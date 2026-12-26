"""LaunchDaemon, LaunchAgent, PF anchor, and SSH drop-in generators."""
from __future__ import annotations

import getpass
import re
from pathlib import Path
from typing import Any

from .config import validate_label_prefix


def pf_anchor_name(prefix: str) -> str:
    short = re.sub(r"[^A-Za-z0-9_]", "_", prefix)
    return f"com.apple/250.{short}"


def root_support_dir(prefix: str) -> Path:
    return Path("/Library/Application Support") / validate_label_prefix(prefix)


def render_pf_anchor(cfg: dict[str, Any]) -> str:
    pf = cfg["pf"]
    ifaces = [str(i).strip() for i in pf.get("interfaces", ["en0", "en1"]) if str(i).strip()]
    ports = [int(p) for p in pf.get("blocked_ports", [22, 5900])]
    rescue = str(pf.get("rescue_lan_ip", "")).strip()
    port_expr = "{ " + ", ".join(str(p) for p in ports) + " }" if len(ports) > 1 else str(ports[0])
    lines = [
        "# Managed by macos-agent-server — blocks direct LAN admin ports while keeping Tailscale (utun*) open.",
    ]
    for iface in ifaces:
        if rescue:
            lines.append(f"pass in quick on {iface} proto tcp from {rescue} to any port {port_expr}")
        lines.append(f"block drop in quick on {iface} proto tcp from any to any port {port_expr}")
    return "\n".join(lines) + "\n"


def render_ssh_hardening(cfg: dict[str, Any], current_user: str | None = None) -> str:
    users = list(cfg["ssh"].get("allow_users") or [])
    if not users:
        users = [current_user or getpass.getuser()]
    allow_line = " ".join(users)
    return (
        "# Managed by macos-agent-server — key-only SSH logins.\n"
        "# Prefix 050- sorts before Apple's 100-macos.conf so these directives take precedence.\n"
        "PasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
        "PermitRootLogin no\n"
        "PubkeyAuthentication yes\n"
        f"AllowUsers {allow_line}\n"
    )


def build_sysctl_plist(cfg: dict[str, Any]) -> dict[str, Any]:
    """Single deterministic boot daemon: raise launchd maxfiles first, then kernel sysctl.

    Order matters on macOS because `launchctl limit maxfiles <soft> <hard>` overwrites
    `kern.maxfilesperproc` down to `<soft>`; running `sysctl -w` afterwards preserves both.
    """
    prefix = validate_label_prefix(cfg["label_prefix"])
    sc = cfg["sysctl"]
    soft = int(sc["launchd_maxfiles_soft"])
    maxfiles = int(sc["maxfiles"])
    maxfilesperproc = int(sc["maxfilesperproc"])
    somaxconn = int(sc["somaxconn"])
    return {
        "Label": f"{prefix}.sysctl",
        "ProgramArguments": [
            "/bin/sh",
            "-c",
            f"/bin/launchctl limit maxfiles {soft} {maxfiles} >/dev/null 2>&1 || true; "
            f"/usr/sbin/sysctl -w kern.ipc.somaxconn={somaxconn} "
            f"kern.maxfiles={maxfiles} kern.maxfilesperproc={maxfilesperproc}",
        ],
        "RunAtLoad": True,
    }


def build_headless_boot_plist(cfg: dict[str, Any]) -> dict[str, Any]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    return {
        "Label": f"{prefix}.headless-boot",
        "ProgramArguments": [
            "/bin/sh",
            "-c",
            "/usr/bin/mdutil -a -i off >/dev/null 2>&1 || true; "
            "/usr/bin/mdutil -X /System/Volumes/Data >/dev/null 2>&1 || true",
        ],
        "RunAtLoad": True,
    }


def build_fseventsd_plist(cfg: dict[str, Any], script_path: str) -> dict[str, Any]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    return {
        "Label": f"{prefix}.fseventsd-recycle",
        "ProgramArguments": [script_path, str(int(cfg["fseventsd_max_bytes"]))],
        "StartInterval": 900,
        "RunAtLoad": True,
    }


def build_pf_plist(cfg: dict[str, Any], anchor_file: str) -> dict[str, Any]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    anchor = pf_anchor_name(prefix)
    return {
        "Label": f"{prefix}.pf",
        "ProgramArguments": [
            "/bin/sh",
            "-c",
            f"/sbin/pfctl -e >/dev/null 2>&1 || true; "
            f"/sbin/pfctl -a '{anchor}' -f '{anchor_file}'",
        ],
        "RunAtLoad": True,
    }


def build_bloat_plist(cfg: dict[str, Any], script_path: str) -> dict[str, Any]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    return {
        "Label": f"{prefix}.headless-harden",
        "ProgramArguments": [script_path],
        "RunAtLoad": True,
        "ProcessType": "Background",
    }


def tidy_env(cfg: dict[str, Any]) -> dict[str, str]:
    tidy = cfg["tidy"]
    env: dict[str, str] = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "AGENT_TIDY_LOW_GB": str(tidy["low_gb"]),
        "AGENT_TIDY_ALERT_GB": str(tidy["alert_gb"]),
        "AGENT_TIDY_LOG_MAX_MB": str(tidy["log_max_mb"]),
        "AGENT_TIDY_DOCKER_BUILDER_PRUNE": "1" if tidy.get("docker_builder_prune") else "0",
        "AGENT_TIDY_TRIM_ALL_LOGS": "1" if tidy.get("trim_all_user_logs") else "0",
    }
    if str(tidy.get("ntfy_url", "")).strip():
        env["AGENT_TIDY_NTFY_URL"] = str(tidy["ntfy_url"]).strip()
    env["AGENT_TIDY_WORKTREES"] = (
        ":".join(str(p) for p in tidy["worktree_roots"]) if tidy.get("worktree_roots") else "none"
    )
    env["AGENT_TIDY_CHECKOUTS"] = (
        ":".join(str(p) for p in tidy["checkout_roots"]) if tidy.get("checkout_roots") else "none"
    )
    casks = tidy.get("unquarantine_casks", "off")
    env["AGENT_TIDY_UNQUARANTINE_CASKS"] = ",".join(str(c) for c in casks) if isinstance(casks, list) else str(casks)
    if tidy.get("skip_cleaners"):
        env["AGENT_TIDY_SKIP_CLEANERS"] = ",".join(str(c) for c in tidy["skip_cleaners"])
    return env


def build_tidy_plist(cfg: dict[str, Any], script_path: str, home: Path) -> dict[str, Any]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    log_path = str(home / "Library/Logs/macos-agent-server-tidy.log")
    return {
        "Label": f"{prefix}.agent-tidy",
        "ProgramArguments": ["/usr/bin/python3", script_path],
        "StartInterval": int(cfg["tidy"]["interval_seconds"]),
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "EnvironmentVariables": tidy_env(cfg),
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }


def reaper_env(cfg: dict[str, Any]) -> dict[str, str]:
    reaper = cfg["reaper"]
    env: dict[str, str] = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "AGENT_REAPER_IDLE_HOURS": str(reaper["cli_idle_hours"]),
        "AGENT_REAPER_GUI_IDLE_HOURS": str(reaper["gui_idle_hours"]),
    }
    if reaper.get("screen_lock_path"):
        env["AGENT_REAPER_SCREEN_LOCK"] = str(reaper["screen_lock_path"])
    if reaper.get("extra_agents"):
        env["AGENT_REAPER_EXTRA_AGENTS"] = ",".join(str(a) for a in reaper["extra_agents"])
    if reaper.get("protected_ancestors"):
        env["AGENT_REAPER_PROTECTED_ANCESTORS"] = ",".join(str(a) for a in reaper["protected_ancestors"])
    if reaper.get("ephemeral_gui_apps"):
        env["AGENT_REAPER_EPHEMERAL_GUI_APPS"] = ",".join(str(a) for a in reaper["ephemeral_gui_apps"])
    if reaper.get("window_close_apps"):
        env["AGENT_REAPER_WINDOW_CLOSE_APPS"] = ",".join(str(a) for a in reaper["window_close_apps"])
    if reaper.get("keep_gui_apps"):
        env["AGENT_REAPER_KEEP_GUI_APPS"] = ",".join(str(a) for a in reaper["keep_gui_apps"])
    return env


def build_reaper_plist(cfg: dict[str, Any], script_path: str, home: Path) -> dict[str, Any]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    log_path = str(home / "Library/Logs/macos-agent-server-reaper.log")
    return {
        "Label": f"{prefix}.agent-reaper",
        "ProgramArguments": ["/usr/bin/python3", script_path],
        "StartInterval": int(cfg["reaper"]["interval_seconds"]),
        "RunAtLoad": False,
        "ProcessType": "Background",
        "EnvironmentVariables": reaper_env(cfg),
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }


def build_tmux_plist(cfg: dict[str, Any], home: Path) -> dict[str, Any]:
    """LaunchAgent keeping the default tmux server outside agent session process trees."""
    prefix = validate_label_prefix(cfg["label_prefix"])
    log_path = str(home / "Library/Logs/macos-agent-server-tmux.log")
    maxfiles = int(cfg["tmux"]["maxfiles"])
    return {
        "Label": f"{prefix}.tmux",
        "ProgramArguments": [
            "/bin/sh",
            "-c",
            'while tmux -N display-message -p "" >/dev/null 2>&1; do sleep 2; done; exec tmux -D',
        ],
        "EnvironmentVariables": {
            "PATH": f"{home / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "WorkingDirectory": str(home),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "SoftResourceLimits": {"NumberOfFiles": maxfiles},
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
