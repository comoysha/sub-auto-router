from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from typing import Sequence

from sub_auto_router.config import load_config, load_env_settings, resolve_config_path, validate_config
from sub_auto_router.dispatch import orca_parameters
from sub_auto_router.models import ProviderStatus, RouteEvent, format_utc
from sub_auto_router.notify import run_watch, send_test_notification
from sub_auto_router.providers import PROVIDERS, discover_all_models, probe_all
from sub_auto_router.router import pick_candidate
from sub_auto_router.runner import run_profile
from sub_auto_router.server import run_server
from sub_auto_router.state import StateStore


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Output machine-readable JSON.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sub-auto-router",
        description="Local auto-router and quota monitor for subscription AI CLIs.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to profiles.yaml (overrides SUB_ROUTER_CONFIG and default path).",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Path to runtime state directory (overrides SUB_ROUTER_STATE_DIR).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=False,
        help="Output machine-readable JSON.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # profiles
    profiles_parser = subparsers.add_parser("profiles", help="Inspect and validate routing profiles.")
    profiles_sub = profiles_parser.add_subparsers(dest="profiles_cmd", required=True)

    list_profiles = profiles_sub.add_parser("list", help="List all configured profiles.")
    _add_json_flag(list_profiles)

    show_parser = profiles_sub.add_parser("show", help="Show details for a single profile.")
    show_parser.add_argument("name", help="Profile name.")
    _add_json_flag(show_parser)

    validate_parser = profiles_sub.add_parser("validate", help="Validate the loaded configuration file.")
    _add_json_flag(validate_parser)

    # cooldown
    cooldown_parser = subparsers.add_parser("cooldown", help="Manage provider cooldown circuit breakers.")
    cooldown_sub = cooldown_parser.add_subparsers(dest="cooldown_cmd", required=True)

    cd_list = cooldown_sub.add_parser("list", help="List currently active provider cooldowns.")
    _add_json_flag(cd_list)

    set_parser = cooldown_sub.add_parser("set", help="Put a provider into cooldown.")
    set_parser.add_argument("provider", help="Provider name (e.g. codex, claude, kimi).")
    set_parser.add_argument(
        "--seconds",
        type=int,
        default=900,
        help="Cooldown duration in seconds (default: 900).",
    )
    set_parser.add_argument(
        "--reason",
        default="manual",
        help="Reason for cooldown (default: manual).",
    )
    _add_json_flag(set_parser)

    clear_parser = cooldown_sub.add_parser("clear", help="Clear a provider's active cooldown.")
    clear_parser.add_argument("provider", help="Provider name.")
    _add_json_flag(clear_parser)

    # status
    status_parser = subparsers.add_parser("status", help="Show provider installation, quota, and cooldown status.")
    _add_json_flag(status_parser)
    status_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass probe cache and refresh provider quota status.",
    )
    status_parser.add_argument(
        "--provider",
        action="append",
        dest="providers",
        default=None,
        help="Filter by provider name (repeatable or comma-separated).",
    )

    # models
    models_parser = subparsers.add_parser("models", help="Discover locally available models for each provider.")
    _add_json_flag(models_parser)
    models_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass model catalog cache and re-scan local CLI caches/commands.",
    )
    models_parser.add_argument(
        "--provider",
        action="append",
        dest="providers",
        default=None,
        help="Filter by provider name (repeatable or comma-separated).",
    )

    # pick
    pick_parser = subparsers.add_parser("pick", help="Select the best candidate for a profile without running it.")
    pick_parser.add_argument(
        "profile",
        nargs="?",
        default=None,
        help="Profile name (defaults to defaults.profile in config).",
    )
    _add_json_flag(pick_parser)
    pick_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass probe cache before selecting a candidate.",
    )
    pick_parser.add_argument("--exclude-provider", help="Skip this provider for this selection.")

    # run
    run_parser = subparsers.add_parser(
        "run",
        help="Route and run the selected subscription CLI for a profile.",
    )
    run_parser.add_argument("profile", help="Profile name.")
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Select candidate and print command without executing it.",
    )
    run_parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Maximum failover retries after rate-limit errors (default: 3).",
    )
    run_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass probe cache on the initial routing attempt.",
    )
    _add_json_flag(run_parser)
    run_parser.add_argument(
        "extra_args",
        nargs="*",
        help="Arguments forwarded to the target CLI (prefix flags with '--').",
    )

    exec_parser = subparsers.add_parser("exec", help="Run one prompt non-interactively using a subscription.")
    exec_parser.add_argument("profile", help="Model chain name.")
    prompt_input = exec_parser.add_mutually_exclusive_group()
    prompt_input.add_argument("--stdin", action="store_true", help="Read the prompt from stdin.")
    prompt_input.add_argument("--prompt", help="Short prompt. Piped stdin is the default.")
    exec_parser.add_argument("--dry-run", action="store_true")
    exec_parser.add_argument("--max-retries", type=int, default=1, help="Fallback attempts in this chain (default: 1).")
    exec_parser.add_argument("--refresh", action="store_true")
    exec_parser.add_argument("--timeout", type=float, default=300, help="Seconds per provider attempt (default: 300).")
    _add_json_flag(exec_parser)

    orca_parser = subparsers.add_parser("orca", help="Dispatch a profile to an existing Orca workspace.")
    orca_parser.add_argument("profile", help="Model chain name.")
    orca_parser.add_argument("--mode", choices=("agent", "worker"), default="agent")
    orca_parser.add_argument("--environment", default="local", help="Saved Orca environment or local.")
    orca_parser.add_argument("--worktree", default="current", help="Existing Orca workspace selector.")
    orca_parser.add_argument("--router-url", default=os.environ.get("SUB_ROUTER_URL"), help="Router on the execution host.")
    orca_parser.add_argument("--orca-bin", help="Override the Orca CLI executable.")
    orca_parser.add_argument("--exclude-provider", help="Skip a provider for a retry of the same chain.")
    orca_parser.add_argument("--timeout", type=float, default=90, help="Seconds for a bridge operation.")
    orca_parser.add_argument("--retry-of", help="Failed Orca dispatch ID for a retry on the same task.")
    orca_input = orca_parser.add_mutually_exclusive_group()
    orca_input.add_argument("--prompt", help="Short agent prompt or worker spec. Piped stdin is the default.")
    orca_input.add_argument("--stdin", action="store_true", help="Read agent prompt or worker spec from stdin.")
    orca_input.add_argument("--task", help="Existing Orca task ID in worker mode.")

    # serve
    serve_parser = subparsers.add_parser(
        "serve",
        help="Start local HTTP server (Web dashboard, JSON API, and Tailscale /usage).",
    )
    serve_parser.add_argument("--host", default=None, help="Bind host (default from SUB_ROUTER_HOST or 127.0.0.1).")
    serve_parser.add_argument("--port", type=int, default=None, help="Bind port (default from SUB_ROUTER_PORT or 8787).")
    serve_parser.add_argument("--token", default=None, help="Optional access token (default from SUB_ROUTER_TOKEN).")

    # watch
    watch_parser = subparsers.add_parser(
        "watch",
        help="Run a one-shot quota check and evaluate alert rules.",
    )
    watch_parser.add_argument(
        "--notify",
        action="store_true",
        help="Send Feishu notifications for triggered alerts.",
    )
    watch_parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass probe cache before evaluating alerts.",
    )
    _add_json_flag(watch_parser)

    # notify
    notify_parser = subparsers.add_parser("notify", help="Manage and test notifications.")
    notify_sub = notify_parser.add_subparsers(dest="notify_cmd", required=True)
    notify_test = notify_sub.add_parser("test", help="Send a test Feishu notification.")
    _add_json_flag(notify_test)

    return parser


def _parse_provider_filter(raw_providers: Sequence[str] | None) -> list[str] | None:
    if not raw_providers:
        return None
    names: list[str] = []
    for item in raw_providers:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
    return names or None


def _format_status_line(status: ProviderStatus) -> str:
    if not status.installed:
        state = "NOT_INSTALLED"
    elif not status.authenticated:
        state = "UNAUTH"
    elif not status.healthy:
        state = "ERROR"
    elif status.cooldown_until:
        state = "COOLDOWN"
    else:
        state = "OK"

    parts = [f"{status.provider:12s} {state:13s}"]
    if status.windows:
        win_parts = []
        for w in status.windows:
            reset_note = f" resets {w.resets_at}" if w.resets_at else ""
            win_parts.append(f"{w.name}={w.remaining_pct:.1f}%{reset_note}")
        parts.append(" | ".join(win_parts))
    elif state == "OK":
        parts.append("no quota telemetry (runtime failover)")

    if status.cooldown_until:
        reason = f" ({status.cooldown_reason})" if status.cooldown_reason else ""
        parts.append(f"cooldown until {status.cooldown_until}{reason}")
    if status.error:
        parts.append(f"error: {status.error}")
    return "  ".join(parts)


def _handle_profiles(args: argparse.Namespace) -> int:
    try:
        resolved_path, is_example = resolve_config_path(args.config)
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.profiles_cmd == "list":
        default_profile = config.defaults.get("profile")
        if args.as_json:
            payload = {
                "config_path": str(resolved_path),
                "is_example_fallback": is_example,
                "default_profile": default_profile,
                "profiles": [
                    {
                        "name": name,
                        "strategy": prof.strategy,
                        "candidates_count": len(prof.candidates),
                        "description": prof.description,
                        "default": name == default_profile,
                    }
                    for name, prof in config.profiles.items()
                ],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        for name, prof in config.profiles.items():
            marker = "*" if name == default_profile else " "
            desc = f" — {prof.description}" if prof.description else ""
            print(f"{marker} {name} ({prof.strategy}, {len(prof.candidates)} candidates){desc}")
        return 0

    if args.profiles_cmd == "show":
        profile = config.profiles.get(args.name)
        if profile is None:
            print(f"Error: Unknown profile '{args.name}'", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(profile.to_dict(), indent=2, ensure_ascii=False))
            return 0

        print(f"Profile: {profile.name}")
        print(f"Strategy: {profile.strategy}")
        if profile.description:
            print(f"Description: {profile.description}")
        print("Candidates:")
        for idx, cand in enumerate(profile.candidates, start=1):
            parts = [f"{cand.provider}/{cand.model}"]
            if cand.reasoning_effort:
                parts.append(f"reasoning_effort={cand.reasoning_effort}")
            if cand.extra_args:
                parts.append(f"extra_args={list(cand.extra_args)}")
            print(f"  {idx}. {' '.join(parts)}")
        return 0

    if args.profiles_cmd == "validate":
        errors = validate_config(config)
        if args.as_json:
            print(
                json.dumps(
                    {
                        "valid": not errors,
                        "config_path": str(resolved_path),
                        "is_example_fallback": is_example,
                        "errors": errors,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0 if not errors else 1

        if errors:
            print(f"Configuration invalid ({resolved_path}):", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1

        source_note = " (example fallback)" if is_example else ""
        print(f"OK: {resolved_path}{source_note}")
        return 0

    return 1


def _handle_cooldown(args: argparse.Namespace) -> int:
    store = StateStore(state_dir=args.state_dir)

    if args.cooldown_cmd == "list":
        active = store.get_active_cooldowns()
        if args.as_json:
            print(json.dumps(active, indent=2, ensure_ascii=False))
            return 0

        if not active:
            print("No active cooldowns.")
            return 0

        for provider, record in sorted(active.items()):
            reason = f" ({record['reason']})" if record.get("reason") else ""
            print(
                f"{provider}: until {record['until']} "
                f"({record['remaining_seconds']}s left){reason}"
            )
        return 0

    if args.cooldown_cmd == "set":
        try:
            record = store.set_cooldown(args.provider, args.seconds, reason=args.reason)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        store.append_event(
            RouteEvent(
                timestamp=format_utc(),
                kind="cooldown_set",
                provider=args.provider,
                reason=args.reason,
                details={"seconds": args.seconds, "until": record["until"]},
            )
        )
        if args.as_json:
            print(json.dumps(record, indent=2, ensure_ascii=False))
            return 0
        print(
            f"Cooldown set for {record['provider']} until {record['until']} "
            f"(reason: {record['reason']})"
        )
        return 0

    if args.cooldown_cmd == "clear":
        removed = store.clear_cooldown(args.provider)
        if removed:
            store.append_event(
                RouteEvent(
                    timestamp=format_utc(),
                    kind="cooldown_clear",
                    provider=args.provider,
                    reason="manual_clear",
                )
            )
        if args.as_json:
            print(json.dumps({"provider": args.provider, "cleared": removed}, indent=2))
            return 0
        if removed:
            print(f"Cooldown cleared for {args.provider}.")
        else:
            print(f"No active cooldown found for {args.provider}.")
        return 0

    return 1


def _handle_status(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    store = StateStore(state_dir=args.state_dir)
    provider_names = _parse_provider_filter(args.providers)
    statuses = probe_all(
        config,
        state_store=store,
        refresh=bool(args.refresh),
        provider_names=provider_names,
    )

    if args.as_json:
        payload = {name: status.to_dict() for name, status in statuses.items()}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    for status in statuses.values():
        print(_format_status_line(status))
    return 0


def _handle_pick(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    profile_name = args.profile or config.defaults.get("profile")
    if not profile_name or profile_name not in config.profiles:
        print(f"Error: Unknown profile '{profile_name}'", file=sys.stderr)
        return 1

    profile = config.profiles[profile_name]
    store = StateStore(state_dir=args.state_dir)
    excluded = {args.exclude_provider} if args.exclude_provider else set()
    if excluded - config.providers.keys():
        print("Error: Unknown excluded provider", file=sys.stderr)
        return 1
    provider_names = list(dict.fromkeys(c.provider for c in profile.candidates if c.provider not in excluded))
    statuses = probe_all(
        config,
        state_store=store,
        refresh=bool(args.refresh),
        provider_names=provider_names,
    )
    decision = pick_candidate(profile_name, config, statuses, exclude_providers=excluded)

    command: list[str] | None = None
    if decision.selected is not None:
        adapter = PROVIDERS.get(decision.selected.provider)
        if adapter is not None:
            command = adapter.build_command(decision.selected, (), config=config)

    if args.as_json:
        payload = decision.to_dict()
        payload["command"] = command
        payload["execution"] = {"orca": orca_parameters(decision.selected)} if decision.selected else None
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if decision.selected is not None else 1

    if decision.selected is None:
        print(f"No eligible candidate for profile '{profile_name}' ({decision.strategy}).", file=sys.stderr)
        for skip in decision.skipped:
            print(f"  skipped {skip.provider}/{skip.model}: {skip.reason}", file=sys.stderr)
        return 1

    sel = decision.selected
    effort = f" reasoning_effort={sel.reasoning_effort}" if sel.reasoning_effort else ""
    print(f"Selected: {sel.provider}/{sel.model}{effort} (profile={profile_name}, strategy={decision.strategy})")
    if command:
        print(f"Command: {shlex.join(command)}")
    for skip in decision.skipped:
        print(f"  skipped {skip.provider}/{skip.model}: {skip.reason}")
    return 0


def _handle_run(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.profile not in config.profiles:
        print(f"Error: Unknown profile '{args.profile}'", file=sys.stderr)
        return 1

    headless = args.command == "exec"
    extra_args = list(getattr(args, "extra_args", None) or []) + args.forwarded_args
    if extra_args and extra_args[0] == "--":
        extra_args = extra_args[1:]

    store = StateStore(state_dir=args.state_dir)
    prompt = None
    if headless:
        prompt = args.prompt
        if prompt is None:
            if args.dry_run:
                prompt = ""
            elif not args.stdin and sys.stdin.isatty():
                print("Error: Pipe the prompt to stdin or use --prompt", file=sys.stderr)
                return 1
            else:
                prompt = sys.stdin.read()
        if not args.dry_run and not prompt.strip():
            print("Error: Prompt must not be empty", file=sys.stderr)
            return 1
    try:
        result = run_profile(
            args.profile,
            extra_args,
            config,
            store,
            dry_run=bool(args.dry_run),
            prompt=prompt,
            timeout=getattr(args, "timeout", 300),
            max_retries=int(args.max_retries),
            refresh=bool(args.refresh),
        )
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
        return result.returncode

    if args.dry_run:
        if result.decision.selected is None or result.command is None:
            print(f"Error: {result.error or 'No eligible candidate available'}", file=sys.stderr)
            for skip in result.decision.skipped:
                print(f"  skipped {skip.provider}/{skip.model}: {skip.reason}", file=sys.stderr)
            return result.returncode
        sel = result.decision.selected
        print(f"Dry run: {sel.provider}/{sel.model} (profile={args.profile})")
        print(shlex.join(result.command))
        return 0

    if result.stdout and (not headless or result.returncode == 0):
        sys.stdout.write(result.stdout)
        if not headless and not result.stdout.endswith("\n"):
            sys.stdout.write("\n")
    if result.stderr:
        sys.stderr.write(result.stderr)
        if not result.stderr.endswith("\n"):
            sys.stderr.write("\n")
    if result.error and (headless or not result.stderr):
        print(f"Error: {result.error}", file=sys.stderr)
    return result.returncode


def _handle_serve(args: argparse.Namespace) -> int:
    env = load_env_settings()
    host = args.host or env.host or "127.0.0.1"
    port = args.port if args.port is not None else (env.port or 8787)
    token = args.token if args.token is not None else (env.token or "")
    run_server(
        host,
        port,
        config_path=args.config,
        state_dir=args.state_dir,
        token=token,
    )
    return 0


def _handle_orca(args: argparse.Namespace) -> int:
    from sub_auto_router.orca_bridge import OrcaBridgeError, OrcaOptions, route_to_orca

    env = load_env_settings()
    if args.environment != "local" and not args.router_url:
        print("Error: Set --router-url to the router on the paired execution host", file=sys.stderr)
        return 1
    prompt = args.prompt
    if args.task is None and prompt is None:
        if not args.stdin and sys.stdin.isatty():
            print("Error: Pipe the brief to stdin or use --prompt", file=sys.stderr)
            return 1
        prompt = sys.stdin.read()
    try:
        result = route_to_orca(OrcaOptions(
            profile=args.profile, router_url=args.router_url or f"http://127.0.0.1:{env.port}",
            router_token=env.token or "", binary=args.orca_bin or "", worktree=args.worktree,
            environment=args.environment, mode=args.mode, prompt=prompt, task=args.task,
            retry_of=args.retry_of, exclude_provider=args.exclude_provider, timeout=args.timeout,
        ))
    except (OrcaBridgeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["started"] else 1


def _handle_watch(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    store = StateStore(state_dir=args.state_dir)
    statuses = probe_all(config, state_store=store, refresh=bool(args.refresh))
    alerts = run_watch(config, store, statuses, notify=bool(args.notify))
    if args.as_json:
        print(json.dumps(alerts, indent=2, ensure_ascii=False))
        return 0
    if not alerts:
        print("OK: no alerts triggered.")
        return 0
    for alert in alerts:
        print(f"[{alert.get('level', 'info')}] {alert.get('title', '')}: {alert.get('message', '')}")
    return 0


def _handle_models(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    store = StateStore(state_dir=args.state_dir)
    provider_names = _parse_provider_filter(args.providers)
    catalogs = discover_all_models(
        config,
        state_store=store,
        refresh=bool(args.refresh),
        provider_names=provider_names,
    )

    if args.as_json:
        payload = {name: cat.to_dict() for name, cat in catalogs.items()}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    for name, cat in catalogs.items():
        if cat.error and not cat.models:
            print(f"{name}: ERROR ({cat.error})")
            continue
        if not cat.models:
            print(f"{name}: (no local models discovered)")
            continue
        print(f"{name} ({cat.source or 'local'}):")
        for m in cat.models:
            tags: list[str] = []
            if m.is_alias:
                tags.append("alias")
            if m.is_default:
                tags.append("default")
            if m.disabled:
                tags.append("plan-locked")
            if m.efforts:
                tags.append(f"efforts={','.join(m.efforts)}")
            tag_str = f" [{' | '.join(tags)}]" if tags else ""
            print(f"  - {m.id}{tag_str}")
    return 0


def _handle_notify(args: argparse.Namespace) -> int:
    if args.notify_cmd == "test":
        ok = send_test_notification()
        if args.as_json:
            print(json.dumps({"ok": ok}, indent=2))
            return 0 if ok else 1
        if ok:
            print("Test Feishu notification sent successfully.")
            return 0
        print("Feishu notification not sent (check FEISHU_NOTIFY_WEBHOOK).", file=sys.stderr)
        return 1
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    forwarded_args: list[str] = []
    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        cli_argv = raw_argv[:sep_idx]
        forwarded_args = raw_argv[sep_idx + 1 :]
    else:
        cli_argv = raw_argv

    parser = _build_parser()
    args = parser.parse_args(cli_argv)
    args.forwarded_args = forwarded_args

    if forwarded_args and args.command != "run":
        parser.error(f"Unexpected arguments after '--': {' '.join(forwarded_args)}")

    if args.command == "profiles":
        return _handle_profiles(args)
    if args.command == "cooldown":
        return _handle_cooldown(args)
    if args.command == "status":
        return _handle_status(args)
    if args.command == "models":
        return _handle_models(args)
    if args.command == "pick":
        return _handle_pick(args)
    if args.command in {"run", "exec"}:
        return _handle_run(args)
    if args.command == "orca":
        return _handle_orca(args)
    if args.command == "serve":
        return _handle_serve(args)
    if args.command == "watch":
        return _handle_watch(args)
    if args.command == "notify":
        return _handle_notify(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
