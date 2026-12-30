#!/usr/bin/env python3
"""Stop idle AI coding CLI sessions (and optionally idle GUI apps) without touching active work.

Supports the major AI coding CLIs out of the box:
  - claude, codex, gemini, opencode, aider, cursor-agent, copilot
  - plus custom executables listed in AGENT_REAPER_EXTRA_AGENTS.

Safety invariants:
  - Scans ONLY the current user's processes (`ps -U <uid>`).
  - Keys CPU activity history by `(pid, lstart)` so PID reuse after exit/reboot never
    inherits a stale idle timestamp.
  - Combines native session-log mtime, controlling TTY activity, and CPU progress using
    `max(...)` so an old session log NEVER overrides a live terminal or active CPU.
  - Keeps the process when a probe (`ps`, `lsof`) fails or times out.
  - Protects MCP / daemon subcommands (`mcp serve`, `mcp-server`, `opencode serve`,
    `remote-control`, `app-server`), IDE/supervisor ancestors, and sessions running a tool.
    Known helpers (local MCP servers, the CLI's own watchers) only protect it while they use CPU.
  - Never kills tmux servers, never kills arbitrary `/tmp` processes, and never sends
    SIGHUP to parent shells.
  - GUI cleanup is strictly OPT-IN (empty lists by default) and guarded by console HID
    idle time, screen lock file, and root-free Screen Sharing detection.
  - Logs only PID, agent name, and idle hours (never full CLI command arguments).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

DRY = False  # Set by main() from --dry-run.
PROBE_TIMEOUT = 20
HELPER_START_WINDOW = 60  # Seconds after session start in which an MCP server is expected to start.


def _finite_float_env(name: str, default: float) -> float:
    try:
        val = float(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return val if math.isfinite(val) and val > 0 else default


IDLE_HOURS = _finite_float_env("AGENT_REAPER_IDLE_HOURS", 4.0)
GUI_IDLE_HOURS = _finite_float_env("AGENT_REAPER_GUI_IDLE_HOURS", 0.5)
HOME = Path.home()
STATE = HOME / ".local/state/macos-agent-server-reaper.json"
SCREEN_LOCK = Path(os.environ.get("AGENT_REAPER_SCREEN_LOCK", "~/.local/state/screen.lock")).expanduser()


def _csv_set(name: str) -> set[str]:
    raw = os.environ.get(name, "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def _csv_tuple(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


MAJOR_AGENTS = {"claude", "codex", "gemini", "opencode", "aider", "cursor-agent", "copilot"}
AGENTS = MAJOR_AGENTS | _csv_set("AGENT_REAPER_EXTRA_AGENTS")
# Framework builds of Python on macOS run as `.../Python.app/Contents/MacOS/Python`.
INTERPRETER_RE = re.compile(r"node|bun|python[\d.]*", re.IGNORECASE)
# Processes that live as long as the session: MCP servers and Codex's own helpers.
MCP_RE = re.compile(r"mcp|modelcontextprotocol", re.IGNORECASE)
PACKAGE_RUNNERS = {"npm", "npx", "pnpm", "bunx", "uv", "uvx"}
HELPER_NAMES = {"node_repl", "codex-code-mode-host"}
SHELLS = {"zsh", "-zsh", "bash", "-bash", "sh", "login", "fish"}

PROTECTED_CMD_FRAGMENTS = (
    "remote-control",
    "app-server",
    "mcp serve",
    "mcp-server",
    "opencode serve",
    " serve",
)


def is_protected_command(command: str) -> bool:
    return any(frag in command for frag in PROTECTED_CMD_FRAGMENTS)


PROTECTED_ANCESTORS = {
    "vscode-server", "cursor-server", "conductor", "superset", "crystal",
    "zed-remote-server", "t3code", "t3-code", "t3-service", "t3 code",
} | _csv_set("AGENT_REAPER_PROTECTED_ANCESTORS")

# GUI cleanup is strictly OPT-IN (empty by default).
KEEP_GUI_APPS = _csv_set("AGENT_REAPER_KEEP_GUI_APPS")
GUI_EPHEMERAL_APPS = _csv_set("AGENT_REAPER_EPHEMERAL_GUI_APPS") - KEEP_GUI_APPS
GUI_WINDOW_CLOSE_APPS = tuple(
    app for app in _csv_tuple("AGENT_REAPER_WINDOW_CLOSE_APPS") if app not in KEEP_GUI_APPS
)
GUI_APP_RE = re.compile(r"/([^/]+)\.app/Contents/MacOS/\1(?:\s|$)")


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%dT%H:%M:%S}  {msg}", flush=True)


def load_state(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: Path = STATE) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)


def parse_ps_time_seconds(raw: str) -> float | None:
    """Parse ps cputime (`MM:SS.cc`, `HH:MM:SS`, or `D-HH:MM:SS`) into seconds."""
    s = raw.strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d_str, s = s.split("-", 1)
        if not d_str.isdigit():
            return None
        days = int(d_str)
    parts = s.split(":")
    try:
        if len(parts) == 2:
            return days * 86400 + int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return days * 86400 + int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return None
    return None


def processes() -> dict[int, tuple[int, str, str, float | None, str]]:
    """Return {pid: (ppid, tty, command, cpu_seconds, lstart)} strictly for the current UID."""
    env = {**os.environ, "LC_ALL": "C"}
    out = subprocess.run(
        ["ps", "-U", str(os.getuid()), "-o", "pid=,ppid=,tty=,time=,lstart=,command="],
        capture_output=True, text=True, env=env, timeout=PROBE_TIMEOUT, check=True,
    ).stdout
    procs: dict[int, tuple[int, str, str, float | None, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 9)
        if len(parts) == 10 and parts[0].isdigit() and parts[1].isdigit():
            lstart = " ".join(parts[4:9])
            procs[int(parts[0])] = (int(parts[1]), parts[2], parts[9], parse_ps_time_seconds(parts[3]), lstart)
    return procs


def exe(command: str) -> str:
    return os.path.basename(command.split()[0])


def is_agent(command: str, agents: set[str] = AGENTS) -> bool:
    parts = command.split()
    if not parts:
        return False
    first = parts[0]
    base = os.path.basename(first)
    if base in agents or "/claude/versions/" in first:
        return True
    if INTERPRETER_RE.fullmatch(base) and len(parts) >= 2:
        if os.path.basename(parts[1]) in agents:
            return True
    return False


def agent_name(command: str, agents: set[str] = AGENTS) -> str:
    parts = command.split()
    base = os.path.basename(parts[0])
    if base in agents:
        return base
    if "/claude/versions/" in parts[0]:
        return "claude"
    if len(parts) >= 2 and os.path.basename(parts[1]) in agents:
        return os.path.basename(parts[1])
    return base


def ancestors(pid: int, procs: dict[int, tuple]) -> list[int]:
    seen: list[int] = []
    while pid in procs and pid > 1 and len(seen) < 64:
        pid = procs[pid][0]
        seen.append(pid)
    return seen


def is_protected_chain(chain: list[str], protected: set[str] = PROTECTED_ANCESTORS) -> bool:
    for c in chain:
        low = c.lower()
        if any(tok.lower() in low for tok in protected):
            return True
        parts = c.split()
        if parts:
            first_base = os.path.basename(parts[0])
            if first_base == "t3":
                return True
            if INTERPRETER_RE.fullmatch(first_base) and len(parts) >= 2:
                if os.path.basename(parts[1]) == "t3":
                    return True
    return False


class ProbeError(Exception):
    """A probe failed, so the process state is unknown and the process must be kept."""


def lsof_names(pid: int, *args: str) -> list[str]:
    try:
        r = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(pid), *args, "-Fn"], capture_output=True, text=True, timeout=PROBE_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ProbeError(f"lsof: {e}") from e
    if r.returncode != 0:
        raise ProbeError(f"lsof exited {r.returncode}")
    return [line[1:] for line in r.stdout.splitlines() if line.startswith("n")]


def tty_last_activity(tty: str) -> float | None:
    if not tty or tty in ("?", "??"):
        return None
    dev = Path("/dev") / tty
    try:
        st = dev.stat()
        return max(st.st_atime, st.st_mtime)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ProbeError(f"tty: {e}") from e


def native_session_activity(pid: int, command: str, home: Path = HOME) -> float | None:
    """Return latest session-log mtime for major AI coding CLIs when determinable."""
    name = agent_name(command)
    files: list[str] = []
    if name == "claude":
        cwd = next(iter(lsof_names(pid, "-d", "cwd")), None)
        if cwd:
            proj = home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)
            try:
                files = [str(proj / name) for name in os.listdir(proj) if name.endswith(".jsonl")]
            except FileNotFoundError:
                pass
            except OSError as e:
                raise ProbeError(f"session log: {e}") from e
    elif name == "codex":
        files = [f for f in lsof_names(pid) if "rollout-" in f or "/.codex/sessions/" in f]
    elif name == "gemini":
        files = [f for f in lsof_names(pid) if "/.gemini/" in f and ("session-" in f or f.endswith(".json"))]
    elif name == "opencode":
        files = [f for f in lsof_names(pid) if "/opencode/" in f and (f.endswith(".db") or f.endswith(".db-wal") or f.endswith(".json"))]
    elif name == "aider":
        files = [f for f in lsof_names(pid) if ".aider.chat.history" in f]
        if not files:
            cwd = next(iter(lsof_names(pid, "-d", "cwd")), None)
            if cwd:
                files = [str(Path(cwd) / ".aider.chat.history.md")]
    elif name == "copilot":
        files = [f for f in lsof_names(pid) if "/.copilot/" in f]
    elif name == "cursor-agent":
        files = [f for f in lsof_names(pid) if "/.cursor/" in f and (f.endswith(".jsonl") or f.endswith(".db") or f.endswith(".db-wal"))]

    times: list[float] = []
    for f in files:
        try:
            times.append(os.stat(f).st_mtime)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise ProbeError(f"session log: {e}") from e
    return max(times) if times else None


def cpu_state_key(pid: int, lstart: str) -> str:
    return f"{pid}:{lstart}" if lstart else str(pid)


def track_cpu_activity(
    pid: int,
    cpu_sec: float | None,
    tty: str,
    now: float,
    cpu_state: dict[str, dict[str, float]],
    lstart: str = "",
) -> tuple[float | None, bool]:
    """Track last time CPU seconds meaningfully increased or controlling TTY had activity.

    Returns `(last_active_ts, is_first_observation)`.
    Uses `(pid, lstart)` as key so PID reuse after exit/reboot never inherits an old idle state.
    """
    if cpu_sec is None:
        return tty_last_activity(tty), False
    key = cpu_state_key(pid, lstart)
    prev = cpu_state.get(key)
    first_seen = prev is None
    # Require >= 0.5s CPU delta per check so idle event-loop wakeups don't mask stuck processes forever,
    # while active work (LLM streaming, tool execution) easily exceeds it.
    if prev is None or cpu_sec > prev.get("cpu", -1.0) + 0.5:
        cpu_state[key] = {"cpu": cpu_sec, "last_active": now}
        last = now
    else:
        last = prev["last_active"]
    tty_ts = tty_last_activity(tty)
    if tty_ts is not None:
        last = max(last, tty_ts)
    return last, first_seen


def combined_last_activity(native_ts: float | None, fallback_ts: float | None) -> float | None:
    """Always use the MOST RECENT activity signal so an old log never overrides a live TTY/CPU."""
    signals = [t for t in (native_ts, fallback_ts) if t is not None]
    return max(signals) if signals else None


def start_time(lstart: str) -> float | None:
    try:
        return datetime.strptime(lstart, "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return None


def descendants(pid: int, procs: dict[int, tuple]) -> list[int]:
    found: list[int] = []
    pending = [pid]
    while pending:
        parent = pending.pop()
        children = [p for p, info in procs.items() if info[0] == parent and p not in found]
        found += children
        pending += children
    return found


def is_mcp_server(command: str) -> bool:
    """Return True when the launched program itself is named after MCP; its other arguments prove nothing."""
    words = command.split()
    name = exe(command)
    if MCP_RE.search(name):
        return True
    if name not in PACKAGE_RUNNERS and not INTERPRETER_RE.fullmatch(name):
        return False
    args = words[words.index("run") + 1 :] if name == "uv" and "run" in words else words[1:]
    program = next((a for a in args if a not in ("exec", "dlx", "tool", "uvx", "-y", "--yes", "-m", "--")), "")
    if program.startswith("-"):
        return False  # The next word may be the value of this option.
    # `npm exec @scope/package`, `node .../node_modules/@scope/package/index.js`, or a plain script path.
    package = program.rpartition("node_modules/")[2]
    is_package = program.startswith("@") or package != program
    return bool(MCP_RE.search(package if is_package else os.path.basename(program)))


def is_helper(command: str, started: float | None, session_start: float | None) -> bool:
    """Return True for a process known to live as long as the session, rather than run a tool call."""
    name = exe(command)
    # Claude Code watches the repository with its own `git ... fsmonitor--daemon run`.
    if name in HELPER_NAMES or (name == "git" and "fsmonitor--daemon" in command.split()):
        return True
    if started is None or session_start is None or started - session_start > HELPER_START_WINDOW:
        return False
    return is_mcp_server(command)


def children_last_activity(
    pid: int, procs: dict[int, tuple], now: float, cpu_state: dict[str, dict[str, float]]
) -> float | None:
    """Return the latest activity among the session's descendants, or `now` while one of them is a running tool.

    Shells and known helpers live as long as the session, so they count only through their own CPU or
    TTY activity. Any other child is a tool call in progress.
    """
    session_start = start_time(procs[pid][4])
    latest: float | None = None
    for child in descendants(pid, procs):
        _, tty, command, cpu_sec, lstart = procs[child]
        if command == "<defunct>":  # Already exited; its parent has not collected it yet.
            continue
        is_shell = exe(command) in SHELLS and "shell-snapshots" not in command
        if not is_shell and not is_helper(command, start_time(lstart), session_start):
            return now
        last, _ = track_cpu_activity(child, cpu_sec, tty, now, cpu_state, lstart=lstart)
        latest = combined_last_activity(latest, last)
    return latest


def tool_running(pid: int, info: tuple, now: float, cpu_state: dict[str, dict[str, float]]) -> bool:
    """Check a fresh process list right before a stop; an unreadable one counts as a running tool."""
    try:
        return children_last_activity(pid, {**processes(), pid: info}, now, dict(cpu_state)) == now
    except (ProbeError, OSError, subprocess.SubprocessError):
        return True


def age_hours(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    days, _, clock = out.rpartition("-")
    hours = 0.0
    for part in clock.split(":") if clock else []:
        if not part.isdigit():
            return 0.0
        hours = hours * 60 + int(part)
    return int(days or 0) * 24 + hours / 3600


def current_process_lstart(pid: int) -> str | None:
    env = {**os.environ, "LC_ALL": "C"}
    r = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        return None
    val = " ".join(r.stdout.strip().split())
    return val or None


def stop(pid: int, expected_lstart: str = "") -> bool:
    """Send SIGTERM safely after re-verifying process identity to avoid PID-reuse races."""
    if expected_lstart:
        cur_lstart = current_process_lstart(pid)
        if cur_lstart is None:
            return True
        if cur_lstart != expected_lstart:
            return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    for _ in range(20):
        time.sleep(0.5)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
    return False


def hid_idle_hours() -> float | None:
    try:
        r = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', r.stdout)
    return int(m.group(1)) / 1e9 / 3600 if m else None


def screen_sharing_active() -> bool:
    """Detect active Apple Screen Sharing without root via on-demand daemons; fail-safe True on error."""
    for proc_name in ("screensharingd", "ScreensharingAgent"):
        try:
            r = subprocess.run(["/usr/bin/pgrep", "-x", proc_name], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return True
        if r.returncode == 0 and r.stdout.strip():
            return True
        if r.returncode not in (0, 1):
            return True
    return False


def screen_busy(lock_path: Path = SCREEN_LOCK, gui_idle_hours: float = GUI_IDLE_HOURS) -> bool:
    if lock_path.exists():
        try:
            if time.time() - lock_path.stat().st_mtime < gui_idle_hours * 3600:
                return True
            fd = os.open(str(lock_path), os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                return True
            finally:
                os.close(fd)
        except OSError:
            return True
    return screen_sharing_active()


def ephemeral_gui_app(ppid: int, command: str, apps: set[str] = GUI_EPHEMERAL_APPS) -> str | None:
    if not apps or ppid != 1 or ".app/Contents/Frameworks/" in command or ".app/Contents/PlugIns/" in command:
        return None
    m = GUI_APP_RE.search(command)
    return m.group(1) if m and m.group(1) in apps else None


def close_idle_windows(console_idle_h: float) -> int:
    closed = 0
    for app in GUI_WINDOW_CLOSE_APPS:
        action = "if n > 0 then close every window" if not DRY else ""
        script = (
            f'if application "{app}" is running then\n'
            f'  tell application "{app}"\n'
            f'    set n to count of windows\n'
            f'    {action}\n'
            f'    return n\n'
            f'  end tell\n'
            f'end if\n'
            f'return 0'
        )
        try:
            res = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if res.returncode != 0:
            continue
        out = res.stdout.strip()
        n = int(out) if out.isdigit() else 0
        if n > 0:
            verb = "would close" if DRY else "closed"
            log(f"{verb} {n} idle window(s) of {app} (console idle {console_idle_h:.1f}h)")
            if not DRY:
                closed += n
    return closed


def main(argv: list[str] | None = None) -> None:
    global DRY
    parser = argparse.ArgumentParser(description="Stop idle AI coding CLI sessions.")
    parser.add_argument("-n", "--dry-run", action="store_true", help="Print actions without stopping anything")
    DRY = parser.parse_args(argv).dry_run
    procs = processes()
    now = time.time()
    state = load_state()
    live_keys = {cpu_state_key(pid, info[4]) for pid, info in procs.items()}
    cpu_state: dict[str, dict[str, float]] = {
        k: v for k, v in state.get("cpu", {}).items() if k in live_keys
    }
    stopped = kept = 0

    for pid, (ppid, tty, command, cpu_sec, lstart) in procs.items():
        if not is_agent(command) or pid == os.getpid():
            continue
        if is_protected_command(command):
            continue
        chain = [procs[a][2] for a in ancestors(pid, procs) if a in procs]
        if is_protected_chain(chain) or any(is_agent(c) for c in chain):
            continue
        try:
            children_ts = children_last_activity(pid, procs, now, cpu_state)
            own_ts, first_seen = track_cpu_activity(pid, cpu_sec, tty, now, cpu_state, lstart=lstart)
            if children_ts is not None:
                # Remember tool activity, so a session does not look idle the moment its long tool call ends.
                entry = cpu_state.get(cpu_state_key(pid, lstart))
                if entry is not None:
                    entry["last_active"] = max(entry["last_active"], children_ts)
            native_ts = native_session_activity(pid, command)
        except ProbeError as e:
            log(f"kept pid {pid} {agent_name(command)}: {e}")
            kept += 1
            continue
        last = combined_last_activity(native_ts, combined_last_activity(own_ts, children_ts))
        if last is None:
            kept += 1
            continue
        idle_h = (now - last) / 3600
        if idle_h < IDLE_HOURS:
            if DRY and first_seen:
                log(
                    f"preview: pid {pid} {agent_name(command)} has no prior CPU baseline yet "
                    f"(native_log={'yes' if native_ts else 'no'}; idle time is measured once the module is enabled)"
                )
            continue
        # Never log full command arguments (may contain prompts or secrets).
        label = f"pid {pid} {agent_name(command)} (idle {idle_h:.1f}h)"
        if DRY:
            log(f"would stop {label}")
        elif tool_running(pid, procs[pid], now, cpu_state):
            log(f"kept {label}: a tool just started")
            kept += 1
        elif stop(pid, expected_lstart=lstart):
            log(f"stopped {label}")
            stopped += 1
        else:
            log(f"FAILED to stop {label}")

    if not DRY:
        state["cpu"] = cpu_state
        save_state(state)

    if sys.platform == "darwin" and (GUI_EPHEMERAL_APPS or GUI_WINDOW_CLOSE_APPS):
        console_idle_h = hid_idle_hours()
        if console_idle_h is not None and console_idle_h >= GUI_IDLE_HOURS and not screen_busy():
            for pid, (ppid, _, command, _, gui_lstart) in procs.items():
                app = ephemeral_gui_app(ppid, command)
                if not app or age_hours(pid) < GUI_IDLE_HOURS:
                    continue
                label = f"pid {pid} idle GUI app {app} (console idle {console_idle_h:.1f}h)"
                if DRY:
                    log(f"would stop {label}")
                elif stop(pid, expected_lstart=gui_lstart):
                    log(f"stopped {label}")
                    stopped += 1
                else:
                    log(f"FAILED to stop {label}")
            close_idle_windows(console_idle_h)

    if stopped or kept:
        log(f"stopped {stopped}, kept {kept}")


if __name__ == "__main__":
    main()
