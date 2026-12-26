"""Shared macOS system primitives, constants, and launchctl/file installation helpers."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

PMSET_SETTINGS: dict[str, int] = {
    "sleep": 0,
    "disksleep": 0,
    "displaysleep": 0,
    "standby": 0,
    "powernap": 0,
    "womp": 1,
    "autorestart": 1,
    "tcpkeepalive": 1,
    "ttyskeepawake": 1,
}
PMSET_CORE_KEYS = frozenset({"sleep", "disksleep", "displaysleep", "standby", "powernap", "tcpkeepalive", "ttyskeepawake"})

# (domain, key, type, value, current_host)
UI_DEFAULTS: list[tuple[str, str, str, Any, bool]] = [
    ("NSGlobalDomain", "NSAutomaticWindowAnimationsEnabled", "bool", False, False),
    ("NSGlobalDomain", "QLPanelAnimationDuration", "float", 0.0, False),
    ("com.apple.dock", "autohide-delay", "float", 0.0, False),
    ("com.apple.dock", "autohide-time-modifier", "float", 0.0, False),
    ("com.apple.dock", "expose-animation-duration", "float", 0.0, False),
    ("com.apple.dock", "launchanim", "bool", False, False),
    ("com.apple.finder", "DisableAllAnimations", "bool", True, False),
    ("com.apple.desktopservices", "DSDontWriteNetworkStores", "bool", True, False),
    ("com.apple.desktopservices", "DSDontWriteUSBStores", "bool", True, False),
    ("com.apple.CrashReporter", "DialogType", "string", "none", False),
    ("com.apple.screensaver", "idleTime", "int", 0, True),
]

GIT_SETTINGS: dict[str, str] = {
    "core.fsmonitor": "false",
    "core.untrackedcache": "true",
    "core.commitgraph": "true",
}

BLOAT_AGENTS: tuple[str, ...] = (
    "com.apple.photoanalysisd",
    "com.apple.mediaanalysisd",
    "com.apple.cloudphotod",
    "com.apple.photolibraryd",
    "com.apple.parsecd",
    "com.apple.parsec-fbf",
    "com.apple.suggestd",
    "com.apple.intelligenceplatformd",
    "com.apple.intelligencetasksd",
    "com.apple.intelligenceflowd",
    "com.apple.intelligencecontextd",
    "com.apple.knowledgeconstructiond",
    "com.apple.spotlightknowledged",
    "com.apple.hybridsearchd",
    "com.apple.peopled",
    "com.apple.ap.promotedcontentd",
    "com.apple.tipsd",
    "com.apple.triald",
    "com.apple.duetexpertd",
    "com.apple.gamed",
    "com.apple.ScreenTimeAgent",
    "com.apple.Siri.agent",
    "com.apple.assistantd",
    "com.apple.siriknowledged",
)
BLOAT_CHECK_AGENTS = BLOAT_AGENTS[:3]


def safe_print(msg: str) -> None:
    """Print to stdout without crashing on closed PTYs (OSError EIO after SIGHUP)."""
    try:
        print(msg, flush=True)
    except OSError:
        pass


def cmd_out(args: list[str], timeout: int = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + "\n" + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def cmd_out_with_env(args: list[str], *, env: dict[str, str] | None = None, timeout: int = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout + "\n" + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def run_cmd(
    args: list[str],
    *,
    sudo: bool = False,
    dry_run: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = (["sudo"] + args) if (sudo and os.geteuid() != 0) else list(args)
    if dry_run:
        print(f"  [dry-run] {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n  {detail}")
    return res


def install_file(
    content: bytes,
    dest: Path,
    *,
    mode: int,
    sudo: bool,
    dry_run: bool,
) -> None:
    if dry_run:
        who = "root" if sudo else "user"
        print(f"  [dry-run] write ({who}, {oct(mode)}) -> {dest}")
        return
    if not sudo:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_bytes(content)
        os.chmod(tmp, mode)
        tmp.replace(dest)
        return
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(content)
        tmp_path = tf.name
    try:
        run_cmd(["mkdir", "-p", str(dest.parent)], sudo=True, check=True)
        run_cmd(["chown", "root:wheel", str(dest.parent)], sudo=True, check=True)
        run_cmd(["chmod", "755", str(dest.parent)], sudo=True, check=True)
        run_cmd(
            ["install", "-o", "root", "-g", "wheel", "-m", f"{mode:o}", tmp_path, str(dest)],
            sudo=True,
            check=True,
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def bootstrap_daemon(plist_path: Path, label: str, *, dry_run: bool) -> None:
    run_cmd(["launchctl", "bootout", f"system/{label}"], sudo=True, dry_run=dry_run)
    run_cmd(["launchctl", "bootstrap", "system", str(plist_path)], sudo=True, dry_run=dry_run, check=not dry_run)


def bootstrap_agent(plist_path: Path, label: str, *, dry_run: bool) -> None:
    uid = os.getuid()
    run_cmd(["launchctl", "bootout", f"gui/{uid}/{label}"], dry_run=dry_run)
    run_cmd(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], dry_run=dry_run, check=not dry_run)


def tmux_has_active_sessions(tmux_bin: str | None = None, *, out_env_fn: Any = None) -> bool:
    """Check whether the DEFAULT tmux server (ignoring any outer $TMUX socket) has >= 1 live session."""
    bin_path = tmux_bin or shutil.which("tmux", path=f"{os.environ.get('PATH', '')}:/opt/homebrew/bin:/usr/local/bin")
    if not bin_path:
        return False
    clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    runner = out_env_fn or cmd_out_with_env
    rc, out = runner([bin_path, "-N", "list-sessions"], env=clean_env)
    return rc == 0 and bool(out.strip())
