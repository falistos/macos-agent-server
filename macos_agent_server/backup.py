"""Baseline settings backup and scoped restore for reversible uninstalls."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import validate_label_prefix
from .system import BLOAT_AGENTS, GIT_SETTINGS, PMSET_SETTINGS, UI_DEFAULTS, cmd_out, run_cmd


def backup_path(cfg: dict[str, Any]) -> Path:
    prefix = validate_label_prefix(cfg["label_prefix"])
    return Path.home() / ".local/state" / f"{prefix}-backup.json"


def parse_pmset_custom(text: str) -> dict[str, dict[str, str]]:
    """Parse `pmset -g custom` into {'battery': {...}, 'ac': {...}} preserving per-power-source values."""
    profiles: dict[str, dict[str, str]] = {}
    current: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Battery Power:"):
            current = "battery"
            profiles.setdefault(current, {})
        elif stripped.startswith("AC Power:"):
            current = "ac"
            profiles.setdefault(current, {})
        elif current:
            parts = stripped.split()
            if len(parts) >= 2 and parts[0] in PMSET_SETTINGS:
                profiles[current][parts[0]] = parts[1]
    return profiles


def save_baseline_backup(cfg: dict[str, Any], selected: list[str] | None = None, *, dry_run: bool) -> None:
    """Capture pre-existing pmset (per profile), UI defaults, SoftwareUpdate, and git values before modifying."""
    dest = backup_path(cfg)
    if dry_run:
        return
    if dest.exists():
        # Preserve original baseline values, only append newly applied module names.
        if selected:
            try:
                existing = json.loads(dest.read_text(encoding="utf-8"))
                merged = sorted(set(existing.get("applied_modules", [])) | set(selected))
                existing["applied_modules"] = merged
                dest.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
            except (OSError, ValueError):
                pass
        return

    pm_profiles: dict[str, dict[str, str]] = {}
    rc, pm_out = cmd_out(["/usr/bin/pmset", "-g", "custom"])
    if rc == 0:
        pm_profiles = parse_pmset_custom(pm_out)

    ui_vals: list[dict[str, Any]] = []
    for domain, key, typ, _, cur_host in UI_DEFAULTS:
        cmd = ["/usr/bin/defaults"] + (["-currentHost"] if cur_host else []) + ["read", domain, key]
        r_rc, r_out = cmd_out(cmd)
        ui_vals.append({
            "domain": domain,
            "key": key,
            "type": typ,
            "current_host": cur_host,
            "existed": r_rc == 0,
            "value": r_out.strip() if r_rc == 0 else None,
        })

    git_vals: dict[str, str | None] = {}
    for k in GIT_SETTINGS:
        g_rc, g_out = cmd_out(["git", "config", "--global", "--get", k])
        git_vals[k] = g_out.strip() if g_rc == 0 else None

    sw_vals: dict[str, str | None] = {}
    for k in ("AutomaticDownload", "AutomaticallyInstallMacOSUpdates", "CriticalUpdateInstall", "ConfigDataInstall"):
        s_rc, s_out = cmd_out(["/usr/bin/defaults", "read", "/Library/Preferences/com.apple.SoftwareUpdate", k])
        sw_vals[k] = s_out.strip() if s_rc == 0 else None

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(
            {
                "applied_modules": sorted(set(selected or [])),
                "pmset_profiles": pm_profiles,
                "ui": ui_vals,
                "git": git_vals,
                "softwareupdate": sw_vals,
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )


def restore_baseline_backup(
    cfg: dict[str, Any],
    *,
    dry_run: bool,
    run_cmd_fn: Any = None,
    out_fn: Any = None,
    backup_path_fn: Any = None,
) -> list[str]:
    """Restore previously saved baseline values strictly scoped to applied modules. Returns error list."""
    runner = run_cmd_fn or run_cmd
    reader = out_fn or cmd_out
    bpath = (backup_path_fn or backup_path)(cfg)
    uid = os.getuid()
    errors: list[str] = []

    def checked_cmd(args: list[str], *, sudo: bool = False, label: str = "") -> None:
        res = runner(args, sudo=sudo, dry_run=dry_run)
        if not dry_run and res.returncode != 0:
            desc = label or " ".join(args)
            errors.append(f"failed ({desc}): {(res.stderr or res.stdout).strip()}")

    data: dict[str, Any] = {}
    if bpath.is_file():
        try:
            data = json.loads(bpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            errors.append(f"failed to read backup {bpath}: {e}")
    elif not dry_run:
        print(f"  No baseline backup found at {bpath}; skipping settings restore.")

    if not data:
        return errors

    applied_mods = data.get("applied_modules")

    def _was_applied(mod: str) -> bool:
        return applied_mods is None or mod in applied_mods

    if isinstance(applied_mods, list) and "bloat" in applied_mods:
        for agent in BLOAT_AGENTS:
            checked_cmd(["/bin/launchctl", "enable", f"gui/{uid}/{agent}"], label=f"enable {agent}")

    if _was_applied("power"):
        # Per-profile pmset restore (-b / -c), with fallback to legacy flat `pmset` dict
        pm_profiles = data.get("pmset_profiles")
        if isinstance(pm_profiles, dict) and pm_profiles:
            for prof_key, flag in (("battery", "-b"), ("ac", "-c")):
                vals = pm_profiles.get(prof_key)
                if vals:
                    pm_args = ["/usr/bin/pmset", flag]
                    for k, v in vals.items():
                        pm_args += [k, str(v)]
                    checked_cmd(pm_args, sudo=True, label=f"pmset {flag}")
        elif data.get("pmset"):
            pm_args = ["/usr/bin/pmset", "-a"]
            for k, v in data["pmset"].items():
                pm_args += [k, str(v)]
            checked_cmd(pm_args, sudo=True, label="pmset -a")

        for k, v in data.get("softwareupdate", {}).items():
            sw_p = "/Library/Preferences/com.apple.SoftwareUpdate"
            if v is not None:
                bool_val = "true" if str(v).strip().lower() in ("1", "true", "yes") else "false"
                checked_cmd(
                    ["/usr/bin/defaults", "write", sw_p, k, "-bool", bool_val],
                    sudo=True,
                    label=f"SoftwareUpdate.{k}",
                )
            else:
                res = runner(["/usr/bin/defaults", "delete", sw_p, k], sudo=True, dry_run=dry_run)
                if not dry_run and res.returncode != 0:
                    rc_still, out_still = reader(["/usr/bin/defaults", "read", sw_p, k])
                    if rc_still == 0 or "does not exist" not in out_still.lower():
                        errors.append(f"failed to delete SoftwareUpdate.{k}: {(res.stderr or res.stdout).strip()}")

    if _was_applied("ui"):
        for item in data.get("ui", []):
            base = ["/usr/bin/defaults"] + (["-currentHost"] if item.get("current_host") else [])
            if item.get("existed") and item.get("value") is not None:
                val_str = str(item["value"])
                if item.get("type") == "bool":
                    val_str = "true" if val_str.strip().lower() in ("1", "true", "yes") else "false"
                checked_cmd(
                    base + ["write", item["domain"], item["key"], f"-{item['type']}", val_str],
                    label=f"restore {item['domain']}.{item['key']}",
                )
            else:
                res = runner(base + ["delete", item["domain"], item["key"]], dry_run=dry_run)
                if not dry_run and res.returncode != 0:
                    rc_still, out_still = reader(base + ["read", item["domain"], item["key"]])
                    if rc_still == 0 or "does not exist" not in out_still.lower():
                        errors.append(
                            f"failed to delete {item['domain']}.{item['key']}: {(res.stderr or res.stdout).strip()}"
                        )

    if _was_applied("git"):
        for k, v in data.get("git", {}).items():
            if v is not None:
                checked_cmd(["git", "config", "--global", k, str(v)], label=f"git {k}")
            else:
                res = runner(["git", "config", "--global", "--unset", k], dry_run=dry_run)
                # git config --unset exits 5 when the key was already absent; any other error is real.
                if not dry_run and res.returncode not in (0, 5):
                    errors.append(f"failed to unset git {k}: {(res.stderr or res.stdout).strip()}")

    if not dry_run and not errors:
        try:
            bpath.unlink(missing_ok=True)
        except OSError as e:
            errors.append(f"failed to clean up backup {bpath}: {e}")

    return errors
