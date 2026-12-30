"""Module catalog, selection, apply handlers, and uninstall orchestration."""
from __future__ import annotations

import getpass
import ipaddress
import os
import plistlib
import select
import shlex
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backup import restore_backup
from .bootstrap import remove_zshenv_homebrew_block
from .config import validate_label_prefix
from .plists import (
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
    GIT_SETTINGS,
    PMSET_CORE_KEYS,
    PMSET_SETTINGS,
    SCRIPTS_DIR,
    SOFTWARE_UPDATE_KEYS,
    SOFTWARE_UPDATE_PLIST,
    UI_DEFAULTS,
    bootstrap_agent,
    bootstrap_daemon,
    cmd_out as _out,
    has_battery,
    install_file,
    run_cmd,
    tmux_sessions_active,
)


PF_ROLLBACK_SECONDS = 60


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
        "Disable Spotlight indexing on every volume, now and at boot",
        "Stops mds_stores from burning CPU/I/O indexing millions of ephemeral worktree files. Repeated at boot "
        "to cover new volumes and macOS updates that turn indexing back on.",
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
        "Docker data or files Git does not ignore). Always run `preview` before enabling.",
    ),
    ModuleMeta(
        "reaper",
        False,
        True,
        True,
        "Opt-in: idle AI coding CLI reaper (+ optional GUI app/window cleanup)",
        "Stops genuinely idle AI coding CLIs using the most recent signal across session logs, TTY, and CPU "
        "time; never kills tmux or a session running a tool. GUI cleanup is empty/opt-in by default.",
    ),
    ModuleMeta(
        "pf",
        True,
        True,
        False,
        "Opt-in: block LAN SSH/VNC via Apple PF anchor without touching /etc/pf.conf",
        "Blocks direct LAN port 22/5900 access while keeping Tailscale (utun*) and optional rescue_lan_ip open. "
        "Requires verified Tailscale or rescue_lan_ip and rolls back unless you confirm from a new connection.",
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
MAINTENANCE_MODULES = ("fseventsd", "tidy", "reaper")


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


# ---------------------------------------------------------------------------
# Apply handlers
# ---------------------------------------------------------------------------

def apply_power(_cfg: dict[str, Any], dry_run: bool) -> None:
    # On a laptop, change the AC profile only, so it still sleeps on battery.
    profile = "-c" if has_battery() else "-a"
    batch = ["/usr/bin/pmset", profile, *(x for k, v in PMSET_SETTINGS.items() for x in (k, str(v)))]
    if run_cmd(batch, sudo=True, dry_run=dry_run).returncode != 0:
        # One key the hardware lacks rejects the whole batch, so retry key by key.
        for k, v in PMSET_SETTINGS.items():
            res = run_cmd(["/usr/bin/pmset", profile, k, str(v)], sudo=True)
            if res.returncode == 0:
                continue
            if k in PMSET_CORE_KEYS:
                raise RuntimeError(f"pmset failed for required key {k}={v}: {(res.stderr or res.stdout).strip()}")
            print(f"  WARNING: pmset key {k}={v} not supported on this hardware; skipping.")
    run_cmd(["/usr/sbin/systemsetup", "-setrestartfreeze", "on"], sudo=True, dry_run=dry_run)
    for key, val in SOFTWARE_UPDATE_KEYS.items():
        run_cmd(
            ["/usr/bin/defaults", "write", SOFTWARE_UPDATE_PLIST, key, "-bool", "true" if val else "false"],
            sudo=True, dry_run=dry_run, check=not dry_run,
        )


def apply_sysctl(cfg: dict[str, Any], dry_run: bool) -> None:
    plist = build_sysctl_plist(cfg)
    dest = Path("/Library/LaunchDaemons") / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), dest, mode=0o644, sudo=True, dry_run=dry_run)
    # RunAtLoad applies the limits now and at every boot.
    bootstrap_daemon(dest, plist["Label"], dry_run=dry_run)


def apply_spotlight(cfg: dict[str, Any], dry_run: bool) -> None:
    plist = build_headless_boot_plist(cfg)
    dest = Path("/Library/LaunchDaemons") / f"{plist['Label']}.plist"
    install_file(plistlib.dumps(plist), dest, mode=0o644, sudo=True, dry_run=dry_run)
    bootstrap_daemon(dest, plist["Label"], dry_run=dry_run)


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


def _pf_rollback_script(plist_dest: Path, label: str, anchor: str, anchor_file: Path) -> str:
    """Shell commands that return to the previous anchor, or remove everything when there was none."""
    rules, previous, daemon = (shlex.quote(str(p)) for p in (anchor_file, f"{anchor_file}.prev", plist_dest))
    return (
        f"if [ -e {previous} ]; then mv -f {previous} {rules}; /sbin/pfctl -a {anchor} -f {rules}; "
        f"else /sbin/pfctl -a {anchor} -F all; /bin/launchctl bootout system/{label}; rm -f {daemon} {rules}; fi"
    )


def _confirm_within(seconds: int) -> bool:
    print(
        f"  PF rules loaded. Open a NEW connection to this Mac, then press ENTER here within {seconds}s to keep them. "
        "Otherwise they are removed automatically, even if this terminal closes.",
        flush=True,
    )
    ready, _, _ = select.select([sys.stdin], [], [], seconds)
    # EOF (Ctrl-D, closed terminal) reads as "" and must not confirm.
    return bool(ready) and sys.stdin.readline() != ""


def apply_pf(cfg: dict[str, Any], dry_run: bool, *, rollback_seconds: int = PF_ROLLBACK_SECONDS) -> None:
    from .inspect import _detect_tailscale, is_valid_rescue_lan_ip

    prefix = validate_label_prefix(cfg["label_prefix"])
    if not dry_run:
        rescue = cfg["pf"]["rescue_lan_ip"].strip()
        client = os.environ.get("SSH_CLIENT", "").split(" ")[0]
        if is_valid_rescue_lan_ip(client) and not (
            rescue and ipaddress.ip_address(client) in ipaddress.ip_network(rescue, strict=False)
        ):
            raise RuntimeError(
                f"Refusing to enable PF LAN blocking: this SSH session comes from the LAN ({client}) and would be cut. "
                "Reconnect through Tailscale, or set pf.rescue_lan_ip to that address."
            )
        if not rescue and not _detect_tailscale()["active"]:
            raise RuntimeError(
                "Refusing to enable PF LAN blocking: Tailscale is not active and pf.rescue_lan_ip is empty. "
                "Set pf.rescue_lan_ip or connect Tailscale first."
            )
        if rollback_seconds > 0 and not sys.stdin.isatty():
            raise RuntimeError(
                "PF confirmation needs an interactive terminal (`ssh -t`). "
                "Pass --pf-rollback-seconds 0 only if you have physical access to this Mac."
            )
    anchor, anchor_file = pf_anchor_name(prefix), Path("/etc/pf.anchors") / f"{prefix}.lan"
    plist = build_pf_plist(cfg, str(anchor_file))
    plist_dest = Path("/Library/LaunchDaemons") / f"{plist['Label']}.plist"
    rules = render_pf_anchor(cfg).encode("utf-8")
    rollback = _pf_rollback_script(plist_dest, plist["Label"], anchor, anchor_file)

    def as_root(*cmd: str) -> None:
        run_cmd(list(cmd), sudo=True, dry_run=dry_run, check=not dry_run)

    with tempfile.NamedTemporaryFile() as candidate:
        candidate.write(rules)
        candidate.flush()
        as_root("/sbin/pfctl", "-nf", candidate.name)
    # `pending` exists while a change waits for its confirmation or rollback. It names that change, so the
    # watchdog of an earlier one cannot act on it, and a reboot clears it along with the watchdog.
    previous, pending, token = f"{anchor_file}.prev", f"/var/run/{prefix}-pf.pending", uuid.uuid4().hex
    claim = run_cmd(["/bin/sh", "-c", f"set -C; echo {token} > {pending}"], sudo=True, dry_run=dry_run)
    if claim.returncode != 0:
        raise RuntimeError(
            f"Another PF change is waiting for its confirmation or rollback ({pending}). Retry in a minute. "
            f"{claim.stderr.strip()}"
        )
    try:
        as_root("rm", "-f", previous)
        if anchor_file.exists():
            as_root("cp", "-p", str(anchor_file), previous)
        if rollback_seconds > 0:
            # A detached root process owns the rollback, so losing this terminal or its sudo ticket cannot lock you out.
            watchdog = (
                f'sleep {rollback_seconds + 3}; if [ "$(cat {pending})" = {token} ]; then {rollback}; rm -f {pending}; fi'
            )
            as_root("/bin/sh", "-c", f"nohup /bin/sh -c {shlex.quote(watchdog)} </dev/null >/dev/null 2>&1 &")
    except RuntimeError:
        run_cmd(["rm", "-f", pending], sudo=True)
        raise
    try:
        install_file(rules, anchor_file, mode=0o644, sudo=True, dry_run=dry_run)
        install_file(plistlib.dumps(plist), plist_dest, mode=0o644, sudo=True, dry_run=dry_run)
        bootstrap_daemon(plist_dest, plist["Label"], dry_run=dry_run)
    except RuntimeError:
        run_cmd(["/bin/sh", "-c", f"{rollback}; rm -f {pending}"], sudo=True)
        raise
    if not dry_run and rollback_seconds > 0:
        if not _confirm_within(rollback_seconds):
            raise RuntimeError("Not confirmed in time: the previous PF state comes back within a few seconds.")
        print("  PF rules confirmed.")
    as_root("rm", "-f", pending, previous)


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
        if rc_loaded == 0 and tmux_sessions_active(tmux_path) is not False:
            print(
                f"  Updated {plist_dest} without restarting {domain_target} because tmux sessions may be live. "
                f"New settings take effect after reboot or manual `launchctl kickstart -k {domain_target}`."
            )
            return
    bootstrap_agent(plist_dest, plist["Label"], dry_run=dry_run)


APPLY_HANDLERS = {
    "power": apply_power,
    "sysctl": apply_sysctl,
    "spotlight": apply_spotlight,
    "ui": apply_ui,
    "fseventsd": apply_fseventsd,
    "git": apply_git,
    "tidy": apply_tidy,
    "reaper": apply_reaper,
    "pf": apply_pf,
    "ssh": apply_ssh,
    "tmux": apply_tmux,
}


def _unload(domain: str, label: str, *, sudo: bool, dry_run: bool) -> str | None:
    """Boot a service out and return an error message if it is still loaded afterwards."""
    target = f"{domain}/{label}"
    if not dry_run and _out(["/bin/launchctl", "print", target])[0] != 0:
        return None
    res = run_cmd(["/bin/launchctl", "bootout", target], sudo=sudo, dry_run=dry_run)
    if dry_run:
        return None
    for _ in range(20):  # bootout returns before launchd has finished stopping the job.
        if _out(["/bin/launchctl", "print", target])[0] != 0:
            return None
        time.sleep(0.25)
    return f"{target} is still loaded: {(res.stderr or res.stdout).strip()}"


def uninstall_all(cfg: dict[str, Any], *, dry_run: bool, restore: bool = False) -> list[str]:
    """Remove everything `apply` installed and return the list of errors."""
    prefix = validate_label_prefix(cfg["label_prefix"])
    home = Path.home()
    errors: list[str] = []

    def remove_file(path: Path, *, sudo: bool) -> None:
        if path.exists() or path.is_symlink():
            res = run_cmd(["rm", "-f", str(path)], sudo=sudo, dry_run=dry_run)
            if res.returncode != 0:
                errors.append(f"failed to remove {path}: {(res.stderr or res.stdout).strip()}")

    def unload(domain: str, label: str, plist_dir: Path, *, sudo: bool) -> None:
        plist = plist_dir / f"{label}.plist"
        if dry_run and not plist.exists():
            return
        error = _unload(domain, label, sudo=sudo, dry_run=dry_run)
        if error:
            errors.append(error)
        remove_file(plist, sudo=sudo)

    for name in ("sysctl", "headless-boot", "fseventsd-recycle", "pf"):
        unload("system", f"{prefix}.{name}", Path("/Library/LaunchDaemons"), sudo=True)

    gui, agents_dir = f"gui/{os.getuid()}", home / "Library/LaunchAgents"
    for name in ("agent-tidy", "agent-reaper"):
        unload(gui, f"{prefix}.{name}", agents_dir, sudo=False)
    tmux_label = f"{prefix}.tmux"
    if not dry_run and _out(["/bin/launchctl", "print", f"{gui}/{tmux_label}"])[0] == 0 and tmux_sessions_active() is not False:
        print(
            f"  Kept {tmux_label} running because tmux sessions may be live; it will not start again after a reboot. "
            f"To stop it now: launchctl bootout {gui}/{tmux_label}"
        )
        remove_file(agents_dir / f"{tmux_label}.plist", sudo=False)
    else:
        unload(gui, tmux_label, agents_dir, sudo=False)

    anchor_file = Path("/etc/pf.anchors") / f"{prefix}.lan"
    if anchor_file.exists():
        res = run_cmd(["/sbin/pfctl", "-a", pf_anchor_name(prefix), "-F", "all"], sudo=True, dry_run=dry_run)
        if res.returncode == 0:
            remove_file(anchor_file, sudo=True)
        else:  # Keep the file, so the next uninstall tries the flush again.
            errors.append(f"failed to flush PF rules: {(res.stderr or res.stdout).strip()}")
    remove_file(Path(f"{anchor_file}.prev"), sudo=True)
    remove_file(Path(f"/var/run/{prefix}-pf.pending"), sudo=True)
    remove_file(Path("/etc/ssh/sshd_config.d") / f"050-{prefix}.conf", sudo=True)

    support_dir = root_support_dir(prefix)
    remove_file(support_dir / "fseventsd-recycle", sudo=True)
    if support_dir.is_dir():
        run_cmd(["rmdir", str(support_dir)], sudo=True, dry_run=dry_run)  # Fails safely if anything else is in it.
    for suffix in ("tidy", "reaper"):
        remove_file(home / ".local/bin" / f"{prefix}-{suffix}", sudo=False)
        remove_file(home / ".local/state" / f"macos-agent-server-{suffix}.json", sudo=False)
    remove_zshenv_homebrew_block(home, dry_run=dry_run)

    if restore:
        errors += restore_backup(cfg, dry_run=dry_run)
    return errors
