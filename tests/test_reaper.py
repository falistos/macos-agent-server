"""Unit and safety tests for scripts/agent-reaper.py."""
from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_reaper():
    path = REPO_ROOT / "scripts/agent-reaper.py"
    loader = importlib.machinery.SourceFileLoader("agent_reaper_mod", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


reaper = load_reaper()


class TestAgentReaper(unittest.TestCase):
    def test_major_cli_detection_direct_and_wrapped(self):
        for cmd, expected in (
            ("/Users/x/.local/share/claude/versions/2.1.0 --print", "claude"),
            ("/opt/homebrew/bin/codex", "codex"),
            ("/opt/homebrew/bin/node /opt/homebrew/bin/gemini", "gemini"),
            ("/opt/homebrew/bin/opencode", "opencode"),
            ("/usr/bin/python3 /opt/homebrew/bin/aider --model sonnet", "aider"),
            ("/usr/local/bin/cursor-agent", "cursor-agent"),
            ("/opt/homebrew/bin/copilot", "copilot"),
        ):
            self.assertTrue(reaper.is_agent(cmd), f"expected agent: {cmd}")
            self.assertEqual(reaper.agent_name(cmd), expected)

        # Non-agents and tmux servers must never match
        self.assertFalse(reaper.is_agent("/usr/bin/python3 -m http.server"))
        self.assertFalse(reaper.is_agent("tmux new-session -d"))
        self.assertFalse(reaper.is_agent("/opt/homebrew/bin/tmux -S /tmp/tmux-501/default"))

    def test_parse_ps_time_seconds(self):
        self.assertAlmostEqual(reaper.parse_ps_time_seconds("0:05.50"), 5.5)
        self.assertAlmostEqual(reaper.parse_ps_time_seconds("12:30.00"), 750.0)
        self.assertAlmostEqual(reaper.parse_ps_time_seconds("1:02:03"), 3723.0)
        self.assertAlmostEqual(reaper.parse_ps_time_seconds("2-01:00:00"), 176400.0)
        self.assertIsNone(reaper.parse_ps_time_seconds(""))

    def test_track_cpu_activity_stagnation_progress_and_pid_reuse(self):
        state: dict[str, dict[str, float]] = {}
        lstart1 = "Sat Dec 26 10:00:00 2026"
        ts1, first1 = reaper.track_cpu_activity(42, 10.0, "??", 1000.0, state, lstart=lstart1)
        self.assertEqual(ts1, 1000.0)
        self.assertTrue(first1)
        # Tiny idle wakeup (+0.02s) 5 hours later -> stays at 1000.0 (idle)
        ts2, first2 = reaper.track_cpu_activity(42, 10.02, "??", 19000.0, state, lstart=lstart1)
        self.assertEqual(ts2, 1000.0)
        self.assertFalse(first2)
        # Meaningful CPU work (+2.5s) -> refreshed to 20000.0 (active)
        ts3, _ = reaper.track_cpu_activity(42, 12.5, "??", 20000.0, state, lstart=lstart1)
        self.assertEqual(ts3, 20000.0)
        # Regression test for PID reuse: same PID 42 with a newer lstart MUST NOT inherit old idle state
        lstart2 = "Sat Dec 26 15:00:00 2026"
        ts_reused, first_reused = reaper.track_cpu_activity(42, 0.1, "??", 25000.0, state, lstart=lstart2)
        self.assertTrue(first_reused)
        self.assertEqual(ts_reused, 25000.0)

    def test_protected_mcp_and_serve_subcommands(self):
        for cmd in (
            "/usr/local/bin/claude mcp serve",
            "/opt/homebrew/bin/codex mcp-server",
            "/opt/homebrew/bin/opencode serve --port 4096",
        ):
            self.assertTrue(any(frag in cmd for frag in reaper.PROTECTED_CMD_FRAGMENTS), cmd)

    def test_combined_last_activity_never_downgrades_live_terminal(self):
        # Regression test for P0.3: a stale native log (e.g. old ~/.codex/sessions file)
        # must NEVER override a fresh TTY or growing CPU timestamp.
        old_log = 1000.0
        fresh_tty = 9999.0
        self.assertEqual(reaper.combined_last_activity(old_log, fresh_tty), fresh_tty)
        self.assertEqual(reaper.combined_last_activity(fresh_tty, old_log), fresh_tty)
        self.assertEqual(reaper.combined_last_activity(None, fresh_tty), fresh_tty)
        self.assertEqual(reaper.combined_last_activity(fresh_tty, None), fresh_tty)
        self.assertIsNone(reaper.combined_last_activity(None, None))

    def test_protected_ancestors_and_active_children(self):
        self.assertTrue(reaper.is_protected_chain(["/usr/bin/vscode-server --start"]))
        self.assertTrue(reaper.is_protected_chain(["/Applications/Conductor.app/Contents/MacOS/conductor"]))
        self.assertTrue(reaper.is_protected_chain(["/opt/homebrew/bin/t3code --serve"]))
        self.assertFalse(reaper.is_protected_chain(["/bin/zsh", "tmux"]))

        procs = {
            10: (1, "ttys001", "claude", 1.0, "Sat Dec 26 10:00:00 2026"),
            11: (10, "ttys001", "zsh", 0.1, "Sat Dec 26 10:00:00 2026"),
            12: (11, "ttys001", "cargo test", 5.0, "Sat Dec 26 10:00:00 2026"),
            20: (1, "ttys002", "codex", 1.0, "Sat Dec 26 10:00:00 2026"),
        }
        self.assertTrue(reaper.has_active_children(10, procs))
        self.assertFalse(reaper.has_active_children(20, procs))

    def test_ephemeral_gui_apps_opt_in_by_default(self):
        # Default GUI_EPHEMERAL_APPS must be empty (opt-in only)
        self.assertEqual(reaper.GUI_EPHEMERAL_APPS, set())
        self.assertIsNone(
            reaper.ephemeral_gui_app(1, "/Applications/Safari.app/Contents/MacOS/Safari")
        )
        # Explicit opt-in still matches only top-level PPID=1 main binary
        self.assertEqual(
            reaper.ephemeral_gui_app(1, "/Applications/Safari.app/Contents/MacOS/Safari", apps={"Safari"}),
            "Safari",
        )
        self.assertIsNone(
            reaper.ephemeral_gui_app(
                1,
                "/Applications/Safari.app/Contents/Frameworks/Helper.app/Contents/MacOS/Helper",
                apps={"Safari"},
            )
        )
        self.assertIsNone(
            reaper.ephemeral_gui_app(42, "/Applications/Safari.app/Contents/MacOS/Safari", apps={"Safari"})
        )

    def test_screen_lock_blocks_gui_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "screen.lock"
            lock.write_text("locked", encoding="utf-8")
            self.assertTrue(reaper.screen_busy(lock_path=lock, gui_idle_hours=0.5))
            old = 1_000_000.0
            os.utime(lock, (old, old))
            fd = os.open(str(lock), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(reaper.screen_busy(lock_path=lock, gui_idle_hours=0.5))
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_screen_sharing_active_fails_safe_on_error(self):
        with mock.patch.object(reaper.subprocess, "run", side_effect=OSError("pgrep unavailable")):
            self.assertTrue(reaper.screen_sharing_active())

    def test_stop_handles_exited_and_unpermitted_process_without_crashing(self):
        with mock.patch.object(reaper.os, "kill", side_effect=ProcessLookupError):
            self.assertTrue(reaper.stop(999999))
        with mock.patch.object(reaper.os, "kill", side_effect=PermissionError):
            self.assertFalse(reaper.stop(999999))

    def test_protected_ancestors_t3_code_app_and_t3_serve(self):
        self.assertTrue(reaper.is_protected_chain(["/Applications/T3 Code.app/Contents/MacOS/T3 Code"]))
        self.assertTrue(reaper.is_protected_chain(["/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)"]))
        self.assertTrue(reaper.is_protected_chain(["/opt/homebrew/bin/t3 serve --port 3773"]))
        self.assertTrue(reaper.is_protected_chain(["node /opt/homebrew/bin/t3 serve"]))
        self.assertFalse(reaper.is_protected_chain(["/bin/zsh"]))

    def test_stop_rechecks_lstart_before_sigterm(self):
        with mock.patch.object(reaper, "current_process_lstart", return_value="Sat Dec 26 12:00:00 2026"), mock.patch.object(
            reaper.os, "kill"
        ) as mock_kill:
            self.assertFalse(reaper.stop(12345, expected_lstart="Fri Dec 25 10:00:00 2026"))
            mock_kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
