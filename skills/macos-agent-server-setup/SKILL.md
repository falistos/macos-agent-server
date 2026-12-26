---
name: macos-agent-server-setup
description: Set up, audit, or change an always-on headless Apple Silicon Mac with macos-agent-server, locally or over SSH. Use when the user wants a Mac turned into a server for AI agents, checked for unattended-reboot readiness, or its modules enabled, verified, or uninstalled.
---

# Headless Mac setup

The goal is a Mac that comes back on its own after a power cut. The owner decides every security trade-off; you audit, explain, and execute.

## Guardrails

- **Consent:** enable an opt-in module (`bloat`, `fseventsd`, `tidy`, `reaper`, `tmux`, `pf`, `ssh`) only after the owner says yes to that module.
- **Trade-off first:** before anyone touches FileVault, Automatic Login, Screen Lock, SSH, PF, or MDM, explain what the change fixes and what it exposes.
- **Normal user:** run the CLI as the Mac's normal user, never `sudo ./macos-agent-server`. It calls `sudo` itself where needed (`apply` and `bootstrap` refuse root).
- **Keep a way in:** restart `tailscaled` remotely only with a tested rescue path (a verified `pf.rescue_lan_ip`, or someone at the Mac).

## 1. Target and threat model

Every command runs on the target Mac. For a remote one, check it first:

```bash
ssh <user>@<host> 'uname -sm; xcode-select -p; git --version'
```

- Connection refused on a fresh Mac: Remote Login is off, and the owner turns it on at the console.
- `xcode-select -p` fails: the Command Line Tools are missing (`xcode-select --install`, confirmed in the GUI).

Clone `https://github.com/falistos/macos-agent-server.git` on the target if needed; paths below are relative to that clone. Ask the owner whether the Mac is physically secured (home, lab) or exposed (laptop, shared office, colocation).

Done when the CLI runs on the target and you know which threat model applies.

## 2. Audit

```bash
./macos-agent-server inspect --json
```

Report every entry in `warnings` and every `readiness` item at `warn`, with its `summary`, `security_tradeoff`, and `action`. Each readiness `id` names a section of `docs/SETUP-GUIDE.md` with the full steps.

`readiness` scores unattended recovery, not security. On an exposed Mac, `filevault: warn` is the right state, and FileVault off or Automatic Login on is a finding even though it reads `ok`.

These values change the plan:

- `hardware.has_battery` is true: recommend `--skip power`.
- `boot.gui_session_available` is false: `bloat`, `tidy`, `reaper`, and `tmux` cannot load until someone logs in at the console or through Screen Sharing.
- `boot.sudo_noninteractive` is false and you have no TTY: you can apply only modules without sudo (`--only ui,git`, plus agreed user modules). Give the owner the exact command for the rest.

The CLI automates six of these via explicit opt-in `bootstrap` flags (always preview with `--dry-run` first, after owner consent):

- **Non-interactive (agent can run directly):** `--zshenv-homebrew` (no sudo), `--screen-sharing` (enables Screen Sharing, disables ARD + legacy VNC; sudo), `--ethernet-first` (sudo).
- **Interactive TTY (Apple prompts for password directly; hand the command to the owner if you have no TTY):** `--disable-filevault`, `--auto-login` (only after FileVault is off), `--disable-screen-lock`.

Only four items strictly require human action outside the CLI: enabling Remote Login before SSH works (TCC/FDA), Tailscale OAuth login + disabling key expiry, Screen Recording / Input Monitoring toggles, and MDM enrollment approval.

After `bootstrap` and any remaining manual steps, run `inspect --json` again.

Done when every `warn` is resolved or explicitly declined by the owner.

## 3. Configure

```bash
./macos-agent-server init-config --output config.json
```

Review the detected disk thresholds, `checkout_roots`, `worktree_roots`, and `pf.interfaces` with the owner, then check:

- `pf.rescue_lan_ip` is pre-filled with your client's address when you run this over LAN SSH. Keep it only if that address is stable.
- `unquarantine_casks: "off"`, `docker_builder_prune: false`, `trim_all_user_logs: false`, and empty `ephemeral_gui_apps` / `window_close_apps` are the safe defaults. Change one only at the owner's request; the GUI lists suit only a dedicated Mac running Computer Use.
- `tidy.ntfy_url` sends the hostname and the 8 largest `~/` directory names to that URL. Use a private, authenticated topic.

Done when the owner has approved `config.json`.

## 4. Preview and consent

Before proposing `tidy` or `reaper`, show the owner what they would touch:

```bash
./macos-agent-server preview --config config.json
./macos-agent-server preview --only tidy --level pressure --config config.json
```

`--level critical` shows the last disk tier. For CLIs without session logs, `reaper` needs a second run to measure CPU use.

Then get a decision on each line:

| Module | Selected by | Tell the owner |
| --- | --- | --- |
| `power`, `sysctl`, `spotlight`, `ui`, `git` | default | Spotlight search stops working; macOS upgrades become manual; the console stops locking when idle. Drop any with `--skip`. |
| `bloat` | `--include-maintenance` | Breaks Photos, iCloud Photos, Siri, Screen Time, and Apple Intelligence. Dedicated servers only. |
| `fseventsd` | `--include-maintenance` | Root watchdog that restarts `fseventsd` after two readings above 1 GiB; file watchers may need a restart. |
| `tidy`, `reaper` | `--include-maintenance` | The preview output. |
| `tmux` | `--include-tmux` | Keeps shared panes alive when an agent session exits. Needs `tmux` installed. |
| `ssh` | `--include-ssh` | Ends password logins. Only after a key login has been tested. |
| `pf` | `--include-pf` | Blocks LAN SSH and Screen Sharing. Only with Tailscale active or a verified `pf.rescue_lan_ip`, and with `--pf-rollback-seconds 60` in an interactive terminal. |

`--include-maintenance` selects all four of its modules; remove the declined ones with `--skip`. `--only a,b` ignores the `--include-*` flags.

Offer MDM only if the owner wants fewer privacy prompts and notifications (`mdm/nanomdm-docker/README.md`).

Done when every opt-in module has a yes or a no.

## 5. Apply and verify

`<selection>` is the same `--only` / `--skip` / `--include-*` flags on all three commands:

```bash
./macos-agent-server apply --dry-run --config config.json <selection>
./macos-agent-server apply --config config.json <selection>
./macos-agent-server check --json --config config.json <selection>
```

Leave `ssh` and `pf` for last, one at a time, following "SSH and PF lockdown" in `docs/SETUP-GUIDE.md`. Finish with one `check --json` whose selection covers everything applied.

Without passwordless `sudo`, `check` reports `pf.loaded_rules` as failed and omits `ssh.effective_config`. Have the owner run `check` in a terminal after `sudo -v`.

Done when `failed` is `0`, or you have explained each failure to the owner.

## 6. Reboot drill and report

Recommend the "Reboot drill" in `docs/SETUP-GUIDE.md` while someone can still reach the Mac. Recovery is unproven until it passes.

Report:

- manual settings done and declined, with the trade-off of each;
- modules applied and skipped, the `check --json` result, and whether the drill ran;
- the rollback command: `./macos-agent-server uninstall --restore --re-enable-spotlight --config config.json` (preview it with `--dry-run`).
