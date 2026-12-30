"""Unit and contract tests for macos-agent-server CLI and package."""
from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from macos_agent_server import backup, bootstrap, checks, config, inspect as host_inspect, mdm, modules, plists, system  # noqa: E402

CLI_PATH = REPO_ROOT / "macos-agent-server"


class TestConfigAndSelection(unittest.TestCase):
    def test_example_config_matches_safe_defaults(self):
        cfg = config.load_config(str(REPO_ROOT / "config.example.json"))
        self.assertEqual(cfg["label_prefix"], "local.macos-agent-server")
        self.assertEqual(cfg["sysctl"]["somaxconn"], 2048)
        self.assertEqual(cfg["sysctl"]["launchd_maxfiles_soft"], 65536)
        self.assertFalse(cfg["tidy"]["trim_all_user_logs"])
        self.assertEqual(cfg["reaper"]["ephemeral_gui_apps"], [])
        self.assertEqual(cfg["reaper"]["window_close_apps"], [])
        self.assertEqual(cfg["reaper"]["gui_idle_hours"], 0.5)
        self.assertEqual(cfg["mdm"]["apps"], [])

    def test_strict_config_rejects_unknown_keys_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_key = Path(tmp) / "bad_key.json"
            bad_key.write_text(json.dumps({"reaper": {"keep_gui_app": ["Safari"]}}), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                config.load_config(str(bad_key))
            self.assertIn("keep_gui_app", str(ctx.exception))

            bad_val = Path(tmp) / "bad_val.json"
            bad_val.write_text(json.dumps({"sysctl": {"somaxconn": -1}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load_config(str(bad_val))

            bad_nan = Path(tmp) / "bad_nan.json"
            bad_nan.write_text('{"reaper": {"cli_idle_hours": NaN}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load_config(str(bad_nan))

            bad_inf = Path(tmp) / "bad_inf.json"
            bad_inf.write_text('{"tidy": {"low_gb": Infinity}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load_config(str(bad_inf))

            bad_prefix = Path(tmp) / "bad_prefix.json"
            bad_prefix.write_text(json.dumps({"label_prefix": "../evil"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load_config(str(bad_prefix))

    def test_cleanup_roots_must_be_a_list_of_specific_absolute_paths(self):
        for bad in ("/Users/agent/Projects", ["/"], ["/Users"], [str(Path.home())], ["Projects"], ["/a/b/../c"], ["/a/b/c:/"], [""]):
            cfg = config.load_config(None)
            cfg["tidy"]["checkout_roots"] = bad
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.validate_config(cfg)
        cfg = config.load_config(None)
        cfg["tidy"]["checkout_roots"] = ["/Users/agent/Projects", "~/workspace"]
        config.validate_config(cfg)

    def test_disk_threshold_scaling(self):
        self.assertEqual(config.recommended_disk_thresholds(256), (40, 20))
        self.assertEqual(config.recommended_disk_thresholds(512), (80, 40))
        self.assertEqual(config.recommended_disk_thresholds(2000), (120, 60))

    def test_module_selection_defaults_opt_in_and_errors(self):
        default = modules.select_modules(None, None)
        self.assertEqual(default, ["power", "sysctl", "spotlight", "ui", "git"])
        for opt_in in ("fseventsd", "tidy", "reaper", "pf", "ssh", "tmux"):
            self.assertNotIn(opt_in, default)

        with_maint = modules.select_modules(None, None, include_maintenance=True)
        for mod in ("fseventsd", "tidy", "reaper"):
            self.assertIn(mod, with_maint)
        for opt_in in ("pf", "ssh", "tmux"):
            self.assertNotIn(opt_in, with_maint)

        with_all = modules.select_modules(
            None, None, include_maintenance=True, include_pf=True, include_ssh=True, include_tmux=True
        )
        for mod in ("pf", "ssh", "tmux"):
            self.assertIn(mod, with_all)

        self.assertEqual(modules.select_modules("power,git,pf,ssh", "git"), ["power", "pf", "ssh"])
        with self.assertRaises(ValueError):
            modules.select_modules("nonexistent", None)


class TestNetworkInspection(unittest.TestCase):
    def test_has_tailscale_utun_ip_rejects_lan_100_and_non_cgnat(self):
        # 192.168.100.5 on en0 must never be mistaken for a Tailscale CGNAT address
        lan_only = (
            "en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n"
            "\tinet 192.168.100.5 netmask 0xffffff00 broadcast 192.168.100.255\n"
            "utun0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380\n"
            "\tinet6 fe80::1%utun0 prefixlen 64 scopeid 0x10\n"
        )
        self.assertFalse(host_inspect.has_tailscale_utun_ip(lan_only))

        # CGNAT outside 100.64.0.0/10 (100.63.x.x and 100.128.x.x)
        outside_cgnat = (
            "utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280\n"
            "\tinet 100.63.10.1 --> 100.63.10.1 netmask 0xffffffff\n"
            "utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280\n"
            "\tinet 100.128.0.1 --> 100.128.0.1 netmask 0xffffffff\n"
        )
        self.assertFalse(host_inspect.has_tailscale_utun_ip(outside_cgnat))

        # CGNAT on en0 (not a utun interface)
        cgnat_on_en0 = (
            "en0: flags=8863<UP,BROADCAST,RUNNING> mtu 1500\n"
            "\tinet 100.80.1.2 netmask 0xffff0000\n"
        )
        self.assertFalse(host_inspect.has_tailscale_utun_ip(cgnat_on_en0))

    def test_has_tailscale_utun_ip_accepts_valid_utun_cgnat(self):
        valid = (
            "en0: flags=8863<UP,BROADCAST,RUNNING> mtu 1500\n"
            "\tinet 192.168.1.50 netmask 0xffffff00\n"
            "utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280\n"
            "\tinet 100.64.0.1 --> 100.64.0.1 netmask 0xffffffff\n"
        )
        self.assertTrue(host_inspect.has_tailscale_utun_ip(valid))

        valid_upper = (
            "utun9: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280\n"
            "\tinet 100.127.255.254 --> 100.127.255.254 netmask 0xffffffff\n"
        )
        self.assertTrue(host_inspect.has_tailscale_utun_ip(valid_upper))

    def test_parse_tailscale_boot_daemon_classifies_root_vs_user(self):
        self.assertEqual(
            host_inspect.parse_tailscale_boot_daemon("root /opt/homebrew/opt/tailscale/bin/tailscaled\n"),
            "tailscaled",
        )
        self.assertEqual(
            host_inspect.parse_tailscale_boot_daemon(
                "root /Library/SystemExtensions/abc/io.tailscale.ipn.macsys.network-extension.systemextension/Contents/MacOS/IPNExtension\n"
            ),
            "sysext",
        )
        self.assertEqual(
            host_inspect.parse_tailscale_boot_daemon(
                "alice /Applications/Tailscale.app/Contents/PlugIns/IPNExtension.appex/Contents/MacOS/IPNExtension\n"
            ),
            "user-app",
        )
        self.assertIsNone(host_inspect.parse_tailscale_boot_daemon("root /sbin/launchd\n"))

    def test_parse_screen_lock_and_primary_network(self):
        self.assertFalse(host_inspect.parse_screen_lock_status("2026-12-26 sysadminctl[1:1] screenLock is off"))
        self.assertTrue(host_inspect.parse_screen_lock_status("sysadminctl[1:1] screenLock is immediate"))
        self.assertTrue(host_inspect.parse_screen_lock_status("sysadminctl[1:1] screenLock delay is 300 seconds"))
        self.assertIsNone(host_inspect.parse_screen_lock_status("unexpected output"))

        hwports = (
            "Hardware Port: Ethernet\nDevice: en0\n\n"
            "Hardware Port: Wi-Fi\nDevice: en1\n"
        )
        self.assertEqual(
            host_inspect.parse_primary_network("   route to: default\n  interface: en0\n", hwports),
            {"interface": "en0", "type": "Ethernet"},
        )
        self.assertEqual(
            host_inspect.parse_primary_network("  interface: en1\n", hwports),
            {"interface": "en1", "type": "Wi-Fi"},
        )

    def test_build_readiness_checklist_surfaces_warnings_and_ok_states(self):
        hw = {"platform": "darwin"}
        boot_warn = {
            "filevault_on": True,
            "auto_login_user": None,
            "screen_lock_on": True,
            "gui_session_available": False,
        }
        det_warn = {
            "remote_access": {"ssh_enabled": False, "screen_sharing_enabled": False},
            "remote_management": {"ard_active": True, "legacy_vnc_enabled": True},
            "ssh_authorized_keys_count": 0,
            "tailscale": {"active": True, "boot_daemon": "user-app", "key_expiry": "2027-01-01T00:00:00Z"},
            "primary_network": {"interface": "en1", "type": "Wi-Fi"},
            "zshenv_has_homebrew": False,
            "displays": [],
            "orbstack": {"installed": True, "app_quarantined": True},
            "mdm": {"enrolled": False},
        }
        items_warn = {
            i["id"]: i
            for i in host_inspect.build_readiness_checklist(hw, boot_warn, det_warn, has_homebrew=True)
        }
        for key in (
            "filevault", "auto_login", "screen_lock", "gui_session",
            "ssh_enabled", "ssh_keys", "screen_sharing", "remote_management",
            "tailscale", "primary_network", "zshenv_homebrew", "display", "orbstack_quarantine",
        ):
            self.assertEqual(items_warn[key]["status"], "warn", f"{key} should warn")
            self.assertTrue(items_warn[key]["security_tradeoff"])
            self.assertTrue(items_warn[key]["action"])
        self.assertEqual(items_warn["mdm"]["status"], "info")

        boot_ok = {
            "filevault_on": False,
            "auto_login_user": "agent",
            "screen_lock_on": False,
            "gui_session_available": True,
        }
        det_ok = {
            "remote_access": {"ssh_enabled": True, "screen_sharing_enabled": True},
            "remote_management": {"ard_active": False, "legacy_vnc_enabled": False},
            "ssh_authorized_keys_count": 2,
            "tailscale": {"active": True, "boot_daemon": "tailscaled", "key_expiry": None, "key_expiry_known": True},
            "primary_network": {"interface": "en0", "type": "Ethernet"},
            "zshenv_has_homebrew": True,
            "displays": ["1920 x 1080"],
            "orbstack": {"installed": True, "app_quarantined": False},
            "mdm": {"enrolled": True},
        }
        items_ok = {
            i["id"]: i
            for i in host_inspect.build_readiness_checklist(hw, boot_ok, det_ok, has_homebrew=True)
        }
        self.assertNotIn("orbstack_quarantine", items_ok)
        for key, item in items_ok.items():
            self.assertEqual(item["status"], "ok", f"{key} should be ok")


class TestRenderedArtifacts(unittest.TestCase):
    def test_pf_anchor_without_rescue_ip(self):
        cfg = config.load_config(None)
        rules = plists.render_pf_anchor(cfg)
        self.assertIn("block drop in quick on en0 proto tcp from any to any port { 22, 5900 }", rules)
        self.assertIn("block drop in quick on en1 proto tcp from any to any port { 22, 5900 }", rules)
        self.assertNotIn("pass in quick", rules)

    def test_pf_anchor_with_rescue_ip(self):
        cfg = config.load_config(None)
        cfg["pf"]["rescue_lan_ip"] = "10.0.0.50"
        rules = plists.render_pf_anchor(cfg)
        self.assertIn("pass in quick on en0 proto tcp from 10.0.0.50 to any port { 22, 5900 } no state", rules)

    def test_render_ssh_hardening(self):
        cfg = config.load_config(None)
        rendered = plists.render_ssh_hardening(cfg, current_user="alice")
        self.assertIn("PasswordAuthentication no", rendered)
        self.assertIn("KbdInteractiveAuthentication no", rendered)
        self.assertIn("PermitRootLogin no", rendered)
        self.assertIn("AllowUsers alice", rendered)

        cfg["ssh"]["allow_users"] = ["alice", "bob"]
        rendered_multi = plists.render_ssh_hardening(cfg, current_user="alice")
        self.assertIn("AllowUsers alice bob", rendered_multi)

    def test_is_valid_rescue_lan_ip_filters_tailscale_loopback_and_link_local(self):
        for rejected in ("", "127.0.0.1", "100.64.0.1", "::1", "fe80::1%en0", "fd7a:115c:a1e0::1234"):
            self.assertFalse(host_inspect.is_valid_rescue_lan_ip(rejected), f"should reject {rejected!r}")
        for accepted in ("192.168.1.50", "10.0.0.42", "172.16.0.10", "2001:db8::1"):
            self.assertTrue(host_inspect.is_valid_rescue_lan_ip(accepted), f"should accept {accepted!r}")
            cfg = config.load_config(None)
            cfg["pf"]["rescue_lan_ip"] = accepted
            config.validate_config(cfg)

    def test_all_generated_plists_roundtrip_xml(self):
        cfg = config.load_config(None)
        cfg["tidy"]["skip_cleaners"] = ["cargo", "gradle"]
        cfg["tidy"]["checkout_roots"] = []
        cfg["tidy"]["worktree_roots"] = []
        cfg["reaper"]["keep_gui_apps"] = ["Safari"]
        home = Path("/Users/example")
        support = plists.root_support_dir(cfg["label_prefix"])
        generated = [
            plists.build_sysctl_plist(cfg),
            plists.build_headless_boot_plist(cfg),
            plists.build_fseventsd_plist(cfg, str(support / "fseventsd-recycle")),
            plists.build_pf_plist(cfg, "/etc/pf.anchors/local.macos-agent-server.lan"),
            plists.build_tidy_plist(cfg, "/Users/example/.local/bin/macos-agent-server-tidy", home),
            plists.build_reaper_plist(cfg, "/Users/example/.local/bin/macos-agent-server-reaper", home),
            plists.build_tmux_plist(cfg, home),
        ]
        for pl in generated:
            parsed = plistlib.loads(plistlib.dumps(pl))
            self.assertEqual(parsed["Label"], pl["Label"])
            self.assertTrue(parsed["Label"].startswith("local.macos-agent-server."))

        # sysctl daemon runs `launchctl limit maxfiles` BEFORE `sysctl -w` so maxfilesperproc is preserved
        sc_cmd = " ".join(generated[0]["ProgramArguments"])
        self.assertLess(sc_cmd.index("launchctl limit maxfiles"), sc_cmd.index("/usr/sbin/sysctl -w"))

        # tmux plist: Interactive, KeepAlive, raised SoftResourceLimits.NumberOfFiles
        tmux_pl = generated[6]
        self.assertEqual(tmux_pl["ProcessType"], "Interactive")
        self.assertIs(tmux_pl["KeepAlive"], True)
        self.assertEqual(tmux_pl["SoftResourceLimits"]["NumberOfFiles"], 1048576)

        # PF daemon uses `pfctl -e` (not `-E` token which disables on exit)
        pf_cmd = " ".join(generated[3]["ProgramArguments"])
        self.assertIn("/sbin/pfctl -e", pf_cmd)
        self.assertNotIn(" -E", pf_cmd)

        # Tidy & Reaper plists: RunAtLoad=False, ProcessType=Background, LowPriorityIO=True on tidy
        self.assertIs(generated[4]["RunAtLoad"], False)
        self.assertEqual(generated[4]["ProcessType"], "Background")
        self.assertIs(generated[4]["LowPriorityIO"], True)
        self.assertIs(generated[5]["RunAtLoad"], False)
        self.assertEqual(generated[5]["ProcessType"], "Background")

        # Tidy env passes UTF-8 locale, explicit "none" for empty root lists, and safe defaults
        tidy_env = generated[4]["EnvironmentVariables"]
        self.assertEqual(tidy_env["LANG"], "en_US.UTF-8")
        self.assertEqual(tidy_env["AGENT_TIDY_SKIP_CLEANERS"], "cargo,gradle")
        self.assertEqual(tidy_env["AGENT_TIDY_CHECKOUTS"], "none")
        self.assertEqual(tidy_env["AGENT_TIDY_WORKTREES"], "none")
        self.assertEqual(tidy_env["AGENT_TIDY_TRIM_ALL_LOGS"], "0")

        # Reaper env
        reaper_env = generated[5]["EnvironmentVariables"]
        self.assertEqual(reaper_env["AGENT_REAPER_KEEP_GUI_APPS"], "Safari")
        self.assertNotIn("AGENT_REAPER_EPHEMERAL_GUI_APPS", reaper_env)
        cfg["reaper"]["ephemeral_gui_apps"] = ["Preview"]
        self.assertEqual(plists.reaper_env(cfg)["AGENT_REAPER_EPHEMERAL_GUI_APPS"], "Preview")

    def test_pppc_least_privilege_by_role(self):
        profile = mdm.build_pppc_profile(
            org_name="Test Lab",
            profile_prefix="local.test",
            identities=[
                {
                    "Identifier": "com.google.Chrome",
                    "IdentifierType": "bundleID",
                    "CodeRequirement": 'identifier "com.google.Chrome" and anchor apple generic',
                    "Role": "browser",
                },
                {
                    "Identifier": "com.example.Agent",
                    "IdentifierType": "bundleID",
                    "CodeRequirement": 'identifier "com.example.Agent" and anchor apple generic',
                    "Role": "app",
                },
            ],
            grant_fda_to_apps=False,
        )
        parsed = plistlib.loads(plistlib.dumps(profile))
        services = parsed["PayloadContent"][0]["Services"]

        # Browser must ONLY get ScreenCapture (standard-user), NEVER FDA or Accessibility
        fda_ids = {e["Identifier"] for e in services["SystemPolicyAllFiles"]}
        acc_ids = {e["Identifier"] for e in services["Accessibility"]}
        sc_ids = {e["Identifier"] for e in services["ScreenCapture"]}
        self.assertIn("com.google.Chrome", sc_ids)
        self.assertNotIn("com.google.Chrome", fda_ids)
        self.assertNotIn("com.google.Chrome", acc_ids)

        # Custom app gets Accessibility + ScreenCapture, NOT FDA unless explicitly requested
        self.assertIn("com.example.Agent", acc_ids)
        self.assertIn("com.example.Agent", sc_ids)
        self.assertNotIn("com.example.Agent", fda_ids)

        # Built-in sshd-keygen-wrapper gets FDA; /usr/bin/python3 (script role) does NOT get FDA
        self.assertIn("/usr/libexec/sshd-keygen-wrapper", fda_ids)
        self.assertNotIn("/usr/bin/python3", fda_ids)
        self.assertIn("/usr/bin/python3", acc_ids)

        # ScreenCapture & ListenEvent MUST use Authorization, never Allowed
        for svc in ("ScreenCapture", "ListenEvent"):
            for entry in services[svc]:
                self.assertEqual(entry.get("Authorization"), "AllowStandardUserToSetSystemService")
                self.assertNotIn("Allowed", entry)

        # Opting into grant_fda_to_apps grants FDA to "app" role, still NEVER to browsers or service apps (OrbStack/Docker/Tailscale)
        self.assertEqual(mdm.classify_role("com.apple.Safari"), "browser")
        self.assertEqual(mdm.classify_role("org.mozilla.firefox"), "browser")
        self.assertEqual(mdm.classify_role("dev.kdrag0n.MacVirt"), "service")
        self.assertEqual(mdm.classify_role("com.docker.docker"), "service")
        profile_fda = mdm.build_pppc_profile(
            org_name="Test Lab",
            profile_prefix="local.test",
            identities=[
                {
                    "Identifier": "com.google.Chrome",
                    "IdentifierType": "bundleID",
                    "CodeRequirement": 'identifier "com.google.Chrome" and anchor apple generic',
                    "Role": "browser",
                },
                {
                    "Identifier": "com.apple.Safari",
                    "IdentifierType": "bundleID",
                    "CodeRequirement": 'identifier "com.apple.Safari" and anchor apple',
                    "Role": "browser",
                },
                {
                    "Identifier": "dev.kdrag0n.MacVirt",
                    "IdentifierType": "bundleID",
                    "CodeRequirement": 'identifier "dev.kdrag0n.MacVirt" and anchor apple generic',
                    "Role": "service",
                },
                {
                    "Identifier": "com.example.Agent",
                    "IdentifierType": "bundleID",
                    "CodeRequirement": 'identifier "com.example.Agent" and anchor apple generic',
                    "Role": "app",
                },
            ],
            grant_fda_to_apps=True,
        )
        services_fda = profile_fda["PayloadContent"][0]["Services"]
        fda_ids_opt = {e["Identifier"] for e in services_fda["SystemPolicyAllFiles"]}
        acc_ids_opt = {e["Identifier"] for e in services_fda["Accessibility"]}
        self.assertIn("com.example.Agent", fda_ids_opt)
        self.assertNotIn("com.google.Chrome", fda_ids_opt)
        self.assertNotIn("com.apple.Safari", fda_ids_opt)
        self.assertNotIn("dev.kdrag0n.MacVirt", fda_ids_opt)
        self.assertNotIn("dev.kdrag0n.MacVirt", acc_ids_opt)

        # T3 Code (Beta).app discovery
        with tempfile.TemporaryDirectory() as tmp:
            apps_dir = Path(tmp)
            (apps_dir / "T3 Code (Beta).app").mkdir()
            discovered = mdm.discover_installed_mdm_apps(applications_dir=apps_dir)
            self.assertIn(str(apps_dir / "T3 Code (Beta).app"), discovered)

    def test_ssh_key_counting_and_allow_users_anti_lockout(self):
        self.assertEqual(host_inspect.count_valid_ssh_keys("   # indented comment\n\nnot-a-key\n"), 0)
        # Syntactically plausible but cryptographically bogus key must be rejected by ssh-keygen -lf
        self.assertEqual(
            host_inspect.count_valid_ssh_keys(
                "ssh-ed25519 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA bogus@host\n"
            ),
            0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "test_ed25519"
            res = subprocess.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_path), "-q"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            pub = (key_path.with_suffix(".pub")).read_text(encoding="utf-8")
            self.assertEqual(host_inspect.count_valid_ssh_keys(f"  # comment\n{pub}\n"), 1)
        cfg = config.load_config(None)
        cfg["ssh"]["allow_users"] = ["somebody_else_not_me"]
        with self.assertRaises(ValueError):
            modules.apply_ssh(cfg, dry_run=True)

    def test_uninstall_reports_services_that_stay_loaded(self):
        failed = subprocess.CompletedProcess([], 1, "", "boom")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(modules.Path, "home", return_value=Path(tmp)), mock.patch.object(
            modules, "run_cmd", return_value=failed
        ), mock.patch.object(modules, "_out", return_value=(0, "loaded")), mock.patch.object(
            modules, "tmux_sessions_active", return_value=False
        ), mock.patch.object(modules.time, "sleep"):
            errors = modules.uninstall_all(config.load_config(None), dry_run=False)
        for label in ("sysctl", "headless-boot", "fseventsd-recycle", "pf", "agent-tidy", "agent-reaper", "tmux"):
            self.assertTrue(any(f".{label} is still loaded" in e for e in errors), label)

    def test_uninstall_keeps_tmux_running_when_sessions_are_unknown(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(modules.Path, "home", return_value=Path(tmp)), mock.patch.object(
            modules, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
        ) as run, mock.patch.object(modules, "_out", return_value=(0, "loaded")), mock.patch.object(
            modules, "tmux_sessions_active", return_value=None
        ), mock.patch.object(modules.time, "sleep"):
            modules.uninstall_all(config.load_config(None), dry_run=False)
        self.assertFalse(any(c.args[0][1:2] == ["bootout"] and c.args[0][2].endswith(".tmux") for c in run.call_args_list))

    def test_apply_tmux_preserves_live_sessions_and_check_tmux_requires_running(self):
        cfg = config.load_config(None)
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            plist = plists.build_tmux_plist(cfg, fake_home)
            pdest = fake_home / "Library/LaunchAgents" / f"{plist['Label']}.plist"
            pdest.parent.mkdir(parents=True)
            pdest.write_bytes(plistlib.dumps(plist))

            # Unchanged plist + already loaded -> MUST NOT call bootstrap_agent (no bootout!)
            with mock.patch.object(modules.Path, "home", return_value=fake_home), mock.patch.object(
                modules.shutil, "which", return_value="/opt/homebrew/bin/tmux"
            ), mock.patch.object(modules, "_out", return_value=(0, "state = running")), mock.patch.object(
                modules, "bootstrap_agent"
            ) as mock_boot:
                modules.apply_tmux(cfg, dry_run=False)
                mock_boot.assert_not_called()

            # Changed plist + live sessions -> updates file, MUST NOT call bootstrap_agent
            cfg2 = config.load_config(None)
            cfg2["tmux"]["maxfiles"] = 2097152
            with mock.patch.object(modules.Path, "home", return_value=fake_home), mock.patch.object(
                modules.shutil, "which", return_value="/opt/homebrew/bin/tmux"
            ), mock.patch.object(modules, "_out", return_value=(0, "state = running")), mock.patch.object(
                modules, "tmux_sessions_active", return_value=True
            ), mock.patch.object(modules, "bootstrap_agent") as mock_boot:
                modules.apply_tmux(cfg2, dry_run=False)
                mock_boot.assert_not_called()
            self.assertEqual(plistlib.loads(pdest.read_bytes())["SoftResourceLimits"]["NumberOfFiles"], 2097152)

        # check_tmux rejects loaded-but-not-running service
        with mock.patch.object(checks, "cmd_out", return_value=(0, "state = not running\nlast exit code = 0\n")):
            res = checks.check_tmux(cfg)
            self.assertFalse(res[0][1])
        with mock.patch.object(checks, "cmd_out", return_value=(0, "state = running\npid = 4242\n")):
            res = checks.check_tmux(cfg)
            self.assertTrue(res[0][1])

    def _apply_pf(self, *, confirm, daemon_error=None, env=None, claimed=False):
        cfg = config.load_config(None)
        cfg["pf"]["rescue_lan_ip"] = "192.168.1.50"
        commands: list[list[str]] = []

        def fake_run(args, *, sudo=False, dry_run=False, check=False):
            commands.append(list(args))
            return subprocess.CompletedProcess(args, 1 if claimed and "set -C" in args[-1] else 0, "", "")

        stdin = mock.MagicMock()
        stdin.isatty.return_value = True
        with mock.patch.object(modules, "install_file"), mock.patch.object(
            modules, "bootstrap_daemon", side_effect=daemon_error
        ), mock.patch.object(modules, "run_cmd", side_effect=fake_run), mock.patch.object(
            modules, "_confirm_within", return_value=confirm
        ), mock.patch.object(modules.sys, "stdin", stdin), mock.patch.dict(os.environ, env or {"SSH_CLIENT": ""}):
            try:
                modules.apply_pf(cfg, dry_run=False, rollback_seconds=10)
                error = None
            except RuntimeError as e:
                error = str(e)
        return commands, error

    def test_pf_rollback_stays_armed_until_confirmed(self):
        def disarmed(commands):
            return any(c[:2] == ["rm", "-f"] and c[2].endswith(".pending") for c in commands)

        commands, error = self._apply_pf(confirm=False)
        watchdog = next(i for i, c in enumerate(commands) if "nohup" in c[-1])
        self.assertIn("pfctl", commands[watchdog][-1])
        claim = next(i for i, c in enumerate(commands) if "set -C" in c[-1])
        self.assertLess(claim, watchdog)
        self.assertIn(commands[claim][-1].split()[3], commands[watchdog][-1])  # The watchdog only obeys its own token.
        self.assertIn("Not confirmed", error)
        self.assertFalse(disarmed(commands))

        commands, error = self._apply_pf(confirm=True)
        self.assertIsNone(error)
        self.assertTrue(disarmed(commands))

    def test_pf_rolls_back_at_once_when_the_daemon_fails(self):
        commands, error = self._apply_pf(confirm=True, daemon_error=RuntimeError("bootstrap failed"))
        self.assertIn("bootstrap failed", error)
        self.assertIn("-F all", commands[-1][-1])

    def test_pf_refuses_a_second_change_while_one_is_pending(self):
        commands, error = self._apply_pf(confirm=True, claimed=True)
        self.assertIn("Another PF change", error)
        self.assertIn("set -C", commands[-1][-1])  # Nothing ran after the refused claim.

    def test_uninstall_keeps_the_pf_rules_file_until_the_flush_succeeds(self):
        def removes_anchor(flush_rc):
            def fake_run(args, **_):
                return subprocess.CompletedProcess(args, flush_rc if "pfctl" in args[0] else 0, "", "")

            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(modules.Path, "home", return_value=Path(tmp)), mock.patch.object(
                modules, "run_cmd", side_effect=fake_run
            ) as run, mock.patch.object(modules, "_out", return_value=(1, "")), mock.patch.object(
                modules.Path, "exists", return_value=True
            ):
                modules.uninstall_all(config.load_config(None), dry_run=False)
            return any(c.args[0][:2] == ["rm", "-f"] and c.args[0][2].endswith(".lan") for c in run.call_args_list)

        self.assertFalse(removes_anchor(1))
        self.assertTrue(removes_anchor(0))

    def test_pf_refuses_to_cut_the_current_lan_session(self):
        commands, error = self._apply_pf(confirm=True, env={"SSH_CLIENT": "192.168.1.77 50000 22"})
        self.assertIn("would be cut", error)
        self.assertEqual(commands, [])
        _, error = self._apply_pf(confirm=True, env={"SSH_CLIENT": "192.168.1.50 50000 22"})
        self.assertIsNone(error)

    def test_tmux_sessions_active_has_an_unknown_state(self):
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-other/sock,123,0"}), mock.patch.object(system, "cmd_out") as out:
            for result, expected in (
                ((0, "main: 1 windows"), True),
                ((0, ""), False),
                ((1, "no server running on /tmp/tmux-501/default"), False),
                ((1, "command timed out"), None),
            ):
                out.return_value = result
                self.assertIs(system.tmux_sessions_active("/opt/homebrew/bin/tmux"), expected)
                self.assertNotIn("TMUX", out.call_args.kwargs["env"])
        with mock.patch.object(system.shutil, "which", return_value=None):
            self.assertIsNone(system.tmux_sessions_active())

    def test_check_ssh_requires_every_directive(self):
        good = "passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin no\npubkeyauthentication yes"
        for result, ok in (
            ((0, good), True),
            ((0, good.replace("kbdinteractiveauthentication no", "kbdinteractiveauthentication yes")), False),
            ((0, good.replace("pubkeyauthentication yes", "pubkeyauthentication no")), False),
            ((1, "sudo: a password is required"), False),
        ):
            with mock.patch.object(checks, "cmd_out", return_value=result):
                self.assertIs(checks.check_ssh(config.load_config(None))[-1][1], ok)

    def test_server_quiet_profile_structure(self):
        profile = mdm.build_server_quiet_profile(
            org_name="Test Lab",
            profile_prefix="local.test",
            managed_label_prefixes=["local.test.", "homebrew.mxcl."],
        )
        payload_types = [p["PayloadType"] for p in profile["PayloadContent"]]
        self.assertEqual(payload_types, ["com.apple.servicemanagement", "com.apple.notificationsettings"])
        self.assertNotIn("com.apple.applicationaccess", payload_types)


class TestCLISubprocess(unittest.TestCase):
    def test_inspect_json_redact_and_init_config(self):
        res = subprocess.run([sys.executable, str(CLI_PATH), "inspect", "--json"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        for key in ("hardware", "boot", "detected", "readiness", "warnings", "recommended_config"):
            self.assertIn(key, data)
        self.assertIn("filevault_on", data["boot"])
        self.assertIn("screen_lock_on", data["boot"])
        self.assertIn("launchctl_maxfiles", data["detected"])
        self.assertIn("remote_access", data["detected"])
        self.assertIn("primary_network", data["detected"])
        self.assertIn("boot_daemon", data["detected"]["tailscale"])
        self.assertIsInstance(data["readiness"], list)
        for item in data["readiness"]:
            if item["status"] == "warn":
                self.assertTrue(
                    any(item["summary"] in w for w in data["warnings"]),
                    f"readiness warn {item['id']} missing from warnings",
                )

        readiness_cli = subprocess.run(
            [sys.executable, str(CLI_PATH), "inspect", "--readiness", "--redact"], capture_output=True, text=True
        )
        self.assertEqual(readiness_cli.returncode, 0, readiness_cli.stderr)
        self.assertIn("Unattended Boot & Remote Access Readiness:", readiness_cli.stdout)

        red = subprocess.run(
            [sys.executable, str(CLI_PATH), "inspect", "--json", "--redact"], capture_output=True, text=True
        )
        self.assertEqual(red.returncode, 0, red.stderr)
        red_data = json.loads(red.stdout)
        home_str = str(Path.home())
        if len(home_str) > 3:
            for p in red_data["recommended_config"]["tidy"]["checkout_roots"]:
                self.assertNotIn(home_str, p)
        if red_data["detected"]["tailscale"]["dns_name"]:
            self.assertEqual(red_data["detected"]["tailscale"]["dns_name"], "<redacted>")

        with tempfile.TemporaryDirectory() as tmp:
            out_cfg = Path(tmp) / "config.json"
            init = subprocess.run(
                [sys.executable, str(CLI_PATH), "init-config", "--output", str(out_cfg)],
                capture_output=True, text=True,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            parsed = json.loads(out_cfg.read_text(encoding="utf-8"))
            self.assertIn("tidy", parsed)
            self.assertIn("reaper", parsed)

    def test_dry_run_and_read_only_cli_commands(self):
        for args in (
            ["list-modules", "--json"],
            ["explain", "reaper"],
            ["preview", "--only", "reaper", "--config", str(REPO_ROOT / "config.example.json")],
            [
                "bootstrap", "--dry-run", "--zshenv-homebrew", "--screen-sharing",
                "--ethernet-first", "--disable-screen-lock", "--auto-login", "--disable-filevault",
            ],
            ["apply", "--dry-run", "--include-maintenance", "--include-pf", "--include-ssh", "--include-tmux", "--config", str(REPO_ROOT / "config.example.json")],
            ["uninstall", "--dry-run", "--restore"],
        ):
            res = subprocess.run([sys.executable, str(CLI_PATH), *args], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"failed {args}: {res.stderr}")

    def test_bootstrap_requires_explicit_flags_and_helpers_work(self):
        no_flags = subprocess.run([sys.executable, str(CLI_PATH), "bootstrap"], capture_output=True, text=True)
        self.assertNotEqual(no_flags.returncode, 0)
        self.assertIn("no bootstrap flags", no_flags.stderr.lower())

        # zshenv add + idempotency + clean removal preserving existing lines
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            zshenv = home / ".zshenv"
            zshenv.write_text("export FOO=bar\n", encoding="utf-8")
            msg1 = bootstrap.bootstrap_zshenv_homebrew(home, has_homebrew=True)
            self.assertIn("added", msg1)
            self.assertIn("/opt/homebrew/bin", zshenv.read_text(encoding="utf-8"))
            self.assertIn("export FOO=bar", zshenv.read_text(encoding="utf-8"))
            msg2 = bootstrap.bootstrap_zshenv_homebrew(home, has_homebrew=True)
            self.assertIn("already configured", msg2)
            self.assertTrue(bootstrap.remove_zshenv_homebrew_block(home))
            cleaned = zshenv.read_text(encoding="utf-8")
            self.assertEqual(cleaned, "export FOO=bar\n")
            self.assertFalse(bootstrap.remove_zshenv_homebrew_block(home))

        # Ethernet-first network service ordering
        wifi_first = (
            "An asterisk (*) denotes that a network service is disabled.\n"
            "(1) Wi-Fi\n(Hardware Port: Wi-Fi, Device: en1)\n\n"
            "(2) Thunderbolt Bridge\n(Hardware Port: Thunderbolt Bridge, Device: bridge0)\n\n"
            "(3) Ethernet\n(Hardware Port: Ethernet, Device: en0)\n\n"
            "(*) Tailscale\n(Hardware Port: io.tailscale.ipn.macsys, Device: )\n"
        )
        ordered, changed = bootstrap.compute_ethernet_first_order(wifi_first)
        self.assertTrue(changed)
        self.assertEqual(ordered, ["Ethernet", "Wi-Fi", "Thunderbolt Bridge", "Tailscale"])

        eth_already_first = (
            "(1) Ethernet\n(Hardware Port: Ethernet, Device: en0)\n\n"
            "(2) Wi-Fi\n(Hardware Port: Wi-Fi, Device: en1)\n"
        )
        _, changed_noop = bootstrap.compute_ethernet_first_order(eth_already_first)
        self.assertFalse(changed_noop)

        # Interactive bootstrap commands refuse non-TTY when not dry-run
        if sys.platform == "darwin":
            non_tty = subprocess.run(
                [sys.executable, str(CLI_PATH), "bootstrap", "--disable-screen-lock"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(non_tty.returncode, 0)
            self.assertIn("interactive terminal", non_tty.stderr.lower())

    def test_invalid_config_exits_cleanly_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"unknown_section": true}', encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(CLI_PATH), "preview", "--config", str(bad)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn("Traceback", res.stderr)
            self.assertIn("error:", res.stderr.lower())

    def test_mdm_profiles_generation_and_plutil_lint(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = subprocess.run(
                [sys.executable, str(CLI_PATH), "mdm-profiles", "--out-dir", tmp],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            pppc = Path(tmp) / "pppc.mobileconfig"
            quiet = Path(tmp) / "server-quiet.mobileconfig"
            self.assertTrue(pppc.is_file())
            self.assertTrue(quiet.is_file())
            if shutil.which("plutil"):
                for p in (pppc, quiet):
                    lint = subprocess.run(["plutil", "-lint", str(p)], capture_output=True, text=True)
                    self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)


class TestBackup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "backup.json"
        patcher = mock.patch.object(backup, "backup_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = config.load_config(None)

    def test_each_module_is_captured_once_when_first_applied(self):
        with mock.patch.dict(backup.CAPTURE, {"ui": lambda: [], "git": lambda: {"core.fsmonitor": "true"}}):
            backup.save_backup(self.cfg, ["ui"], dry_run=False)
            self.assertNotIn("git", backup.load_backup(self.path))
            backup.save_backup(self.cfg, ["git"], dry_run=False)
        with mock.patch.dict(backup.CAPTURE, {"git": lambda: {"core.fsmonitor": "false"}}):
            backup.save_backup(self.cfg, ["git"], dry_run=False)
        self.assertEqual(backup.load_backup(self.path)["git"], {"core.fsmonitor": "true"})

    def test_corrupt_backup_blocks_apply_and_is_kept(self):
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            backup.save_backup(self.cfg, ["git"], dry_run=False)
        self.assertEqual(len(backup.restore_backup(self.cfg, dry_run=False)), 1)
        self.assertTrue(self.path.exists())

    def test_restore_commands_cover_every_power_source_and_unset_keys(self):
        profiles = backup.parse_pmset_custom("Battery Power:\n sleep 1\nAC Power:\n sleep 0\n womp 1\nUPS Power:\n sleep 5\n")
        self.assertEqual(profiles, {"-b": {"sleep": "1"}, "-c": {"sleep": "0", "womp": "1"}, "-u": {"sleep": "5"}})
        commands = [c for c, _ in backup.restore_commands({
            "power": {"pmset": profiles, "restart_on_freeze": False, "software_update": {"AutomaticDownload": "1", "ConfigDataInstall": None}},
            "spotlight": ["/System/Volumes/Data"],
            "ui": [{"domain": "d", "key": "k", "type": "bool", "current_host": True, "value": "0"}],
            "git": {"core.fsmonitor": None},
        })]
        plist = system.SOFTWARE_UPDATE_PLIST
        for expected in (
            ["/usr/bin/pmset", "-u", "sleep", "5"],
            ["/usr/sbin/systemsetup", "-setrestartfreeze", "off"],
            ["/usr/bin/defaults", "write", plist, "AutomaticDownload", "-bool", "true"],
            ["/usr/bin/defaults", "delete", plist, "ConfigDataInstall"],
            ["/usr/bin/mdutil", "-i", "on", "/System/Volumes/Data"],
            ["/usr/bin/defaults", "-currentHost", "write", "d", "k", "-bool", "false"],
            ["git", "config", "--global", "--unset", "core.fsmonitor"],
        ):
            self.assertIn(expected, commands)

    def test_capture_records_only_what_apply_changes_and_refuses_unknown_states(self):
        status = "/:\n\tIndexing enabled. \n/System/Volumes/Data:\n\tIndexing enabled. \n/Volumes/Off:\n\tIndexing and searching disabled.\n/Volumes/Odd:\n\tError: unknown indexing state."
        with mock.patch.object(backup, "cmd_out", return_value=(0, status)):
            self.assertEqual(backup._capture_spotlight(), ["/", "/System/Volumes/Data"])
        for failed in ((1, "timed out"), (0, "")):
            with mock.patch.object(backup, "cmd_out", return_value=failed), self.assertRaises(RuntimeError):
                backup._capture_spotlight()

        with mock.patch.object(backup, "cmd_out", return_value=(1, "")):
            self.assertEqual(set(backup._capture_git().values()), {None})
        with mock.patch.object(backup, "cmd_out", return_value=(1, "timed out")), self.assertRaises(RuntimeError):
            backup._capture_git()

        pmset = (0, "Battery Power:\n sleep 1\nAC Power:\n sleep 0")
        with mock.patch.object(backup, "cmd_out", return_value=pmset), mock.patch.object(
            backup, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "Restart After Freeze: On", "")
        ), mock.patch.object(backup, "_read_default", return_value=None), mock.patch.object(backup, "has_battery") as battery:
            battery.return_value = True
            self.assertEqual(backup._capture_power()["pmset"], {"-c": {"sleep": "0"}})
            battery.return_value = False
            self.assertEqual(set(backup._capture_power()["pmset"]), {"-b", "-c"})

    def test_failed_restore_keeps_the_backup_but_an_absent_key_is_fine(self):
        self.path.write_text(json.dumps({"modules": {"git": {"core.fsmonitor": None}}}), encoding="utf-8")
        with mock.patch.object(backup, "run_cmd", return_value=subprocess.CompletedProcess([], 1, "", "permission denied")):
            self.assertEqual(len(backup.restore_backup(self.cfg, dry_run=False)), 1)
        self.assertTrue(self.path.exists())
        with mock.patch.object(backup, "run_cmd", return_value=subprocess.CompletedProcess([], 5, "", "")):
            self.assertEqual(backup.restore_backup(self.cfg, dry_run=False), [])
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
