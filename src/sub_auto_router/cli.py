from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from sub_auto_router.config import load_config, resolve_config_path, validate_config
from sub_auto_router.models import RouteEvent, format_utc
from sub_auto_router.state import StateStore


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
        help="Output machine-readable JSON.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # profiles
    profiles_parser = subparsers.add_parser("profiles", help="Inspect and validate routing profiles.")
    profiles_sub = profiles_parser.add_subparsers(dest="profiles_cmd", required=True)

    profiles_sub.add_parser("list", help="List all configured profiles.")

    show_parser = profiles_sub.add_parser("show", help="Show details for a single profile.")
    show_parser.add_argument("name", help="Profile name.")

    profiles_sub.add_parser("validate", help="Validate the loaded configuration file.")

    # cooldown
    cooldown_parser = subparsers.add_parser("cooldown", help="Manage provider cooldown circuit breakers.")
    cooldown_sub = cooldown_parser.add_subparsers(dest="cooldown_cmd", required=True)

    cooldown_sub.add_parser("list", help="List currently active provider cooldowns.")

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

    clear_parser = cooldown_sub.add_parser("clear", help="Clear a provider's active cooldown.")
    clear_parser.add_argument("provider", help="Provider name.")

    return parser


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


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "profiles":
        return _handle_profiles(args)
    if args.command == "cooldown":
        return _handle_cooldown(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
