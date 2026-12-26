---
name: macos-agent-server-setup
description: Step-by-step A-to-Z operator skill for AI coding agents to inspect, prepare, harden, and verify a 24/7 headless Apple Silicon Mac server (local or remote over SSH) using falistos/macos-agent-server.
---

# `macos-agent-server` A-to-Z Setup Skill

Use this skill when a user asks you to set up, harden, or audit a Mac (Mac mini / Mac Studio) as an always-on headless AI-agent server — either **locally on the target Mac** or **remotely over SSH** from the user's workstation.

**Golden rules:**
1. **Never** enable opt-in modules (`bloat`, `fseventsd`, `tidy`, `reaper`, `tmux`, `pf`, `ssh`) without explicit human confirmation.
2. **Never** change FileVault, Auto-Login, Screen Lock, SSH password auth, or PF firewall rules without first explaining the exact security trade-off in plain language.
3. **Never** run `sudo ./macos-agent-server ...` (run as the normal user; the CLI invokes `sudo` only for root-scoped steps).
4. **Never** restart `tailscaled` remotely without a verified fallback path.

---

## Step 0 — Establish Target & Mode (Local vs Remote SSH)

- Ask (or detect) whether you are running **directly on the target Mac** or **remotely over SSH** (e.g. `ssh <user>@<host>`).
- If remote: verify `ssh <target> 'uname -sm && which git python3'` first. If the repo is not cloned on the target Mac yet, clone `https://github.com/falistos/macos-agent-server.git` there and run all CLI commands on the target Mac.
- Confirm the user's **threat model** in one short question: dedicated physically secured home/lab Mac mini vs laptop / shared office (this determines whether FileVault OFF + Auto-Login is appropriate).

## Step 1 — Full Read-Only Discovery & Readiness Audit

Run on the target Mac (no sudo prompt):

```bash
./macos-agent-server inspect --json
```

Read `hardware`, `boot`, `detected`, **`readiness`**, and `warnings`.

Present a concise status summary to the user grouped into:
1. **Host & tooling** (macOS version, RAM, free disk, battery, AI CLIs, Docker/OrbStack, tmux).
2. **Unattended Boot & Remote Access Readiness** (every non-`"ok"` item from `readiness`):
   - **FileVault** (`filevault`) — explain: OFF = zero-touch power-loss reboot but disk unencrypted at rest; ON = encrypted at rest, use macOS 26+ Apple Silicon pre-boot SSH unlock.
   - **Automatic Login** (`auto_login`) — explain: needed so `gui/<uid>`, LaunchAgents (`tidy`/`reaper`/`bloat`/`tmux`), and GUI apps survive reboot; security trade-off = console unlocks on boot.
   - **Screen Lock** (`screen_lock`) — explain: needed only for headless GUI / Computer Use on a physically secured host.
   - **Remote Login (SSH) & keys** (`ssh_enabled`, `ssh_keys`) — verify Ed25519 key login before ever enabling `ssh` hardening.
   - **Screen Sharing & ARD/Legacy VNC** (`screen_sharing`, `remote_management`) — Screen Sharing ON as GUI fallback, ARD OFF, legacy 8-char DES VNC OFF.
   - **Tailscale** (`tailscale`) — prefer boot-time root daemon (`tailscaled` via Homebrew or Standalone SysExt) + Key Expiry OFF.
   - **Network, `~/.zshenv` Homebrew PATH, Display, OrbStack Quarantine** (`primary_network`, `zshenv_homebrew`, `display`, `orbstack_quarantine`).

Walk the user through any **manual Phase 0 items** they choose to fix (exact paths and trade-offs are in `docs/SETUP-GUIDE.md`), then re-run `inspect --json` to confirm they turned `"ok"`.

## Step 2 — Generate & Review `config.json`

```bash
./macos-agent-server init-config --output config.json
```

Summarize the tailored thresholds (`low_gb`, `alert_gb`), `checkout_roots`, `worktree_roots`, and `pf.interfaces`, and confirm safe defaults (`unquarantine_casks: "off"`, `docker_builder_prune: false`, `trim_all_user_logs: false`, empty `reaper` GUI lists).

## Step 3 — Preview Maintenance Targets Before Asking Consent

If the user is interested in disk/process maintenance, always run `preview` first:

```bash
./macos-agent-server preview --config config.json
./macos-agent-server preview --only tidy --level pressure --config config.json
```

Show the user exactly what `tidy` and `reaper` would touch.

## Step 4 — Ask Explicit Consent Per Group (With Trade-Offs)

Confirm each group separately before running `apply`:

1. **Non-destructive baseline** (`power`, `sysctl`, `spotlight`, `ui`, `git`):
   - If `has_battery: true`, recommend `--skip power`.
   - Confirm whether to disable Spotlight (`--skip spotlight` if needed).
2. **Opt-in maintenance & tmux**:
   - `bloat` (affects Photos, iCloud Photos, Siri, Screen Time, Apple Intelligence — dedicated server only).
   - `fseventsd` (root watchdog recycling `fseventsd` after 2 readings > 1 GiB).
   - `tidy` & `reaper` (based on Step 3 preview).
   - `tmux` (`--include-tmux`, if `tmux_installed` is true).
3. **Opt-in SSH & PF firewall lockdown** (only after `ssh_keys` is `"ok"` and Tailscale or `pf.rescue_lan_ip` is verified):
   - `ssh` (`--include-ssh`): key-only SSH drop-in.
   - `pf` (`--include-pf`): blocks LAN TCP 22 & 5900; always recommend `--pf-rollback-seconds 60` in an interactive terminal so loss of connectivity auto-reverts.
4. **Optional local MDM** (`mdm-profiles` + `mdm/nanomdm-docker/README.md`) if the user wants zero TCC popups and quiet notifications.

## Step 5 — Dry-Run, Apply, Verify

```bash
./macos-agent-server apply --dry-run --config config.json [agreed flags]
./macos-agent-server apply --config config.json [agreed flags]
./macos-agent-server check --json --config config.json [agreed flags]
```

## Step 6 — Reboot Recovery Drill & Final Report

Recommend a controlled reboot drill while the user has physical access (`sudo reboot`, wait ~60–90s, reconnect via Tailscale SSH, re-run `inspect --readiness` and `check --json` with the applied flags) to prove 100% unattended recovery.

End with a concise summary:
- What manual Phase 0 prerequisites are done vs intentionally skipped (with trade-offs noted).
- Modules applied vs skipped and `check --json` result.
- Exact rollback command (`./macos-agent-server uninstall --restore --re-enable-spotlight --config config.json`).
