# AI Agent Setup Guide (`AGENTS.md`)

This repository is designed for an **A-to-Z headless Mac server setup** led by an AI coding agent (Claude Code, Codex, Gemini CLI, OpenCode, Aider, Cursor, Copilot) — either **locally on the target Mac** or **remotely over SSH** to a freshly installed Mac mini.

> **Agent Skill:** A concise step-by-step skill is also packaged at [`skills/macos-agent-server-setup/SKILL.md`](skills/macos-agent-server-setup/SKILL.md). Full manual macOS instructions and security trade-offs live in [`docs/SETUP-GUIDE.md`](docs/SETUP-GUIDE.md).

**Hard rules:**
- **Never enable opt-in modules (`bloat`, `fseventsd`, `tidy`, `reaper`, `pf`, `ssh`, `tmux`) without explicit human approval.**
- **Always explain the security trade-off** before recommending any change to FileVault, Automatic Login, Screen Lock, SSH, PF, or MDM.
- Run as a **normal user** — never run `sudo ./macos-agent-server ...` (the CLI refuses root and invokes `sudo` only for root-scoped operations).

---

## Prerequisites

- Apple Silicon Mac with Xcode Command Line Tools (`git` and `/usr/bin/python3`).
- If guiding a **remote Mac mini over SSH**, verify SSH connectivity first, clone this repo on the remote Mac, and run all CLI commands there (never restart `tailscaled` remotely without a fallback path).

---

## Phase 0 & Step 1 — Read-Only Host Discovery + Unattended Boot Readiness

```bash
./macos-agent-server inspect --json
```

*(Note: `inspect` probes non-interactive `sudo -n true` to report `boot.sudo_noninteractive`; it never prompts for a password or modifies the host. For public sharing, use `--redact`.)*

Read every section carefully:
- `hardware`: `macos_version`, `is_apple_silicon`, `ram_gb`, `disk_total_gb`, `disk_free_gb`, **`has_battery`**.
- `boot`: `filevault_on`, `auto_login_user`, `screen_lock_on`, **`gui_session_available`**, `sudo_noninteractive`.
- `detected`: `ai_clis`, `package_managers`, `checkout_roots`, `worktree_roots`, `remote_access` (`ssh_enabled`, `screen_sharing_enabled`), `remote_management` (`ard_active`, `legacy_vnc_enabled`), `tailscale` (`active`, `boot_daemon`, `key_expiry`), `primary_network` (`interface`, `type`), `launchctl_maxfiles`, `apfs_local_snapshots`, `displays`, `docker`, `orbstack`, `tmux_installed`, `ssh_authorized_keys_count`, `zshenv_has_homebrew`, `mdm`.
- **`readiness`**: ordered list of unattended-server prerequisites (`id`, `status` = `ok`/`warn`/`info`, `summary`, `security_tradeoff`, `action`).
- `warnings`: report **every** warning to the owner.

**Walk the owner through Phase 0 manual prerequisites first** (see [`docs/SETUP-GUIDE.md`](docs/SETUP-GUIDE.md#phase-0--unattended-boot--remote-access-manual-macos-settings)):
- Ask their threat model (physically secured home server vs laptop / shared office).
- For every `"warn"` item in `readiness` (FileVault, Auto-Login, Screen Lock, Remote Login SSH + keys, Screen Sharing vs ARD/legacy VNC, Tailscale boot daemon + key expiry, Ethernet vs Wi-Fi, `~/.zshenv` Homebrew PATH, display, OrbStack quarantine), explain **what it fixes**, its **exact security implication**, and the **manual step** if they want to change it.
- Note: if `gui_session_available` is `false`, user LaunchAgent modules (`bloat`, `tidy`, `reaper`, `tmux`) cannot bootstrap over pure SSH until a console GUI session is logged in.

---

## Step 2 — Generate and Review `config.json`

```bash
./macos-agent-server init-config --output config.json
```

`config.json` is strictly validated — unknown keys or invalid ranges fail immediately with a clear error. Review with the owner:
- `tidy` defaults are conservative (`unquarantine_casks: "off"`, `docker_builder_prune: false`, `trim_all_user_logs: false`). Docker containers and volumes are **never** pruned.
- `reaper` GUI cleanup is **off by default** (`ephemeral_gui_apps: []`, `window_close_apps: []`). Only populate those lists if the user explicitly runs Computer Use agents on a dedicated headless Mac.
- `tidy.ntfy_url`: if enabled, warn that low-disk alerts send the hostname and top 8 `~/` directory names/sizes to that URL — use a private authenticated topic.

---

## Step 3 — Preview Before Asking to Enable Maintenance Modules

If the user is considering `tidy` or `reaper`, **always** run `preview` first (use `--level pressure` or `--level critical` to also inspect disk-pressure cache actions):

```bash
./macos-agent-server preview --config config.json
./macos-agent-server preview --only tidy --level pressure --config config.json
```

*(Note: for CLIs without native session logs, `reaper` needs two runs to measure CPU stagnation; `preview` explicitly reports processes with no prior CPU baseline yet.)*

---

## Step 4 — Ask Explicit Consent Before Modifying the Host

Default `apply` is **non-destructive** (`power`, `sysctl`, `spotlight`, `ui`, `git`). Before applying anything, confirm with the user:

1. **Default baseline (`power`, `sysctl`, `spotlight`, `ui`, `git`)**:
   - If `has_battery: true` (laptop), ask whether to `--skip power`.
   - Confirm disabling Spotlight (`spotlight`) is desired (or pass `--skip spotlight`).
2. **Opt-in maintenance & session modules** (ask individually or as a group):
   - `bloat` — disables 24 Apple consumer/AI agents (including **Photos, iCloud Photos, Siri, Screen Time, Apple Intelligence**). Only enable on a dedicated server where those apps are unused.
   - `fseventsd` — installs root LaunchDaemon in `/Library/Application Support/<prefix>/` recycling `fseventsd` after 2 consecutive readings > 1 GiB for the same PID.
   - `tidy` — enables the disk/cache/log janitor (show `preview` output first).
   - `reaper` — enables idle AI CLI reaping (show `preview` output first; confirm whether GUI lists stay empty).
   - `tmux` (`--include-tmux`, if `tmux_installed` is `true`): runs the default `tmux` server under `launchd` (`ProcessType=Interactive`, raised `NumberOfFiles`) so exiting an AI agent session (T3 Code, Conductor, SSH) never kills shared `tmux` panes.
3. **Opt-in network/SSH modules** (ask separately):
   - `pf` (`--include-pf`): **never** enable unless `tailscale.active` is `true` **or** `pf.rescue_lan_ip` is set and verified. For interactive terminal runs, recommend `--pf-rollback-seconds 60` (foreground confirmation timer: press Enter after verifying connectivity in another session, or PF rules and LaunchDaemon are automatically rolled back, including on `SIGHUP`/disconnect).
   - `ssh` (`--include-ssh`): requires valid public keys in `~/.ssh/authorized_keys` (with strict permissions) and verified key login. If `filevault_on` is `true` on macOS 26+, note that pre-boot SSH unlock uses password auth at the pre-boot stage (independent of runtime `sshd`), while runtime SSH will require keys.
4. **Optional MDM (`mdm-profiles`)**: if the user wants zero TCC privacy popups and quiet notifications, point to `mdm/nanomdm-docker/README.md` and generate least-privilege profiles with `./macos-agent-server mdm-profiles`.
5. **Sudo availability**: if `sudo_noninteractive` is `false` and you have no TTY for a sudo prompt, apply user-only modules (or stop and give the user the exact command to run interactively).

---

## Step 5 — Dry-Run, Apply, Verify & Reboot Drill

Always dry-run the exact agreed command first, then apply and verify using the **exact same module selection flags**:

```bash
./macos-agent-server apply --dry-run --config config.json [agreed flags]
./macos-agent-server apply --config config.json [agreed flags]
./macos-agent-server check --json --config config.json [agreed flags]
```

Then recommend a **controlled reboot drill** (see [`docs/SETUP-GUIDE.md`](docs/SETUP-GUIDE.md#phase-6--unattended-reboot-verification-drill)) while the owner has physical access so unattended recovery is proven, not assumed.

Report back concisely with:
1. Phase 0 manual prerequisites resolved vs intentionally skipped (and their trade-offs).
2. Applied vs skipped modules and `check --json` results.
3. How to revert (`./macos-agent-server uninstall --restore --re-enable-spotlight --config config.json`).
