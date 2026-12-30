"""Unit and safety tests for scripts/agent-reaper.py."""
from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
import subprocess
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
            ("/x/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python /opt/homebrew/bin/aider", "aider"),
            ("/x/bin/python3.12 /x/bin/aider", "aider"),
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
            self.assertTrue(reaper.is_protected_command(cmd), cmd)
        self.assertFalse(reaper.is_protected_command("/opt/homebrew/bin/codex"))

    def test_combined_last_activity_never_downgrades_live_terminal(self):
        old_log = 1000.0
        fresh_tty = 9999.0
        self.assertEqual(reaper.combined_last_activity(old_log, fresh_tty), fresh_tty)
        self.assertEqual(reaper.combined_last_activity(fresh_tty, old_log), fresh_tty)
        self.assertEqual(reaper.combined_last_activity(None, fresh_tty), fresh_tty)
        self.assertEqual(reaper.combined_last_activity(fresh_tty, None), fresh_tty)
        self.assertIsNone(reaper.combined_last_activity(None, None))

    def test_protected_ancestors_and_active_children(self):
        for protected in (
            ["/usr/bin/vscode-server --start"],
            ["/Applications/Conductor.app/Contents/MacOS/conductor"],
            ["/opt/homebrew/bin/t3code --serve"],
            ["/Applications/T3 Code.app/Contents/MacOS/T3 Code"],
            ["/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)"],
            ["/opt/homebrew/bin/t3 serve --port 3773"],
            ["node /opt/homebrew/bin/t3 serve"],
        ):
            self.assertTrue(reaper.is_protected_chain(protected), f"should protect {protected}")
        self.assertFalse(reaper.is_protected_chain(["/bin/zsh", "tmux"]))

        procs = {
            10: (1, "ttys001", "claude", 1.0, "Sat Dec 26 10:00:00 2026"),
            11: (10, "ttys001", "zsh", 0.1, "Sat Dec 26 10:00:00 2026"),
            12: (11, "ttys001", "cargo test", 5.0, "Sat Dec 26 10:00:00 2026"),
            20: (1, "ttys002", "codex", 1.0, "Sat Dec 26 10:00:00 2026"),
        }
        now = 1_900_000_000.0
        self.assertEqual(reaper.children_last_activity(20, procs, now, {}), None)
        # A tool started after the session is work in progress, even when it uses no CPU.
        procs[12] = (11, "ttys001", "cargo test", 5.0, "Sat Dec 26 12:00:00 2026")
        self.assertEqual(reaper.children_last_activity(10, procs, now, {}), now)

    def test_idle_mcp_server_does_not_protect_a_session_but_a_busy_one_does(self):
        start = "Sat Dec 26 10:00:00 2026"
        procs = {
            10: (1, "??", "claude", 1.0, start),
            11: (10, "??", "node /x/bin/some-mcp", 3.0, "Sat Dec 26 10:00:05 2026"),
        }
        state: dict = {}
        self.assertEqual(reaper.children_last_activity(10, procs, 1000.0, state), 1000.0)
        self.assertEqual(reaper.children_last_activity(10, procs, 90000.0, state), 1000.0)
        procs[11] = (10, "??", "node /x/bin/some-mcp", 9.0, "Sat Dec 26 10:00:05 2026")
        self.assertEqual(reaper.children_last_activity(10, procs, 95000.0, state), 95000.0)

    def test_only_known_helpers_are_not_running_tools(self):
        early, late = "Sat Dec 26 10:00:30 2026", "Sat Dec 26 10:02:00 2026"
        for command, started, running_tool in (
            ("gh run watch 1234", early, True),
            ("node /x/agent.js run --task fix the mcp server", early, True),
            ("kubectl wait deployment/mcp-api --for=condition=available", early, True),
            ("python3 -m pytest tests/mcp", early, True),
            ("node /x/mcp/scripts/wait.js", early, True),
            ("uv run --directory /x/mcp pytest", early, True),
            ("npm run test:mcp", early, True),
            ("npm exec @playwright/mcp@latest", early, False),
            ("npx -y mcp-remote https://example.invalid", early, False),
            ("uv --directory /x/tools run mail-mcp", early, False),
            ("uv tool uvx mcp-server-git", early, False),
            ("/x/.venv/bin/python /x/.venv/bin/mail-mcp", early, False),
            ("python3 -m mcp_server_git", early, False),
            ("/x/bin/github-mcp-server stdio", early, False),
            ("node /x/node_modules/@modelcontextprotocol/server-git/index.js", early, False),
            ("/x/codex-code-mode-host", late, False),
            ("/x/git -c core.fsmonitor= fsmonitor--daemon run", late, False),
            ("/x/git clone https://example.invalid/repo.git", early, True),
            ("npm exec @playwright/mcp@latest", late, True),
        ):
            procs = {10: (1, "??", "codex", 1.0, "Sat Dec 26 10:00:00 2026"), 11: (10, "??", command, 1.0, started)}
            state = {f"11:{started}": {"cpu": 1.0, "last_active": 5.0}}
            expected = 90000.0 if running_tool else 5.0
            self.assertEqual(reaper.children_last_activity(10, procs, 90000.0, state), expected, command)

    def test_an_exited_child_is_not_a_running_tool(self):
        start = "Sat Dec 26 10:00:00 2026"
        procs = {10: (1, "??", "codex", 1.0, start), 11: (10, "??", "<defunct>", 0.0, "Sat Dec 26 12:00:00 2026")}
        self.assertIsNone(reaper.children_last_activity(10, procs, 90000.0, {}))

    def _run_main(self, procs, state, *, now, native=None):
        """Run main() on a fake process table; return the pids it stopped and the saved state."""
        with mock.patch.object(reaper, "processes", return_value=procs), mock.patch.object(
            reaper, "load_state", return_value={"cpu": state}
        ), mock.patch.object(reaper, "save_state") as save, mock.patch.object(
            reaper, "stop", return_value=True
        ) as stop, mock.patch.object(reaper, "native_session_activity", side_effect=native, return_value=None), mock.patch.object(
            reaper.time, "time", return_value=now
        ), mock.patch.object(reaper, "log"):
            reaper.main([])
        return [c.args[0] for c in stop.call_args_list], save.call_args.args[0]["cpu"]

    def test_session_is_not_idle_right_after_a_long_tool_call(self):
        start = "Sat Dec 26 10:00:00 2026"
        agent = (1, "??", "codex", 1.0, start)
        tool = (10, "??", "cargo test", 1.0, "Sat Dec 26 12:00:00 2026")
        hour = 3600.0
        _, state = self._run_main({10: agent}, {}, now=0.0)
        stopped, state = self._run_main({10: agent, 11: tool}, state, now=5 * hour)
        self.assertEqual(stopped, [])
        stopped, state = self._run_main({10: agent}, state, now=5.5 * hour)
        self.assertEqual(stopped, [])
        stopped, _ = self._run_main({10: agent}, state, now=10 * hour)
        self.assertEqual(stopped, [10])

    def test_failed_probe_keeps_the_session(self):
        failed = subprocess.CompletedProcess([], 1, "", "")
        for outcome in ({"return_value": failed}, {"side_effect": subprocess.TimeoutExpired("lsof", 20)}):
            with mock.patch.object(reaper.subprocess, "run", **outcome), self.assertRaises(reaper.ProbeError):
                reaper.lsof_names(1)
        start = "Sat Dec 26 10:00:00 2026"
        state = {f"10:{start}": {"cpu": 1.0, "last_active": 0.0}}
        stopped, _ = self._run_main({10: (1, "??", "codex", 1.0, start)}, state, now=90000.0, native=reaper.ProbeError("x"))
        self.assertEqual(stopped, [])

    def test_unreadable_terminal_or_session_log_keeps_the_session(self):
        denied = PermissionError("denied")
        with mock.patch.object(reaper.Path, "stat", side_effect=denied), self.assertRaises(reaper.ProbeError):
            reaper.tty_last_activity("ttys001")
        with mock.patch.object(reaper, "lsof_names", return_value=["/x/rollout-1.jsonl"]), mock.patch.object(
            reaper.os, "stat", side_effect=denied
        ), self.assertRaises(reaper.ProbeError):
            reaper.native_session_activity(1, "codex")
        with mock.patch.object(reaper, "lsof_names", return_value=["/x"]), mock.patch.object(
            reaper.os, "listdir", side_effect=denied
        ), self.assertRaises(reaper.ProbeError):
            reaper.native_session_activity(1, "claude")
        start = "Sat Dec 26 10:00:00 2026"
        state = {f"10:{start}": {"cpu": 1.0, "last_active": 0.0}}
        with mock.patch.object(reaper, "tty_last_activity", side_effect=reaper.ProbeError("tty")):
            stopped, _ = self._run_main({10: (1, "ttys001", "codex", 1.0, start)}, state, now=90000.0)
        self.assertEqual(stopped, [])

    def test_unknown_arguments_are_rejected(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            reaper.main(["--dryrun"])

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

    def test_stop_rechecks_lstart_before_sigterm(self):
        with mock.patch.object(reaper, "current_process_lstart", return_value="Sat Dec 26 12:00:00 2026"), mock.patch.object(
            reaper.os, "kill"
        ) as mock_kill:
            self.assertFalse(reaper.stop(12345, expected_lstart="Fri Dec 25 10:00:00 2026"))
            mock_kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
