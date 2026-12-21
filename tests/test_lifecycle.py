from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "install.sh"


def _detect_uv_cache_dir() -> str | None:
    if os.environ.get("UV_CACHE_DIR"):
        return os.environ["UV_CACHE_DIR"]
    if shutil.which("uv") is None:
        return None
    proc = subprocess.run(
        ["uv", "cache", "dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _build_release_tarball(archive_path: Path, tag: str) -> str:
    """Create a wrapped release tarball matching .github/workflows/release.yml."""
    include_items = [
        "src",
        "config",
        "scripts",
        "launchd",
        "launchd_script",
        "integrations",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "install.sh",
        ".python-version",
    ]
    exclude_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
    exclude_files = {".DS_Store"}

    def _ignore(_directory: str, names: list[str]) -> list[str]:
        return [
            name
            for name in names
            if name in exclude_dirs or name in exclude_files or name.endswith(".pyc")
        ]

    with tempfile.TemporaryDirectory() as stage_tmp:
        pkg_dir = Path(stage_tmp) / f"sub-auto-router-{tag}"
        pkg_dir.mkdir(parents=True)
        for item in include_items:
            src = REPO_ROOT / item
            if not src.exists():
                continue
            dst = pkg_dir / item
            if src.is_dir():
                shutil.copytree(src, dst, ignore=_ignore, symlinks=False)
            else:
                shutil.copy2(src, dst)
        (pkg_dir / "VERSION").write_text(f"{tag}\n", encoding="utf-8")

        with tarfile.open(archive_path, "w:gz") as tf:
            tf.add(pkg_dir, arcname=pkg_dir.name)

    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    return digest


class LifecycleTest(unittest.TestCase):
    uv_cache_dir: str | None = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.uv_cache_dir = _detect_uv_cache_dir()

    def _make_sandbox(self, tmp: str) -> tuple[dict[str, Path], dict[str, str]]:
        root = Path(tmp)
        paths = {
            "root": root,
            "home": root / "home",
            "install": root / "share" / "sub-auto-router",
            "bin": root / "bin",
            "config": root / "config" / "profiles.yaml",
            "state": root / "state",
            "agents": root / "LaunchAgents",
            "empty_cwd": root / "empty-cwd",
        }
        for key in ("home", "agents", "empty_cwd"):
            paths[key].mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(paths["home"]),
                "SUB_ROUTER_INSTALL_DIR": str(paths["install"]),
                "SUB_ROUTER_BIN_DIR": str(paths["bin"]),
                "SUB_ROUTER_CONFIG": str(paths["config"]),
                "SUB_ROUTER_STATE_DIR": str(paths["state"]),
                "SUB_ROUTER_LAUNCH_AGENTS_DIR": str(paths["agents"]),
                "SUB_ROUTER_SERVICE_LABEL": "io.github.sub-auto-router.test",
                "SUB_ROUTER_SKIP_LAUNCHD": "1",
                "TMPDIR": str(root / "tmp"),
            }
        )
        Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
        if self.uv_cache_dir:
            env["UV_CACHE_DIR"] = self.uv_cache_dir
        return paths, env

    def _run(
        self,
        args: list[str],
        *,
        env: dict[str, str],
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            args,
            env=env,
            cwd=str(cwd) if cwd else str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"Command failed (rc={proc.returncode}): {args}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return proc

    def test_full_lifecycle_local_archive_rollback_and_uninstall(self) -> None:
        if shutil.which("uv") is None:
            self.skipTest("uv is required for lifecycle installation test")

        with tempfile.TemporaryDirectory() as tmp:
            paths, env = self._make_sandbox(tmp)
            install_dir = paths["install"]
            bin_dir = paths["bin"]
            config_path = paths["config"]
            state_dir = paths["state"]
            agents_dir = paths["agents"]
            empty_cwd = paths["empty_cwd"]
            plist_path = agents_dir / "io.github.sub-auto-router.test.plist"

            # 1. status before install exits 0 cleanly
            status_before = self._run(["bash", str(INSTALL_SCRIPT), "status"], env=env)
            self.assertIn("not installed", status_before.stdout)

            # 2. install --from-local (v1) with LaunchAgent plist generation
            # Unset SUB_ROUTER_CONFIG here so LaunchAgent installs before user config exists
            # and detached CLI calls exercise fallback to bundled config/profiles.example.yaml.
            install_env = {k: v for k, v in env.items() if k != "SUB_ROUTER_CONFIG"}
            self._run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "install",
                    "--from-local",
                    str(REPO_ROOT),
                    "--version",
                    "v0.1.0-test1",
                    "--with-service",
                ],
                env=install_env,
            )

            current_link = install_dir / "current"
            previous_link = install_dir / "previous"
            self.assertTrue(current_link.is_symlink())
            self.assertEqual(os.readlink(current_link), "releases/v0.1.0-test1")
            self.assertFalse(previous_link.exists())

            rel1 = install_dir / "releases" / "v0.1.0-test1"
            self.assertEqual((rel1 / "VERSION").read_text(encoding="utf-8").strip(), "v0.1.0-test1")
            self.assertTrue((rel1 / "config" / "profiles.example.yaml").is_file())
            self.assertTrue((rel1 / ".venv" / "bin" / "sub-auto-router").is_file())
            self.assertTrue((rel1 / ".venv" / "bin" / "sar").is_file())

            # Bin symlinks point through logical current path
            for cmd in ("sub-auto-router", "sar"):
                link = bin_dir / cmd
                self.assertTrue(link.is_symlink())
                self.assertEqual(
                    os.readlink(link),
                    str(install_dir / "current" / ".venv" / "bin" / cmd),
                )

            # LaunchAgent plist preserves logical current path (NOT resolved releases/<ver>)
            self.assertTrue(plist_path.is_file())
            with plist_path.open("rb") as f:
                plist_data = plistlib.load(f)
            expected_current = os.path.abspath(str(install_dir / "current"))
            self.assertEqual(plist_data["WorkingDirectory"], expected_current)
            self.assertEqual(
                plist_data["ProgramArguments"],
                [os.path.join(expected_current, "scripts", "run_router_foreground.sh")],
            )
            self.assertNotIn("releases/", plist_data["WorkingDirectory"])

            # Detached execution from unrelated empty directory falls back to bundled example config
            self.assertFalse(config_path.exists())
            self._run([str(bin_dir / "sub-auto-router"), "--help"], env=install_env, cwd=empty_cwd)
            self._run([str(bin_dir / "sar"), "--help"], env=install_env, cwd=empty_cwd)
            profiles_proc = self._run(
                [str(bin_dir / "sar"), "profiles", "list", "--json"],
                env=install_env,
                cwd=empty_cwd,
            )
            profiles_payload = json.loads(profiles_proc.stdout)
            self.assertIn("profiles", profiles_payload)
            self.assertTrue(profiles_payload["profiles"])

            validate_proc = self._run(
                [str(bin_dir / "sub-auto-router"), "profiles", "validate", "--json"],
                env=install_env,
                cwd=empty_cwd,
            )
            validate_payload = json.loads(validate_proc.stdout)
            self.assertTrue(validate_payload.get("valid"))
            self.assertTrue(validate_payload.get("is_example_fallback"))
            self.assertIn("releases/v0.1.0-test1/config/profiles.example.yaml", validate_payload["config_path"])

            # 3. Seed user config and runtime state to confirm preservation across upgrade/uninstall
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_sentinel = "version: 1\n# user sentinel\n"
            config_path.write_text(config_sentinel, encoding="utf-8")
            state_dir.mkdir(parents=True, exist_ok=True)
            cooldown_sentinel = '{"codex": {"until": "2099-01-01T00:00:00Z"}}'
            (state_dir / "cooldowns.json").write_text(cooldown_sentinel, encoding="utf-8")
            (state_dir / "events.jsonl").write_text('{"event": "sentinel"}\n', encoding="utf-8")

            # 4. upgrade --from-local (v2) updates current & previous
            self._run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "upgrade",
                    "--from-local",
                    str(REPO_ROOT),
                    "--version",
                    "v0.1.0-test2",
                ],
                env=env,
            )
            self.assertEqual(os.readlink(current_link), "releases/v0.1.0-test2")
            self.assertEqual(os.readlink(previous_link), "releases/v0.1.0-test1")

            # 5. upgrade to same version without --force is a no-op
            noop = self._run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "upgrade",
                    "--from-local",
                    str(REPO_ROOT),
                    "--version",
                    "v0.1.0-test2",
                ],
                env=env,
            )
            self.assertIn("Already at version v0.1.0-test2", noop.stdout)
            self.assertEqual(os.readlink(previous_link), "releases/v0.1.0-test1")

            # 6. upgrade --from-archive with valid SHA256SUMS.txt and --keep 2
            archive_dir = paths["root"] / "archives"
            archive_dir.mkdir()
            archive_path = archive_dir / "sub-auto-router-v0.1.0-test3.tar.gz"
            digest = _build_release_tarball(archive_path, "v0.1.0-test3")
            good_sums = archive_dir / "SHA256SUMS.txt"
            good_sums.write_text(f"{digest}  {archive_path.name}\n", encoding="utf-8")

            self._run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "upgrade",
                    "--from-archive",
                    str(archive_path),
                    "--checksums",
                    str(good_sums),
                    "--keep",
                    "2",
                ],
                env=env,
            )
            self.assertEqual(os.readlink(current_link), "releases/v0.1.0-test3")
            self.assertEqual(os.readlink(previous_link), "releases/v0.1.0-test2")
            self.assertFalse((install_dir / "releases" / "v0.1.0-test1").exists())
            self.assertTrue((install_dir / "releases" / "v0.1.0-test2").is_dir())
            self.assertTrue((install_dir / "releases" / "v0.1.0-test3").is_dir())

            # 7. corrupted checksum must fail without altering current/previous or leaving staging behind
            bad_sums = archive_dir / "BAD_SHA256SUMS.txt"
            bad_sums.write_text(f"{'0' * 64}  {archive_path.name}\n", encoding="utf-8")
            failed = self._run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "upgrade",
                    "--from-archive",
                    str(archive_path),
                    "--checksums",
                    str(bad_sums),
                    "--version",
                    "v0.1.0-corrupt",
                ],
                env=env,
                check=False,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("SHA-256 mismatch", failed.stderr)
            self.assertEqual(os.readlink(current_link), "releases/v0.1.0-test3")
            self.assertEqual(os.readlink(previous_link), "releases/v0.1.0-test2")
            self.assertFalse((install_dir / "releases" / "v0.1.0-corrupt").exists())
            # Ensure staging temp dirs were cleaned up
            tmp_leftovers = list(Path(env["TMPDIR"]).glob("sub-auto-router-stage.*"))
            self.assertEqual(tmp_leftovers, [])

            # 8. rollback (no args) returns to v0.1.0-test2
            self._run(["bash", str(INSTALL_SCRIPT), "rollback"], env=env)
            self.assertEqual(os.readlink(current_link), "releases/v0.1.0-test2")
            self.assertEqual(os.readlink(previous_link), "releases/v0.1.0-test3")

            # 9. status reports active, previous, releases, bin links, config, state, and plist
            status_after = self._run(["bash", str(INSTALL_SCRIPT), "status"], env=env)
            self.assertIn("Current version: v0.1.0-test2", status_after.stdout)
            self.assertIn("Previous version: v0.1.0-test3", status_after.stdout)
            self.assertIn("Config:", status_after.stdout)
            self.assertIn("(exists)", status_after.stdout)
            self.assertIn("current/scripts/run_router_foreground.sh", status_after.stdout)

            # 10. uninstall removes install dir, bin symlinks, and owned plist, while preserving config & state
            self._run(["bash", str(INSTALL_SCRIPT), "uninstall"], env=env)
            self.assertFalse(install_dir.exists())
            self.assertFalse((bin_dir / "sub-auto-router").exists())
            self.assertFalse((bin_dir / "sar").exists())
            self.assertFalse(plist_path.exists())
            self.assertEqual(config_path.read_text(encoding="utf-8"), config_sentinel)
            self.assertEqual((state_dir / "cooldowns.json").read_text(encoding="utf-8"), cooldown_sentinel)
            self.assertTrue((state_dir / "events.jsonl").is_file())

    def test_uninstall_preserves_foreign_symlinks_and_plist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths, env = self._make_sandbox(tmp)
            paths["install"].mkdir(parents=True)
            paths["bin"].mkdir(parents=True)
            foreign_bin = paths["bin"] / "sar"
            foreign_bin.symlink_to("/usr/bin/true")

            foreign_plist = paths["agents"] / "io.github.sub-auto-router.test.plist"
            with foreign_plist.open("wb") as f:
                plistlib.dump(
                    {
                        "Label": "io.github.sub-auto-router.test",
                        "ProgramArguments": ["/some/other/checkout/scripts/run_router_foreground.sh"],
                    },
                    f,
                )

            self._run(["bash", str(INSTALL_SCRIPT), "uninstall"], env=env)
            self.assertFalse(paths["install"].exists())
            self.assertTrue(foreign_bin.is_symlink())
            self.assertEqual(os.readlink(foreign_bin), "/usr/bin/true")
            self.assertTrue(foreign_plist.is_file())

    def test_install_service_replace_keeps_logical_current_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths, env = self._make_sandbox(tmp)
            rel_dir = paths["install"] / "releases" / "v1.0.0"
            (rel_dir / "launchd").mkdir(parents=True)
            (rel_dir / "launchd_script").mkdir(parents=True)
            (rel_dir / "scripts").mkdir(parents=True)
            (rel_dir / ".venv" / "bin").mkdir(parents=True)
            shutil.copy2(
                REPO_ROOT / "launchd" / "io.github.sub-auto-router.plist.template",
                rel_dir / "launchd" / "io.github.sub-auto-router.plist.template",
            )
            shutil.copy2(
                REPO_ROOT / "launchd_script" / "install_and_start_service.sh",
                rel_dir / "launchd_script" / "install_and_start_service.sh",
            )
            stub_exe = rel_dir / ".venv" / "bin" / "sub-auto-router"
            stub_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub_exe.chmod(0o755)

            current_link = paths["install"] / "current"
            current_link.symlink_to("releases/v1.0.0")

            # Seed an existing plist pointing to an old checkout path
            plist_path = paths["agents"] / "io.github.sub-auto-router.test.plist"
            with plist_path.open("wb") as f:
                plistlib.dump(
                    {
                        "Label": "io.github.sub-auto-router.test",
                        "ProgramArguments": ["/legacy/checkout/scripts/run_router_foreground.sh"],
                    },
                    f,
                )

            paths["config"].parent.mkdir(parents=True, exist_ok=True)
            paths["config"].write_text("version: 1\n", encoding="utf-8")

            env["SUB_ROUTER_SERVICE_ROOT"] = str(current_link)
            self._run(
                ["bash", str(current_link / "launchd_script" / "install_and_start_service.sh"), "--replace"],
                env=env,
            )

            with plist_path.open("rb") as f:
                plist_data = plistlib.load(f)
            expected_root = os.path.abspath(str(current_link))
            self.assertEqual(plist_data["WorkingDirectory"], expected_root)
            self.assertEqual(
                plist_data["ProgramArguments"],
                [os.path.join(expected_root, "scripts", "run_router_foreground.sh")],
            )
            self.assertNotIn("releases/v1.0.0", plist_data["WorkingDirectory"])

    def test_run_router_foreground_prefers_venv_without_uv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            (root / "scripts").mkdir(parents=True)
            (root / ".venv" / "bin").mkdir(parents=True)
            runner = root / "scripts" / "run_router_foreground.sh"
            shutil.copy2(REPO_ROOT / "scripts" / "run_router_foreground.sh", runner)
            runner.chmod(0o755)

            stub = root / ".venv" / "bin" / "sub-auto-router"
            stub.write_text('#!/bin/sh\necho "venv-exec:$*"\n', encoding="utf-8")
            stub.chmod(0o755)

            # Put a failing uv stub on PATH to prove uv is not invoked
            fake_bin = Path(tmp) / "fakebin"
            fake_bin.mkdir()
            fake_uv = fake_bin / "uv"
            fake_uv.write_text("#!/bin/sh\necho 'uv should not be called' >&2\nexit 99\n", encoding="utf-8")
            fake_uv.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            env["HOME"] = str(Path(tmp) / "emptyhome")

            proc = subprocess.run(
                ["/bin/bash", str(runner)],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc.stdout.strip(), "venv-exec:serve")

    def test_from_archive_rejects_path_traversal(self) -> None:
        if shutil.which("uv") is None:
            self.skipTest("uv is required for install.sh archive check")

        with tempfile.TemporaryDirectory() as tmp:
            paths, env = self._make_sandbox(tmp)
            bad_tar = paths["root"] / "evil.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                data = b"pwned"
                info = tarfile.TarInfo(name="../escaped.txt")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))

            proc = self._run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "install",
                    "--from-archive",
                    str(bad_tar),
                    "--version",
                    "v0.0.1-evil",
                ],
                env=env,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Unsafe path", proc.stderr)
            self.assertFalse((paths["install"] / "current").exists())


if __name__ == "__main__":
    unittest.main()
