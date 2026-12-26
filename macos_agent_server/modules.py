"""Module catalog, selection, apply handlers, and uninstall orchestration."""
from __future__ import annotations

import getpass
import os
import plistlib
import select
import shutil
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backup import backup_path, restore_baseline_backup, save_baseline_backup
from .bootstrap import remove_zshenv_homebrew_block
from .checks import CHECK_HANDLERS, check_tmux
from .config import validate_label_prefix
from .plists import (
    build_bloat_plist,
    build_fseventsd_plist,
    build_headless_boot_plist,
    build_pf_plist,
    build_reaper_plist,
    build_sysctl_plist,
    build_tidy_plist,
    build_tmux_plist,
    pf_anchor_name,
    render_pf_anchor,
    render_ssh_hardening,
    root_support_dir,
)
from .system import (
    BLOAT_AGENTS,
    GIT_SETTINGS,
    PMSET_CORE_KEYS,
    PMSET_SETTINGS,
    SCRIPTS_DIR,
    UI_DEFAULTS,
    bootstrap_agent,
    bootstrap_daemon,
    cmd_out as _out,
    cmd_out_with_env as _out_with_env,
    install_file,
    run_cmd,
    safe_print as _safe_print,
    tmux_has_active_sessions,
)


@dataclass(frozen=True)
class ModuleMeta:
    name: str
    sudo: bool
    opt_in: bool
    needs_gui_session: bool
    summary: str
    why: str


MODULES: tuple[ModuleMeta, ...] = (
    ModuleMeta(
        "power",
        True,
        False,
        False,
        "24/7 power management (pmset), auto-reboot on freeze/power loss, manual OS updates",
        "Prevents sleep/Power Nap from interrupting SSH sessions and background agents, auto-reboots after "
        "power loss or freezes, and disables unattended macOS upgrades while keeping XProtect/config data updates.",
    ),
    ModuleMeta(
        "sysctl",
        True,
        False,
        False,
        "Raise kern.ipc.somaxconn, kern.maxfiles, kern.maxfilesperproc, and launchd maxfiles",
        "Raises macOS socket backlog (default 128) and both kernel + launchd soft open-file limits "
        "(default 256) via RunAtLoad LaunchDaemons so parallel agents and servers avoid EMFILE.",
    ),
    ModuleMeta(
        "spotlight",
        True,
        False,
        False,
        "Disable Spotlight indexing and re-enforce on every boot",
        "Stops mds_stores from burning CPU/I/O indexing millions of ephemeral worktree files. Re-enforced "
        "at boot because recent macOS releases silently re-enable indexing on /System/Volumes/Data after reboot.",
    ),
    ModuleMeta(
        "ui",
        False,
        False,
        False,
        "Disable animations, crash dialogs, screensaver (-currentHost), and network/USB .DS_Store",
        "Makes GUI automation faster and deterministic, prevents CrashReporter popups and screensaver lockouts, "
        "and stops .DS_Store creation on network/USB mounts.",
    ),
    ModuleMeta(
        "git",
        False,
        False,
        False,
        "Configure global git settings for high-churn worktrees (no fsmonitor)",
        "Disables core.fsmonitor to avoid spawning one persistent fsmonitor--daemon per temporary worktree, "
        "while enabling untrackedcache and commitgraph to keep git status/log fast.",
    ),
    ModuleMeta(
        "bloat",
        False,
        True,
        True,
        "Opt-in: disable 24 Apple consumer/Photos/Siri/AI agents at every login",
        "Re-disables Photos, iCloud Photos, Siri, Screen Time, and Apple Intelligence background agents at login. "
        "Opt-in because it affects consumer Apple apps (Photos/Siri/Screen Time) if you use them on this Mac.",
    ),
    ModuleMeta(
        "fseventsd",
        True,
        True,
        False,
        "Opt-in: LaunchDaemon watchdog recycling fseventsd after 2 consecutive readings > 1 GiB",
        "Mitigates fseventsd memory leaks under heavy worktree churn by measuring physical footprint via "
        "/usr/bin/footprint every 15 min and recycling only after 2 consecutive readings above limit.",
    ),
    ModuleMeta(
        "tidy",
        False,
        True,
        True,
        "Opt-in: threshold-driven disk, git-ignored worktree artifact, cache, and log janitor",
        "Prevents silent disk exhaustion via 3 pressure tiers with strict non-deletion guards (never touches "
        "Docker containers/volumes or unignored files). Always run `preview` before enabling.",
    ),
    ModuleMeta(
        "reaper",
        False,
        True,
        True,
        "Opt-in: idle AI coding CLI reaper (+ optional GUI app/window cleanup)",
        "Stops genuinely idle AI coding CLIs using the most recent signal across session logs, TTY, and CPU "
        "time; never kills tmux or active children. GUI cleanup is empty/opt-in by default.",
    ),
    ModuleMeta(
        "pf",
        True,
        True,
        False,
        "Opt-in: block LAN SSH/VNC via Apple PF anchor without touching /etc/pf.conf",
        "Blocks direct LAN port 22/5900 access while keeping Tailscale (utun*) and optional rescue_lan_ip open. "
        "Requires verified Tailscale or rescue_lan_ip and supports timed automatic rollback.",
    ),
    ModuleMeta(
        "ssh",
        True,
        True,
        False,
        "Opt-in: key-only SSH drop-in (/etc/ssh/sshd_config.d/050-<prefix>.conf)",
        "Disables password SSH logins and root SSH login while restricting AllowUsers. Verifies non-empty "
        "~/.ssh/authorized_keys and runs `sshd -t` before completing.",
    ),
    ModuleMeta(
        "tmux",
        False,
        True,
        True,
        "Opt-in: LaunchAgent keeping the default tmux server outside agent session trees",
        "Runs `tmux -D` under launchd with ProcessType=Interactive and raised SoftResourceLimits.NumberOfFiles "
        "so closing an AI agent session (T3 Code, Conductor, SSH) never kills shared tmux panes.",
    ),
)
MODULE_MAP = {m.name: m for m in MODULES}
MAINTENANCE_MODULES = ("bloat", "fseventsd", "tidy", "reaper")


def select_modules(
    only: str | None,
    skip: str | None,
    *,
    include_maintenance: bool = False,
    include_pf: bool = False,
    include_ssh: bool = False,
    include_tmux: bool = False,
) -> list[str]:
    if only:
        chosen = [m.strip() for m in only.split(",") if m.strip()]
        unknown = [m for m in chosen if m not in MODULE_MAP]
        if unknown:
            raise ValueError(f"Unknown module(s): {', '.join(unknown)}")
    else:
        chosen = [m.name for m in MODULES if not m.opt_in]
        if include_maintenance:
            chosen.extend(MAINTENANCE_MODULES)
        if include_pf:
            chosen.append("pf")
        if include_ssh:
            chosen.append("ssh")
        if include_tmux:
            chosen.append("tmux")
    if skip:
        excluded = {m.strip() for m in skip.split(",") if m.strip()}
        unknown = [m for m in excluded if m not in MODULE_MAP]
        if unknown:
            raise ValueError(f"Unknown module(s) in --skip: {', '.join(unknown)}")
        chosen = [m for m in chosen if m not in excluded]
    return list(dict.fromkeys(chosen))


def preflight_apply(selected: list[str], *, dry_run: bool) -> None:
    if dry_run:
        return
    if os.geteuid() == 0:
        raise RuntimeError(
            "Do not run macos-agent-server with sudo. Run as your normal user; sudo is invoked only for root actions."
        )
    if any(MODULE_MAP[m].needs_gui_session for m in selected):
        rc, _ = _out(["/bin/launchctl", "print", f"gui/{os.getuid()}"])
        if rc != 0:
            raise RuntimeError(
                f"User LaunchAgent modules ({', '.join(m for m in selected if MODULE_MAP[m].needs_gui_session)}) "
                f"require an active gui/{os.getuid()} console session. Log in to the macOS GUI first or skip them."
            )


def _tmux_has_active_sessions(tmux_bin: str | None = None) -> bool:
    return tmux_has_active_sessions(tmux_bin, out_env_fn=_out_with_env)


# ---------------------------------------------------------------------------
# Apply handlers
# ---------------------------------------------------------------------------

def apply_power(_cfg: dict[str, Any], dry_run: bool) -> None:
    pm_args = ["/usr/bin/pmset", "-a"]
    for k, v in PMSET_SETTINGS.items():
        pm_args += [k, str(v)]
    if dry_run:
        run_cmd(pm_args, sudo=True, dry_run=True)
    else:
        res = run_cmd(pm_args, sudo=True, dry_run=False, check=False)
        if res.returncode != 0:
            # Fall back to per-key pmset so one unsupported hardware key never aborts core power settings.
            for k, v in PMSET_SETTINGS.items():
                r_key = run_cmd(["/usr/bin/pmset", "-a", k, str(v)], sudo=True, dry_run=False, check=False)
                if r_key.returncode != 0:
                    if k in PMSET_CORE_KEYS:
                        raise RuntimeError(f"pmset failed for required key {k}={v}: {(r_key.stderr or r_key.stdout).strip()}")
                    print(f"  WARNING: pmset key {k}={v} not supported on this hardware; skipping.")
    run_cmd(["/usr/sbin/systemsetup", "-setrestartpowerfailure", "on"], sudo=True, dry_run=dry_run)
    run_cmd(["/usr/sbin/systemsetup", "-setrestartfreeze", "on"], sudo=True, dry_run=dry_run)
    sw_plist = "/Library/Preferences/com.apple.SoftwareUpdate"
    for key, val in (
        ("AutomaticDownload", "false"),
        ("AutomaticallyInstallMacOSUpdates", "false"),
        ("CriticalUpdateInstall", "true"),
        ("ConfigDataInstall", "true"),
    ):
        run_cmd(["/usr/bin/defaults", "write", sw_plist, key, "-bool", val], sudo=True, dry_run=dry_run, check=not dry_run)


def apply_sysctl(cfg: dict[str, Any], dry_run: bool) -> None:
    prefix = validate_label_prefix(cfg["label_prefix"])
    sc = cfg["sysctl"]

    # Clean up legacy separate limit.maxfiles daemon so it cannot race with sysctl at boot.
    legacy_label = f"{prefix}.limit.maxfiles"
    legacy_dest = Path("/Library/LaunchDaemons") / f"{legacy_label}.plist"
    if not dry_run and legacy_dest.exists():
        run_cmd(["launchctl", "bootout", f"system/{legacy_label}"], sudo=True, dry_run=False)
        run_cmd(["rm", "-f", str(legacy_dest)], sudo=True, dry_run=False)

    sc_plist = build_sysctl_plist(cfg)
    sc_dest = Path("/Library/LaunchDaemons") / f"{sc_plist['Label']}.plist"
    install_file(plistlib.dumps(sc_plist), sc_dest, mode=0o644, sudo=True, dry_run=dry_run)
    bootstrap_daemon(sc_dest, sc_plist["Label"], dry_run=dry_run)

    # Apply immediately in deterministic order: launchctl limit first, then sysctl -w
    # (launchctl limit maxfiles overwrites kern.maxfilesperproc down to its soft limit).
    lim_cmd = ["/bin/launchctl", "limit", "maxfiles", str(int(sc["launchd_maxfiles_soft"])), str(int(sc["maxfiles"]))]
    sysctl_cmd = [
        "/usr/sbin/sysctl",
        "-w",
        f"kern.ipc.somaxconn={int(sc['somaxconn'])}",
        f"kern.maxfiles={int(sc['maxfiles'])}",
        f"kern.maxfilesperproc={int(sc['maxfilesperproc'])}",
    ]
    if dry_run:
        run_cmd(lim_cmd, sudo=True, dry_run=True)
        run_cmd(sysctl_cmd, sudo=True, dry_run=True)
    else:
        res = run_cmd(lim_cmd, sudo=True, dry_run=False, check=False)
        if res.returncode != 0:
            print(
                f"  WARNING: launchctl limit maxfiles was rejected by macOS/SIP "
                f"({(res.stderr or res.stdout).strip() or f'rc={res.returncode}'}). "
                f"Continuing with remaining modules; set SoftResourceLimits.NumberOfFiles per LaunchAgent if needed."
            )
        run_cmd(sysctl_cmd, sudo=True, dry_run=False, check=True)


def apply_spotlight(cfg: dict[str, Any], dry_run: bool) -> None:
    plist = build_headless_boot_plist(cfg)
    dest = Path("/Library/LaunchDaemons") / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), dest, mode=0o644, sudo=True, dry_run=dry_run)
    bootstrap_daemon(dest, plist["Label"], dry_run=dry_run)
    run_cmd(["/usr/bin/mdutil", "-a", "-i", "off"], sudo=True, dry_run=dry_run)
    run_cmd(["/usr/bin/mdutil", "-X", "/System/Volumes/Data"], sudo=True, dry_run=dry_run)


def apply_bloat(cfg: dict[str, Any], dry_run: bool) -> None:
    home = Path.home()
    prefix = validate_label_prefix(cfg["label_prefix"])
    script_dest = home / ".local/bin" / f"{prefix}-headless-harden"
    install_file((SCRIPTS_DIR / "headless-harden.sh").read_bytes(), script_dest, mode=0o755, sudo=False, dry_run=dry_run)
    plist = build_bloat_plist(cfg, str(script_dest))
    plist_dest = home / "Library/LaunchAgents" / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), plist_dest, mode=0o644, sudo=False, dry_run=dry_run)
    bootstrap_agent(plist_dest, plist["Label"], dry_run=dry_run)
    run_cmd([str(script_dest)], dry_run=dry_run)


def apply_ui(_cfg: dict[str, Any], dry_run: bool) -> None:
    for domain, key, typ, val, cur_host in UI_DEFAULTS:
        flag = f"-{typ}"
        raw_val = ("true" if val else "false") if typ == "bool" else str(val)
        cmd = ["/usr/bin/defaults"] + (["-currentHost"] if cur_host else []) + ["write", domain, key, flag, raw_val]
        run_cmd(cmd, dry_run=dry_run, check=not dry_run)


def apply_fseventsd(cfg: dict[str, Any], dry_run: bool) -> None:
    prefix = validate_label_prefix(cfg["label_prefix"])
    # Installed under root-only /Library/Application Support/<prefix> (never user-writable /usr/local/bin).
    script_dest = root_support_dir(prefix) / "fseventsd-recycle"
    install_file((SCRIPTS_DIR / "fseventsd-recycle.sh").read_bytes(), script_dest, mode=0o755, sudo=True, dry_run=dry_run)
    plist = build_fseventsd_plist(cfg, str(script_dest))
    plist_dest = Path("/Library/LaunchDaemons") / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), plist_dest, mode=0o644, sudo=True, dry_run=dry_run)
    bootstrap_daemon(plist_dest, plist["Label"], dry_run=dry_run)


def apply_git(_cfg: dict[str, Any], dry_run: bool) -> None:
    for key, val in GIT_SETTINGS.items():
        run_cmd(["git", "config", "--global", key, val], dry_run=dry_run, check=not dry_run)


def apply_tidy(cfg: dict[str, Any], dry_run: bool) -> None:
    home = Path.home()
    prefix = validate_label_prefix(cfg["label_prefix"])
    script_dest = home / ".local/bin" / f"{prefix}-tidy"
    install_file((SCRIPTS_DIR / "agent-tidy.py").read_bytes(), script_dest, mode=0o755, sudo=False, dry_run=dry_run)
    plist = build_tidy_plist(cfg, str(script_dest), home)
    plist_dest = home / "Library/LaunchAgents" / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), plist_dest, mode=0o644, sudo=False, dry_run=dry_run)
    bootstrap_agent(plist_dest, plist["Label"], dry_run=dry_run)


def apply_reaper(cfg: dict[str, Any], dry_run: bool) -> None:
    home = Path.home()
    prefix = validate_label_prefix(cfg["label_prefix"])
    script_dest = home / ".local/bin" / f"{prefix}-reaper"
    install_file((SCRIPTS_DIR / "agent-reaper.py").read_bytes(), script_dest, mode=0o755, sudo=False, dry_run=dry_run)
    plist = build_reaper_plist(cfg, str(script_dest), home)
    plist_dest = home / "Library/LaunchAgents" / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), plist_dest, mode=0o644, sudo=False, dry_run=dry_run)
    bootstrap_agent(plist_dest, plist["Label"], dry_run=dry_run)


def apply_pf(cfg: dict[str, Any], dry_run: bool, *, rollback_seconds: int = 0) -> None:
    from .inspect import _detect_tailscale

    prefix = validate_label_prefix(cfg["label_prefix"])
    rescue = str(cfg["pf"].get("rescue_lan_ip", "")).strip()
    if not dry_run and not rescue and not _detect_tailscale()["active"]:
        raise RuntimeError(
            "Refusing to enable PF LAN blocking: Tailscale is not active and pf.rescue_lan_ip is empty. "
            "Set pf.rescue_lan_ip or connect Tailscale first."
        )
    anchor_file = Path("/etc/pf.anchors") / f"{prefix}.lan"
    rules = render_pf_anchor(cfg).encode("utf-8")
    install_file(rules, anchor_file, mode=0o644, sudo=True, dry_run=dry_run)
    if not dry_run:
        run_cmd(["/sbin/pfctl", "-nf", str(anchor_file)], sudo=True, check=True)
    plist = build_pf_plist(cfg, str(anchor_file))
    plist_dest = Path("/Library/LaunchDaemons") / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), plist_dest, mode=0o644, sudo=True, dry_run=dry_run)

    if rollback_seconds <= 0 or dry_run:
        bootstrap_daemon(plist_dest, plist["Label"], dry_run=dry_run)
        return

    anchor = pf_anchor_name(prefix)
    prev_hup = signal.getsignal(signal.SIGHUP)
    hup_received = False

    def _on_hup(_signum: int, _frame: Any) -> None:
        nonlocal hup_received
        hup_received = True

    signal.signal(signal.SIGHUP, _on_hup)
    confirmed = False
    try:
        bootstrap_daemon(plist_dest, plist["Label"], dry_run=False)
        prompt_ok = True
        try:
            print(
                f"  PF rules loaded. Verify connectivity in another session, then press ENTER within "
                f"{int(rollback_seconds)}s to KEEP the rules (otherwise PF anchor and daemon will be rolled back)...",
                flush=True,
            )
        except OSError:
            prompt_ok = False
        if prompt_ok and not hup_received and sys.stdin.isatty():
            ready, _, _ = select.select([sys.stdin], [], [], int(rollback_seconds))
            if ready and not hup_received:
                line = sys.stdin.readline()
                # Only an actual newline (ENTER) confirms; EOF / Ctrl-D returns "" and must roll back.
                if line != "":
                    confirmed = True
    except (OSError, KeyboardInterrupt):
        confirmed = False
    finally:
        signal.signal(signal.SIGHUP, prev_hup)
    if not confirmed:
        # Execute rollback BEFORE writing to stdout — after SIGHUP/PTY close, print() raises OSError(EIO).
        rb_errors: list[str] = []
        for label_step, cmd in (
            ("pfctl flush", ["/sbin/pfctl", "-a", anchor, "-F", "all"]),
            ("launchctl bootout", ["launchctl", "bootout", f"system/{plist['Label']}"]),
            ("remove files", ["rm", "-f", str(plist_dest), str(anchor_file)]),
        ):
            res = run_cmd(cmd, sudo=True)
            if res.returncode != 0:
                rb_errors.append(f"{label_step}: {(res.stderr or res.stdout).strip() or f'rc={res.returncode}'}")
        if rb_errors:
            _safe_print(f"  PF rollback encountered errors: {'; '.join(rb_errors)}")
            raise RuntimeError(
                "PF confirmation timed out AND automatic rollback had errors "
                f"({'; '.join(rb_errors)}). Manually run: sudo pfctl -a {anchor} -F all"
            )
        _safe_print("  No confirmation received — PF anchor and LaunchDaemon rolled back cleanly.")
        raise RuntimeError("PF rules rolled back because connectivity was not confirmed in time.")
    _safe_print("  PF rules confirmed and kept active.")


def apply_ssh(cfg: dict[str, Any], dry_run: bool) -> None:
    from .inspect import count_valid_ssh_keys

    current_user = getpass.getuser()
    allow_users = [str(u).strip() for u in cfg.get("ssh", {}).get("allow_users", []) if str(u).strip()]
    if allow_users and current_user not in allow_users:
        raise ValueError(
            f"Refusing SSH hardening: ssh.allow_users ({', '.join(allow_users)}) does not include "
            f"the current user ({current_user!r}), which would lock you out."
        )

    home_dir = Path.home()
    ssh_dir = home_dir / ".ssh"
    auth_keys = ssh_dir / "authorized_keys"
    if not dry_run:
        key_count = count_valid_ssh_keys(auth_keys.read_text(errors="ignore")) if auth_keys.is_file() else 0
        if key_count == 0:
            raise RuntimeError(
                f"Refusing to disable SSH password logins: {auth_keys} has no valid OpenSSH public keys "
                "(verified with ssh-keygen -lf). Install a valid SSH public key first and test key login."
            )
        for p, label in ((home_dir, "~"), (ssh_dir, "~/.ssh"), (auth_keys, "~/.ssh/authorized_keys")):
            mode = p.stat().st_mode & 0o777
            if mode & 0o022:
                raise RuntimeError(
                    f"Refusing SSH hardening: {label} is group/world-writable (mode {oct(mode)}). "
                    "OpenSSH StrictModes rejects keys under writable permissions. "
                    "Fix with `chmod go-w ~ && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys`."
                )

    prefix = validate_label_prefix(cfg["label_prefix"])
    dropin = Path("/etc/ssh/sshd_config.d") / f"050-{prefix}.conf"
    content = render_ssh_hardening(cfg, current_user=current_user).encode("utf-8")
    install_file(content, dropin, mode=0o644, sudo=True, dry_run=dry_run)
    if not dry_run:
        res = run_cmd(["/usr/sbin/sshd", "-t"], sudo=True)
        if res.returncode != 0:
            run_cmd(["rm", "-f", str(dropin)], sudo=True)
            raise RuntimeError(f"sshd -t failed; removed {dropin}:\n{res.stderr.strip()}")


def apply_tmux(cfg: dict[str, Any], dry_run: bool) -> None:
    tmux_path = shutil.which("tmux", path=f"{os.environ.get('PATH', '')}:/opt/homebrew/bin:/usr/local/bin")
    if not dry_run and not tmux_path:
        raise RuntimeError("tmux is not installed in PATH. Install tmux first (e.g. `brew install tmux`).")
    home = Path.home()
    plist = build_tmux_plist(cfg, home)
    plist_bytes = plistlib.dumps(plist)
    plist_dest = home / "Library/LaunchAgents" / f"{plist['Label']}.plist"
    domain_target = f"gui/{os.getuid()}/{plist['Label']}"

    if not dry_run:
        rc_loaded, _ = _out(["/bin/launchctl", "print", domain_target])
        if rc_loaded == 0 and plist_dest.is_file() and plist_dest.read_bytes() == plist_bytes:
            print("  tmux LaunchAgent is unchanged and already loaded; preserving live tmux sessions.")
            return

    install_file(plist_bytes, plist_dest, mode=0o644, sudo=False, dry_run=dry_run)
    if not dry_run:
        rc_loaded, _ = _out(["/bin/launchctl", "print", domain_target])
        if rc_loaded == 0 and _tmux_has_active_sessions(tmux_path):
            print(
                f"  Updated {plist_dest} without restarting {domain_target} because live tmux sessions are active. "
                f"New settings take effect after reboot or manual `launchctl kickstart -k {domain_target}`."
            )
            return
    bootstrap_agent(plist_dest, plist["Label"], dry_run=dry_run)


APPLY_HANDLERS = {
    "power": apply_power,
    "sysctl": apply_sysctl,
    "spotlight": apply_spotlight,
    "bloat": apply_bloat,
    "ui": apply_ui,
    "fseventsd": apply_fseventsd,
    "git": apply_git,
    "tidy": apply_tidy,
    "reaper": apply_reaper,
    "pf": apply_pf,
    "ssh": apply_ssh,
    "tmux": apply_tmux,
}


def uninstall_all(
    cfg: dict[str, Any],
    *,
    dry_run: bool,
    re_enable_spotlight: bool,
    restore_backup: bool = False,
) -> list[str]:
    """Remove installed LaunchDaemons, LaunchAgents, PF/SSH configs, and scripts. Returns list of errors."""
    prefix = validate_label_prefix(cfg["label_prefix"])
    uid = os.getuid()
    home = Path.home()
    errors: list[str] = []

    def checked_rm_file(path: Path, *, sudo: bool) -> None:
        if path.exists() or path.is_symlink() or dry_run:
            res = run_cmd(["rm", "-f", str(path)], sudo=sudo, dry_run=dry_run)
            if not dry_run and res.returncode != 0:
                errors.append(f"failed to remove {path}: {(res.stderr or res.stdout).strip()}")

    def checked_cmd(args: list[str], *, sudo: bool = False, label: str = "") -> None:
        res = run_cmd(args, sudo=sudo, dry_run=dry_run)
        if not dry_run and res.returncode != 0:
            desc = label or " ".join(args)
            errors.append(f"failed ({desc}): {(res.stderr or res.stdout).strip()}")

    daemons = (
        f"{prefix}.sysctl",
        f"{prefix}.limit.maxfiles",
        f"{prefix}.headless-boot",
        f"{prefix}.fseventsd-recycle",
        f"{prefix}.pf",
    )
    agents = (
        f"{prefix}.headless-harden",
        f"{prefix}.agent-tidy",
        f"{prefix}.agent-reaper",
        f"{prefix}.tmux",
    )
    for label in daemons:
        p = Path("/Library/LaunchDaemons") / f"{label}.plist"
        run_cmd(["launchctl", "bootout", f"system/{label}"], sudo=True, dry_run=dry_run)
        checked_rm_file(p, sudo=True)

    for label in agents:
        p = home / "Library/LaunchAgents" / f"{label}.plist"
        if label == f"{prefix}.tmux" and not dry_run and _tmux_has_active_sessions():
            rc_t, _ = _out(["/bin/launchctl", "print", f"gui/{uid}/{label}"])
            if rc_t == 0:
                print(
                    f"  Skipping `launchctl bootout gui/{uid}/{label}` because live tmux sessions are active. "
                    f"Removed plist only; run `launchctl bootout gui/{uid}/{label}` after closing your tmux sessions."
                )
                checked_rm_file(p, sudo=False)
                continue
        run_cmd(["launchctl", "bootout", f"gui/{uid}/{label}"], dry_run=dry_run)
        checked_rm_file(p, sudo=False)

    anchor_file = Path("/etc/pf.anchors") / f"{prefix}.lan"
    if anchor_file.exists() or dry_run:
        run_cmd(["/sbin/pfctl", "-a", pf_anchor_name(prefix), "-F", "all"], sudo=True, dry_run=dry_run)
        checked_rm_file(anchor_file, sudo=True)

    checked_rm_file(Path("/etc/ssh/sshd_config.d") / f"050-{prefix}.conf", sudo=True)

    # NEVER `rm -rf` a directory under /Library/Application Support: delete ONLY our installed script,
    # then attempt `rmdir` which safely fails if any unrelated file exists.
    support_dir = root_support_dir(prefix)
    checked_rm_file(support_dir / "fseventsd-recycle", sudo=True)
    if support_dir.is_dir() or dry_run:
        run_cmd(["rmdir", str(support_dir)], sudo=True, dry_run=dry_run)

    for suffix in ("headless-harden", "tidy", "reaper"):
        checked_rm_file(home / ".local/bin" / f"{prefix}-{suffix}", sudo=False)

    remove_zshenv_homebrew_block(home, dry_run=dry_run)

    if restore_backup:
        errors.extend(
            restore_baseline_backup(
                cfg,
                dry_run=dry_run,
                run_cmd_fn=run_cmd,
                out_fn=_out,
                backup_path_fn=backup_path,
            )
        )

    if re_enable_spotlight:
        checked_cmd(["/usr/bin/mdutil", "-a", "-i", "on"], sudo=True, label="mdutil -a -i on")

    return errors


__all__ = [
    "APPLY_HANDLERS",
    "BLOAT_AGENTS",
    "CHECK_HANDLERS",
    "MAINTENANCE_MODULES",
    "MODULE_MAP",
    "MODULES",
    "ModuleMeta",
    "SCRIPTS_DIR",
    "apply_pf",
    "apply_ssh",
    "apply_tmux",
    "backup_path",
    "check_tmux",
    "preflight_apply",
    "save_baseline_backup",
    "select_modules",
    "uninstall_all",
]
