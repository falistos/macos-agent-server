"""Per-module backup of pre-existing settings, and their restore on uninstall."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import validate_label_prefix
from .system import GIT_SETTINGS, PMSET_SETTINGS, SOFTWARE_UPDATE_KEYS, SOFTWARE_UPDATE_PLIST, UI_DEFAULTS, cmd_out, has_battery, run_cmd

PMSET_PROFILES = {"Battery Power:": "-b", "AC Power:": "-c", "UPS Power:": "-u"}


def backup_path(cfg: dict[str, Any]) -> Path:
    prefix = validate_label_prefix(cfg["label_prefix"])
    return Path.home() / ".local/state" / f"{prefix}-backup.json"


def parse_pmset_custom(text: str) -> dict[str, dict[str, str]]:
    """Parse `pmset -g custom` into `{pmset flag: {key: value}}`, one entry per power source."""
    profiles: dict[str, dict[str, str]] = {}
    current: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in PMSET_PROFILES:
            current = PMSET_PROFILES[stripped]
            profiles[current] = {}
            continue
        parts = stripped.split()
        if current and len(parts) >= 2 and parts[0] in PMSET_SETTINGS:
            profiles[current][parts[0]] = parts[1]
    return profiles


def _read_default(domain: str, key: str, *, current_host: bool = False) -> str | None:
    """Return the current value, None when the key is unset, and raise when it cannot be read."""
    rc, out = cmd_out(["/usr/bin/defaults", *(["-currentHost"] if current_host else []), "read", domain, key])
    if rc == 0:
        return out
    if "does not exist" in out.lower() or "could not find" in out.lower() or "not found" in out.lower():
        return None
    raise RuntimeError(f"Cannot back up {domain} {key}: {out}")


def _capture_power() -> dict[str, Any]:
    rc, out = cmd_out(["/usr/bin/pmset", "-g", "custom"])
    profiles = parse_pmset_custom(out) if rc == 0 else {}
    if not profiles:
        raise RuntimeError(f"Cannot back up pmset settings: {out}")
    if has_battery():  # The power module only changes the AC profile of a laptop.
        profiles = {"-c": profiles.get("-c", {})}
    freeze = run_cmd(["/usr/sbin/systemsetup", "-getrestartfreeze"], sudo=True)
    return {
        "pmset": profiles,
        "restart_on_freeze": freeze.stdout.strip().lower().endswith(": on") if freeze.returncode == 0 else None,
        "software_update": {k: _read_default(SOFTWARE_UPDATE_PLIST, k) for k in SOFTWARE_UPDATE_KEYS},
    }


def parse_mdutil_status(text: str) -> dict[str, bool]:
    """Parse `mdutil -a -s` into `{volume: indexing enabled}`, without volumes whose state is unknown."""
    volumes: dict[str, bool] = {}
    current = ""
    for line in text.splitlines():
        if line.startswith("/") and line.rstrip().endswith(":"):
            current = line.rstrip()[:-1]
        elif current and line.strip().startswith("Indexing"):
            volumes[current] = line.strip().startswith("Indexing enabled")
    return volumes


def _capture_spotlight() -> list[str]:
    """Return the indexed volumes, so a restore leaves out the ones you had excluded."""
    rc, out = cmd_out(["/usr/bin/mdutil", "-a", "-s"])
    volumes = parse_mdutil_status(out) if rc == 0 else {}
    if "/System/Volumes/Data" not in volumes:
        raise RuntimeError(f"Cannot back up the Spotlight state: {out}")
    return [volume for volume, enabled in volumes.items() if enabled]


def _capture_ui() -> list[dict[str, Any]]:
    return [
        {"domain": domain, "key": key, "type": typ, "current_host": host, "value": _read_default(domain, key, current_host=host)}
        for domain, key, typ, _, host in UI_DEFAULTS
    ]


def _capture_git() -> dict[str, str | None]:
    values: dict[str, str | None] = {}
    for key in GIT_SETTINGS:
        rc, out = cmd_out(["git", "config", "--global", "--get", key])
        if rc != 0 and (rc != 1 or out):  # An unset key exits 1 without a message.
            raise RuntimeError(f"Cannot back up git {key}: {out}")
        values[key] = out if rc == 0 else None
    return values


CAPTURE = {"power": _capture_power, "spotlight": _capture_spotlight, "ui": _capture_ui, "git": _capture_git}


def load_backup(path: Path) -> dict[str, Any]:
    """Return the saved modules, `{}` when there is no backup, and raise when it is unreadable."""
    if not path.exists():
        return {}
    try:
        modules = json.loads(path.read_text(encoding="utf-8"))["modules"]
        if not isinstance(modules, dict):
            raise TypeError("'modules' is not an object")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise RuntimeError(f"Backup {path} is unreadable ({e}). Repair it or move it away, then retry.") from e
    return modules


def save_backup(cfg: dict[str, Any], selected: list[str], *, dry_run: bool) -> None:
    """Capture each selected module once, right before it is first applied."""
    if dry_run:
        return
    dest = backup_path(cfg)
    modules = load_backup(dest)
    missing = [m for m in selected if m in CAPTURE and m not in modules]
    if not missing:
        return
    for name in missing:
        modules[name] = CAPTURE[name]()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps({"modules": modules}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dest)


def _as_bool(value: str) -> str:
    return "true" if value.strip().lower() in ("1", "true", "yes") else "false"


def _restore_default(domain: str, key: str, typ: str, value: str | None, *, current_host: bool, sudo: bool) -> tuple[list[str], bool]:
    base = ["/usr/bin/defaults", *(["-currentHost"] if current_host else [])]
    if value is None:
        return base + ["delete", domain, key], sudo
    return base + ["write", domain, key, f"-{typ}", _as_bool(value) if typ == "bool" else value], sudo


def restore_commands(modules: dict[str, Any]) -> list[tuple[list[str], bool]]:
    """Turn a backup into `(command, needs_sudo)` pairs."""
    commands: list[tuple[list[str], bool]] = []
    if "power" in modules:
        power = modules["power"]
        for flag, values in power["pmset"].items():
            if values:
                commands.append((["/usr/bin/pmset", flag, *(x for kv in values.items() for x in kv)], True))
        if power["restart_on_freeze"] is not None:
            state = "on" if power["restart_on_freeze"] else "off"
            commands.append((["/usr/sbin/systemsetup", "-setrestartfreeze", state], True))
        for key, value in power["software_update"].items():
            commands.append(_restore_default(SOFTWARE_UPDATE_PLIST, key, "bool", value, current_host=False, sudo=True))
    for volume in modules.get("spotlight", []):
        commands.append((["/usr/bin/mdutil", "-i", "on", volume], True))
    for item in modules.get("ui", []):
        commands.append(
            _restore_default(
                item["domain"], item["key"], item["type"], item["value"], current_host=item["current_host"], sudo=False
            )
        )
    for key, value in modules.get("git", {}).items():
        action = ["--unset", key] if value is None else [key, value]
        commands.append((["git", "config", "--global", *action], False))
    return commands


def _already_absent(cmd: list[str], returncode: int, output: str) -> bool:
    """Deleting a key that is already unset is a success, not a failure."""
    if cmd[0] == "git":
        return "--unset" in cmd and returncode == 5
    return "delete" in cmd and ("does not exist" in output.lower() or "not found" in output.lower())


def restore_backup(cfg: dict[str, Any], *, dry_run: bool) -> list[str]:
    """Restore every saved module. Keeps the backup and returns the errors when any command fails."""
    path = backup_path(cfg)
    try:
        modules = load_backup(path)
    except RuntimeError as e:
        return [str(e)]
    if not modules:
        print(f"  No backup found at {path}; nothing to restore.")
        return []
    errors: list[str] = []
    for cmd, sudo in restore_commands(modules):
        res = run_cmd(cmd, sudo=sudo, dry_run=dry_run)
        output = (res.stderr or res.stdout).strip()
        if res.returncode != 0 and not _already_absent(cmd, res.returncode, output):
            errors.append(f"failed ({' '.join(cmd)}): {output}")
    if not dry_run and not errors:
        path.unlink()
    return errors
