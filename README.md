<div align="center">

<img src="assets/banner.svg" alt="macos-agent-server banner" width="100%" />

<p>
  <a href="https://github.com/falistos/macos-agent-server/actions/workflows/ci.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/falistos/macos-agent-server/ci.yml?branch=main&style=flat-square&label=CI" alt="CI" />
  </a>
  <img src="https://img.shields.io/badge/platform-Apple%20Silicon%20macOS-161B22?style=flat-square&logo=apple&logoColor=white" alt="Apple Silicon macOS" />
  <img src="https://img.shields.io/badge/dependencies-zero%20(Python%203.9%2B%20stdlib)-238636?style=flat-square" alt="Zero dependencies" />
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-MIT-30363D?style=flat-square" alt="MIT License" />
  </a>
</p>

<p>
  <a href="#install-with-your-ai-agent">AI-Agent Setup</a> ·
  <a href="#unattended-boot-prerequisites">Boot Checklist</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#modules">Modules</a> ·
  <a href="docs/SETUP-GUIDE.md">Setup Guide</a> ·
  <a href="docs/RATIONALE.md">Why Every Tweak</a> ·
  <a href="#uninstall--restore">Uninstall</a>
</p>

</div>

---

## Why This Exists

Out of the box, macOS behaves like a consumer laptop, not a 24/7 headless server for parallel AI coding agents:

| Friction on stock macOS | What `macos-agent-server` does |
| --- | --- |
| Sleep, Power Nap, and auto-reboots interrupt SSH & long agent runs | `pmset` 24/7 uptime + freeze/power-loss auto-reboot + manual OS upgrades (XProtect kept on) |
| Default socket backlog (`128`) & `launchctl` soft file limit (`256`) choke parallel builds | `RunAtLoad` LaunchDaemons raise kernel `sysctl` and attempt `launchctl limit maxfiles` |
| Recent macOS releases re-enable Spotlight & reset `launchctl disable` on reboot | Boot LaunchDaemon (`mdutil`) + optional login LaunchAgent (`bloat`) re-enforce every restart |
| Disk fills up from `/tmp`, git-ignored worktree artifacts, package caches, and logs | Opt-in 3-tier janitor (`tidy`) with strict non-deletion guards + `preview` command |
| Abandoned AI CLIs pile up across tmux/SSH sessions | Opt-in `reaper` for major CLIs (latest log/TTY/CPU signal) + optional `tmux` LaunchAgent |
| TCC privacy popups & Notification Center banners interrupt unattended hosts | Role-scoped `mdm-profiles` generator + multi-arch NanoMDM Docker setup |

> **Compatibility & security note:** Core hardening patterns come from a live Apple Silicon server (macOS 27) and target recent macOS releases (15+). `power` + `ui` disable display sleep and the screensaver, so the console will not auto-lock on idle — use only on physically secured hosts. Every setting, trade-off, and rollback command is documented in **[`docs/RATIONALE.md`](docs/RATIONALE.md)**.

---

## What It Looks Like

```text
$ ./macos-agent-server inspect
Host:             macOS 27.2.1 (arm64) | RAM: 24.0 GB | Disk: 214.5/460.4 GB free | Battery: no
Boot readiness:   FileVault=off | AutoLogin=agent | ScreenLock=off | GUI session=yes | sudo -n=yes
Remote access:    SSH=on (keys=2) | Screen Sharing=on | Tailscale=active (daemon=tailscaled, key_expiry=off)
Network & MDM:    Primary=en0 (Ethernet) | LAN=en0, en1 | MDM=enrolled
AI CLIs:          claude, codex, opencode
Tooling:          brew, uv, npm, bun, go, cargo, docker, orbctl | tmux=yes | OrbStack=4096MiB/8cpu
Checkouts:        /Users/agent/workspace, /Users/agent/Projects
Worktrees:        /Users/agent/.t3/worktrees
System details:   launchd maxfiles=65536/unlimited | APFS snapshots=0 | Displays=1 | ~/.zshenv brew=yes
Suggested tidy:   low_gb=75, alert_gb=35

$ ./macos-agent-server check --config config.json
[OK  ] pmset.sleep                              actual=0 expected=0
[OK  ] softwareupdate.auto_macos                actual=0
[OK  ] sysctl.kern.ipc.somaxconn                actual=2048 target>=2048
[OK  ] spotlight.data_volume                    Indexing disabled.
[OK  ] ui.idleTime                              actual=0
[OK  ] git.core.fsmonitor                       actual=false expected=false

Summary: 0 failed check(s).
```

---

## Install With Your AI Agent

Any coding agent that can run shell commands (Claude Code, Codex, Gemini CLI, OpenCode, Aider, Cursor, Copilot) can do the setup, on the Mac itself or over SSH. The Mac needs the Xcode Command Line Tools (`xcode-select --install`).

Paste this into your agent:

```text
Set up my Mac as an always-on headless server for AI agents.
Target: this Mac (or: ssh <user>@<host>)

Clone https://github.com/falistos/macos-agent-server on the target Mac, then read
and follow skills/macos-agent-server-setup/SKILL.md. Start with the read-only audit.
Explain each security trade-off and get my approval before you change anything.
```

The agent audits the Mac, walks you through the settings only you can change, previews what each module would do, and asks before enabling anything opt-in.

---

## Unattended Boot Prerequisites

To recover from a power cut on its own, a Mac needs a few boot-time settings. Each one has a security cost, so you decide. `./macos-agent-server inspect --readiness` audits them read-only, `./macos-agent-server bootstrap` automates six of them via explicit opt-in flags (including over `ssh -t`), and the **[Setup Guide](docs/SETUP-GUIDE.md)** covers the remaining Apple/OAuth-only steps.

| Setting | Why it matters | What it costs |
| --- | --- | --- |
| **FileVault off** | With it on, every reboot waits for a password (macOS 26+ accepts it over SSH) | Anyone who takes the Mac can read its disk |
| **Automatic Login on, Screen Lock off** | User LaunchAgents, OrbStack, and GUI automation start only after login | Anyone at the console gets an unlocked desktop |
| **SSH and Screen Sharing on** | A shell, plus a GUI for prompts that need a click | Ports 22 and 5900 are open on the LAN until you enable `ssh` and `pf` |
| **Tailscale as a boot daemon, key expiry off** | Connects before login and stays connected past 180 days | Access depends on your Tailscale ACLs |
| **Ethernet, Homebrew in `~/.zshenv`** | A stable link, and remote commands that find `brew` and `tmux` | None |
| **Login items approved once, a working display** | Avoids Gatekeeper and GUI automation stalls after a reboot | None, if you verify each app first |

**On a laptop or in a shared office, keep FileVault on and Automatic Login off.**

---

## Quickstart

```bash
git clone https://github.com/falistos/macos-agent-server.git
cd macos-agent-server

# 1. Inspect your Mac (read-only, no sudo) and generate a tailored config.json
./macos-agent-server inspect
./macos-agent-server init-config

# 2. Preview and apply the non-destructive baseline (run as normal user — never with sudo)
./macos-agent-server apply --dry-run --config config.json
./macos-agent-server apply --config config.json

# 3. Optional: preview tidy/reaper targets before opting into maintenance modules
./macos-agent-server preview --config config.json
./macos-agent-server apply --include-maintenance --config config.json

# 4. Audit live state anytime (pass the same flags you applied)
./macos-agent-server check --config config.json
```

---

## Modules

Default `apply` runs **only the 5 non-destructive baseline modules**. Higher-impact modules are **strictly opt-in** (`--include-maintenance`, `--include-pf`, `--include-ssh`, `--include-tmux`, or `--only ...`).

| Module | Sudo | Default | Summary & Rationale |
| --- | :---: | :---: | --- |
| [`power`](docs/RATIONALE.md#power) | Yes | **Yes** | 24/7 `pmset`, auto-reboot on freeze/power loss, manual OS upgrades (XProtect kept on) |
| [`sysctl`](docs/RATIONALE.md#sysctl) | Yes | **Yes** | Raises kernel `somaxconn=2048`, `maxfiles=524288`, `maxfilesperproc=262144` + `launchctl limit maxfiles` |
| [`spotlight`](docs/RATIONALE.md#spotlight) | Yes | **Yes** | Disables Spotlight and re-enforces via boot LaunchDaemon |
| [`ui`](docs/RATIONALE.md#ui) | No | **Yes** | Disables animations, CrashReporter popups, screensaver (`-currentHost`), network/USB `.DS_Store` |
| [`git`](docs/RATIONALE.md#git) | No | **Yes** | `core.fsmonitor=false`, `core.untrackedcache=true`, `core.commitgraph=true` |
| [`bloat`](docs/RATIONALE.md#bloat) | No | Opt-in | Re-disables 24 Apple consumer/Photos/Siri/Screen Time/AI agents at every login |
| [`fseventsd`](docs/RATIONALE.md#fseventsd) | Yes | Opt-in | Root LaunchDaemon (in `/Library/Application Support/`) recycling `fseventsd` after 2 readings > 1 GiB |
| [`tidy`](docs/RATIONALE.md#tidy) | No | Opt-in | 3-tier disk janitor with strict non-deletion guards (never prunes containers/volumes; run `preview` first) |
| [`reaper`](docs/RATIONALE.md#reaper) | No | Opt-in | Idle AI CLI reaper (Claude, Codex, Gemini, OpenCode, Aider, Cursor, Copilot) + opt-in GUI cleanup |
| [`pf`](docs/RATIONALE.md#pf) | Yes | Opt-in | Blocks LAN SSH/VNC via `com.apple/250.*` anchor; requires Tailscale or `rescue_lan_ip` + `--pf-rollback-seconds` |
| [`ssh`](docs/RATIONALE.md#ssh) | Yes | Opt-in | Key-only SSH drop-in (`/etc/ssh/sshd_config.d/050-<prefix>.conf`), `ssh-keygen -lf` + `StrictModes` + `sshd -t` |
| [`tmux`](docs/RATIONALE.md#tmux) | No | Opt-in | LaunchAgent keeping the default `tmux` server outside agent session trees (`ProcessType=Interactive`) |

---

## Safety Guards & Apple Limits

<details>
<summary><strong>Non-deletion & process safety guarantees (click to expand)</strong></summary>

### `tidy` safety guards
- **Fail-safe on tool errors, symlinks & UTF-8 paths:** `lsof` runs with UTF-8 locale and `\xNN` unescaping, matching both raw and `realpath()` targets; if `lsof` fails or times out, all open-file-dependent cleanup steps (including cache directory removals) are skipped.
- **Mount-point protection:** mounted volumes (DMG, SMB, SSHFS) under `/tmp` or any candidate build dir are never traversed or deleted.
- **Git protection with no expiry:** non-git temp entries owned by your UID in `/tmp`/`$TMPDIR` are pruned after 24h of inactivity (3h under disk pressure). Repositories (including bare repos and raw `.git` copies) without a network push remote, with commits not pushed to a network remote on **any** branch, with a `git stash`, with dirty/untracked/`skip-worktree`/`assume-unchanged` files (overriding `status.showUntrackedFiles=no`), with nested git repos, or with sensitive `.env`/`.envrc` files (including inside `target/`/`build/`/`venv`) are kept indefinitely.
- **Worktree build directories:** deleted **only** when `git ls-files` is empty, `git check-ignore -q` succeeds (`rc=0`), no nested `.git` repo, mount point, or `.env`/`.envrc` file exists inside, no open files are held, and the worktree is idle.
- **Containers:** **never** runs `container prune`, `volume prune`, `image prune`, or any `podman` prune (`podman builder prune -af` aliases `image prune -af`). Optional Docker `builder prune` is disabled by default (`docker_builder_prune: false`), runs only under disk pressure, and verifies that the active Docker endpoint is a local `unix://` socket (`docker context inspect`).
- **Log trimming:** streams from EOF in bounded 64 KiB chunks (max 4 MiB RAM) and by default only trims `macos-agent-server-*.log`.
- **Gatekeeper quarantine:** stripping `com.apple.quarantine` on Homebrew CLI casks is **off** by default (`unquarantine_casks: "off"`).

### `reaper` safety guards
- **Own UID & PID-reuse safe:** scans only `ps -U <uid>`, keys CPU history by `(pid, lstart)`, re-verifies `lstart` right before `SIGTERM`, and never sends `SIGHUP` to parent shells or kills `tmux`.
- **Most recent activity wins:** combines native session logs (`claude`, `codex`, `gemini`, `opencode`, `aider`, `cursor-agent`, `copilot`), controlling TTY `atime`/`mtime`, and persisted CPU seconds using `max()`.
- **Server/MCP & active child protection:** protects `mcp serve`, `mcp-server`, `opencode serve`, `remote-control`, `app-server`, IDE/agent supervisors (VS Code, Cursor, Conductor, Superset, Crystal, Zed, T3 Code / `t3 serve`), and processes with active tool or interactive-shell children.
- **Privacy-safe logs:** logs only PID, agent name, and idle hours (never CLI arguments or prompts).
- **GUI cleanup is opt-in (empty lists by default):** when configured, runs only if `HIDIdleTime >= gui_idle_hours`, `screen.lock` is neither held nor recent, **and** Apple Screen Sharing (`screensharingd`/`ScreensharingAgent`) is inactive.

</details>

<details>
<summary><strong>Apple hard limits (what no script can bypass)</strong></summary>

- **Screen Recording (`ScreenCapture`) & Input Monitoring (`ListenEvent`):** Apple only permits `Authorization: AllowStandardUserToSetSystemService` in MDM PPPC (`Allowed: true` fails with `NSPOSIXErrorDomain Code=22`). A local user toggles the permission once in System Settings.
- **FileVault & automatic login:** with FileVault enabled, unattended power-loss reboots pause at the pre-boot unlock screen (macOS 26+ Apple Silicon supports password-based pre-boot SSH unlock). `inspect` surfaces both FileVault and `autoLoginUser` status without altering disk encryption.
- **Unsupervised Macs** reject `com.apple.applicationaccess` AI restriction payloads (`CPProfileManager 134030`).

</details>

---

## Optional MDM (PPPC & Quiet Notifications)

TCC privacy prompts and Notification Center banners require an enrolled MDM server (User-Approved MDM is enough — Apple Business Manager / Supervision is not required).

```bash
# Generates least-privilege PPPC (browsers get ScreenCapture standard-user only; container/VPN apps get no unnecessary TCC grants)
./macos-agent-server mdm-profiles --out-dir ./profiles --config config.json --app /System/Applications/Utilities/Terminal.app
plutil -lint ./profiles/*.mobileconfig
```

See [`mdm/nanomdm-docker/README.md`](mdm/nanomdm-docker/README.md) for the multi-arch `FROM scratch` NanoMDM image (with SHA-256 verification) and complete CA + PKCS#12 + enrollment guide.

---

## Uninstall & Restore

Before its first modification, `apply` saves your previous `pmset`, UI `defaults`, `SoftwareUpdate`, and `git` settings to `~/.local/state/<prefix>-backup.json`.

```bash
./macos-agent-server uninstall --dry-run --restore --re-enable-spotlight --config config.json
./macos-agent-server uninstall --restore --re-enable-spotlight --config config.json
```

---

## Development & Tests

```bash
python3 -m py_compile macos-agent-server macos_agent_server/*.py scripts/*.py tests/*.py
for s in scripts/*.sh; do sh -n "$s"; done
python3 -m unittest discover -s tests -v
```

---

## License

[MIT](LICENSE)
