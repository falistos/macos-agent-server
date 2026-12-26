"""CLI entrypoint for macos-agent-server."""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from . import VERSION
from .bootstrap import (
    bootstrap_auto_login,
    bootstrap_disable_filevault,
    bootstrap_disable_screen_lock,
    bootstrap_ethernet_first,
    bootstrap_screen_sharing,
    bootstrap_zshenv_homebrew,
)
from .config import load_config
from .inspect import inspect_host
from .mdm import (
    build_pppc_profile,
    build_server_quiet_profile,
    discover_installed_mdm_apps,
    extract_code_identity,
)
from .modules import (
    APPLY_HANDLERS,
    CHECK_HANDLERS,
    MODULE_MAP,
    MODULES,
    SCRIPTS_DIR,
    apply_pf,
    preflight_apply,
    save_baseline_backup,
    select_modules,
    uninstall_all,
)
from .plists import reaper_env, tidy_env


def _run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="macos-agent-server",
        description="Turn a fresh Apple Silicon Mac into an always-on, self-healing server for AI agents.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="Read-only host discovery (hardware, boot/FileVault, remote access, tools, readiness)")
    p_inspect.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON (includes structured readiness checklist)")
    p_inspect.add_argument("--readiness", action="store_true", help="Print the full unattended-boot readiness checklist with security trade-offs")
    p_inspect.add_argument("--redact", action="store_true", help="Redact personal paths, usernames, and IP/DNS details for public sharing")

    p_init = sub.add_parser("init-config", help="Generate a config.json tailored to this Mac from live inspection")
    p_init.add_argument("--output", "-o", default="config.json", help="Output path (default: config.json, use '-' for stdout)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing output file")

    p_list = sub.add_parser("list-modules", help="List available hardening and maintenance modules")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")

    p_explain = sub.add_parser("explain", help="Explain why each module exists and what failure mode it fixes")
    p_explain.add_argument("module", nargs="?", help="Optional module name (omit to explain all)")

    p_preview = sub.add_parser("preview", help="Dry-run tidy and reaper with your config to preview every file/process target")
    p_preview.add_argument("--config", help="Path to JSON config file")
    p_preview.add_argument("--only", choices=("tidy", "reaper"), help="Preview only tidy or reaper")
    p_preview.add_argument("--level", choices=("routine", "pressure", "critical"), default="routine", help="Disk pressure tier to preview for tidy")

    p_boot = sub.add_parser(
        "bootstrap",
        help="One-time unattended-boot prep (explicit opt-in flags: ~/.zshenv, Screen Sharing, Ethernet order, TTY FileVault/AutoLogin/ScreenLock)",
    )
    p_boot.add_argument("--zshenv-homebrew", action="store_true", help="Add reversible /opt/homebrew/bin PATH block to ~/.zshenv")
    p_boot.add_argument("--screen-sharing", action="store_true", help="Enable Apple Screen Sharing; disable ARD and legacy 8-char DES VNC (sudo)")
    p_boot.add_argument("--ethernet-first", action="store_true", help="Move enabled Ethernet ahead of Wi-Fi in network service order (sudo)")
    p_boot.add_argument("--disable-screen-lock", action="store_true", help="Disable screen lock on wake/screensaver via sysadminctl (interactive TTY)")
    p_boot.add_argument("--auto-login", action="store_true", help="Enable macOS Automatic Login for current user via sysadminctl (sudo + interactive TTY, requires FileVault off)")
    p_boot.add_argument("--disable-filevault", action="store_true", help="Disable FileVault via fdesetup disable (sudo + interactive TTY)")
    p_boot.add_argument("--dry-run", action="store_true", help="Print actions and trade-offs without modifying the system")

    p_apply = sub.add_parser("apply", help="Apply selected modules (default: non-destructive system baseline only)")
    p_apply.add_argument("--config", help="Path to JSON config file (overrides defaults)")
    p_apply.add_argument("--only", help="Comma-separated list of modules to run")
    p_apply.add_argument("--skip", help="Comma-separated list of modules to skip")
    p_apply.add_argument("--include-maintenance", action="store_true", help="Also enable opt-in bloat, fseventsd, tidy, reaper")
    p_apply.add_argument("--include-pf", action="store_true", help="Also apply opt-in LAN PF firewall anchor")
    p_apply.add_argument("--include-ssh", action="store_true", help="Also apply opt-in key-only SSH hardening drop-in")
    p_apply.add_argument("--include-tmux", action="store_true", help="Also install opt-in launchd-managed persistent tmux server")
    p_apply.add_argument("--pf-rollback-seconds", type=int, default=0, help="Auto-flush PF anchor after N seconds unless cancelled")
    p_apply.add_argument("--dry-run", action="store_true", help="Print actions without modifying the system")

    p_check = sub.add_parser("check", help="Read-only drift audit against configured targets")
    p_check.add_argument("--config", help="Path to JSON config file")
    p_check.add_argument("--only", help="Comma-separated list of modules to check")
    p_check.add_argument("--skip", help="Comma-separated list of modules to skip")
    p_check.add_argument("--include-maintenance", action="store_true", help="Also check opt-in maintenance modules")
    p_check.add_argument("--include-pf", action="store_true", help="Also check opt-in LAN PF firewall anchor")
    p_check.add_argument("--include-ssh", action="store_true", help="Also check opt-in SSH hardening drop-in")
    p_check.add_argument("--include-tmux", action="store_true", help="Also check opt-in launchd-managed tmux server")
    p_check.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")

    p_mdm = sub.add_parser("mdm-profiles", help="Generate least-privilege PPPC + server-quiet .mobileconfig files")
    p_mdm.add_argument("--out-dir", required=True, help="Directory where .mobileconfig files will be written")
    p_mdm.add_argument("--config", help="Path to JSON config file")
    p_mdm.add_argument("--app", action="append", default=[], help="Extra .app or binary path to inspect via codesign")
    p_mdm.add_argument("--grant-fda-to-apps", action="store_true", help="Also grant Full Disk Access to non-terminal apps/scripts")
    p_mdm.add_argument("--no-builtins", action="store_true", help="Omit built-in sshd-keygen-wrapper/osascript/python3 entries from PPPC")
    p_mdm.add_argument("--org-name", help="Override PayloadOrganization")
    p_mdm.add_argument("--prefix", help="Override PayloadIdentifier prefix")

    p_un = sub.add_parser("uninstall", help="Unload and remove installed daemons, agents, PF/SSH configs, and scripts")
    p_un.add_argument("--config", help="Path to JSON config file")
    p_un.add_argument("--dry-run", action="store_true", help="Print actions without removing files")
    p_un.add_argument("--restore", action="store_true", help="Restore pre-apply pmset/defaults/git/SoftwareUpdate backup and re-enable Apple agents")
    p_un.add_argument("--re-enable-spotlight", action="store_true", help="Also re-enable Spotlight indexing")

    args = parser.parse_args(argv)

    if args.command == "inspect":
        data = inspect_host(redact=args.redact)
        if args.as_json:
            print(json.dumps(data, indent=2))
            return 0
        hw = data["hardware"]
        boot = data["boot"]
        det = data["detected"]
        mf = det["launchctl_maxfiles"]
        mf_str = f"{mf['soft']}/{mf['hard']}" if mf.get("soft") else "unknown"
        orb = det["orbstack"]
        orb_str = (
            f"{orb['memory_mib']}MiB/{orb['cpu']}cpu" if orb.get("memory_mib") and orb.get("cpu") else ("installed" if orb["installed"] else "no")
        )
        ra = det.get("remote_access") or {}
        ssh_str = "on" if ra.get("ssh_enabled") else ("off" if ra.get("ssh_enabled") is False else "unknown")
        vnc_str = "on" if ra.get("screen_sharing_enabled") else ("off" if ra.get("screen_sharing_enabled") is False else "unknown")
        ts = det["tailscale"]
        ts_meta = f"daemon={ts.get('boot_daemon') or 'none'}, key_expiry={ts['key_expiry'] or 'off'}"
        sl = boot.get("screen_lock_on")
        sl_str = "on" if sl is True else ("off" if sl is False else "unknown")
        pn = det.get("primary_network") or {}
        pn_str = f"{pn['interface']} ({pn['type'] or 'unknown'})" if pn.get("interface") else "unknown"
        print(f"Host:             macOS {hw['macos_version'] or hw['platform']} ({hw['arch']}) | RAM: {hw['ram_gb']} GB | Disk: {hw['disk_free_gb']}/{hw['disk_total_gb']} GB free | Battery: {'yes' if hw['has_battery'] else 'no'}")
        print(f"Boot readiness:   FileVault={'on' if boot['filevault_on'] else 'off'} | AutoLogin={boot['auto_login_user'] or 'none'} | ScreenLock={sl_str} | GUI session={'yes' if boot['gui_session_available'] else 'no'} | sudo -n={'yes' if boot['sudo_noninteractive'] else 'no'}")
        print(f"Remote access:    SSH={ssh_str} (keys={det['ssh_authorized_keys_count']}) | Screen Sharing={vnc_str} | Tailscale={'active' if ts['active'] else 'off'} ({ts_meta})")
        print(f"Network & MDM:    Primary={pn_str} | LAN={', '.join(det['lan_interfaces'])} | MDM={'enrolled' if det['mdm']['enrolled'] else 'no'}")
        print(f"AI CLIs:          {', '.join(det['ai_clis']) or 'none detected'}")
        print(f"Tooling:          {', '.join(det['package_managers']) or 'none'} | tmux={'yes' if det['tmux_installed'] else 'no'} | OrbStack={orb_str}")
        print(f"Checkouts:        {', '.join(det['checkout_roots']) or 'none detected'}")
        print(f"Worktrees:        {', '.join(det['worktree_roots']) or 'none detected'}")
        print(f"System details:   launchd maxfiles={mf_str} | APFS snapshots={det['apfs_local_snapshots']} | Displays={len(det['displays'])} | ~/.zshenv brew={'yes' if det['zshenv_has_homebrew'] else 'no'}")
        rec = data["recommended_config"]["tidy"]
        print(f"Suggested tidy:   low_gb={rec['low_gb']}, alert_gb={rec['alert_gb']}")
        if args.readiness:
            print("\nUnattended Boot & Remote Access Readiness:")
            for item in data["readiness"]:
                tag = item["status"].upper().ljust(4)
                print(f"  [{tag}] {item['id']:<20} {item['summary']}")
                if item["status"] != "ok":
                    print(f"         Trade-off: {item['security_tradeoff']}")
                    if item["action"]:
                        print(f"         Action:    {item['action']}")
        for w in data["warnings"]:
            print(f"WARNING: {w}")
        return 0

    if args.command == "init-config":
        data = inspect_host()
        rendered = json.dumps(data["recommended_config"], indent=2) + "\n"
        if args.output == "-":
            sys.stdout.write(rendered)
            return 0
        out_path = Path(args.output)
        if out_path.exists() and not args.force:
            raise ValueError(f"{out_path} already exists (use --force to overwrite).")
        out_path.write_text(rendered, encoding="utf-8")
        print(f"Wrote tailored config to {out_path}")
        for w in data["warnings"]:
            print(f"WARNING: {w}")
        return 0

    if args.command == "list-modules":
        if args.as_json:
            print(json.dumps([asdict(m) for m in MODULES], indent=2))
            return 0
        print(f"{'MODULE':<12} {'SUDO':<6} {'DEFAULT':<9} DESCRIPTION")
        for m in MODULES:
            print(f"{m.name:<12} {'yes' if m.sudo else 'no':<6} {'opt-in' if m.opt_in else 'yes':<9} {m.summary}")
        return 0

    if args.command == "explain":
        if args.module:
            if args.module not in MODULE_MAP:
                raise ValueError(f"Unknown module {args.module!r}")
            targets = [MODULE_MAP[args.module]]
        else:
            targets = list(MODULES)
        for m in targets:
            flags = f"sudo={'yes' if m.sudo else 'no'}, default={'opt-in' if m.opt_in else 'yes'}"
            print(f"[{m.name}] ({flags})")
            print(f"  What: {m.summary}")
            print(f"  Why:  {m.why}\n")
        print("Full per-setting rationale and rollback guide: docs/RATIONALE.md")
        return 0

    if args.command == "bootstrap":
        actions = [
            (args.zshenv_homebrew, "zshenv-homebrew", lambda: bootstrap_zshenv_homebrew(dry_run=args.dry_run)),
            (args.screen_sharing, "screen-sharing", lambda: bootstrap_screen_sharing(dry_run=args.dry_run)),
            (args.ethernet_first, "ethernet-first", lambda: bootstrap_ethernet_first(dry_run=args.dry_run)),
            (args.disable_filevault, "disable-filevault", lambda: bootstrap_disable_filevault(dry_run=args.dry_run)),
            (args.auto_login, "auto-login", lambda: bootstrap_auto_login(dry_run=args.dry_run)),
            (args.disable_screen_lock, "disable-screen-lock", lambda: bootstrap_disable_screen_lock(dry_run=args.dry_run)),
        ]
        chosen = [(label, fn) for enabled, label, fn in actions if enabled]
        if not chosen:
            raise ValueError(
                "No bootstrap flags specified. Pass one or more explicit flags "
                "(--zshenv-homebrew, --screen-sharing, --ethernet-first, --disable-screen-lock, --auto-login, --disable-filevault)."
            )
        if not args.dry_run:
            if sys.platform != "darwin":
                raise RuntimeError("bootstrap without --dry-run must run on macOS.")
            if os.geteuid() == 0:
                raise RuntimeError(
                    "Do not run macos-agent-server with sudo. Run as your normal user; sudo is invoked only for root actions."
                )
        for label, fn in chosen:
            print(f"==> [bootstrap:{label}]")
            detail = fn()
            print(f"  {detail}")
        print("Done." if not args.dry_run else "Dry-run complete (no changes made).")
        return 0

    cfg = load_config(getattr(args, "config", None))

    if args.command == "preview":
        targets = [args.only] if args.only else ["tidy", "reaper"]
        for t in targets:
            print(f"==> [preview:{t}] dry-run with active config" + (f" (level={args.level})" if t == "tidy" else ""))
            env = dict(os.environ)
            if t == "tidy":
                env.update(tidy_env(cfg))
                if args.level in ("pressure", "critical"):
                    env["AGENT_TIDY_FORCE_LEVEL"] = args.level
                script = SCRIPTS_DIR / "agent-tidy.py"
            else:
                env.update(reaper_env(cfg))
                script = SCRIPTS_DIR / "agent-reaper.py"
            res = subprocess.run([sys.executable, str(script), "-n"], env=env, text=True)
            if res.returncode != 0:
                return res.returncode
        return 0

    if args.command == "apply":
        selected = select_modules(
            args.only,
            args.skip,
            include_maintenance=args.include_maintenance,
            include_pf=args.include_pf,
            include_ssh=args.include_ssh,
            include_tmux=args.include_tmux,
        )
        if not args.dry_run and sys.platform != "darwin":
            raise RuntimeError("apply without --dry-run must run on macOS.")
        preflight_apply(selected, dry_run=args.dry_run)
        save_baseline_backup(cfg, selected, dry_run=args.dry_run)
        for name in selected:
            meta = MODULE_MAP[name]
            print(f"==> [{name}] {meta.summary}")
            if name == "pf":
                apply_pf(cfg, args.dry_run, rollback_seconds=args.pf_rollback_seconds)
            else:
                APPLY_HANDLERS[name](cfg, args.dry_run)
        print("Done." if not args.dry_run else "Dry-run complete (no changes made).")
        return 0

    if args.command == "check":
        selected = select_modules(
            args.only,
            args.skip,
            include_maintenance=args.include_maintenance,
            include_pf=args.include_pf,
            include_ssh=args.include_ssh,
            include_tmux=args.include_tmux,
        )
        records: list[dict[str, object]] = []
        failed = 0
        for name in selected:
            for item, ok, detail in CHECK_HANDLERS[name](cfg):
                if not ok:
                    failed += 1
                records.append({"module": name, "check": item, "ok": ok, "detail": detail})
                if not args.as_json:
                    status = "OK  " if ok else "FAIL"
                    print(f"[{status}] {item:<40} {detail}")
        if args.as_json:
            print(json.dumps({"failed": failed, "checks": records}, indent=2))
        else:
            print(f"\nSummary: {failed} failed check(s).")
        return 1 if failed else 0

    if args.command == "mdm-profiles":
        mdm_cfg = cfg["mdm"]
        org_name = args.org_name or mdm_cfg.get("org_name") or cfg["org_name"]
        prefix = args.prefix or mdm_cfg.get("profile_prefix") or cfg["label_prefix"]
        raw_apps = mdm_cfg.get("apps", [])
        base_apps = discover_installed_mdm_apps() if raw_apps == "auto" else list(raw_apps)
        app_paths = base_apps + list(args.app)
        identities: list[dict[str, str]] = []
        for raw_path in dict.fromkeys(app_paths):
            info = extract_code_identity(raw_path)
            if info:
                identities.append(info)
                print(f"  + {info['Identifier']} ({info['IdentifierType']}, role={info['Role']})")
            else:
                print(f"  - skipped (not found or unsigned): {raw_path}", file=sys.stderr)
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        pppc = build_pppc_profile(
            org_name=org_name,
            profile_prefix=prefix,
            identities=identities,
            include_builtins=not args.no_builtins,
            grant_fda_to_apps=args.grant_fda_to_apps,
        )
        quiet = build_server_quiet_profile(
            org_name=org_name,
            profile_prefix=prefix,
            managed_label_prefixes=list(mdm_cfg.get("managed_label_prefixes", [])),
        )
        pppc_path = out_dir / "pppc.mobileconfig"
        quiet_path = out_dir / "server-quiet.mobileconfig"
        pppc_path.write_bytes(plistlib.dumps(pppc))
        quiet_path.write_bytes(plistlib.dumps(quiet))
        print(f"Wrote {pppc_path}")
        print(f"Wrote {quiet_path}")
        return 0

    if args.command == "uninstall":
        errors = uninstall_all(
            cfg,
            dry_run=args.dry_run,
            re_enable_spotlight=args.re_enable_spotlight,
            restore_backup=args.restore,
        )
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print("Uninstall complete." if not args.dry_run else "Uninstall dry-run complete.")
        return 0

    return 2


def main(argv: list[str] | None = None) -> int:
    try:
        return _run_cli(argv)
    except (ValueError, RuntimeError) as e:
        try:
            print(f"Error: {e}", file=sys.stderr)
        except OSError:
            pass
        return 2
