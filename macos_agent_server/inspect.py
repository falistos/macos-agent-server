"""Read-only host discovery for humans and AI agents (supports --redact)."""
from __future__ import annotations

import copy
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import DEFAULT_CONFIG, recommended_disk_thresholds
from .mdm import discover_installed_mdm_apps

MAJOR_AI_CLIS = ("claude", "codex", "gemini", "opencode", "aider", "cursor-agent", "copilot")
KNOWN_PACKAGE_MANAGERS = (
    "brew", "uv", "npm", "pnpm", "yarn", "bun", "pip", "pip3",
    "go", "cargo", "gradle", "docker", "colima", "orbctl",
)
STANDARD_CHECKOUT_DIRS = ("workspace", "Developer", "Projects", "src", "code", "repos")
STANDARD_WORKTREE_DIRS = (
    ".claude/worktrees",
    ".codex/worktrees",
    ".t3/worktrees",
    "conductor/workspaces",
)
# RFC 6598 CGNAT range 100.64.0.0/10 used by Tailscale on utun* interfaces.
TAILSCALE_UTUN_IP_RE = re.compile(r"\binet 100\.(6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\.\d+\.\d+\b")


def _cmd_out(args: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + "\n" + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _detect_battery() -> bool:
    if sys.platform != "darwin":
        return False
    rc, out = _cmd_out(["/usr/bin/pmset", "-g", "batt"])
    return rc == 0 and "InternalBattery" in out


def _detect_lan_interfaces() -> list[str]:
    if sys.platform != "darwin":
        return ["en0", "en1"]
    rc, out = _cmd_out(["/usr/sbin/networksetup", "-listallhardwareports"])
    if rc != 0:
        return ["en0", "en1"]
    ifaces: list[str] = []
    for block in out.split("\n\n"):
        port_m = re.search(r"Hardware Port:\s*(.+)", block)
        dev_m = re.search(r"Device:\s*(en\d+)", block)
        if not port_m or not dev_m:
            continue
        port_name = port_m.group(1).strip()
        if ("Ethernet" in port_name or "Wi-Fi" in port_name or "LAN" in port_name) and "Bridge" not in port_name:
            if dev_m.group(1) not in ifaces:
                ifaces.append(dev_m.group(1))
    return ifaces or ["en0", "en1"]


def has_tailscale_utun_ip(ifconfig_text: str) -> bool:
    """Strictly check for a 100.64.0.0/10 IPv4 address on a utun* interface (never matches 192.168.100.x)."""
    in_utun = False
    for line in ifconfig_text.splitlines():
        if line and not line[0].isspace():
            in_utun = line.startswith("utun")
        elif in_utun and TAILSCALE_UTUN_IP_RE.search(line):
            return True
    return False


SSH_KEY_TYPE_RE = re.compile(
    r"(?:^|\s)(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)\s+[A-Za-z0-9+/=]{16,}"
)


def _ssh_keygen_validates_line(line: str, ssh_keygen: str) -> bool:
    try:
        r = subprocess.run(
            [ssh_keygen, "-lf", "-"],
            input=line + "\n",
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def count_valid_ssh_keys(text: str) -> int:
    """Count OpenSSH public keys validated by `ssh-keygen -lf` (fallback to syntax regex if absent)."""
    candidates = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not candidates:
        return 0
    ssh_keygen = shutil.which("ssh-keygen") or ("/usr/bin/ssh-keygen" if Path("/usr/bin/ssh-keygen").is_file() else None)
    if ssh_keygen:
        return sum(1 for line in candidates if _ssh_keygen_validates_line(line, ssh_keygen))
    return sum(1 for line in candidates if SSH_KEY_TYPE_RE.search(line))


def _tailscale_daemon_running() -> bool:
    for cmd in (["/usr/bin/pgrep", "-x", "tailscaled"], ["/usr/bin/pgrep", "-f", "IPNExtension"]):
        rc, out = _cmd_out(cmd, timeout=5)
        if rc == 0 and out.strip():
            return True
    return False


def _detect_tailscale() -> dict[str, Any]:
    info: dict[str, Any] = {"active": False, "key_expiry": None, "dns_name": ""}
    if sys.platform != "darwin":
        return info
    ts_bin = shutil.which("tailscale") or (
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        if Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale").is_file()
        else None
    )
    if ts_bin:
        rc, out = _cmd_out([ts_bin, "status", "--json"])
        if rc == 0 and out.startswith("{"):
            try:
                parsed = json.loads(out)
                self_node = parsed.get("Self") or {}
                info["active"] = parsed.get("BackendState") == "Running"
                info["key_expiry"] = self_node.get("KeyExpiry")
                info["dns_name"] = str(self_node.get("DNSName", "")).rstrip(".")
                return info
            except ValueError:
                pass
    # Fallback ONLY when both a CGNAT utun IP AND a Tailscale process exist (never confuses other VPNs).
    rc, ifcfg = _cmd_out(["/sbin/ifconfig"])
    if rc == 0 and has_tailscale_utun_ip(ifcfg) and _tailscale_daemon_running():
        info["active"] = True
    return info


def _detect_remote_management() -> dict[str, Any]:
    """Detect ARD (Apple Remote Desktop) and legacy VNC (8-char DES) which override Screen Sharing."""
    if sys.platform != "darwin":
        return {"ard_active": False, "legacy_vnc_enabled": False}
    rc_ard, out_ard = _cmd_out(["/usr/bin/pgrep", "-x", "ARDAgent"], timeout=5)
    rc_vnc, out_vnc = _cmd_out([
        "/usr/bin/defaults", "read", "/Library/Preferences/com.apple.RemoteManagement", "VNCLegacyConnectionsEnabled",
    ], timeout=5)
    return {
        "ard_active": rc_ard == 0 and bool(out_ard.strip()),
        "legacy_vnc_enabled": rc_vnc == 0 and out_vnc.strip() in ("1", "true"),
    }


def _detect_mdm_status() -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"enrolled": False, "user_approved": False}
    rc, out = _cmd_out(["/usr/bin/profiles", "status", "-type", "enrollment"])
    return {
        "enrolled": rc == 0 and "MDM enrollment: Yes" in out,
        "user_approved": rc == 0 and "User Approved" in out,
    }


def _detect_boot_readiness() -> dict[str, Any]:
    if sys.platform != "darwin":
        return {
            "filevault_on": None,
            "auto_login_user": None,
            "gui_session_available": False,
            "sudo_noninteractive": False,
        }
    rc_fv, fv_out = _cmd_out(["/usr/bin/fdesetup", "status"])
    fv_on = None if rc_fv != 0 else ("FileVault is On" in fv_out)
    rc_al, al_out = _cmd_out([
        "/usr/bin/defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser",
    ])
    auto_user = al_out.strip() if rc_al == 0 and al_out.strip() else None
    rc_gui, _ = _cmd_out(["/bin/launchctl", "print", f"gui/{os.getuid()}"])
    rc_sudo, _ = _cmd_out(["/usr/bin/sudo", "-n", "true"])
    return {
        "filevault_on": fv_on,
        "auto_login_user": auto_user,
        "gui_session_available": rc_gui == 0,
        "sudo_noninteractive": rc_sudo == 0,
    }


def _detect_launchctl_maxfiles() -> dict[str, str | None]:
    if sys.platform != "darwin":
        return {"soft": None, "hard": None}
    rc, out = _cmd_out(["/bin/launchctl", "limit", "maxfiles"])
    if rc == 0:
        parts = out.split()
        if len(parts) >= 3:
            return {"soft": parts[1], "hard": parts[2]}
    return {"soft": None, "hard": None}


def _detect_apfs_snapshots() -> int | None:
    if sys.platform != "darwin":
        return None
    rc, out = _cmd_out(["/usr/bin/tmutil", "listlocalsnapshots", "/"])
    if rc != 0:
        return None
    return sum(1 for line in out.splitlines() if "com.apple." in line)


def _detect_displays() -> list[str]:
    if sys.platform != "darwin":
        return []
    rc, out = _cmd_out(["/usr/sbin/system_profiler", "SPDisplaysDataType"])
    if rc != 0:
        return []
    return [m.group(1).strip() for m in re.finditer(r"Resolution:\s*(.+)", out)]


def _which_with_brew(name: str) -> str | None:
    search_path = f"{os.environ.get('PATH', '')}:/opt/homebrew/bin:/usr/local/bin"
    return shutil.which(name, path=search_path)


def _detect_orbstack() -> dict[str, Any]:
    orb_app = Path("/Applications/OrbStack.app")
    orb_bin = _which_with_brew("orbctl")
    if not orb_bin and not orb_app.exists():
        return {"installed": False, "memory_mib": None, "cpu": None, "app_quarantined": False}
    mem_mib = None
    cpu = None
    if orb_bin:
        rc_m, out_m = _cmd_out([orb_bin, "config", "get", "memory_mib"], timeout=5)
        if rc_m == 0 and out_m.strip().isdigit():
            mem_mib = int(out_m.strip())
        rc_c, out_c = _cmd_out([orb_bin, "config", "get", "cpu"], timeout=5)
        if rc_c == 0 and out_c.strip().isdigit():
            cpu = int(out_c.strip())
    quarantined = False
    if sys.platform == "darwin" and orb_app.exists():
        rc_q, out_q = _cmd_out(["/usr/bin/xattr", "-p", "com.apple.quarantine", str(orb_app)], timeout=5)
        # Bit 0x0040 in the leading hex flags marks a user-approved quarantine (e.g. 00c1 / 01c1).
        if rc_q == 0 and out_q.strip():
            flags_hex = out_q.strip().split(";", 1)[0]
            try:
                quarantined = (int(flags_hex, 16) & 0x0040) == 0
            except ValueError:
                quarantined = True
    return {"installed": True, "memory_mib": mem_mib, "cpu": cpu, "app_quarantined": quarantined}


def _detect_docker() -> dict[str, Any]:
    docker_bin = _which_with_brew("docker")
    if not docker_bin:
        return {"installed": False, "context": None, "is_local": None, "stopped_containers": None}
    rc_ctx, ctx = _cmd_out([docker_bin, "context", "show"])
    ctx_name = ctx.strip() if rc_ctx == 0 else None
    host = os.environ.get("DOCKER_HOST", "").strip()
    if host:
        is_local = host.startswith("unix://")
    else:
        rc_ep, ep = _cmd_out([docker_bin, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
        ep_s = ep.strip()
        is_local = rc_ep == 0 and (ep_s == "" or ep_s.startswith("unix://"))
    rc_ps, ps_out = _cmd_out([docker_bin, "ps", "-aq", "--filter", "status=exited"])
    stopped = len([l for l in ps_out.splitlines() if l.strip()]) if rc_ps == 0 else None
    return {"installed": True, "context": ctx_name, "is_local": is_local, "stopped_containers": stopped}


def _detect_hardware_and_disk() -> dict[str, Any]:
    home = Path.home()
    st = os.statvfs(home)
    total_gb = round(st.f_blocks * st.f_frsize / 2**30, 1)
    free_gb = round(st.f_bavail * st.f_frsize / 2**30, 1)
    ram_gb = 0.0
    if sys.platform == "darwin":
        rc, mem = _cmd_out(["/usr/sbin/sysctl", "-n", "hw.memsize"])
        if rc == 0 and mem.strip().isdigit():
            ram_gb = round(int(mem.strip()) / 2**30, 1)
    macos_ver = ""
    if sys.platform == "darwin":
        _, macos_ver = _cmd_out(["/usr/bin/sw_vers", "-productVersion"])
    return {
        "platform": sys.platform,
        "arch": platform.machine(),
        "is_apple_silicon": sys.platform == "darwin" and platform.machine() == "arm64",
        "macos_version": macos_ver.strip(),
        "ram_gb": ram_gb,
        "disk_total_gb": total_gb,
        "disk_free_gb": free_gb,
        "has_battery": _detect_battery(),
    }


def _redact_path(path_str: str, home_str: str) -> str:
    return path_str.replace(home_str, "~", 1) if path_str.startswith(home_str) else path_str


def inspect_host(*, redact: bool = False) -> dict[str, Any]:
    """Collect a read-only snapshot of the current Mac for human or AI-agent setup."""
    home = Path.home()
    home_str = str(home)
    hw = _detect_hardware_and_disk()
    installed_clis = [cli for cli in MAJOR_AI_CLIS if shutil.which(cli)]
    installed_tools = [t for t in KNOWN_PACKAGE_MANAGERS if shutil.which(t)]
    checkout_roots = [str(home / d) for d in STANDARD_CHECKOUT_DIRS if (home / d).is_dir()]
    worktree_roots = [str(home / d) for d in STANDARD_WORKTREE_DIRS if (home / d).is_dir()]
    mdm_apps = discover_installed_mdm_apps()
    lan_interfaces = _detect_lan_interfaces()
    tailscale = _detect_tailscale()
    ssh_client = os.environ.get("SSH_CLIENT", "").split()
    ssh_client_ip = ssh_client[0] if ssh_client else ""
    mdm_status = _detect_mdm_status()
    boot = _detect_boot_readiness()
    launchctl_maxfiles = _detect_launchctl_maxfiles()
    apfs_snapshots = _detect_apfs_snapshots()
    displays = _detect_displays()
    docker = _detect_docker()
    orbstack = _detect_orbstack()
    remote_mgmt = _detect_remote_management()
    auth_keys = home / ".ssh/authorized_keys"
    ssh_keys_count = count_valid_ssh_keys(auth_keys.read_text(errors="ignore")) if auth_keys.is_file() else 0
    zshenv = home / ".zshenv"
    zshenv_has_brew = zshenv.is_file() and "/opt/homebrew/bin" in zshenv.read_text(errors="ignore")

    low_gb, alert_gb = recommended_disk_thresholds(hw["disk_total_gb"])
    warnings: list[str] = []
    if hw["has_battery"]:
        warnings.append("Internal battery detected (laptop): consider skipping `power` or keeping display sleep.")
    if boot["filevault_on"] is True:
        warnings.append(
            "FileVault is ON: unattended power-loss reboots stop at the pre-boot unlock screen "
            "(macOS 26+ Apple Silicon supports password-based SSH pre-boot unlock; keep FileVault on if physical security matters)."
        )
    if sys.platform == "darwin" and not boot["auto_login_user"]:
        warnings.append("Automatic login is not set: user LaunchAgents (including tidy/reaper/Tailscale app) will not start after reboot until someone logs in.")
    if sys.platform == "darwin" and not boot["gui_session_available"]:
        warnings.append("No active gui/<uid> session detected: user LaunchAgent modules (bloat, tidy, reaper) cannot bootstrap over pure SSH without a logged-in console session.")
    if not tailscale["active"]:
        warnings.append("Tailscale is not active: do NOT enable `pf` without setting and verifying `pf.rescue_lan_ip`.")
    elif tailscale["key_expiry"]:
        warnings.append(f"Tailscale key expiry is enabled ({tailscale['key_expiry']}): disable key expiry in Tailscale admin console for an unattended server.")
    if apfs_snapshots and apfs_snapshots > 0:
        warnings.append(f"{apfs_snapshots} local APFS Time Machine snapshot(s) present: snapshots can hold disk space after file deletion (inspect with `tmutil listlocalsnapshots /`).")
    if sys.platform == "darwin" and not displays:
        warnings.append(
            "No active display reported by SPDisplaysDataType: on older macOS/Intel Macs or after a cold boot without Screen Sharing, "
            "GUI automation/Computer Use may fall back to low resolution unless a virtual display (native Screen Sharing / BetterDisplay) or HDMI dummy plug is active."
        )
    if remote_mgmt["legacy_vnc_enabled"]:
        warnings.append("Legacy VNC (8-char DES password) is enabled in com.apple.RemoteManagement: disable it and use native Apple Screen Sharing (SRP).")
    if remote_mgmt["ard_active"]:
        warnings.append("Apple Remote Desktop (ARDAgent) is active: ARD overrides Screen Sharing ACLs and can reject valid logins if privileges are misconfigured.")
    if orbstack["installed"] and orbstack["app_quarantined"]:
        warnings.append(
            "/Applications/OrbStack.app carries an unapproved com.apple.quarantine attribute: "
            "it may block on a first-launch Gatekeeper prompt after an unattended reboot (see docs/RATIONALE.md)."
        )
    if docker["installed"] and docker["is_local"] is False:
        shown_ctx = "<redacted-context>" if redact else docker["context"]
        warnings.append(f"Active Docker context ({shown_ctx}) is remote: keep `tidy.docker_builder_prune=false`.")
    if Path("/opt/homebrew/bin/brew").is_file() and not zshenv_has_brew:
        warnings.append("Homebrew is installed but `/opt/homebrew/bin` was not found in `~/.zshenv` (non-interactive SSH commands may miss Homebrew tools).")

    recommended = copy.deepcopy(DEFAULT_CONFIG)
    recommended["tidy"]["low_gb"] = low_gb
    recommended["tidy"]["alert_gb"] = alert_gb
    recommended["tidy"]["checkout_roots"] = checkout_roots
    recommended["tidy"]["worktree_roots"] = worktree_roots
    recommended["pf"]["interfaces"] = lan_interfaces
    low_ip = ssh_client_ip.lower()
    if (
        ssh_client_ip
        and not ssh_client_ip.startswith("100.")
        and not ssh_client_ip.startswith("127.")
        and low_ip != "::1"
        and not low_ip.startswith("fe80:")
        and not low_ip.startswith("fd7a:115c:a1e0:")
        and "%" not in ssh_client_ip
    ):
        recommended["pf"]["rescue_lan_ip"] = ssh_client_ip
    recommended["mdm"]["apps"] = mdm_apps

    if redact:
        checkout_roots = [_redact_path(p, home_str) for p in checkout_roots]
        worktree_roots = [_redact_path(p, home_str) for p in worktree_roots]
        recommended["tidy"]["checkout_roots"] = checkout_roots
        recommended["tidy"]["worktree_roots"] = worktree_roots
        if recommended["pf"]["rescue_lan_ip"]:
            recommended["pf"]["rescue_lan_ip"] = "<redacted-lan-ip>"
        ssh_client_ip = "<redacted>" if ssh_client_ip else ""
        tailscale["dns_name"] = "<redacted>" if tailscale["dns_name"] else ""
        if boot["auto_login_user"]:
            boot["auto_login_user"] = "<redacted-user>"
        if docker.get("context") and docker.get("is_local") is False:
            docker["context"] = "<redacted-context>"

    return {
        "hardware": hw,
        "boot": boot,
        "detected": {
            "ai_clis": installed_clis,
            "package_managers": installed_tools,
            "checkout_roots": checkout_roots,
            "worktree_roots": worktree_roots,
            "mdm_apps": mdm_apps,
            "lan_interfaces": lan_interfaces,
            "tailscale": tailscale,
            "ssh_client_ip": ssh_client_ip,
            "ssh_authorized_keys_count": ssh_keys_count,
            "zshenv_has_homebrew": zshenv_has_brew,
            "launchctl_maxfiles": launchctl_maxfiles,
            "apfs_local_snapshots": apfs_snapshots,
            "displays": displays,
            "docker": docker,
            "orbstack": orbstack,
            "tmux_installed": bool(_which_with_brew("tmux")),
            "remote_management": remote_mgmt,
            "mdm": mdm_status,
        },
        "warnings": warnings,
        "recommended_config": recommended,
    }
