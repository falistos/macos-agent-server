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

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from macos_agent_server import bootstrap, config, inspect as host_inspect, mdm, modules, plists  # noqa: E402

CLI_PATH = REPO_ROOT / "macos-agent-server"


class TestConfigAndSelection(unittest.TestCase):
    def test_example_config_matches_safe_defaults(self):
        cfg = config.load_config(str(REPO_ROOT / "config.example.json"))
        self.assertEqual(cfg["label_prefix"], "local.macos-agent-server")
        self.assertEqual(cfg["sysctl"]["somaxconn"], 2048)
        self.assertEqual(cfg["sysctl"]["launchd_maxfiles_soft"], 65536)
        self.assertEqual(cfg["tidy"]["unquarantine_casks"], "off")
        self.assertFalse(cfg["tidy"]["docker_builder_prune"])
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

            bad_unq = Path(tmp) / "bad_unq.json"
            bad_unq.write_text(json.dumps({"tidy": {"unquarantine_casks": 123}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load_config(str(bad_unq))

    def test_disk_threshold_scaling(self):
        self.assertEqual(config.recommended_disk_thresholds(256), (40, 20))
        self.assertEqual(config.recommended_disk_thresholds(512), (80, 40))
        self.assertEqual(config.recommended_disk_thresholds(2000), (120, 60))

    def test_default_selection_is_non_destructive_core_only(self):
        selected = modules.select_modules(None, None)
        self.assertEqual(selected, ["power", "sysctl", "spotlight", "ui", "git"])
        for opt_in in ("bloat", "fseventsd", "tidy", "reaper", "pf", "ssh", "tmux"):
            self.assertNotIn(opt_in, selected)

    def test_include_flags_add_opt_in_modules(self):
        with_maint = modules.select_modules(None, None, include_maintenance=True)
        for mod in ("bloat", "fseventsd", "tidy", "reaper"):
            self.assertIn(mod, with_maint)
        self.assertNotIn("pf", with_maint)
        self.assertNotIn("ssh", with_maint)
        self.assertNotIn("tmux", with_maint)

        with_all = modules.select_modules(
            None, None, include_maintenance=True, include_pf=True, include_ssh=True, include_tmux=True
        )
        self.assertIn("pf", with_all)
        self.assertIn("ssh", with_all)
        self.assertIn("tmux", with_all)

    def test_only_and_skip(self):
        selected = modules.select_modules("power,git,pf,ssh", "git")
        self.assertEqual(selected, ["power", "pf", "ssh"])

    def test_unknown_module_raises(self):
        with self.assertRaises(ValueError):
            modules.select_modules("nonexistent", None)


class TestNetworkInspection(unittest.TestCase):
    def test_has_tailscale_utun_ip_rejects_lan_100_and_non_cgnat(self):
        # Classic P0.6 false positive: 192.168.100.5 on en0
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
            "tailscale": {"active": True, "boot_daemon": "tailscaled", "key_expiry": None},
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
        self.assertIn("pass in quick on en0 proto tcp from 10.0.0.50 to any port { 22, 5900 }", rules)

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

    def test_root_support_dir_is_root_owned_library_path(self):
        support = plists.root_support_dir("local.macos-agent-server")
        self.assertEqual(str(support), "/Library/Application Support/local.macos-agent-server")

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
            plists.build_limit_maxfiles_plist(cfg),
            plists.build_headless_boot_plist(cfg),
            plists.build_fseventsd_plist(cfg, str(support / "fseventsd-recycle")),
            plists.build_pf_plist(cfg, "/etc/pf.anchors/local.macos-agent-server.lan"),
            plists.build_bloat_plist(cfg, "/Users/example/.local/bin/macos-agent-server-headless-harden"),
            plists.build_tidy_plist(cfg, "/Users/example/.local/bin/macos-agent-server-tidy", home),
            plists.build_reaper_plist(cfg, "/Users/example/.local/bin/macos-agent-server-reaper", home),
            plists.build_tmux_plist(cfg, home),
        ]
        for pl in generated:
            parsed = plistlib.loads(plistlib.dumps(pl))
            self.assertEqual(parsed["Label"], pl["Label"])
            self.assertTrue(parsed["Label"].startswith("local.macos-agent-server."))

        # tmux plist: Interactive, KeepAlive, raised SoftResourceLimits.NumberOfFiles
        tmux_pl = generated[8]
        self.assertEqual(tmux_pl["ProcessType"], "Interactive")
        self.assertIs(tmux_pl["KeepAlive"], True)
        self.assertEqual(tmux_pl["SoftResourceLimits"]["NumberOfFiles"], 1048576)

        # PF daemon uses `pfctl -e` (not `-E` token which disables on exit)
        pf_cmd = " ".join(generated[4]["ProgramArguments"])
        self.assertIn("/sbin/pfctl -e", pf_cmd)
        self.assertNotIn(" -E", pf_cmd)

        # Tidy & Reaper plists: RunAtLoad=False, ProcessType=Background, LowPriorityIO=True on tidy
        self.assertIs(generated[6]["RunAtLoad"], False)
        self.assertEqual(generated[6]["ProcessType"], "Background")
        self.assertIs(generated[6]["LowPriorityIO"], True)
        self.assertIs(generated[7]["RunAtLoad"], False)
        self.assertEqual(generated[7]["ProcessType"], "Background")

        # Tidy env passes UTF-8 locale, explicit "none" for empty root lists, and safe defaults
        tidy_env = generated[6]["EnvironmentVariables"]
        self.assertEqual(tidy_env["LANG"], "en_US.UTF-8")
        self.assertEqual(tidy_env["AGENT_TIDY_SKIP_CLEANERS"], "cargo,gradle")
        self.assertEqual(tidy_env["AGENT_TIDY_CHECKOUTS"], "none")
        self.assertEqual(tidy_env["AGENT_TIDY_WORKTREES"], "none")
        self.assertEqual(tidy_env["AGENT_TIDY_DOCKER_BUILDER_PRUNE"], "0")
        self.assertEqual(tidy_env["AGENT_TIDY_TRIM_ALL_LOGS"], "0")
        self.assertEqual(tidy_env["AGENT_TIDY_UNQUARANTINE_CASKS"], "off")

        # Reaper env
        reaper_env = generated[7]["EnvironmentVariables"]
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

    def test_uninstall_never_uses_rm_rf_and_surfaces_restore_errors(self):
        from unittest import mock

        cfg = config.load_config(None)
        cfg["label_prefix"] = "ExampleVendor"
        recorded: list[list[str]] = []

        def fake_run(args, *, sudo=False, dry_run=False, check=False):
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(modules, "run_cmd", side_effect=fake_run):
            modules.uninstall_all(cfg, dry_run=True, re_enable_spotlight=False, restore_backup=False)
        for cmd in recorded:
            self.assertNotEqual(cmd[:2], ["rm", "-rf"], f"rm -rf must never be used: {cmd}")
        self.assertTrue(
            any(cmd == ["rm", "-f", "/Library/Application Support/ExampleVendor/fseventsd-recycle"] for cmd in recorded)
        )
        self.assertTrue(
            any(cmd == ["rmdir", "/Library/Application Support/ExampleVendor"] for cmd in recorded)
        )

        # Simulate failing restore commands -> uninstall_all MUST report non-empty errors
        def failing_run(args, *, sudo=False, dry_run=False, check=False):
            return subprocess.CompletedProcess(args, 1, "", "simulated failure")

        with tempfile.TemporaryDirectory() as tmp:
            bfile = Path(tmp) / "backup.json"
            bfile.write_text(
                json.dumps({"applied_modules": ["power", "bloat"], "pmset_profiles": {"ac": {"sleep": "1"}}}),
                encoding="utf-8",
            )
            with mock.patch.object(modules, "backup_path", return_value=bfile), mock.patch.object(
                modules, "run_cmd", side_effect=failing_run
            ):
                errs = modules.uninstall_all(cfg, dry_run=False, re_enable_spotlight=False, restore_backup=True)
            self.assertGreater(len(errs), 0)
            # Backup must NOT be deleted when restore had errors
            self.assertTrue(bfile.exists())

    def test_uninstall_restore_normalizes_bools_scopes_modules_and_checks_unset_errors(self):
        from unittest import mock

        cfg = config.load_config(None)
        recorded: list[list[str]] = []

        def ok_run(args, *, sudo=False, dry_run=False, check=False):
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        # 1. Backup with ONLY `ui` applied: bool "1"/"0" MUST normalize to "true"/"false", and pmset/bloat/git untouched
        with tempfile.TemporaryDirectory() as tmp:
            bfile = Path(tmp) / "backup.json"
            bfile.write_text(
                json.dumps({
                    "applied_modules": ["ui"],
                    "pmset_profiles": {"ac": {"sleep": "1"}},
                    "git": {"core.fsmonitor": None},
                    "ui": [
                        {"domain": "NSGlobalDomain", "key": "NSAutomaticWindowAnimationsEnabled", "type": "bool", "current_host": False, "existed": True, "value": "1"},
                        {"domain": "com.apple.finder", "key": "DisableAllAnimations", "type": "bool", "current_host": False, "existed": True, "value": "0"},
                    ],
                }),
                encoding="utf-8",
            )
            with mock.patch.object(modules, "backup_path", return_value=bfile), mock.patch.object(
                modules, "run_cmd", side_effect=ok_run
            ), mock.patch.object(modules, "_tmux_has_active_sessions", return_value=False):
                errs = modules.uninstall_all(cfg, dry_run=False, re_enable_spotlight=False, restore_backup=True)
            self.assertEqual(errs, [])
            self.assertIn(
                ["/usr/bin/defaults", "write", "NSGlobalDomain", "NSAutomaticWindowAnimationsEnabled", "-bool", "true"],
                recorded,
            )
            self.assertIn(
                ["/usr/bin/defaults", "write", "com.apple.finder", "DisableAllAnimations", "-bool", "false"],
                recorded,
            )
            self.assertFalse(any(cmd[0] == "/usr/bin/pmset" for cmd in recorded))
            self.assertFalse(any(cmd[:2] == ["/bin/launchctl", "enable"] for cmd in recorded))
            self.assertFalse(any(cmd[0] == "git" for cmd in recorded))

        # 2. Missing backup -> must NOT re-enable 24 Apple bloat agents
        recorded.clear()
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.json"
            with mock.patch.object(modules, "backup_path", return_value=missing), mock.patch.object(
                modules, "run_cmd", side_effect=ok_run
            ), mock.patch.object(modules, "_tmux_has_active_sessions", return_value=False):
                errs = modules.uninstall_all(cfg, dry_run=False, re_enable_spotlight=False, restore_backup=True)
            self.assertEqual(errs, [])
            self.assertFalse(any(cmd[:2] == ["/bin/launchctl", "enable"] for cmd in recorded))

        # 3. Failing `git --unset` (rc=1, not 5) must surface error and preserve backup
        def git_fail_run(args, *, sudo=False, dry_run=False, check=False):
            if args[:3] == ["git", "config", "--global"]:
                return subprocess.CompletedProcess(args, 1, "", "permission denied")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            bfile = Path(tmp) / "backup.json"
            bfile.write_text(
                json.dumps({"applied_modules": ["git"], "git": {"core.fsmonitor": None}}),
                encoding="utf-8",
            )
            with mock.patch.object(modules, "backup_path", return_value=bfile), mock.patch.object(
                modules, "run_cmd", side_effect=git_fail_run
            ), mock.patch.object(modules, "_tmux_has_active_sessions", return_value=False):
                errs = modules.uninstall_all(cfg, dry_run=False, re_enable_spotlight=False, restore_backup=True)
            self.assertTrue(any("git" in e for e in errs))
            self.assertTrue(bfile.exists())

    def test_apply_tmux_preserves_live_sessions_and_check_tmux_requires_running(self):
        from unittest import mock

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
                modules, "_tmux_has_active_sessions", return_value=True
            ), mock.patch.object(modules, "bootstrap_agent") as mock_boot:
                modules.apply_tmux(cfg2, dry_run=False)
                mock_boot.assert_not_called()
            self.assertEqual(plistlib.loads(pdest.read_bytes())["SoftResourceLimits"]["NumberOfFiles"], 2097152)

        # check_tmux rejects loaded-but-not-running service
        from macos_agent_server import checks as mas_checks

        with mock.patch.object(mas_checks, "cmd_out", return_value=(0, "state = not running\nlast exit code = 0\n")):
            res = mas_checks.check_tmux(cfg)
            self.assertFalse(res[0][1])
        with mock.patch.object(mas_checks, "cmd_out", return_value=(0, "state = running\npid = 4242\n")):
            res = mas_checks.check_tmux(cfg)
            self.assertTrue(res[0][1])

    def test_inspect_skips_ipv6_link_local_zone_id_for_rescue_lan_ip(self):
        from unittest import mock

        for ip in ("fe80::1%en0", "::1", "fd7a:115c:a1e0::1234"):
            with mock.patch.dict(os.environ, {"SSH_CLIENT": f"{ip} 55555 22"}):
                data = host_inspect.inspect_host(redact=False)
            self.assertEqual(data["recommended_config"]["pf"]["rescue_lan_ip"], "", f"should skip {ip}")
            config.validate_config(data["recommended_config"])

    def test_pf_rollback_executes_even_when_pty_closes_with_eio(self):
        import errno
        from unittest import mock

        cfg = config.load_config(None)
        cfg["pf"]["rescue_lan_ip"] = "192.168.1.50"
        rollback_cmds: list[list[str]] = []

        def fake_run(args, *, sudo=False, dry_run=False, check=False):
            rollback_cmds.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        # Simulate closed PTY immediately after daemon load: even the FIRST print() raises OSError(EIO)
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        fake_stdin.readline.return_value = ""
        with mock.patch.object(modules, "install_file"), mock.patch.object(
            modules, "bootstrap_daemon"
        ), mock.patch.object(modules, "run_cmd", side_effect=fake_run), mock.patch.object(
            modules.select, "select", return_value=([fake_stdin], [], [])
        ), mock.patch.object(
            modules.sys, "stdin", fake_stdin
        ), mock.patch(
            "builtins.print", side_effect=OSError(errno.EIO, "Input/output error")
        ):
            with self.assertRaises(RuntimeError):
                modules.apply_pf(cfg, dry_run=False, rollback_seconds=10)

        self.assertTrue(any(cmd[:2] == ["/sbin/pfctl", "-a"] and "-F" in cmd for cmd in rollback_cmds))
        self.assertTrue(any(cmd[:2] == ["launchctl", "bootout"] for cmd in rollback_cmds))
        self.assertTrue(any(cmd[:2] == ["rm", "-f"] for cmd in rollback_cmds))

        # CLI top-level error handler must also survive OSError(EIO) on stderr
        from macos_agent_server import cli as mas_cli

        with mock.patch.object(mas_cli, "_run_cli", side_effect=RuntimeError("rolled back")), mock.patch(
            "builtins.print", side_effect=OSError(errno.EIO, "Input/output error")
        ):
            self.assertEqual(mas_cli.main(["apply"]), 2)

    def test_tmux_has_active_sessions_ignores_outer_tmux_env_and_empty_output(self):
        from unittest import mock

        seen_envs: list[dict[str, str] | None] = []

        def fake_out(args, *, env=None):
            seen_envs.append(env)
            return 0, ""

        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-other/sock,123,0"}), mock.patch.object(
            modules, "_out_with_env", side_effect=fake_out
        ):
            # Empty stdout even with rc=0 -> no active sessions
            self.assertFalse(modules._tmux_has_active_sessions("/opt/homebrew/bin/tmux"))
            self.assertIsNotNone(seen_envs[-1])
            self.assertNotIn("TMUX", seen_envs[-1])

        with mock.patch.object(modules, "_out_with_env", return_value=(0, "main: 1 windows (created Sat)")):
            self.assertTrue(modules._tmux_has_active_sessions("/opt/homebrew/bin/tmux"))

    def test_legacy_backup_without_applied_modules_skips_bloat_and_defaults_read_error_preserves_backup(self):
        from unittest import mock

        cfg = config.load_config(None)
        recorded: list[list[str]] = []

        def fail_delete(args, *, sudo=False, dry_run=False, check=False):
            recorded.append(list(args))
            if len(args) >= 2 and args[1] == "delete":
                return subprocess.CompletedProcess(args, 1, "", "permission denied")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            bfile = Path(tmp) / "legacy.json"
            bfile.write_text(
                json.dumps({
                    "ui": [
                        {"domain": "com.apple.finder", "key": "DisableAllAnimations", "type": "bool", "current_host": False, "existed": False, "value": None}
                    ]
                }),
                encoding="utf-8",
            )
            with mock.patch.object(modules, "backup_path", return_value=bfile), mock.patch.object(
                modules, "run_cmd", side_effect=fail_delete
            ), mock.patch.object(
                modules, "_out", return_value=(1, "cfprefsd error")
            ), mock.patch.object(
                modules, "_tmux_has_active_sessions", return_value=False
            ):
                errs = modules.uninstall_all(cfg, dry_run=False, re_enable_spotlight=False, restore_backup=True)
            self.assertFalse(any(cmd[:2] == ["/bin/launchctl", "enable"] for cmd in recorded))
            self.assertTrue(any("DisableAllAnimations" in e for e in errs))
            self.assertTrue(bfile.exists())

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
            self.assertEqual(parsed["tidy"]["unquarantine_casks"], "off")
            self.assertFalse(parsed["tidy"]["docker_builder_prune"])

    def test_list_explain_preview_dry_run_and_uninstall(self):
        for args in (
            ["list-modules"],
            ["list-modules", "--json"],
            ["explain"],
            ["explain", "reaper"],
            ["explain", "ssh"],
            ["explain", "tmux"],
            ["preview", "--config", str(REPO_ROOT / "config.example.json")],
            ["preview", "--only", "tidy", "--level", "pressure", "--config", str(REPO_ROOT / "config.example.json")],
            [
                "bootstrap", "--dry-run", "--zshenv-homebrew", "--screen-sharing",
                "--ethernet-first", "--disable-screen-lock", "--auto-login", "--disable-filevault",
            ],
            ["apply", "--dry-run", "--include-maintenance", "--include-pf", "--include-ssh", "--include-tmux", "--config", str(REPO_ROOT / "config.example.json")],
            ["uninstall", "--dry-run", "--restore", "--re-enable-spotlight"],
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


if __name__ == "__main__":
    unittest.main()
