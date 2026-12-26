"""Read-only live audit handlers (`check` subcommand) for every hardening/maintenance module."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .config import validate_label_prefix
from .plists import pf_anchor_name
from .system import BLOAT_CHECK_AGENTS, GIT_SETTINGS, PMSET_SETTINGS, cmd_out


def _check_launchd_service(domain_target: str) -> tuple[bool, str]:
    rc, out = cmd_out(["/bin/launchctl", "print", domain_target])
    if rc != 0:
        return False, f"not loaded ({domain_target})"
    m = re.search(r"last exit code\s*=\s*(\d+)", out)
    if m and m.group(1) != "0":
        return False, f"loaded but last exit code={m.group(1)} ({domain_target})"
    return True, f"loaded ok ({domain_target})"


def check_power(_cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []
    rc, out = cmd_out(["/usr/bin/pmset", "-g"])
    kv: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            kv[parts[0]] = parts[1]
    for key in ("sleep", "disksleep", "displaysleep", "powernap"):
        expected = str(PMSET_SETTINGS[key])
        actual = kv.get(key, "missing")
        results.append((f"pmset.{key}", rc == 0 and actual == expected, f"actual={actual} expected={expected}"))
    for key in ("womp", "autorestart"):
        expected = str(PMSET_SETTINGS[key])
        if key in kv:
            actual = kv[key]
            results.append((f"pmset.{key}", rc == 0 and actual == expected, f"actual={actual} expected={expected}"))
        else:
            results.append((f"pmset.{key}", rc == 0, "not exposed on this hardware"))
    rc, sw = cmd_out([
        "/usr/bin/defaults", "read",
        "/Library/Preferences/com.apple.SoftwareUpdate",
        "AutomaticallyInstallMacOSUpdates",
    ])
    results.append(("softwareupdate.auto_macos", rc == 0 and sw.strip() in ("0", "false"), f"actual={sw.strip() or 'unset'}"))
    return results


def check_sysctl(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    sc = cfg["sysctl"]
    results: list[tuple[str, bool, str]] = []
    for name, key in (
        ("kern.ipc.somaxconn", "somaxconn"),
        ("kern.maxfiles", "maxfiles"),
        ("kern.maxfilesperproc", "maxfilesperproc"),
    ):
        rc, out = cmd_out(["/usr/sbin/sysctl", "-n", name])
        val = int(out.strip()) if rc == 0 and out.strip().isdigit() else -1
        target = int(sc[key])
        results.append((f"sysctl.{name}", val >= target, f"actual={val} target>={target}"))
    rc_l, out_l = cmd_out(["/bin/launchctl", "limit", "maxfiles"])
    soft = int(out_l.split()[1]) if rc_l == 0 and len(out_l.split()) >= 2 and out_l.split()[1].isdigit() else -1
    target_soft = int(sc["launchd_maxfiles_soft"])
    results.append(("launchctl.limit.maxfiles", soft >= target_soft, f"soft={soft} target>={target_soft}"))
    return results


def check_spotlight(_cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    rc, out = cmd_out(["/usr/bin/mdutil", "-s", "/System/Volumes/Data"])
    ok = rc == 0 and "Indexing disabled" in out
    return [("spotlight.data_volume", ok, out.splitlines()[-1].strip() if out else "no output")]


def check_bloat(_cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    uid = os.getuid()
    rc, out = cmd_out(["/bin/launchctl", "print-disabled", f"gui/{uid}"])
    results: list[tuple[str, bool, str]] = []
    for agent in BLOAT_CHECK_AGENTS:
        pat = re.compile(rf'"{re.escape(agent)}"\s*=>\s*(disabled|true)')
        ok = rc == 0 and bool(pat.search(out))
        results.append((f"bloat.{agent}", ok, "disabled" if ok else "not disabled"))
    return results


def check_ui(_cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    checks = [
        ("NSGlobalDomain", "NSAutomaticWindowAnimationsEnabled", ("0", "false"), False),
        ("com.apple.desktopservices", "DSDontWriteNetworkStores", ("1", "true"), False),
        ("com.apple.CrashReporter", "DialogType", ("none",), False),
        ("com.apple.screensaver", "idleTime", ("0",), True),
    ]
    results: list[tuple[str, bool, str]] = []
    for domain, key, expected, cur_host in checks:
        cmd = ["/usr/bin/defaults"] + (["-currentHost"] if cur_host else []) + ["read", domain, key]
        rc, out = cmd_out(cmd)
        val = out.strip().lower()
        results.append((f"ui.{key}", rc == 0 and val in expected, f"actual={val or 'unset'}"))
    return results


def check_fseventsd(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    ok, detail = _check_launchd_service(f"system/{prefix}.fseventsd-recycle")
    return [("fseventsd.daemon", ok, detail)]


def check_git(_cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []
    for key, expected in GIT_SETTINGS.items():
        rc, out = cmd_out(["git", "config", "--global", "--get", key])
        val = out.strip().lower()
        results.append((f"git.{key}", rc == 0 and val == expected, f"actual={val or 'unset'} expected={expected}"))
    return results


def check_tidy(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    ok, detail = _check_launchd_service(f"gui/{os.getuid()}/{prefix}.agent-tidy")
    return [("tidy.agent", ok, detail)]


def check_reaper(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    ok, detail = _check_launchd_service(f"gui/{os.getuid()}/{prefix}.agent-reaper")
    return [("reaper.agent", ok, detail)]


def check_pf(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    anchor = pf_anchor_name(prefix)
    anchor_file = Path("/etc/pf.anchors") / f"{prefix}.lan"
    ok_daemon, daemon_detail = _check_launchd_service(f"system/{prefix}.pf")
    results = [
        ("pf.anchor_file", anchor_file.exists(), str(anchor_file) if anchor_file.exists() else f"missing {anchor_file}"),
        ("pf.daemon", ok_daemon, daemon_detail),
    ]
    rc_rules, out_rules = cmd_out(["/usr/bin/sudo", "-n", "/sbin/pfctl", "-a", anchor, "-sr"])
    if rc_rules == 0:
        has_block = "block drop in" in out_rules
        results.append(("pf.loaded_rules", has_block, "active in kernel PF" if has_block else f"anchor {anchor} is empty/flushed"))
    else:
        results.append(("pf.loaded_rules", False, f"cannot inspect kernel rules without sudo -n (run: sudo pfctl -a {anchor} -sr)"))
    return results


def check_ssh(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    dropin = Path("/etc/ssh/sshd_config.d") / f"050-{prefix}.conf"
    file_ok = dropin.exists() and "PasswordAuthentication no" in dropin.read_text(errors="ignore")
    results = [("ssh.hardening_dropin", file_ok, str(dropin) if file_ok else f"missing {dropin}")]
    rc_t, out_t = cmd_out(["/usr/bin/sudo", "-n", "/usr/sbin/sshd", "-T"])
    if rc_t == 0:
        eff_ok = "passwordauthentication no" in out_t.lower() and "permitrootlogin no" in out_t.lower()
        results.append(("ssh.effective_config", eff_ok, "sshd -T confirms key-only, no root" if eff_ok else "sshd -T does not enforce passwordauthentication no + permitrootlogin no"))
    return results


def check_tmux(cfg: dict[str, Any]) -> list[tuple[str, bool, str]]:
    prefix = validate_label_prefix(cfg["label_prefix"])
    domain_target = f"gui/{os.getuid()}/{prefix}.tmux"
    rc, out = cmd_out(["/bin/launchctl", "print", domain_target])
    if rc != 0:
        return [("tmux.agent", False, f"not loaded ({domain_target})")]
    running = ("state = running" in out) or bool(re.search(r"\bpid\s*=\s*\d+", out))
    if not running:
        return [("tmux.agent", False, f"loaded but not running ({domain_target})")]
    return [("tmux.agent", True, f"running ({domain_target})")]


CHECK_HANDLERS = {
    "power": check_power,
    "sysctl": check_sysctl,
    "spotlight": check_spotlight,
    "bloat": check_bloat,
    "ui": check_ui,
    "fseventsd": check_fseventsd,
    "git": check_git,
    "tidy": check_tidy,
    "reaper": check_reaper,
    "pf": check_pf,
    "ssh": check_ssh,
    "tmux": check_tmux,
}
