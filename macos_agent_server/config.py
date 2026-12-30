"""Configuration schema, defaults, deep-merge, and strict validation."""
from __future__ import annotations

import copy
import ipaddress
import json
import math
import re
from pathlib import Path
from typing import Any

VALID_CLEANERS = frozenset({
    "tmp", "artifacts", "fsmonitor", "chrome", "logs", "caches",
    "uv", "npx", "brew", "pnpm", "yarn", "bun", "pip", "go", "npm",
    "cargo", "gradle", "xcode",
})

DEFAULT_CONFIG: dict[str, Any] = {
    "org_name": "My Homelab",
    "label_prefix": "local.macos-agent-server",
    "sysctl": {
        "somaxconn": 2048,
        "maxfiles": 524288,
        "maxfilesperproc": 262144,
        "launchd_maxfiles_soft": 65536,
    },
    "fseventsd_max_bytes": 1073741824,
    "tidy": {
        "interval_seconds": 300,
        "low_gb": 80,
        "alert_gb": 40,
        "log_max_mb": 20,
        "ntfy_url": "",
        "worktree_roots": [],
        "checkout_roots": [],
        "trim_all_user_logs": False,
        "skip_cleaners": [],
    },
    "reaper": {
        "interval_seconds": 1800,
        "cli_idle_hours": 4.0,
        "gui_idle_hours": 0.5,
        "screen_lock_path": "~/.local/state/screen.lock",
        "extra_agents": [],
        "protected_ancestors": [],
        "ephemeral_gui_apps": [],
        "window_close_apps": [],
        "keep_gui_apps": [],
    },
    "pf": {
        "interfaces": ["en0", "en1"],
        "blocked_ports": [22, 5900],
        "rescue_lan_ip": "",
    },
    "ssh": {
        "allow_users": [],
    },
    "tmux": {
        "maxfiles": 1048576,
    },
    "mdm": {
        "org_name": "My Homelab",
        "profile_prefix": "local.macos-agent-server",
        "apps": [],
        "managed_label_prefixes": [
            "local.macos-agent-server.",
            "homebrew.mxcl.",
        ],
    },
}


def validate_label_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{1,120}", prefix):
        raise ValueError(f"Invalid label_prefix: {prefix!r}")
    return prefix.rstrip(".")


def _check_unknown_keys(raw: dict[str, Any], schema: dict[str, Any], path: str = "") -> None:
    for k, v in raw.items():
        full = f"{path}.{k}" if path else k
        if k not in schema:
            valid = ", ".join(sorted(schema))
            raise ValueError(f"Unknown config key {full!r} (valid keys here: {valid})")
        if isinstance(schema[k], dict):
            if not isinstance(v, dict):
                raise ValueError(f"Config key {full!r} must be an object")
            _check_unknown_keys(v, schema[k], full)


def _is_finite_pos_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _check_str_list(name: str, value: Any) -> None:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() and "," not in v for v in value):
        raise ValueError(f"{name} must be a list of non-empty strings without commas")


def _check_roots(name: str, value: Any) -> None:
    """Cleanup roots must be specific absolute directories, never a whole disk or home folder."""
    _check_str_list(name, value)
    for raw in value:
        path = Path(raw).expanduser()
        if not path.is_absolute() or ".." in path.parts or ":" in raw:
            raise ValueError(f"{name}: {raw!r} must be an absolute path without '..' or ':'")
        if len(path.parts) < 4 or path == Path.home():
            raise ValueError(f"{name}: {raw!r} is too broad; use a project directory such as ~/workspace")


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    validate_label_prefix(cfg["label_prefix"])
    validate_label_prefix(cfg["mdm"]["profile_prefix"])

    sc = cfg["sysctl"]
    for k in ("somaxconn", "maxfiles", "maxfilesperproc", "launchd_maxfiles_soft"):
        if not isinstance(sc[k], int) or isinstance(sc[k], bool) or sc[k] <= 0:
            raise ValueError(f"sysctl.{k} must be a positive integer")
    if sc["maxfilesperproc"] > sc["maxfiles"]:
        raise ValueError("sysctl.maxfilesperproc cannot exceed sysctl.maxfiles")

    if not isinstance(cfg["fseventsd_max_bytes"], int) or isinstance(cfg["fseventsd_max_bytes"], bool) or cfg["fseventsd_max_bytes"] < 64 * 1024 * 1024:
        raise ValueError("fseventsd_max_bytes must be an integer >= 67108864 (64 MiB)")

    tidy = cfg["tidy"]
    if not isinstance(tidy["interval_seconds"], int) or isinstance(tidy["interval_seconds"], bool) or tidy["interval_seconds"] < 60:
        raise ValueError("tidy.interval_seconds must be an integer >= 60")
    if not _is_finite_pos_num(tidy["alert_gb"]) or not _is_finite_pos_num(tidy["low_gb"]) or tidy["alert_gb"] >= tidy["low_gb"]:
        raise ValueError("tidy thresholds must be finite numbers satisfying 0 < alert_gb < low_gb")
    if not isinstance(tidy["log_max_mb"], int) or isinstance(tidy["log_max_mb"], bool) or tidy["log_max_mb"] < 1:
        raise ValueError("tidy.log_max_mb must be an integer >= 1")
    if not isinstance(tidy["trim_all_user_logs"], bool):
        raise ValueError("tidy.trim_all_user_logs must be a boolean")
    _check_str_list("tidy.skip_cleaners", tidy["skip_cleaners"])
    bad_cleaners = [c for c in tidy["skip_cleaners"] if str(c).lower() not in VALID_CLEANERS]
    if bad_cleaners:
        raise ValueError(f"Unknown cleaner(s) in tidy.skip_cleaners: {', '.join(map(str, bad_cleaners))}")
    if not isinstance(tidy["ntfy_url"], str):
        raise ValueError("tidy.ntfy_url must be a string")
    _check_roots("tidy.worktree_roots", tidy["worktree_roots"])
    _check_roots("tidy.checkout_roots", tidy["checkout_roots"])

    reaper = cfg["reaper"]
    if not isinstance(reaper["interval_seconds"], int) or reaper["interval_seconds"] < 60:
        raise ValueError("reaper.interval_seconds must be an integer >= 60")
    if not _is_finite_pos_num(reaper["cli_idle_hours"]) or not _is_finite_pos_num(reaper["gui_idle_hours"]):
        raise ValueError("reaper idle hours must be finite numbers > 0")
    for list_key in ("extra_agents", "protected_ancestors", "ephemeral_gui_apps", "window_close_apps", "keep_gui_apps"):
        _check_str_list(f"reaper.{list_key}", reaper[list_key])

    pf = cfg["pf"]
    if not isinstance(pf["interfaces"], list) or not pf["interfaces"]:
        raise ValueError("pf.interfaces must be a non-empty list")
    for iface in pf["interfaces"]:
        if not isinstance(iface, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", iface):
            raise ValueError(f"Invalid interface name in pf.interfaces: {iface!r}")
    if not isinstance(pf["blocked_ports"], list) or not pf["blocked_ports"]:
        raise ValueError("pf.blocked_ports must be a non-empty list")
    for port in pf["blocked_ports"]:
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            raise ValueError(f"Invalid TCP port in pf.blocked_ports: {port!r}")
    rescue = str(pf["rescue_lan_ip"]).strip()
    if rescue:
        try:
            ipaddress.ip_network(rescue, strict=False)
        except ValueError:
            raise ValueError(f"Invalid pf.rescue_lan_ip: {rescue!r}") from None

    if not isinstance(cfg["ssh"]["allow_users"], list):
        raise ValueError("ssh.allow_users must be a list")
    for u in cfg["ssh"]["allow_users"]:
        if not isinstance(u, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", u):
            raise ValueError(f"Invalid username in ssh.allow_users: {u!r}")

    tmux_mf = cfg["tmux"]["maxfiles"]
    if not isinstance(tmux_mf, int) or isinstance(tmux_mf, bool) or tmux_mf < 1024:
        raise ValueError("tmux.maxfiles must be an integer >= 1024")

    if cfg["mdm"]["apps"] != "auto":
        _check_str_list("mdm.apps", cfg["mdm"]["apps"])
    _check_str_list("mdm.managed_label_prefixes", cfg["mdm"]["managed_label_prefixes"])
    return cfg


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(path: str | None) -> dict[str, Any]:
    if not path:
        return validate_config(copy.deepcopy(DEFAULT_CONFIG))
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"Config file not found: {path}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in {path}: {e}") from e
    if not isinstance(raw, dict):
        raise ValueError(f"Config root must be a JSON object: {path}")
    _check_unknown_keys(raw, DEFAULT_CONFIG)
    return validate_config(deep_merge(DEFAULT_CONFIG, raw))


def recommended_disk_thresholds(total_gb: float) -> tuple[int, int]:
    """Scale tidy pressure/alert thresholds proportionally to total volume size."""
    if total_gb <= 0:
        return 80, 40
    low = max(25, min(120, int(round(total_gb * 0.16 / 5) * 5)))
    alert = max(15, min(60, int(round(total_gb * 0.08 / 5) * 5)))
    if alert >= low:
        alert = max(10, low - 10)
    return low, alert
