#!/usr/bin/env bash
set -euo pipefail

# Sub Auto Router lifecycle manager: install / upgrade / rollback / status / uninstall
# Compatible with macOS default Bash 3.2+ and Linux Bash.
#
# Four-directory layout (defaults):
#   Runtime:  ${SUB_ROUTER_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/sub-auto-router}
#               releases/<ver>/  (isolated release dir with its own .venv/)
#               current          -> releases/<ver>
#               previous         -> releases/<prev_ver>
#   Binaries: ${SUB_ROUTER_BIN_DIR:-$HOME/.local/bin}/{sub-auto-router,sar}
#   Config:   ${SUB_ROUTER_CONFIG:-$HOME/.config/sub-auto-router/profiles.yaml}
#   State:    ${SUB_ROUTER_STATE_DIR:-$HOME/.local/state/sub-auto-router}

DEFAULT_REPO="comoysha/sub-auto-router"
DEFAULT_KEEP=5
DEFAULT_LABEL="io.github.sub-auto-router"

REPO="${SUB_ROUTER_REPO:-$DEFAULT_REPO}"
INSTALL_DIR="${SUB_ROUTER_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/sub-auto-router}"
BIN_DIR="${SUB_ROUTER_BIN_DIR:-$HOME/.local/bin}"
CONFIG_PATH="${SUB_ROUTER_CONFIG:-$HOME/.config/sub-auto-router/profiles.yaml}"
STATE_DIR="${SUB_ROUTER_STATE_DIR:-$HOME/.local/state/sub-auto-router}"
SERVICE_LABEL="${SUB_ROUTER_SERVICE_LABEL:-$DEFAULT_LABEL}"
LAUNCH_AGENTS_DIR="${SUB_ROUTER_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
SKIP_LAUNCHD="${SUB_ROUTER_SKIP_LAUNCHD:-0}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -L)"
STAGING_DIR=""
BACKUP_DIR=""
ACTIVE_TARGET_DIR=""
INSTALL_COMMITTED=0

cleanup() {
    if [[ -n "$STAGING_DIR" && -d "$STAGING_DIR" ]]; then
        rm -rf "$STAGING_DIR"
    fi
    if (( INSTALL_COMMITTED == 0 )); then
        if [[ -n "$ACTIVE_TARGET_DIR" && -d "$ACTIVE_TARGET_DIR" ]]; then
            rm -rf "$ACTIVE_TARGET_DIR"
        fi
        if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" && -n "$ACTIVE_TARGET_DIR" ]]; then
            mv "$BACKUP_DIR" "$ACTIVE_TARGET_DIR"
        fi
    else
        if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then
            rm -rf "$BACKUP_DIR"
        fi
    fi
}
trap cleanup EXIT

log() {
    printf '%s\n' "$*"
}

err() {
    printf 'Error: %s\n' "$*" >&2
}

usage() {
    cat <<'USAGE'
Usage: install.sh <command> [options]

Commands:
  install    Install a release into ~/.local/share/sub-auto-router/releases/<ver>
  upgrade    Install a newer release, switch current atomically, and restart LaunchAgent
  rollback   Switch current back to previous (or a specified installed version)
  status     Show active version, symlinks, installed releases, and service state
  uninstall  Remove LaunchAgent (if owned), bin symlinks, and runtime install dir

Options for install / upgrade:
  --version <ver|latest>   Target version tag (default: latest for GitHub Releases)
  --from-local [dir]       Install from a local checkout directory (default: script dir)
  --from-archive <tar.gz>  Install from a local release tarball
  --checksums <file>       SHA256SUMS.txt file to verify --from-archive against
  --with-service           Install or replace the macOS LaunchAgent bound to current
  --keep <N>               Number of recent releases to retain (default: 5)
  --force                  Reinstall even if the target version is already active or exists

Options for uninstall:
  --purge-config           Also remove user configuration file (kept by default)
  --purge-state            Also remove runtime state directory (kept by default)

Environment overrides:
  SUB_ROUTER_INSTALL_DIR        Runtime root (default: ${XDG_DATA_HOME:-~/.local/share}/sub-auto-router)
  SUB_ROUTER_BIN_DIR            Command symlink dir (default: ~/.local/bin)
  SUB_ROUTER_CONFIG             User config file (default: ~/.config/sub-auto-router/profiles.yaml)
  SUB_ROUTER_STATE_DIR          Runtime state dir (default: ~/.local/state/sub-auto-router)
  SUB_ROUTER_REPO               GitHub repository (default: comoysha/sub-auto-router)
  SUB_ROUTER_SERVICE_LABEL      LaunchAgent label (default: io.github.sub-auto-router)
  SUB_ROUTER_LAUNCH_AGENTS_DIR  LaunchAgents dir (default: ~/Library/LaunchAgents)
  SUB_ROUTER_SKIP_LAUNCHD=1     Skip launchctl operations (sandbox/testing)
USAGE
}

abs_logical() {
    python3 - "$1" <<'PY'
import os, sys
print(os.path.abspath(os.path.expanduser(sys.argv[1])))
PY
}

INSTALL_DIR="$(abs_logical "$INSTALL_DIR")"
BIN_DIR="$(abs_logical "$BIN_DIR")"
CONFIG_PATH="$(abs_logical "$CONFIG_PATH")"
STATE_DIR="$(abs_logical "$STATE_DIR")"
LAUNCH_AGENTS_DIR="$(abs_logical "$LAUNCH_AGENTS_DIR")"

validate_version_name() {
    local v="$1"
    if [[ -z "$v" || "$v" == "." || "$v" == ".." ]]; then
        err "Invalid version name: '$v'"
        exit 1
    fi
    if [[ ! "$v" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
        err "Invalid version name '$v' (allowed: letters, digits, '.', '_', '+', '-')"
        exit 1
    fi
}

validate_positive_int() {
    local val="$1"
    local name="$2"
    if [[ ! "$val" =~ ^[1-9][0-9]*$ ]]; then
        err "$name must be a positive integer, got '$val'"
        exit 1
    fi
}

atomic_symlink() {
    local target="$1"
    local link_path="$2"
    local link_dir tmp_link
    link_dir="$(dirname "$link_path")"
    mkdir -p "$link_dir"
    tmp_link="$(mktemp "$link_dir/.tmp-link.XXXXXXXX")"
    rm -f "$tmp_link"
    ln -s "$target" "$tmp_link"
    if [[ "$(uname -s)" == "Darwin" ]]; then
        if ! mv -h -f "$tmp_link" "$link_path"; then
            rm -f "$tmp_link"
            err "Failed to atomically replace symlink: $link_path"
            exit 1
        fi
    else
        if ! mv -Tf "$tmp_link" "$link_path"; then
            rm -f "$tmp_link"
            err "Failed to atomically replace symlink: $link_path"
            exit 1
        fi
    fi
}

read_link_target() {
    local p="$1"
    if [[ -L "$p" ]]; then
        readlink "$p"
    fi
}

current_version_name() {
    local cur_link="$INSTALL_DIR/current"
    if [[ -L "$cur_link" ]]; then
        local target
        target="$(readlink "$cur_link")"
        basename "$target"
    elif [[ -f "$cur_link/VERSION" ]]; then
        tr -d '[:space:]' < "$cur_link/VERSION"
    fi
}

previous_version_name() {
    local prev_link="$INSTALL_DIR/previous"
    if [[ -L "$prev_link" ]]; then
        local target
        target="$(readlink "$prev_link")"
        basename "$target"
    fi
}

read_pyproject_version() {
    local dir="$1"
    python3 - "$dir/pyproject.toml" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
ver = data.get("project", {}).get("version", "")
if not isinstance(ver, str) or not ver.strip():
    sys.exit("Could not read project.version from pyproject.toml")
print(ver.strip())
PY
}

fetch_latest_tag() {
    command -v curl >/dev/null || { err "curl is required to fetch releases"; exit 1; }
    local api_url="https://api.github.com/repos/${REPO}/releases/latest"
    local payload
    if ! payload="$(curl -fsSL "$api_url")"; then
        err "Failed to query latest release from $api_url"
        exit 1
    fi
    python3 - "$payload" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
tag = data.get("tag_name")
if not isinstance(tag, str) or not tag.strip():
    sys.exit("Latest GitHub release response did not contain tag_name")
print(tag.strip())
PY
}

verify_sha256() {
    local archive_path="$1"
    local checksums_path="$2"
    if [[ ! -f "$checksums_path" ]]; then
        err "Checksums file not found: $checksums_path"
        exit 1
    fi
    python3 - "$archive_path" "$checksums_path" <<'PY'
import hashlib, os, sys

archive_path, checksums_path = sys.argv[1], sys.argv[2]
archive_name = os.path.basename(archive_path)

expected = None
with open(checksums_path, "r", encoding="utf-8") as f:
    for raw_line in f:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].strip().lower(), parts[1].strip()
        if fname.startswith("*"):
            fname = fname[1:]
        fname = os.path.basename(fname)
        if fname == archive_name:
            expected = digest
            break

if expected is None:
    sys.exit(f"No SHA-256 entry for '{archive_name}' in {checksums_path}")

h = hashlib.sha256()
with open(archive_path, "rb") as f:
    for chunk in iter(lambda: f.read(65536), b""):
        h.update(chunk)
actual = h.hexdigest().lower()

if actual != expected:
    sys.exit(f"SHA-256 mismatch for {archive_name}: expected {expected}, got {actual}")

print(f"Verified SHA-256 for {archive_name}: {actual[:12]}...")
PY
}

extract_tarball_safely() {
    local archive_path="$1"
    local dest_dir="$2"
    python3 - "$archive_path" "$dest_dir" <<'PY'
import os, sys, tarfile

archive_path, dest_dir = sys.argv[1], sys.argv[2]
os.makedirs(dest_dir, exist_ok=True)
dest_real = os.path.realpath(dest_dir)

with tarfile.open(archive_path, "r:*") as tf:
    members = tf.getmembers()
    # Determine if all non-root entries share a single top-level directory prefix
    top_levels = set()
    for m in members:
        norm = os.path.normpath(m.name)
        if norm in ("", "."):
            continue
        if norm.startswith("/") or ".." in norm.split(os.sep):
            sys.exit(f"Unsafe path in archive: {m.name}")
        top_levels.add(norm.split(os.sep, 1)[0])

    strip_prefix = None
    if len(top_levels) == 1:
        only = next(iter(top_levels))
        # Only strip if it looks like a wrapper directory (multiple entries under it)
        nested = any(
            os.path.normpath(m.name).startswith(only + os.sep)
            for m in members
        )
        if nested:
            strip_prefix = only

    for m in members:
        norm = os.path.normpath(m.name)
        if norm in ("", "."):
            continue
        if strip_prefix is not None:
            if norm == strip_prefix:
                continue
            prefix = strip_prefix + os.sep
            if not norm.startswith(prefix):
                sys.exit(f"Unexpected entry outside top-level directory: {m.name}")
            rel = norm[len(prefix):]
        else:
            rel = norm

        target = os.path.realpath(os.path.join(dest_real, rel))
        if target != dest_real and not target.startswith(dest_real + os.sep):
            sys.exit(f"Archive entry escapes destination: {m.name}")

        if m.issym() or m.islnk():
            sys.exit(f"Archive contains disallowed link entry: {m.name}")
        if m.isdev():
            sys.exit(f"Archive contains disallowed device entry: {m.name}")

        out_path = os.path.join(dest_real, rel)
        if m.isdir():
            os.makedirs(out_path, exist_ok=True)
        elif m.isfile():
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with src, open(out_path, "wb") as dst:
                dst.write(src.read())
            # Preserve executable bit where set
            mode = 0o755 if (m.mode & 0o111) else 0o644
            os.chmod(out_path, mode)
PY
}

copy_local_assets() {
    local src_dir="$1"
    local dest_dir="$2"
    python3 - "$src_dir" "$dest_dir" <<'PY'
import os, shutil, sys

src_dir, dest_dir = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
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

def should_ignore(directory, names):
    ignored = []
    for name in names:
        if name in exclude_dirs or name in exclude_files or name.endswith(".pyc"):
            ignored.append(name)
    return ignored

os.makedirs(dest_dir, exist_ok=True)
for item in include_items:
    src = os.path.join(src_dir, item)
    dst = os.path.join(dest_dir, item)
    if not os.path.exists(src):
        continue
    if os.path.isdir(src):
        shutil.copytree(src, dst, ignore=should_ignore, symlinks=False)
    else:
        shutil.copy2(src, dst)
PY
}

validate_staged_assets() {
    local dir="$1"
    local required=(
        "pyproject.toml"
        "uv.lock"
        "src/sub_auto_router"
        "config/profiles.example.yaml"
        "scripts/run_router_foreground.sh"
        "launchd/io.github.sub-auto-router.plist.template"
        "launchd_script/install_and_start_service.sh"
    )
    local rel
    for rel in "${required[@]}"; do
        if [[ ! -e "$dir/$rel" ]]; then
            err "Release payload is missing required path: $rel"
            exit 1
        fi
    done
}

ensure_executable_bits() {
    local dir="$1"
    local pattern
    for pattern in \
        "$dir/install.sh" \
        "$dir/scripts/"*.sh \
        "$dir/launchd_script/"*.sh \
        "$dir/integrations/swiftbar/"*.sh; do
        if [[ -f "$pattern" ]]; then
            chmod 0755 "$pattern"
        fi
    done
}

prune_releases() {
    local keep="$1"
    local releases_dir="$INSTALL_DIR/releases"
    local cur_name prev_name
    cur_name="$(current_version_name || true)"
    prev_name="$(previous_version_name || true)"

    python3 - "$releases_dir" "$keep" "$cur_name" "$prev_name" <<'PY'
import os, shutil, sys

releases_dir, keep_str, cur_name, prev_name = sys.argv[1:]
keep = int(keep_str)
protected = {n for n in (cur_name, prev_name) if n}

entries = []
for name in os.listdir(releases_dir):
    if name.startswith("."):
        continue
    full = os.path.join(releases_dir, name)
    if not os.path.isdir(full) or os.path.islink(full):
        continue
    st = os.stat(full)
    entries.append((st.st_mtime_ns, name, full))

entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
kept = 0
for _, name, full in entries:
    if name in protected:
        kept += 1
        continue
    if kept < keep:
        kept += 1
        continue
    shutil.rmtree(full)
    print(f"Pruned old release: {name}")
PY
}

plist_program_arg0() {
    local plist_path="$1"
    if [[ ! -f "$plist_path" ]]; then
        return 0
    fi
    if command -v /usr/libexec/PlistBuddy >/dev/null 2>&1; then
        /usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$plist_path" 2>/dev/null || true
    else
        python3 - "$plist_path" <<'PY'
import plistlib, sys
with open(sys.argv[1], "rb") as f:
    data = plistlib.load(f)
args = data.get("ProgramArguments") or []
print(args[0] if args else "")
PY
    fi
}

restart_or_install_service() {
    local with_service="$1"
    local plist_path="$LAUNCH_AGENTS_DIR/$SERVICE_LABEL.plist"
    local expected_runner="$INSTALL_DIR/current/scripts/run_router_foreground.sh"
    local installer="$INSTALL_DIR/current/launchd_script/install_and_start_service.sh"
    local domain="gui/$(id -u)"

    if [[ -f "$plist_path" ]]; then
        local existing_runner
        existing_runner="$(plist_program_arg0 "$plist_path")"
        if [[ "$existing_runner" == "$expected_runner" ]]; then
            if [[ "$SKIP_LAUNCHD" == "1" ]]; then
                log "LaunchAgent plist already points to current (skipping launchctl because SUB_ROUTER_SKIP_LAUNCHD=1)."
                return 0
            fi
            if launchctl print "$domain/$SERVICE_LABEL" >/dev/null 2>&1; then
                log "Restarting LaunchAgent $SERVICE_LABEL..."
                launchctl kickstart -k "$domain/$SERVICE_LABEL"
            else
                log "Bootstrapping LaunchAgent $SERVICE_LABEL..."
                launchctl enable "$domain/$SERVICE_LABEL"
                launchctl bootstrap "$domain" "$plist_path"
            fi
            return 0
        fi

        if (( with_service == 1 )); then
            log "Replacing existing LaunchAgent plist with one bound to $INSTALL_DIR/current..."
            SUB_ROUTER_SERVICE_ROOT="$INSTALL_DIR/current" \
            SUB_ROUTER_SERVICE_LABEL="$SERVICE_LABEL" \
            SUB_ROUTER_LAUNCH_AGENTS_DIR="$LAUNCH_AGENTS_DIR" \
            SUB_ROUTER_STATE_DIR="$STATE_DIR" \
            SUB_ROUTER_SKIP_LAUNCHD="$SKIP_LAUNCHD" \
                bash "$installer" --replace
            return 0
        fi

        log "Note: LaunchAgent $plist_path currently points to '$existing_runner'."
        log "      Re-run with --with-service to migrate it to $expected_runner."
        return 0
    fi

    if (( with_service == 1 )); then
        log "Installing LaunchAgent bound to $INSTALL_DIR/current..."
        SUB_ROUTER_SERVICE_ROOT="$INSTALL_DIR/current" \
        SUB_ROUTER_SERVICE_LABEL="$SERVICE_LABEL" \
        SUB_ROUTER_LAUNCH_AGENTS_DIR="$LAUNCH_AGENTS_DIR" \
        SUB_ROUTER_STATE_DIR="$STATE_DIR" \
        SUB_ROUTER_SKIP_LAUNCHD="$SKIP_LAUNCHD" \
            bash "$installer"
    fi
}

cmd_install_or_upgrade() {
    local mode="$1"
    shift

    local source_mode="release"
    local local_dir=""
    local archive_path=""
    local checksums_path=""
    local version=""
    local with_service=0
    local keep="$DEFAULT_KEEP"
    local force=0

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --version)
                [[ $# -ge 2 ]] || { err "--version requires a value"; exit 1; }
                version="$2"
                shift 2
                ;;
            --version=*)
                version="${1#--version=}"
                shift
                ;;
            --from-local)
                source_mode="local"
                if [[ $# -ge 2 && "$2" != -* ]]; then
                    local_dir="$2"
                    shift 2
                else
                    local_dir="$SCRIPT_DIR"
                    shift
                fi
                ;;
            --from-local=*)
                source_mode="local"
                local_dir="${1#--from-local=}"
                shift
                ;;
            --from-archive)
                [[ $# -ge 2 ]] || { err "--from-archive requires a path"; exit 1; }
                source_mode="archive"
                archive_path="$2"
                shift 2
                ;;
            --from-archive=*)
                source_mode="archive"
                archive_path="${1#--from-archive=}"
                shift
                ;;
            --checksums)
                [[ $# -ge 2 ]] || { err "--checksums requires a path"; exit 1; }
                checksums_path="$2"
                shift 2
                ;;
            --checksums=*)
                checksums_path="${1#--checksums=}"
                shift
                ;;
            --with-service)
                with_service=1
                shift
                ;;
            --keep)
                [[ $# -ge 2 ]] || { err "--keep requires a value"; exit 1; }
                keep="$2"
                shift 2
                ;;
            --keep=*)
                keep="${1#--keep=}"
                shift
                ;;
            --force)
                force=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                err "Unknown option for $mode: $1"
                exit 1
                ;;
        esac
    done

    validate_positive_int "$keep" "--keep"
    command -v uv >/dev/null || { err "uv is required (https://docs.astral.sh/uv/)"; exit 1; }
    command -v python3 >/dev/null || { err "python3 is required"; exit 1; }

    local releases_dir="$INSTALL_DIR/releases"
    mkdir -p "$releases_dir"

    local cur_ver
    cur_ver="$(current_version_name || true)"

    STAGING_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sub-auto-router-stage.XXXXXXXX")"
    local payload_dir="$STAGING_DIR/payload"
    mkdir -p "$payload_dir"

    case "$source_mode" in
        release)
            if [[ -z "$version" || "$version" == "latest" ]]; then
                log "Resolving latest release from $REPO..."
                version="$(fetch_latest_tag)"
            fi
            validate_version_name "$version"

            if [[ "$mode" == "upgrade" && "$version" == "$cur_ver" && $force -eq 0 ]]; then
                log "Already at version $version."
                return 0
            fi

            local dl_dir="$STAGING_DIR/download"
            mkdir -p "$dl_dir"
            local asset_name="sub-auto-router-${version}.tar.gz"
            local base_url="https://github.com/${REPO}/releases/download/${version}"
            log "Downloading $asset_name and SHA256SUMS.txt..."
            curl -fsSL "$base_url/$asset_name" -o "$dl_dir/$asset_name"
            curl -fsSL "$base_url/SHA256SUMS.txt" -o "$dl_dir/SHA256SUMS.txt"
            verify_sha256 "$dl_dir/$asset_name" "$dl_dir/SHA256SUMS.txt"
            extract_tarball_safely "$dl_dir/$asset_name" "$payload_dir"
            ;;

        archive)
            archive_path="$(abs_logical "$archive_path")"
            if [[ ! -f "$archive_path" ]]; then
                err "Archive not found: $archive_path"
                exit 1
            fi
            if [[ -n "$checksums_path" ]]; then
                checksums_path="$(abs_logical "$checksums_path")"
                verify_sha256 "$archive_path" "$checksums_path"
            else
                local sibling_sums
                sibling_sums="$(dirname "$archive_path")/SHA256SUMS.txt"
                if [[ -f "$sibling_sums" ]]; then
                    verify_sha256 "$archive_path" "$sibling_sums"
                else
                    log "Note: no SHA256SUMS.txt found next to archive; skipping checksum verification."
                fi
            fi

            extract_tarball_safely "$archive_path" "$payload_dir"
            if [[ -z "$version" ]]; then
                if [[ -f "$payload_dir/VERSION" ]]; then
                    version="$(tr -d '[:space:]' < "$payload_dir/VERSION")"
                else
                    local base_name
                    base_name="$(basename "$archive_path")"
                    if [[ "$base_name" =~ ^sub-auto-router-(.+)\.tar\.gz$ ]]; then
                        version="${BASH_REMATCH[1]}"
                    elif [[ -f "$payload_dir/pyproject.toml" ]]; then
                        version="v$(read_pyproject_version "$payload_dir")"
                    fi
                fi
            fi
            validate_version_name "$version"

            if [[ "$mode" == "upgrade" && "$version" == "$cur_ver" && $force -eq 0 ]]; then
                log "Already at version $version."
                return 0
            fi
            ;;

        local)
            local_dir="$(abs_logical "$local_dir")"
            if [[ ! -d "$local_dir" ]]; then
                err "Local directory not found: $local_dir"
                exit 1
            fi
            if [[ ! -f "$local_dir/pyproject.toml" ]]; then
                err "No pyproject.toml found in local directory: $local_dir"
                exit 1
            fi
            if [[ -z "$version" ]]; then
                local proj_ver ts candidate idx
                proj_ver="$(read_pyproject_version "$local_dir")"
                ts="$(date -u +%Y%m%dT%H%M%SZ)"
                candidate="local-${proj_ver}-${ts}"
                idx=1
                while [[ -e "$releases_dir/$candidate" ]]; do
                    candidate="local-${proj_ver}-${ts}-${idx}"
                    idx=$((idx + 1))
                done
                version="$candidate"
            fi
            validate_version_name "$version"

            if [[ "$mode" == "upgrade" && "$version" == "$cur_ver" && $force -eq 0 ]]; then
                log "Already at version $version."
                return 0
            fi

            log "Copying runtime assets from $local_dir..."
            copy_local_assets "$local_dir" "$payload_dir"
            ;;
    esac

    validate_staged_assets "$payload_dir"
    ensure_executable_bits "$payload_dir"
    printf '%s\n' "$version" > "$payload_dir/VERSION"

    local target_dir="$releases_dir/$version"
    if [[ -e "$target_dir" ]]; then
        if (( force == 0 )); then
            err "Release '$version' already exists at $target_dir (use --force to replace)."
            exit 1
        fi
        BACKUP_DIR="$releases_dir/.backup-${version}-$$"
        mv "$target_dir" "$BACKUP_DIR"
    fi

    ACTIVE_TARGET_DIR="$target_dir"
    mv "$payload_dir" "$target_dir"
    rm -rf "$STAGING_DIR"
    STAGING_DIR=""

    log "Creating isolated environment in $target_dir/.venv..."
    (cd "$target_dir" && env -u VIRTUAL_ENV uv sync --locked --no-dev)

    log "Running smoke checks..."
    "$target_dir/.venv/bin/sub-auto-router" --help >/dev/null
    "$target_dir/.venv/bin/sar" --help >/dev/null

    local prev_target=""
    if [[ -L "$INSTALL_DIR/current" ]]; then
        prev_target="$(readlink "$INSTALL_DIR/current")"
    fi

    atomic_symlink "releases/$version" "$INSTALL_DIR/current"
    INSTALL_COMMITTED=1

    if [[ -n "$prev_target" && "$prev_target" != "releases/$version" ]]; then
        atomic_symlink "$prev_target" "$INSTALL_DIR/previous"
    fi

    atomic_symlink "$INSTALL_DIR/current/.venv/bin/sub-auto-router" "$BIN_DIR/sub-auto-router"
    atomic_symlink "$INSTALL_DIR/current/.venv/bin/sar" "$BIN_DIR/sar"

    # Cleanup backup before pruning so dot-dirs stay out of the way
    if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then
        rm -rf "$BACKUP_DIR"
        BACKUP_DIR=""
    fi

    prune_releases "$keep"

    log "Installed sub-auto-router $version -> $INSTALL_DIR/current"
    log "Commands: $BIN_DIR/sub-auto-router, $BIN_DIR/sar"

    restart_or_install_service "$with_service"
}

cmd_rollback() {
    local target_version="${1:-}"
    if [[ $# -gt 1 ]]; then
        err "rollback accepts at most one version argument"
        exit 1
    fi

    local cur_ver
    cur_ver="$(current_version_name || true)"
    if [[ -z "$target_version" ]]; then
        target_version="$(previous_version_name || true)"
        if [[ -z "$target_version" ]]; then
            err "No previous release recorded. Specify a version: install.sh rollback <version>"
            exit 1
        fi
    fi

    validate_version_name "$target_version"
    local target_dir="$INSTALL_DIR/releases/$target_version"
    if [[ ! -d "$target_dir" ]]; then
        err "Target release not found: $target_dir"
        exit 1
    fi
    if [[ ! -x "$target_dir/.venv/bin/sub-auto-router" ]]; then
        err "Target release is missing executable .venv/bin/sub-auto-router: $target_dir"
        exit 1
    fi

    if [[ "$target_version" == "$cur_ver" ]]; then
        log "Already at version $target_version."
        return 0
    fi

    local prev_target=""
    if [[ -L "$INSTALL_DIR/current" ]]; then
        prev_target="$(readlink "$INSTALL_DIR/current")"
    fi

    atomic_symlink "releases/$target_version" "$INSTALL_DIR/current"
    if [[ -n "$prev_target" && "$prev_target" != "releases/$target_version" ]]; then
        atomic_symlink "$prev_target" "$INSTALL_DIR/previous"
    fi

    atomic_symlink "$INSTALL_DIR/current/.venv/bin/sub-auto-router" "$BIN_DIR/sub-auto-router"
    atomic_symlink "$INSTALL_DIR/current/.venv/bin/sar" "$BIN_DIR/sar"

    log "Rolled back sub-auto-router to $target_version"
    if [[ -n "$cur_ver" ]]; then
        log "Previous recorded as: $cur_ver"
    fi

    restart_or_install_service 0
}

cmd_status() {
    local cur_link="$INSTALL_DIR/current"
    local prev_link="$INSTALL_DIR/previous"
    local releases_dir="$INSTALL_DIR/releases"

    log "Install dir: $INSTALL_DIR"
    if [[ -L "$cur_link" ]]; then
        local cur_target cur_ver
        cur_target="$(readlink "$cur_link")"
        cur_ver="$(basename "$cur_target")"
        log "Current version: $cur_ver ($cur_link -> $cur_target)"
    elif [[ -d "$INSTALL_DIR" ]]; then
        log "Current version: (current symlink missing)"
    else
        log "Current version: not installed"
    fi

    if [[ -L "$prev_link" ]]; then
        local prev_target prev_ver
        prev_target="$(readlink "$prev_link")"
        prev_ver="$(basename "$prev_target")"
        log "Previous version: $prev_ver ($prev_link -> $prev_target)"
    else
        log "Previous version: (none)"
    fi

    if [[ -d "$releases_dir" ]]; then
        log "Installed releases:"
        local found=0
        local entry name
        for entry in "$releases_dir"/*; do
            [[ -d "$entry" ]] || continue
            name="$(basename "$entry")"
            [[ "$name" == .* ]] && continue
            log "  - $name"
            found=1
        done
        if (( found == 0 )); then
            log "  (none)"
        fi
    else
        log "Installed releases: (none)"
    fi

    local cmd_name bin_path
    for cmd_name in sub-auto-router sar; do
        bin_path="$BIN_DIR/$cmd_name"
        if [[ -L "$bin_path" ]]; then
            log "Bin $cmd_name: $bin_path -> $(readlink "$bin_path")"
        elif [[ -e "$bin_path" ]]; then
            log "Bin $cmd_name: $bin_path (not a symlink)"
        else
            log "Bin $cmd_name: (not present)"
        fi
    done

    if [[ -f "$CONFIG_PATH" ]]; then
        log "Config: $CONFIG_PATH (exists)"
    else
        log "Config: $CONFIG_PATH (not found; CLI falls back to bundled example)"
    fi

    if [[ -d "$STATE_DIR" ]]; then
        log "State dir: $STATE_DIR (exists)"
    else
        log "State dir: $STATE_DIR (not created yet)"
    fi

    local plist_path="$LAUNCH_AGENTS_DIR/$SERVICE_LABEL.plist"
    if [[ -f "$plist_path" ]]; then
        local runner
        runner="$(plist_program_arg0 "$plist_path")"
        log "LaunchAgent plist: $plist_path (runner: ${runner:-unknown})"
        if [[ "$SKIP_LAUNCHD" != "1" ]] && command -v launchctl >/dev/null 2>&1; then
            if launchctl print "gui/$(id -u)/$SERVICE_LABEL" >/dev/null 2>&1; then
                log "LaunchAgent state: loaded"
            else
                log "LaunchAgent state: unloaded"
            fi
        fi
    else
        log "LaunchAgent plist: (not installed)"
    fi
}

cmd_uninstall() {
    local purge_config=0
    local purge_state=0

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --purge-config)
                purge_config=1
                shift
                ;;
            --purge-state)
                purge_state=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                err "Unknown option for uninstall: $1"
                exit 1
                ;;
        esac
    done

    local plist_path="$LAUNCH_AGENTS_DIR/$SERVICE_LABEL.plist"
    if [[ -f "$plist_path" ]]; then
        local runner
        runner="$(plist_program_arg0 "$plist_path")"
        if [[ "$runner" == "$INSTALL_DIR/current/scripts/run_router_foreground.sh" || "$runner" == "$INSTALL_DIR/releases/"*"/scripts/run_router_foreground.sh" ]]; then
            if [[ "$SKIP_LAUNCHD" != "1" ]] && command -v launchctl >/dev/null 2>&1; then
                if launchctl print "gui/$(id -u)/$SERVICE_LABEL" >/dev/null 2>&1; then
                    log "Unloading LaunchAgent $SERVICE_LABEL..."
                    launchctl bootout "gui/$(id -u)/$SERVICE_LABEL" || true
                fi
            fi
            rm -f "$plist_path"
            log "Removed LaunchAgent plist: $plist_path"
        else
            log "Keeping LaunchAgent $plist_path (belongs to '$runner', not $INSTALL_DIR)."
        fi
    fi

    local cmd_name bin_path link_target
    for cmd_name in sub-auto-router sar; do
        bin_path="$BIN_DIR/$cmd_name"
        if [[ -L "$bin_path" ]]; then
            link_target="$(readlink "$bin_path")"
            case "$link_target" in
                "$INSTALL_DIR"/*)
                    rm -f "$bin_path"
                    log "Removed symlink: $bin_path"
                    ;;
                *)
                    log "Keeping symlink $bin_path (points to '$link_target', not $INSTALL_DIR)."
                    ;;
            esac
        fi
    done

    if [[ -d "$INSTALL_DIR" ]]; then
        rm -rf "$INSTALL_DIR"
        log "Removed install directory: $INSTALL_DIR"
    else
        log "Install directory already absent: $INSTALL_DIR"
    fi

    if (( purge_config == 1 )); then
        if [[ -e "$CONFIG_PATH" ]]; then
            rm -f "$CONFIG_PATH"
            log "Purged config file: $CONFIG_PATH"
        fi
    else
        log "Preserved config: $CONFIG_PATH"
    fi

    if (( purge_state == 1 )); then
        if [[ -d "$STATE_DIR" ]]; then
            rm -rf "$STATE_DIR"
            log "Purged state directory: $STATE_DIR"
        fi
    else
        log "Preserved state dir: $STATE_DIR"
    fi
}

if [[ $# -eq 0 ]]; then
    usage
    exit 1
fi

command="$1"
shift

case "$command" in
    install)
        cmd_install_or_upgrade install "$@"
        ;;
    upgrade)
        cmd_install_or_upgrade upgrade "$@"
        ;;
    rollback)
        cmd_rollback "$@"
        ;;
    status)
        cmd_status "$@"
        ;;
    uninstall)
        cmd_uninstall "$@"
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        err "Unknown command: $command"
        usage >&2
        exit 1
        ;;
esac
