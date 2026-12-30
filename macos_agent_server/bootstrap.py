"""One-time unattended-boot host preparation (`bootstrap` subcommand)."""
from __future__ import annotations

import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

from .inspect import parse_screen_lock_status
from .system import cmd_out, run_cmd

ZSHENV_START = "# >>> macos-agent-server >>>"
ZSHENV_END = "# <<< macos-agent-server <<<"
ZSHENV_BLOCK = (
    f"{ZSHENV_START}\n"
    'export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:$PATH"\n'
    f"{ZSHENV_END}\n"
)
KICKSTART_BIN = "/System/Library/CoreServices/RemoteManagement/ARDAgent.app/Contents/Resources/kickstart"
SCREENSHARING_PLIST = "/System/Library/LaunchDaemons/com.apple.screensharing.plist"


def compute_ethernet_first_order(order_output: str) -> tuple[list[str], bool]:
    """Parse `networksetup -listnetworkserviceorder` and move enabled Ethernet before Wi-Fi.

    Returns (ordered_service_names, changed). Disabled services (`(*)`) stay in place relative
    to other services and are stripped of their marker so `networksetup -ordernetworkservices`
    accepts them cleanly.
    """
    entries: list[tuple[str, bool, bool, bool]] = []  # (name, enabled, is_eth, is_wifi)
    blocks = re.split(r"\n\s*\n", order_output.strip())
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        header_idx = next((i for i, line in enumerate(lines) if re.match(r"^\((?:\d+|\*)\)", line)), None)
        if header_idx is None:
            continue
        m = re.match(r"^\((\d+|\*)\)\s+(.+)$", lines[header_idx])
        if not m:
            continue
        enabled = m.group(1) != "*"
        name = m.group(2).strip()
        detail = lines[header_idx + 1] if header_idx + 1 < len(lines) else ""
        hw_m = re.search(r"Hardware Port:\s*([^,)]+)", detail)
        hw_port = hw_m.group(1).strip() if hw_m else name
        low_port = hw_port.lower()
        is_wifi = "wi-fi" in low_port or "wi-fi" in name.lower()
        is_eth = ("ethernet" in low_port or "lan" in low_port) and "bridge" not in low_port and not is_wifi
        entries.append((name, enabled, is_eth, is_wifi))

    if not entries:
        return [], False

    first_wifi = next((i for i, (_, en, _, is_w) in enumerate(entries) if en and is_w), None)
    eth_after_wifi = [
        i for i, (_, en, is_e, _) in enumerate(entries)
        if en and is_e and first_wifi is not None and i > first_wifi
    ]
    if first_wifi is None or not eth_after_wifi:
        return [name for name, *_ in entries], False

    moved = [entries[i] for i in eth_after_wifi]
    remaining = [entry for i, entry in enumerate(entries) if i not in set(eth_after_wifi)]
    insert_at = next(i for i, (_, en, _, is_w) in enumerate(remaining) if en and is_w)
    reordered = remaining[:insert_at] + moved + remaining[insert_at:]
    return [name for name, *_ in reordered], True


def bootstrap_zshenv_homebrew(
    home: Path | None = None,
    *,
    dry_run: bool = False,
    has_homebrew: bool | None = None,
) -> str:
    """Add a reversible delimited `/opt/homebrew/bin` PATH block to `~/.zshenv`."""
    home_dir = home or Path.home()
    brew_present = Path("/opt/homebrew/bin/brew").is_file() if has_homebrew is None else has_homebrew
    if not brew_present:
        return "skipped (/opt/homebrew/bin/brew not found)"

    zshenv = home_dir / ".zshenv"
    existing = zshenv.read_text(encoding="utf-8", errors="ignore") if zshenv.is_file() else ""
    if "/opt/homebrew/bin" in existing:
        return f"already configured ({zshenv})"

    if dry_run:
        print(f"  [dry-run] append Homebrew PATH block to {zshenv}")
        return f"dry-run ({zshenv})"

    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    zshenv.write_text(existing + prefix + ZSHENV_BLOCK, encoding="utf-8")
    return f"added Homebrew PATH block to {zshenv}"


def remove_zshenv_homebrew_block(home: Path | None = None, *, dry_run: bool = False) -> bool:
    """Remove only the delimited `macos-agent-server` block from `~/.zshenv` if present."""
    zshenv = (home or Path.home()) / ".zshenv"
    if not zshenv.is_file():
        return False
    text = zshenv.read_text(encoding="utf-8", errors="ignore")
    pattern = re.compile(
        rf"(?:\n)?{re.escape(ZSHENV_START)}\n.*?{re.escape(ZSHENV_END)}\n?",
        re.DOTALL,
    )
    if not pattern.search(text):
        return False
    if dry_run:
        print(f"  [dry-run] remove macos-agent-server PATH block from {zshenv}")
        return True
    cleaned = pattern.sub("\n", text).lstrip("\n")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    zshenv.write_text(cleaned, encoding="utf-8")
    return True


def bootstrap_screen_sharing(*, dry_run: bool = False) -> str:
    """Enable Apple Screen Sharing while disabling ARD and legacy 8-char DES VNC."""
    print("  Trade-off: Screen Sharing opens TCP 5900 (SRP account auth) on LAN until `pf` is enabled.")
    if Path(KICKSTART_BIN).is_file() or dry_run:
        run_cmd(
            [KICKSTART_BIN, "-deactivate", "-configure", "-access", "-off"],
            sudo=True, dry_run=dry_run, check=not dry_run,
        )
    run_cmd(
        [
            "/usr/bin/defaults", "write",
            "/Library/Preferences/com.apple.RemoteManagement",
            "VNCLegacyConnectionsEnabled", "-bool", "false",
        ],
        sudo=True,
        dry_run=dry_run,
        check=not dry_run,
    )
    run_cmd(["/bin/rm", "-f", "/Library/Preferences/com.apple.VNCSettings.txt"], sudo=True, dry_run=dry_run)
    run_cmd(["/bin/launchctl", "enable", "system/com.apple.screensharing"], sudo=True, dry_run=dry_run, check=not dry_run)
    if dry_run:
        run_cmd(["/bin/launchctl", "bootstrap", "system", SCREENSHARING_PLIST], sudo=True, dry_run=True)
        return "dry-run (ARD/legacy VNC off, Screen Sharing on)"
    rc_loaded, _ = cmd_out(["/bin/launchctl", "print", "system/com.apple.screensharing"])
    if rc_loaded != 0:
        run_cmd(
            ["/bin/launchctl", "bootstrap", "system", SCREENSHARING_PLIST],
            sudo=True,
            dry_run=False,
            check=True,
        )
    return "enabled Screen Sharing; disabled ARD and legacy VNC"


def bootstrap_ethernet_first(*, dry_run: bool = False) -> str:
    """Move enabled Ethernet service(s) ahead of Wi-Fi in macOS network service order."""
    if dry_run and (sys.platform != "darwin" or not Path("/usr/sbin/networksetup").is_file()):
        print("  [dry-run] sudo /usr/sbin/networksetup -ordernetworkservices <Ethernet before Wi-Fi>")
        return "dry-run (networksetup unavailable on this host)"
    rc, out = cmd_out(["/usr/sbin/networksetup", "-listnetworkserviceorder"])
    if rc != 0:
        raise RuntimeError(f"networksetup -listnetworkserviceorder failed: {out}")
    ordered, changed = compute_ethernet_first_order(out)
    if not changed:
        return "already ordered (Ethernet ahead of Wi-Fi or no Wi-Fi/Ethernet pair)"
    run_cmd(["/usr/sbin/networksetup", "-ordernetworkservices", *ordered], sudo=True, dry_run=dry_run, check=not dry_run)
    return f"reordered services: {', '.join(ordered)}"


def _require_tty(action_label: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise RuntimeError(
            f"{action_label} requires an interactive terminal (TTY) so Apple's tool can prompt securely for your password. "
            "Run this command directly in an interactive terminal or `ssh -t` session."
        )


def _run_interactive(args: list[str], *, sudo: bool, dry_run: bool) -> None:
    cmd = (["sudo"] + args) if (sudo and os.geteuid() != 0) else list(args)
    if dry_run:
        print(f"  [dry-run] {' '.join(cmd)}")
        return
    res = subprocess.run(cmd)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed (rc={res.returncode}): {' '.join(cmd)}")


def bootstrap_disable_filevault(*, dry_run: bool = False) -> str:
    """Interactively disable FileVault via Apple's `fdesetup disable`."""
    print(
        "  Security trade-off: disabling FileVault leaves the internal disk unencrypted at rest. "
        "Only disable on a physically secured host."
    )
    if not dry_run:
        rc_fv, fv_out = cmd_out(["/usr/bin/fdesetup", "status"])
        if rc_fv == 0 and "FileVault is Off" in fv_out:
            return "already off"
        _require_tty("--disable-filevault")
    _run_interactive(["/usr/bin/fdesetup", "disable"], sudo=True, dry_run=dry_run)
    return "FileVault decryption initiated (reboot after completion before enabling --auto-login)" if not dry_run else "dry-run"


def bootstrap_auto_login(username: str | None = None, *, dry_run: bool = False) -> str:
    """Interactively enable macOS Automatic Login via `sysadminctl -autologin set`."""
    target_user = username or getpass.getuser()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", target_user):
        raise ValueError(f"Invalid username for --auto-login: {target_user!r}")
    print(
        f"  Security trade-off: Automatic Login ({target_user}) unlocks the console desktop on boot. "
        "Only enable on a physically secured host."
    )
    if not dry_run:
        rc_fv, fv_out = cmd_out(["/usr/bin/fdesetup", "status"])
        if rc_fv == 0 and "FileVault is On" in fv_out:
            raise RuntimeError(
                "Refusing --auto-login while FileVault is ON (macOS requires FileVault off for Automatic Login). "
                "Disable FileVault first or keep FileVault ON with macOS 26+ pre-boot SSH unlock."
            )
        _require_tty("--auto-login")
    _run_interactive(
        ["/usr/sbin/sysadminctl", "-autologin", "set", "-userName", target_user, "-password", "-"],
        sudo=True,
        dry_run=dry_run,
    )
    if not dry_run:
        # sysadminctl can return exit code 0 even when authentication or options fail; verify actual state.
        rc_al, al_out = cmd_out(["/usr/bin/defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"])
        if rc_al != 0 or al_out.strip() != target_user:
            raise RuntimeError(
                f"Automatic Login did not take effect for {target_user!r} (autoLoginUser={al_out.strip() or 'unset'}). "
                "Verify password and FileVault status, or set it in System Settings -> Users & Groups."
            )
    return f"automatic login enabled for {target_user}" if not dry_run else f"dry-run ({target_user})"


def bootstrap_disable_screen_lock(*, dry_run: bool = False) -> str:
    """Interactively disable screen lock on wake/screensaver via `sysadminctl -screenLock off`."""
    print(
        "  Security trade-off: disabling Screen Lock leaves the desktop unlocked if someone has physical console access."
    )
    if not dry_run:
        _require_tty("--disable-screen-lock")
    _run_interactive(["/usr/sbin/sysadminctl", "-screenLock", "off", "-password", "-"], sudo=False, dry_run=dry_run)
    if not dry_run:
        rc_sl, sl_out = cmd_out(["/usr/sbin/sysadminctl", "-screenLock", "status"])
        if rc_sl != 0 or parse_screen_lock_status(sl_out) is not False:
            raise RuntimeError(
                f"Screen Lock did not turn off (status: {sl_out or f'rc={rc_sl}'}). "
                "Verify your account password and retry."
            )
    return "screen lock disabled" if not dry_run else "dry-run"
