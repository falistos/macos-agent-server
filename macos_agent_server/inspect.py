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


def parse_tailscale_boot_daemon(ps_output: str) -> str | None:
    """Classify Tailscale daemon privilege from `ps -eo user,comm` output.

    Returns:
      - 'tailscaled': root-owned tailscaled (e.g. Homebrew LaunchDaemon) — connects before login
      - 'sysext': root-owned IPNExtension (Tailscale Standalone SysExt) — can connect before login
      - 'user-app': non-root IPNExtension/tailscaled (e.g. Mac App Store app) — waits for console login
      - None: no Tailscale daemon process detected
    """
    seen_sysext_root = False
    seen_user_app = False
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        user, comm = parts[0], parts[1].strip()
        base = os.path.basename(comm)
        if base == "tailscaled":
            if user == "root":
                return "tailscaled"
            seen_user_app = True
        elif base == "IPNExtension":
            if user == "root":
                seen_sysext_root = True
            else:
                seen_user_app = True
    if seen_sysext_root:
        return "sysext"
    if seen_user_app:
        return "user-app"
    return None


def _detect_tailscale_boot_daemon() -> str | None:
    if sys.platform != "darwin":
        return None
    rc, out = _cmd_out(["/bin/ps", "-eo", "user,comm"], timeout=5)
    return parse_tailscale_boot_daemon(out) if rc == 0 else None


def _detect_tailscale() -> dict[str, Any]:
    info: dict[str, Any] = {
        "active": False,
        "boot_daemon": _detect_tailscale_boot_daemon(),
        "key_expiry": None,
        "dns_name": "",
    }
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


def _detect_remote_access() -> dict[str, bool | None]:
    """Detect whether Remote Login (SSH) and Apple Screen Sharing LaunchDaemons are enabled."""
    if sys.platform != "darwin":
        return {"ssh_enabled": None, "screen_sharing_enabled": None}
    rc_ssh, _ = _cmd_out(["/bin/launchctl", "print", "system/com.openssh.sshd"], timeout=5)
    rc_vnc, _ = _cmd_out(["/bin/launchctl", "print", "system/com.apple.screensharing"], timeout=5)
    return {
        "ssh_enabled": rc_ssh == 0,
        "screen_sharing_enabled": rc_vnc == 0,
    }


def parse_primary_network(route_output: str, hwports_output: str) -> dict[str, str | None]:
    """Identify the active default-route interface and its hardware port type (Ethernet vs Wi-Fi)."""
    m = re.search(r"^\s*interface:\s*(\S+)", route_output, re.MULTILINE)
    if not m:
        return {"interface": None, "type": None}
    iface = m.group(1).strip()
    port_type: str | None = None
    for block in hwports_output.split("\n\n"):
        port_m = re.search(r"Hardware Port:\s*(.+)", block)
        dev_m = re.search(r"Device:\s*(\S+)", block)
        if port_m and dev_m and dev_m.group(1).strip() == iface:
            raw = port_m.group(1).strip()
            if "Wi-Fi" in raw:
                port_type = "Wi-Fi"
            elif "Ethernet" in raw or "LAN" in raw:
                port_type = "Ethernet"
            else:
                port_type = raw
            break
    return {"interface": iface, "type": port_type}


def _detect_primary_network() -> dict[str, str | None]:
    if sys.platform != "darwin":
        return {"interface": None, "type": None}
    rc_r, out_r = _cmd_out(["/sbin/route", "-n", "get", "default"], timeout=5)
    rc_h, out_h = _cmd_out(["/usr/sbin/networksetup", "-listallhardwareports"], timeout=5)
    if rc_r != 0:
        return {"interface": None, "type": None}
    return parse_primary_network(out_r, out_h if rc_h == 0 else "")


def parse_screen_lock_status(output: str) -> bool | None:
    """Parse `sysadminctl -screenLock status` output (returns False if off, True if on, None if unknown)."""
    low = output.lower()
    if "screenlock is off" in low:
        return False
    if "screenlock is immediate" in low or "screenlock delay is" in low:
        return True
    return None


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
            "screen_lock_on": None,
            "gui_session_available": False,
            "sudo_noninteractive": False,
        }
    rc_fv, fv_out = _cmd_out(["/usr/bin/fdesetup", "status"])
    fv_on = None if rc_fv != 0 else ("FileVault is On" in fv_out)
    rc_al, al_out = _cmd_out([
        "/usr/bin/defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser",
    ])
    auto_user = al_out.strip() if rc_al == 0 and al_out.strip() else None
    rc_sl, sl_out = _cmd_out(["/usr/sbin/sysadminctl", "-screenLock", "status"], timeout=5)
    screen_lock_on = parse_screen_lock_status(sl_out) if rc_sl == 0 else None
    rc_gui, _ = _cmd_out(["/bin/launchctl", "print", f"gui/{os.getuid()}"])
    rc_sudo, _ = _cmd_out(["/usr/bin/sudo", "-n", "true"])
    return {
        "filevault_on": fv_on,
        "auto_login_user": auto_user,
        "screen_lock_on": screen_lock_on,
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


def build_readiness_checklist(
    hw: dict[str, Any],
    boot: dict[str, Any],
    detected: dict[str, Any],
    *,
    has_homebrew: bool = False,
) -> list[dict[str, str]]:
    """Build an ordered unattended-server readiness checklist with security trade-offs and actions."""
    items: list[dict[str, str]] = []
    is_darwin = hw.get("platform") == "darwin"

    # 1. FileVault
    fv = boot.get("filevault_on")
    if fv is True:
        items.append({
            "id": "filevault",
            "status": "warn",
            "summary": "FileVault is ON (unattended power-loss reboot pauses at pre-boot unlock)",
            "security_tradeoff": (
                "Turning FileVault off leaves the internal volume unencrypted at rest — only disable on a physically "
                "secured host. On macOS 26+ Apple Silicon, you can keep FileVault ON and use pre-boot SSH unlock instead."
            ),
            "action": "System Settings -> Privacy & Security -> FileVault (turn off for zero-touch reboots, or keep on and configure macOS 26+ pre-boot SSH).",
        })
    elif fv is False:
        items.append({
            "id": "filevault",
            "status": "ok",
            "summary": "FileVault is off (zero-touch reboot supported)",
            "security_tradeoff": "Internal disk is not FileVault-encrypted at rest; keep this Mac in a physically secured location.",
            "action": "",
        })

    # 2. Automatic login
    if is_darwin:
        al = boot.get("auto_login_user")
        if al:
            items.append({
                "id": "auto_login",
                "status": "ok",
                "summary": f"Automatic login is enabled ({al})",
                "security_tradeoff": "The console unlocks automatically on boot; require physical security and restrict network admin ports.",
                "action": "",
            })
        else:
            items.append({
                "id": "auto_login",
                "status": "warn",
                "summary": "Automatic login is OFF (user LaunchAgents & GUI apps will not start after reboot)",
                "security_tradeoff": "Enabling automatic login auto-unlocks the console on boot (only possible with FileVault off and only safe on a physically secured host).",
                "action": "System Settings -> Users & Groups -> Automatically log in as <your user>.",
            })

    # 3. Screen lock
    sl = boot.get("screen_lock_on")
    if sl is True:
        items.append({
            "id": "screen_lock",
            "status": "warn",
            "summary": "Screen lock on wake/screensaver is ON (can block headless GUI/Computer Use)",
            "security_tradeoff": "Disabling screen lock means anyone with physical console access gets an unlocked session.",
            "action": "System Settings -> Lock Screen -> Require password after screen saver begins or display is turned off -> Never.",
        })
    elif sl is False:
        items.append({
            "id": "screen_lock",
            "status": "ok",
            "summary": "Screen lock is off",
            "security_tradeoff": "Console does not auto-lock; keep host physically secured.",
            "action": "",
        })

    # 4. GUI console session
    if is_darwin:
        if boot.get("gui_session_available"):
            items.append({
                "id": "gui_session",
                "status": "ok",
                "summary": "Active gui/<uid> console session detected",
                "security_tradeoff": "User LaunchAgents (tidy, reaper, bloat, tmux) can bootstrap immediately.",
                "action": "",
            })
        else:
            items.append({
                "id": "gui_session",
                "status": "warn",
                "summary": "No active gui/<uid> session (user LaunchAgents cannot bootstrap over pure SSH)",
                "security_tradeoff": "None — required by macOS launchd for user-domain agents.",
                "action": "Log in once via local console or Screen Sharing (and enable Automatic Login so it survives reboots).",
            })

    # 5. Remote Login (SSH) & keys
    ra = detected.get("remote_access") or {}
    if ra.get("ssh_enabled") is True:
        items.append({
            "id": "ssh_enabled",
            "status": "ok",
            "summary": "Remote Login (SSH) is enabled",
            "security_tradeoff": "Expose SSH only over Tailscale (via opt-in `pf` module) and enforce key-only auth (opt-in `ssh` module).",
            "action": "",
        })
    elif ra.get("ssh_enabled") is False:
        items.append({
            "id": "ssh_enabled",
            "status": "warn",
            "summary": "Remote Login (SSH) is OFF",
            "security_tradeoff": "Enabling SSH opens port 22 on LAN until hardened with the opt-in `ssh` (key-only) and `pf` (LAN block) modules.",
            "action": "System Settings -> General -> Sharing -> Remote Login -> ON.",
        })

    key_count = int(detected.get("ssh_authorized_keys_count") or 0)
    if key_count > 0:
        items.append({
            "id": "ssh_keys",
            "status": "ok",
            "summary": f"{key_count} valid OpenSSH public key(s) in ~/.ssh/authorized_keys",
            "security_tradeoff": "Ready for key-only SSH hardening (`apply --include-ssh`).",
            "action": "",
        })
    else:
        items.append({
            "id": "ssh_keys",
            "status": "warn",
            "summary": "No valid OpenSSH public keys found in ~/.ssh/authorized_keys",
            "security_tradeoff": "Password SSH is vulnerable to brute-force; install an Ed25519 key before enabling `ssh` hardening.",
            "action": "From your workstation: `ssh-copy-id -i ~/.ssh/id_ed25519.pub <user>@<mac-ip>` and verify key login.",
        })

    # 6. Screen Sharing & Remote Management (ARD / Legacy VNC)
    if ra.get("screen_sharing_enabled") is True:
        items.append({
            "id": "screen_sharing",
            "status": "ok",
            "summary": "Apple Screen Sharing is enabled (GUI recovery fallback)",
            "security_tradeoff": "Port 5900 listens on LAN by default; restrict it to Tailscale with the opt-in `pf` module.",
            "action": "",
        })
    elif ra.get("screen_sharing_enabled") is False:
        items.append({
            "id": "screen_sharing",
            "status": "warn",
            "summary": "Apple Screen Sharing is OFF (no GUI fallback if SSH or a macOS consent prompt blocks)",
            "security_tradeoff": "Opens port 5900 (SRP account auth); keep legacy VNC off and block LAN port 5900 with `pf`.",
            "action": "System Settings -> General -> Sharing -> Screen Sharing -> ON (do NOT enable legacy VNC password).",
        })

    rm = detected.get("remote_management") or {}
    if rm.get("ard_active") or rm.get("legacy_vnc_enabled"):
        bad = []
        if rm.get("ard_active"):
            bad.append("ARD (ARDAgent)")
        if rm.get("legacy_vnc_enabled"):
            bad.append("Legacy VNC (8-char DES)")
        items.append({
            "id": "remote_management",
            "status": "warn",
            "summary": f"Risky remote management active: {', '.join(bad)}",
            "security_tradeoff": "Legacy VNC truncates passwords to an 8-char DES hash; ARD silently overrides Screen Sharing ACLs.",
            "action": "Disable Remote Management in System Settings -> General -> Sharing (keep only Screen Sharing without VNC password).",
        })
    elif is_darwin:
        items.append({
            "id": "remote_management",
            "status": "ok",
            "summary": "ARD and legacy 8-char DES VNC are off",
            "security_tradeoff": "Screen Sharing uses full macOS account SRP authentication.",
            "action": "",
        })

    # 7. Tailscale (active + boot daemon + key expiry)
    ts = detected.get("tailscale") or {}
    if not ts.get("active"):
        items.append({
            "id": "tailscale",
            "status": "warn",
            "summary": "Tailscale is not active",
            "security_tradeoff": "Without a private mesh VPN, admin ports rely on LAN exposure; do NOT enable `pf` without `pf.rescue_lan_ip`.",
            "action": "Install Homebrew `tailscale` LaunchDaemon (`brew install tailscale && sudo brew services start tailscale`) or Tailscale Standalone SysExt, then disable key expiry.",
        })
    elif ts.get("boot_daemon") == "user-app":
        items.append({
            "id": "tailscale",
            "status": "warn",
            "summary": "Tailscale is active as a user-session app (will not connect before console login)",
            "security_tradeoff": "If Auto-Login ever breaks after a macOS update, a user-only Tailscale app cannot bring remote access back.",
            "action": "Switch to boot-time root daemon (`brew install tailscale && sudo brew services start tailscale`) or Tailscale Standalone SysExt with Unattended Mode.",
        })
    elif ts.get("key_expiry"):
        items.append({
            "id": "tailscale",
            "status": "warn",
            "summary": f"Tailscale key expiry is ON ({ts['key_expiry']})",
            "security_tradeoff": "An expired node key silently cuts off remote access after ~180 days; disabling expiry relies on tailnet ACLs/revocation.",
            "action": "In Tailscale Admin Console -> Machines -> this Mac -> Disable key expiry.",
        })
    else:
        daemon_label = ts.get("boot_daemon") or "active"
        items.append({
            "id": "tailscale",
            "status": "ok",
            "summary": f"Tailscale active ({daemon_label}, key expiry disabled)",
            "security_tradeoff": "Manage access via Tailscale ACLs; never restart `tailscaled` remotely without a rescue path.",
            "action": "",
        })

    # 8. Primary network interface (Ethernet vs Wi-Fi)
    pn = detected.get("primary_network") or {}
    if pn.get("type") == "Wi-Fi":
        items.append({
            "id": "primary_network",
            "status": "warn",
            "summary": f"Primary network is Wi-Fi ({pn.get('interface')})",
            "security_tradeoff": "Reliability risk: Wi-Fi drops, power-save glitches, and pre-boot reconnect failures are common on unattended servers.",
            "action": "Connect wired Ethernet and place Ethernet above Wi-Fi in System Settings -> Network -> Service Order.",
        })
    elif pn.get("interface"):
        items.append({
            "id": "primary_network",
            "status": "ok",
            "summary": f"Primary network is {pn.get('type') or 'wired'} ({pn.get('interface')})",
            "security_tradeoff": "Wired interface avoids Wi-Fi roaming/sleep drops.",
            "action": "",
        })

    # 9. Homebrew in ~/.zshenv
    if has_homebrew:
        if detected.get("zshenv_has_homebrew"):
            items.append({
                "id": "zshenv_homebrew",
                "status": "ok",
                "summary": "`/opt/homebrew/bin` is configured in ~/.zshenv",
                "security_tradeoff": "Non-interactive SSH commands and LaunchAgents can resolve Homebrew tools.",
                "action": "",
            })
        else:
            items.append({
                "id": "zshenv_homebrew",
                "status": "warn",
                "summary": "Homebrew is installed but `/opt/homebrew/bin` is missing from ~/.zshenv",
                "security_tradeoff": "Non-interactive SSH commands (`ssh host 'tmux ls'`) fail to find brew/AI CLIs without PATH in ~/.zshenv.",
                "action": "Add `export PATH=\"/opt/homebrew/bin:/opt/homebrew/sbin:$PATH\"` to `~/.zshenv`.",
            })

    # 10. Display
    if is_darwin:
        displays = detected.get("displays") or []
        if displays:
            items.append({
                "id": "display",
                "status": "ok",
                "summary": f"{len(displays)} active display(s) reported",
                "security_tradeoff": "GUI apps and Computer Use have an active display pipeline.",
                "action": "",
            })
        else:
            items.append({
                "id": "display",
                "status": "warn",
                "summary": "No active display reported by SPDisplaysDataType",
                "security_tradeoff": "GUI automation / Computer Use may stall or fall back to low resolution on cold boot.",
                "action": "Connect via native Apple Screen Sharing (virtual display), install BetterDisplay, or attach an HDMI dummy plug.",
            })

    # 11. OrbStack quarantine (only if installed)
    orb = detected.get("orbstack") or {}
    if orb.get("installed") and orb.get("app_quarantined"):
        items.append({
            "id": "orbstack_quarantine",
            "status": "warn",
            "summary": "/Applications/OrbStack.app has an unapproved com.apple.quarantine flag",
            "security_tradeoff": "Approve only after verifying the downloaded bundle signature (`codesign -dvv /Applications/OrbStack.app`).",
            "action": "Open OrbStack once in Screen Sharing to approve, or swap in a clean `ditto` copy without quarantine (see docs/SETUP-GUIDE.md).",
        })

    # 12. MDM enrollment (optional info)
    mdm_st = detected.get("mdm") or {}
    if mdm_st.get("enrolled"):
        items.append({
            "id": "mdm",
            "status": "ok",
            "summary": "MDM enrolled (can deploy least-privilege PPPC & quiet-notification profiles)",
            "security_tradeoff": "Review generated `.mobileconfig` payloads before installing; keep NanoMDM behind Tailscale/auth.",
            "action": "",
        })
    elif is_darwin:
        items.append({
            "id": "mdm",
            "status": "info",
            "summary": "No MDM enrolled (optional; needed only to pre-approve TCC prompts & silence Notification Center)",
            "security_tradeoff": "Local MDM grants powerful profile management; keep NanoMDM bound to localhost/Tailscale with strong auth.",
            "action": "Optional: see `mdm/nanomdm-docker/README.md` and run `./macos-agent-server mdm-profiles`.",
        })

    return items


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
    primary_network = _detect_primary_network()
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
    remote_access = _detect_remote_access()
    remote_mgmt = _detect_remote_management()
    auth_keys = home / ".ssh/authorized_keys"
    ssh_keys_count = count_valid_ssh_keys(auth_keys.read_text(errors="ignore")) if auth_keys.is_file() else 0
    has_homebrew = Path("/opt/homebrew/bin/brew").is_file()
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
        warnings.append("Automatic login is not set: user LaunchAgents (including tidy/reaper/tmux) will not start after reboot until someone logs in.")
    if boot["screen_lock_on"] is True:
        warnings.append("Screen lock is enabled: disable screen lock on wake/screensaver if running unattended GUI/Computer Use on a physically secured server.")
    if sys.platform == "darwin" and not boot["gui_session_available"]:
        warnings.append("No active gui/<uid> session detected: user LaunchAgent modules (bloat, tidy, reaper, tmux) cannot bootstrap over pure SSH without a logged-in console session.")
    if remote_access["ssh_enabled"] is False:
        warnings.append("Remote Login (SSH) is OFF: enable it in System Settings -> General -> Sharing -> Remote Login.")
    if remote_access["screen_sharing_enabled"] is False:
        warnings.append("Apple Screen Sharing is OFF: enable it in System Settings -> General -> Sharing -> Screen Sharing as a GUI fallback.")
    if not tailscale["active"]:
        warnings.append("Tailscale is not active: do NOT enable `pf` without setting and verifying `pf.rescue_lan_ip`.")
    else:
        if tailscale.get("boot_daemon") == "user-app":
            warnings.append("Tailscale is running only as a user-session app: switch to root `tailscaled` (Homebrew LaunchDaemon) or Standalone SysExt so VPN connects before console login.")
        if tailscale["key_expiry"]:
            warnings.append(f"Tailscale key expiry is enabled ({tailscale['key_expiry']}): disable key expiry in Tailscale admin console for an unattended server.")
    if primary_network.get("type") == "Wi-Fi":
        warnings.append(f"Primary default route uses Wi-Fi ({primary_network.get('interface')}): wired Ethernet is strongly recommended for a 24/7 headless server.")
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
            "it may block on a first-launch Gatekeeper prompt after an unattended reboot (see docs/SETUP-GUIDE.md)."
        )
    if docker["installed"] and docker["is_local"] is False:
        shown_ctx = "<redacted-context>" if redact else docker["context"]
        warnings.append(f"Active Docker context ({shown_ctx}) is remote: keep `tidy.docker_builder_prune=false`.")
    if has_homebrew and not zshenv_has_brew:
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

    detected = {
        "ai_clis": installed_clis,
        "package_managers": installed_tools,
        "checkout_roots": checkout_roots,
        "worktree_roots": worktree_roots,
        "mdm_apps": mdm_apps,
        "lan_interfaces": lan_interfaces,
        "primary_network": primary_network,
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
        "remote_access": remote_access,
        "remote_management": remote_mgmt,
        "mdm": mdm_status,
    }
    readiness = build_readiness_checklist(hw, boot, detected, has_homebrew=has_homebrew)

    return {
        "hardware": hw,
        "boot": boot,
        "detected": detected,
        "readiness": readiness,
        "warnings": warnings,
        "recommended_config": recommended,
    }
