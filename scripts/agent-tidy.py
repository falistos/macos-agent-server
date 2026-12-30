#!/usr/bin/env python3
"""Disk-pressure and workspace maintenance for a headless macOS AI agent server.

Safety invariants:
  - Never touches Docker or Podman containers, volumes, images, or build cache.
  - Removes nothing that depends on open files when `lsof` fails or times out.
  - Never removes or traverses mounted filesystems (DMG, SMB, SSHFS) under `/tmp`.
  - Keeps any temp directory that holds an `.env*` file, or a git repo with unpushed, stashed,
    dirty, hidden, nested, or git-ignored local data, regardless of age.
  - Removes a build directory only when it is untracked, git-ignored, idle, closed, and free of
    mount points, `.env*` files, and nested git repositories.
  - Removes a cache directory only while no process holds a file open in it.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

HOME = Path.home()
STATE = HOME / ".local/state/macos-agent-server-tidy.json"
DRY = False  # Set by main() from --dry-run.


def _finite_float_env(name: str, default: float) -> float:
    try:
        val = float(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return val if math.isfinite(val) and val > 0 else default


LOW_GB = _finite_float_env("AGENT_TIDY_LOW_GB", 80.0)
ALERT_GB = _finite_float_env("AGENT_TIDY_ALERT_GB", 40.0)
USER_LOG_MAX_MB = int(os.environ.get("AGENT_TIDY_LOG_MAX_MB", "20"))
USER_LOG_KEEP_LINES = 2000
LOG_READ_MAX_BYTES = 4 * 1024 * 1024
GO_CACHE_MAX_GB = 8
HOUR = 3600

ROUTINE_EVERY = 2 * HOUR
PRESSURE_RETRY = 1800
PRESSURE_RETRY_DROP_GB = 10
ALERT_EVERY = 6 * HOUR
TMP_EVERY = HOUR

ARTIFACT_DIRS = {
    "node_modules", "build", ".venv", "target", "dist", ".gradle",
    ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".next", ".nuxt", ".turbo", ".svelte-kit", ".parcel-cache",
    ".tox", ".nox", ".zig-cache", "zig-out",
}
REGENERABLE_DIRS = ARTIFACT_DIRS | {"__pycache__"}
CHECKOUT_KEEP = {".venv", "venv", "node_modules"}
TMP_KEEP_PREFIX = (
    "com.apple.", "tmux-", "claude-", "codex-", "gemini-", "ssh-", "TemporaryItems", ".AddressBook",
)
TMP_KEEP_SUFFIX = ("Service", "Registrar", "-shm", "-wal")
DEFAULT_CHECKOUT_NAMES = ("workspace", "Developer", "Projects", "src")
DEFAULT_WORKTREE_RELPATHS = (".claude/worktrees", ".codex/worktrees", ".t3/worktrees", "conductor/workspaces")
LSOF_HEX_RE = re.compile(rb"\\x([0-9a-fA-F]{2})")


def parse_csv_env(name: str) -> set[str]:
    raw = os.environ.get(name, "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


SKIP_CLEANERS = parse_csv_env("AGENT_TIDY_SKIP_CLEANERS")
TRIM_ALL_USER_LOGS = os.environ.get("AGENT_TIDY_TRIM_ALL_LOGS", "0") == "1"


@dataclass(frozen=True)
class Ages:
    worktree: int
    build: int
    tmp: int


ROUTINE = Ages(worktree=48 * HOUR, build=6 * HOUR, tmp=24 * HOUR)
PRESSURE = replace(ROUTINE, worktree=24 * HOUR, build=1 * HOUR, tmp=3 * HOUR)
counts: dict[str, int] = {}


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%dT%H:%M:%S}  {msg}", flush=True)


def run(
    args: list[str],
    cwd: Path | str | None = None,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 124, str(e)


def free_gb() -> float:
    st = os.statvfs(HOME)
    return st.f_bavail * st.f_frsize / 2**30


def remove(path: Path | str, kind: str) -> None:
    counts[kind] = counts.get(kind, 0) + 1
    if DRY:
        log(f"would remove {kind} {path}")
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.unlink(path)
        except OSError:
            pass
    log(f"removed {kind} {path}" + (" (FAILED)" if os.path.lexists(path) else ""))


def unescape_lsof_path(raw: str) -> str:
    """Decode lsof's \\xNN byte escapes (emitted on non-UTF-8 locales) back to UTF-8 paths."""
    raw_bytes = raw.encode("utf-8", errors="surrogateescape")
    decoded = LSOF_HEX_RE.sub(lambda m: bytes([int(m.group(1), 16)]), raw_bytes)
    return decoded.decode("utf-8", errors="surrogateescape")


def open_paths() -> list[tuple[str, str]] | None:
    """Return open (comm, path) pairs for this UID, or None if lsof failed/timed out."""
    utf8_env = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    rc, out = run(["lsof", "-nP", "-w", "-u", str(os.getuid()), "-Fcn"], timeout=120, env=utf8_env)
    if rc != 0:
        log(f"lsof failed (rc={rc}); skipping open-file-dependent cleanup for safety")
        return None
    pairs: list[tuple[str, str]] = []
    comm = ""
    for line in out.splitlines():
        if line[:1] == "c":
            comm = os.path.basename(line[1:])
        elif line[:1] == "n" and line[1:2] == "/":
            path = unescape_lsof_path(line[1:])
            pairs.append((comm, path))
            try:
                real = os.path.realpath(path)
                if real != path:
                    pairs.append((comm, real))
            except OSError:
                pass
    return pairs


def inside(paths: list[str], root: Path | str) -> bool:
    """Check whether any open path sits at or inside `root`, resolving symlinks on both sides."""
    candidates = {str(root)}
    try:
        candidates.add(os.path.realpath(root))
    except OSError:
        pass
    for s in candidates:
        prefix = s.rstrip("/") + "/"
        if any(p == s or p.startswith(prefix) for p in paths):
            return True
    return False


def git(cwd: Path | str, *args: str, timeout: int = 120) -> tuple[int, str]:
    return run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(cwd), *args], timeout=timeout)


def contains_mount(path: Path | str, root_dev: int | None = None) -> bool:
    """Return True if `path` or any descendant directory is a mount point or different filesystem."""
    p_str = str(path)
    try:
        st = os.lstat(p_str)
    except OSError:
        return True  # Fail safe on unreadable paths
    if root_dev is None:
        root_dev = st.st_dev
    if os.path.ismount(p_str) or st.st_dev != root_dev:
        return True
    if not stat.S_ISDIR(st.st_mode):
        return False
    for cur, dirs, _ in os.walk(p_str, followlinks=False):
        for d in dirs:
            dp = os.path.join(cur, d)
            try:
                dst = os.lstat(dp)
            except OSError:
                return True
            if stat.S_ISLNK(dst.st_mode):
                continue
            if os.path.ismount(dp) or dst.st_dev != root_dev:
                return True
    return False


def is_git_dir_structure(path: Path | str) -> bool:
    """Return True for bare repos AND raw `.git` copies (e.g. `cp -r .git /tmp/git-backup`)."""
    p = Path(path)
    return (p / "HEAD").is_file() and (p / "objects").is_dir() and (p / "refs").is_dir()


def _is_network_remote(url: str) -> bool:
    """Return True only when a git remote URL looks like an external/network remote, not a local path."""
    u = url.strip()
    if not u:
        return False
    if u.startswith(("file://", "/", "./", "../", "~")):
        return False
    return "://" in u or ("@" in u and ":" in u)


def _network_remote_names(repo_root: Path | str) -> list[str]:
    """Return remote names whose `(push)` URL is an external/network remote (ignores local pushurl)."""
    rc, out = git(repo_root, "remote", "-v")
    if rc != 0 or not out.strip():
        return []
    names: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "(push)" and _is_network_remote(parts[1]) and parts[0] not in names:
            names.append(parts[0])
    return names


def contains_git_repo(path: Path | str) -> bool:
    """Return True if `path` or any subdirectory contains a `.git` file/dir, bare repo, or `.git` copy."""
    p = Path(path)
    if (p / ".git").exists() or is_git_dir_structure(p):
        return True
    for cur, dirs, files in os.walk(p, followlinks=False):
        if ".git" in dirs or ".git" in files:
            return True
        for d in dirs:
            if is_git_dir_structure(os.path.join(cur, d)):
                return True
    return False


def _is_sensitive_env(name: str) -> bool:
    return name in (".env", ".envrc") or (
        name.startswith((".env.", ".envrc.")) and not name.endswith((".example", ".sample", ".template"))
    )


def _contains_sensitive_env(top: Path | str) -> bool:
    """Look for `.env*` files, except in `node_modules`, where published packages ship their own."""
    if os.path.basename(top) == "node_modules":
        return False
    for _, dirs, files in os.walk(top, followlinks=False):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
        if any(_is_sensitive_env(f) for f in files):
            return True
    return False


def newest_mtime(root_path: Path | str) -> float:
    newest = 0.0
    for root, dirs, files in os.walk(root_path, followlinks=False):
        dirs[:] = [d for d in dirs if d not in ARTIFACT_DIRS and d not in (".git", "run")]
        for f in files:
            try:
                newest = max(newest, os.lstat(os.path.join(root, f)).st_mtime)
            except OSError:
                pass
    return newest


def newest_ctime(top: Path | str) -> float:
    """Walk full subtree without symlink traversal so deep edits are never missed."""
    newest = os.lstat(top).st_ctime
    for root, dirs, files in os.walk(top, followlinks=False):
        for name in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_ctime)
            except OSError:
                pass
    return newest


def idle(wt: Path, seconds: int) -> bool:
    """Return True only when git metadata and worktree files are provably older than `seconds`."""
    cutoff = time.time() - seconds
    rc, gitdir = git(wt, "rev-parse", "--absolute-git-dir")
    if rc != 0 or not gitdir:
        return False
    for f in ("HEAD", "index", "logs/HEAD"):
        p = os.path.join(gitdir, f)
        try:
            if os.path.exists(p) and os.stat(p).st_mtime > cutoff:
                return False
        except OSError:
            return False
    return newest_mtime(wt) < cutoff


def _has_ignored_data(repo_root: Path | str) -> bool:
    """Return True if git-ignored files exist outside known build/cache directories (local DBs, exports, notes)."""
    rc, out = git(
        repo_root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "--no-empty-directory", "-z"
    )
    if rc != 0:
        return True
    for entry in filter(None, out.split("\0")):
        if not REGENERABLE_DIRS.isdisjoint(entry.split("/")):
            continue
        if not entry.endswith("/"):
            if os.path.basename(entry) != ".DS_Store":
                return True
            continue
        for _, dirs, files in os.walk(os.path.join(repo_root, entry)):
            dirs[:] = [d for d in dirs if d not in REGENERABLE_DIRS]
            if any(f != ".DS_Store" for f in files):
                return True
    return False


def holds_work(entry: Path | str) -> bool:
    """Return True if `entry` contains ANY git work that is not safely pushed to a network remote:
    - Bare git repositories or raw `.git` directory copies
    - Local-only repositories (no network remote)
    - Unpushed commits on ANY branch/ref relative to network remotes only (ignoring local disk remotes)
    - Stashed changes (`git stash list`)
    - Uncommitted, untracked, or skip-worktree files (ignoring user's `status.showUntrackedFiles=no`)
    - Linked worktrees, whose index and stashes live in this repository
    - Nested git repositories inside ignored or build folders
    - Sensitive `.env*` files (including inside `target/` or `build/`)
    - Any other git-ignored file outside known build/cache directories
    """
    entry_p = Path(entry)
    for cur, dirs, files in os.walk(entry_p, followlinks=False):
        if is_git_dir_structure(cur):
            return True
        if ".git" in dirs or ".git" in files:
            net_remotes = _network_remote_names(cur)
            if not net_remotes or any(any(ch in r for ch in "*?[") for r in net_remotes):
                return True
            rc_ahead, ahead = git(
                cur, "rev-list", "--count", "--all", "--not", *[f"--remotes={r}" for r in net_remotes]
            )
            rc_stash, stash_out = git(cur, "stash", "list")
            rc_st, st_out = git(cur, "-c", "status.showUntrackedFiles=all", "status", "--porcelain", "-uall")
            rc_sw, sw_out = git(cur, "ls-files", "-v")
            # `git ls-files -v`: S = skip-worktree, h = assume-unchanged, s = both; any lowercase or S/s marks hidden mods.
            has_hidden_flags = rc_sw != 0 or any(
                len(line) >= 2 and line[1] == " " and (line[0] in ("S", "s") or line[0].islower())
                for line in sw_out.splitlines()
            )
            if (
                rc_ahead != 0
                or ahead.strip() != "0"
                or rc_stash != 0
                or bool(stash_out.strip())
                or rc_st != 0
                or bool(st_out.strip())
                or has_hidden_flags
            ):
                return True
            if _contains_sensitive_env(cur) or _has_ignored_data(cur):
                return True
            # Never descend into `.git` itself, but DO keep descending into subdirectories
            # so nested git repos inside ignored folders are still detected.
            if ".git" in dirs:
                rc_wt, wt_out = git(cur, "worktree", "list", "--porcelain")
                if rc_wt != 0 or sum(line.startswith("worktree ") for line in wt_out.splitlines()) != 1:
                    return True
                dirs.remove(".git")
    return False


def is_safely_deletable_build_dir(repo_root: Path, target_dir: Path) -> bool:
    """Require untracked + gitignored + no nested git repo + no mount points + no `.env*` before deleting."""
    if contains_mount(target_dir) or contains_git_repo(target_dir) or _contains_sensitive_env(target_dir):
        return False
    # An ignored folder can hold another repository, whose tracked files `repo_root` knows nothing about.
    rc_top, owner = git(target_dir.parent, "rev-parse", "--show-toplevel")
    if rc_top != 0 or os.path.realpath(owner) != os.path.realpath(repo_root):
        return False
    rc_ls, tracked = git(repo_root, "ls-files", "--", str(target_dir))
    if rc_ls != 0 or tracked.strip():
        return False
    rc_ign, _ = git(repo_root, "check-ignore", "-q", "--", str(target_dir))
    return rc_ign == 0


def checkout_roots(home: Path = HOME) -> list[Path]:
    raw = os.environ.get("AGENT_TIDY_CHECKOUTS")
    if raw is not None:
        cleaned = raw.strip()
        if not cleaned or cleaned.lower() == "none":
            return []
        return [Path(p).expanduser() for p in cleaned.split(":") if p and Path(p).expanduser().is_dir()]
    return [home / d for d in DEFAULT_CHECKOUT_NAMES if (home / d).is_dir()]


def worktree_roots(home: Path = HOME) -> list[Path]:
    raw = os.environ.get("AGENT_TIDY_WORKTREES")
    if raw is not None:
        cleaned = raw.strip()
        if not cleaned or cleaned.lower() == "none":
            return []
        candidates = [Path(p).expanduser() for p in cleaned.split(":") if p]
    else:
        candidates = [home / rel for rel in DEFAULT_WORKTREE_RELPATHS]
    seen: list[Path] = []
    for r in candidates:
        if r.is_dir() and r not in seen:
            seen.append(r)
    return seen


def read_tail_lines(path: Path, keep_lines: int = USER_LOG_KEEP_LINES, max_bytes: int = LOG_READ_MAX_BYTES) -> list[bytes]:
    """Read at most `keep_lines` from EOF in bounded 64 KiB chunks without loading huge logs into RAM."""
    chunk_size = 65536
    data = bytearray()
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        newlines = 0
        while pos > 0 and len(data) < max_bytes and newlines <= keep_lines:
            read_len = min(chunk_size, pos, max_bytes - len(data))
            pos -= read_len
            fh.seek(pos)
            chunk = fh.read(read_len)
            data[:0] = chunk
            newlines += chunk.count(b"\n")
    return bytes(data).splitlines(keepends=True)[-keep_lines:]


def trim_log_file(path: Path, max_mb: int = USER_LOG_MAX_MB, keep_lines: int = USER_LOG_KEEP_LINES) -> bool:
    """Trim an oversized log file in-place using bounded EOF reads so launchd FDs remain valid."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= max_mb * 1024 * 1024:
            return False
    except OSError:
        return False
    if DRY:
        log(f"would trim log {path} (> {max_mb} MB)")
        return True
    tail = read_tail_lines(path, keep_lines=keep_lines)
    with open(path, "r+b") as fh:
        fh.seek(0)
        fh.writelines(tail)
        fh.truncate()
    log(f"trimmed log {path} to last {len(tail)} lines")
    return True


def build_dirs(top: Path, names: set[str], skip: set[str] | tuple[str, ...] = ()) -> list[Path]:
    found: list[Path] = []
    for root, dirs, _ in os.walk(top, followlinks=False):
        depth = len(Path(root).relative_to(top).parts)
        descend: list[str] = []
        for d in dirs:
            if d in skip or d in (".git", "run"):
                continue
            if d in names or os.path.exists(os.path.join(root, d, "CACHEDIR.TAG")):
                found.append(Path(root) / d)
            elif depth < 5:
                descend.append(d)
        dirs[:] = descend
    return found


def tidy_tmp(busy: list[str], ages: Ages) -> None:
    if "tmp" in SKIP_CLEANERS:
        return
    now, uid = time.time(), os.getuid()
    roots = ["/tmp"]
    rc_tmp, user_tmp = run(["getconf", "DARWIN_USER_TEMP_DIR"])
    if rc_tmp == 0 and user_tmp:
        roots.append(user_tmp)
    for root in [os.path.realpath(r) for r in roots]:
        try:
            root_dev = os.stat(root).st_dev
            entries = list(os.scandir(root))
        except OSError:
            continue
        held: set[str] = set()
        for p in busy:
            if p.startswith(("/tmp/", "/var/")):
                p = "/private" + p
            if p.startswith(root + "/"):
                held.add(p[len(root) + 1 :].split("/", 1)[0])
        rc_sip, sip_out = run(["find", root, "-mindepth", "1", "-maxdepth", "1", "-xattrname", "com.apple.rootless"])
        if rc_sip == 0:
            held |= {os.path.basename(p) for p in sip_out.splitlines()}
        for e in entries:
            if e.name in held or e.name.startswith(TMP_KEEP_PREFIX) or e.name.endswith(TMP_KEEP_SUFFIX):
                continue
            try:
                st = e.stat(follow_symlinks=False)
                if st.st_uid != uid or stat.S_ISLNK(st.st_mode) or stat.S_ISSOCK(st.st_mode):
                    continue
                if e.is_dir(follow_symlinks=False) and contains_mount(e.path, root_dev=root_dev):
                    log(f"kept tmp {e.path}: contains mounted filesystem")
                    continue
                if inside(busy, e.path):
                    continue
                newest = newest_ctime(e.path) if e.is_dir(follow_symlinks=False) else st.st_ctime
            except OSError:
                continue
            if newest > now - ages.tmp:
                continue
            if _is_sensitive_env(e.name) or (
                e.is_dir(follow_symlinks=False) and (_contains_sensitive_env(e.path) or holds_work(e.path))
            ):
                log(f"kept tmp {e.path}: contains .env files or local git work")
                continue
            remove(e.path, "tmp")


def tidy_artifacts(busy: list[str], ages: Ages) -> None:
    if "artifacts" in SKIP_CLEANERS:
        return
    cutoff = time.time() - ages.build
    for wt_root in worktree_roots():
        candidates = list(wt_root.glob("*")) + list(wt_root.glob("*/*"))
        for wt in sorted(set(candidates)):
            if not wt.is_dir() or not (wt / ".git").exists() or not idle(wt, ages.build):
                continue
            for d in build_dirs(wt, ARTIFACT_DIRS):
                if inside(busy, d) or max(d.lstat().st_mtime, newest_mtime(d)) > cutoff:
                    continue
                if not is_safely_deletable_build_dir(wt, d):
                    continue
                remove(d, "build-dir")
    idle_repos: dict[str, bool] = {}
    for root in checkout_roots():
        for d in build_dirs(root, set(), skip=CHECKOUT_KEEP):
            if inside(busy, d) or max(d.lstat().st_mtime, newest_mtime(d)) > cutoff:
                continue
            rc, top = git(d.parent, "rev-parse", "--show-toplevel")
            if rc != 0 or not top:
                continue
            if top not in idle_repos:
                idle_repos[top] = idle(Path(top), ages.build)
            if not idle_repos[top]:
                continue
            if not is_safely_deletable_build_dir(Path(top), d):
                continue
            remove(d, "build-dir")


def stop_idle_fsmonitors(pairs: list[tuple[str, str]], ages: Ages) -> None:
    if "fsmonitor" in SKIP_CLEANERS:
        return
    held = {p for c, p in pairs if c == "git" and os.path.exists(os.path.join(p, ".git"))}
    for wt in sorted(held):
        if git(wt, "fsmonitor--daemon", "status")[0] != 0 or not idle(Path(wt), ages.worktree):
            continue
        counts["fsmonitor"] = counts.get("fsmonitor", 0) + 1
        if DRY:
            log(f"would stop fsmonitor {wt}")
            continue
        rc, out = git(wt, "fsmonitor--daemon", "stop")
        log(f"stopped fsmonitor {wt}" if rc == 0 else f"fsmonitor stop FAILED {wt}: {out[-200:]}")


def tidy_chrome_clones(busy: list[str], ages: Ages) -> None:
    if "chrome" in SKIP_CLEANERS:
        return
    rc, user_tmp = run(["getconf", "DARWIN_USER_TEMP_DIR"])
    if rc != 0 or not user_tmp:
        return
    clones = Path(os.path.realpath(user_tmp)).parent / "X/com.google.Chrome.code_sign_clone"
    if not clones.is_dir():
        return
    cutoff = time.time() - ages.tmp
    for entry in sorted(clones.iterdir()):
        if entry.is_symlink() or inside(busy, entry):
            continue
        try:
            if newest_ctime(entry) > cutoff:
                continue
        except OSError:
            continue
        remove(entry, "chrome-clone")


def tidy_logs() -> None:
    if "logs" in SKIP_CLEANERS:
        return
    pattern = "*.log" if TRIM_ALL_USER_LOGS else "macos-agent-server-*.log"
    for lf in (HOME / "Library/Logs").glob(pattern):
        try:
            if trim_log_file(lf):
                counts["log-trim"] = counts.get("log-trim", 0) + 1
        except OSError as e:
            log(f"log trim FAILED {lf}: {e}")


def _remove_cache_dir_if_idle(path: Path, kind: str) -> None:
    """Remove a cache directory only if a fresh `lsof` succeeds and shows no open file in it."""
    if not path.is_dir() or path.is_symlink():
        return
    pairs = open_paths()
    if pairs is None:
        log(f"skipped {kind} {path}: lsof unavailable")
    elif inside([p for _, p in pairs], path):
        log(f"kept {kind} {path}: open files detected")
    else:
        remove(path, kind)


def _prune_with(tool: str, *args: str) -> None:
    """Run a package manager's own prune command when the tool is installed."""
    cleaner = "pip" if tool == "pip3" else tool
    if cleaner in SKIP_CLEANERS or not shutil.which(tool):
        return
    cmd = " ".join((tool, *args))
    if DRY:
        log(f"would run: {cmd}")
        return
    rc, out = run([tool, *args], timeout=600, env={**os.environ, "UV_LOCK_TIMEOUT": "60"})
    if rc != 0:
        log(f"{cmd} FAILED (rc={rc}): {out[-200:]}")


def _go_cache_oversized() -> bool:
    if "go" in SKIP_CLEANERS or not shutil.which("go"):
        return False
    rc_go, gocache = run(["go", "env", "GOCACHE"])
    if rc_go != 0 or not gocache:
        return False
    rc_du, du = run(["du", "-sk", gocache])
    return rc_du == 0 and du[:1].isdigit() and int(du.split()[0]) > GO_CACHE_MAX_GB * 2**20


def tidy_caches(pressure: bool, critical: bool) -> None:
    if "caches" in SKIP_CLEANERS:
        return
    _prune_with("uv", "cache", "prune")
    _prune_with("brew", "cleanup", "--prune=7", "-s")
    if critical or _go_cache_oversized():
        _prune_with("go", "clean", "-cache")
    if pressure:
        if "npx" not in SKIP_CLEANERS:
            _remove_cache_dir_if_idle(HOME / ".npm/_npx", "cache-npx")
        _prune_with("pnpm", "store", "prune")
        _prune_with("yarn", "cache", "clean")
        _prune_with("bun", "pm", "cache", "rm")
        _prune_with("pip3", "cache", "purge")
    if critical:
        _prune_with("npm", "cache", "clean", "--force")
        for cleaner, rel in (
            ("cargo", ".cargo/registry/cache"),
            ("gradle", ".gradle/caches"),
            ("xcode", "Library/Developer/Xcode/DerivedData"),
        ):
            if cleaner not in SKIP_CLEANERS:
                _remove_cache_dir_if_idle(HOME / rel, f"cache-{cleaner}")


def largest(top: int = 8) -> str:
    entries = [p for p in HOME.iterdir() if not p.is_symlink() and not p.is_mount()]

    def size(p: Path) -> int:
        _, out = run(["du", "-xsk", str(p)], timeout=600)
        return int(out.split()[0]) if out[:1].isdigit() else 0

    with ThreadPoolExecutor(6) as pool:
        sizes = sorted(zip(pool.map(size, entries), entries), reverse=True)[:top]
    return ", ".join(f"{str(p).replace(str(HOME), '~')} {kb / 2**20:.0f} GB" for kb, p in sizes)


def alert_low_space(state: dict) -> None:
    free = free_gb()
    if free >= ALERT_GB:
        state.pop("alert", None)
        return
    if time.time() - state.get("alert", 0) < ALERT_EVERY:
        return
    msg = f"{socket.gethostname()}: {free:.0f} GB free after pressure pass. Largest: {largest()}"
    log(f"WARNING low disk: {msg}")
    url = os.environ.get("AGENT_TIDY_NTFY_URL", "").strip()
    if not url:
        state["alert"] = time.time()
        return
    if DRY:
        log(f"would alert ntfy: {msg}")
        return
    req = urllib.request.Request(url, data=msg.encode(), headers={
        "Title": f"{socket.gethostname()}: low disk", "Tags": "warning", "Priority": "high",
    })
    try:
        urllib.request.urlopen(req, timeout=20).close()
        state["alert"] = time.time()
    except OSError as e:
        log(f"low-space alert FAILED: {e}")


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE)
    except OSError:
        tmp.unlink(missing_ok=True)


def tidy(ages: Ages, pressure: bool, critical: bool, full: bool) -> None:
    before = free_gb()

    def with_open_paths(step: Callable[[list[tuple[str, str]]], None]) -> Callable[[], None]:
        """Take a fresh `lsof` snapshot right before each step, since earlier steps can run for minutes."""

        def runner() -> None:
            pairs = open_paths()
            if pairs is not None:
                step(pairs)

        return runner

    steps = [with_open_paths(lambda pairs: tidy_tmp([p for _, p in pairs], ages))]
    if full:
        steps += [
            with_open_paths(lambda pairs: tidy_artifacts([p for _, p in pairs], ages)),
            with_open_paths(lambda pairs: stop_idle_fsmonitors(pairs, ages)),
            with_open_paths(lambda pairs: tidy_chrome_clones([p for _, p in pairs], ages)),
            tidy_logs,
            lambda: tidy_caches(pressure, critical),
        ]
    for step in steps:
        try:
            step()
        except Exception as e:
            log(f"step failed: {e!r}")
    done = " ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing"
    kind = "critical" if critical else "pressure" if pressure else "routine" if full else "tmp"
    log(f"{'dry run' if DRY else 'done'} ({kind}): {done}; free {before:.1f} GB -> {free_gb():.1f} GB")


def main(argv: list[str] | None = None) -> None:
    global DRY
    parser = argparse.ArgumentParser(description="Disk janitor for a headless Mac running AI agents.")
    parser.add_argument("-n", "--dry-run", action="store_true", help="Print actions without changing anything")
    parser.add_argument("--level", choices=("auto", "pressure", "critical"), default="auto", help="Force a disk-pressure tier")
    args = parser.parse_args(argv)
    DRY = args.dry_run
    force_critical = args.level == "critical"
    force_pressure = args.level != "auto"
    state = load_state()
    now, free = time.time(), free_gb()
    pressure = force_pressure or (free < LOW_GB and (
        now - state.get("pressure", 0) >= PRESSURE_RETRY
        or free < state.get("pressure_free", 0) - PRESSURE_RETRY_DROP_GB
        or free < ALERT_GB <= state.get("pressure_free", 0)
    ))
    critical = pressure and (force_critical or free < ALERT_GB)
    full = pressure or DRY or now - state.get("routine", 0) >= ROUTINE_EVERY
    if full or now - state.get("tmp", 0) >= TMP_EVERY:
        ages = PRESSURE if pressure else ROUTINE
        tidy(ages, pressure, critical, full)
        if not DRY:
            state["tmp"] = now
            if full:
                state["routine"] = now
            if pressure:
                state["pressure"], state["pressure_free"] = now, free_gb()
    alert_low_space(state)
    if not DRY:
        save_state(state)


if __name__ == "__main__":
    main()
