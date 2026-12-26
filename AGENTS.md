# AI Agent Setup Guide (`AGENTS.md`)

This repository is designed to be **inspected, configured, previewed, applied, and verified by an AI coding agent** (Claude Code, Codex, Gemini CLI, OpenCode, Aider, Cursor, Copilot) on behalf of the machine owner.

Follow these steps strictly. **Never enable opt-in modules (`bloat`, `fseventsd`, `tidy`, `reaper`, `pf`, `ssh`, `tmux`) without explicit human approval.**

---

## Prerequisites

- macOS on Apple Silicon with Xcode Command Line Tools (`git` and `/usr/bin/python3` available).
- Run as a **normal user** — never run `sudo ./macos-agent-server ...` (the CLI refuses root and invokes `sudo` only for root-scoped operations).

---

## Step 1 — Read-only host inspection (no password prompt)

```bash
./macos-agent-server inspect --json
```

*(Note: `inspect` probes non-interactive `sudo -n true` to report `boot.sudo_noninteractive`; it never prompts for a password or modifies the host.)*

Read every field and warning carefully:
- `hardware`: check `macos_version`, `is_apple_silicon`, `ram_gb`, `disk_total_gb`, `disk_free_gb`, **`has_battery`**.
- `boot`: check `filevault_on`, `auto_login_user`, **`gui_session_available`**, `sudo_noninteractive`.
  - If `gui_session_available` is `false`, user LaunchAgent modules (`bloat`, `tidy`, `reaper`) cannot bootstrap over pure SSH until a console GUI session is logged in.
- `detected`: check `ai_clis`, `package_managers`, `checkout_roots`, `worktree_roots`, `tailscale.active` + `tailscale.key_expiry`, `launchctl_maxfiles`, `apfs_local_snapshots`, `displays`, `docker.is_local` + `docker.stopped_containers`, `orbstack`, `tmux_installed`, `remote_management` (`ard_active` / `legacy_vnc_enabled`), `ssh_authorized_keys_count`, `zshenv_has_homebrew`.
- `warnings`: report **every** warning to the owner.

*(If the user wants to share inspection output publicly, use `./macos-agent-server inspect --json --redact`.)*

---

## Step 2 — Generate and review `config.json`

```bash
./macos-agent-server init-config --output config.json
```

`config.json` is strictly validated — unknown keys or invalid ranges fail immediately with a clear error. Review with the owner:
- `tidy` defaults are conservative (`unquarantine_casks: "off"`, `docker_builder_prune: false`, `trim_all_user_logs: false`). Docker containers and volumes are **never** pruned.
- `reaper` GUI cleanup is **off by default** (`ephemeral_gui_apps: []`, `window_close_apps: []`). Only populate those lists if the user explicitly runs Computer Use agents on a dedicated headless Mac.
- `tidy.ntfy_url`: if enabled, warn that low-disk alerts send the hostname and top 8 `~/` directory names/sizes to that URL — use a private authenticated topic.

---

## Step 3 — Preview before asking to enable maintenance modules

If the user is considering `tidy` or `reaper`, **always** run `preview` first (use `--level pressure` or `--level critical` to also inspect disk-pressure cache actions):

```bash
./macos-agent-server preview --config config.json
./macos-agent-server preview --only tidy --level pressure --config config.json
```

*(Note: for CLIs without native session logs, `reaper` needs two runs to measure CPU stagnation; `preview` explicitly reports processes with no prior CPU baseline yet.)*

---

## Step 4 — Ask explicit consent before modifying the host

Default `apply` is **non-destructive** (`power`, `sysctl`, `spotlight`, `ui`, `git`). Before applying anything, confirm with the user:

1. **Default baseline (`power`, `sysctl`, `spotlight`, `ui`, `git`)**:
   - If `has_battery: true` (laptop), ask whether to `--skip power`.
   - Confirm disabling Spotlight (`spotlight`) is desired (or pass `--skip spotlight`).
2. **Opt-in maintenance modules** (ask individually or as a group):
   - `bloat` — disables 24 Apple consumer/AI agents (including **Photos, iCloud Photos, Siri, Screen Time, Apple Intelligence**). Only enable on a dedicated server where those apps are unused.
   - `fseventsd` — installs root LaunchDaemon in `/Library/Application Support/<prefix>/` recycling `fseventsd` after 2 consecutive readings > 1 GiB for the same PID.
   - `tidy` — enables the disk/cache/log janitor (show `preview` output first).
   - `reaper` — enables idle AI CLI reaping (show `preview` output first; confirm whether GUI lists stay empty).
   - `tmux` (`--include-tmux`, if `tmux_installed` is `true`): runs the default `tmux` server under `launchd` (`ProcessType=Interactive`, raised `NumberOfFiles`) so exiting an AI agent session (T3 Code, Conductor, SSH) never kills shared `tmux` panes.
3. **Opt-in network/SSH modules** (ask separately):
   - `pf` (`--include-pf`): **never** enable unless `tailscale.active` is `true` **or** `pf.rescue_lan_ip` is set and verified. For interactive terminal runs, recommend `--pf-rollback-seconds 60` (foreground confirmation timer: press Enter after verifying connectivity in another session, or PF rules and LaunchDaemon are automatically rolled back).
   - `ssh` (`--include-ssh`): requires valid public keys in `~/.ssh/authorized_keys` (with strict permissions) and verified key login. If `filevault_on` is `true` on macOS 26+, note that pre-boot SSH unlock uses password auth at the pre-boot stage (independent of runtime `sshd`), while runtime SSH will require keys.
4. **Sudo availability**: if `sudo_noninteractive` is `false` and you have no TTY for a sudo prompt, apply user-only modules (or stop and give the user the exact command to run interactively).

---

## Step 5 — Dry-run, apply, and verify with matching flags

Always dry-run the exact agreed command first:

```bash
./macos-agent-server apply --dry-run --config config.json [agreed flags]
```

Then apply:

```bash
./macos-agent-server apply --config config.json [agreed flags]
```

Then verify using the **exact same module selection flags**:

```bash
./macos-agent-server check --json --config config.json [agreed flags]
```

Report back concisely with:
1. Applied vs skipped modules.
2. Any `check` failures or remaining warnings (FileVault, AutoLogin, Tailscale key expiry, APFS snapshots, headless display).
3. How to revert (`./macos-agent-server uninstall --restore --re-enable-spotlight --config config.json`).
