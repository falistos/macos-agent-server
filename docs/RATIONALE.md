# Design Rationale & Every Single Tweak Explained

This document records **every setting, daemon, LaunchAgent, firewall rule, safety guard, and MDM payload** in `macos-agent-server` — why it exists, what failure mode it addresses, its trade-offs, and how to revert it.

> Quick terminal summary: run `./macos-agent-server explain` or `./macos-agent-server explain <module>`.

---

## Table of Contents

1. [`power` — 24/7 Uptime, Crash Recovery & SoftwareUpdate](#power)
2. [`sysctl` — Kernel Socket Backlog, Kernel Maxfiles & launchd Soft Limit](#sysctl)
3. [`spotlight` — Persistent Spotlight Disable](#spotlight)
4. [`ui` — Deterministic Headless GUI & Screensaver (`-currentHost`)](#ui)
5. [`git` — Global Settings for Parallel Agent Worktrees](#git)
6. [`fseventsd` (Opt-in) — Two-Strike Physical Footprint Watchdog](#fseventsd)
7. [`tidy` (Opt-in) — Threshold-Driven Disk, Cache & Log Janitor](#tidy)
8. [`reaper` (Opt-in) — Idle AI CLIs & Optional GUI Cleanup](#reaper)
9. [`pf` (Opt-in) — LAN Admin Port Blocking via Apple PF Anchor](#pf)
10. [`ssh` (Opt-in) — Key-Only SSH Hardening Drop-In](#ssh)
11. [`tmux` (Opt-in) — LaunchAgent-Owned Persistent tmux Server](#tmux)
12. [`mdm` — Least-Privilege PPPC, Managed Login Items & Quiet Notifications](#mdm)
13. [Host Readiness Diagnostics (`inspect`)](#inspect)
14. [Tested and Left Out](#not-included)

---

## <a id="power"></a>1. `power` — 24/7 Uptime, Crash Recovery & SoftwareUpdate

**Default module (sudo).** On a laptop it changes the AC profile only (`pmset -c`), so the Mac still sleeps on battery.

| Setting | Value | Why it exists / trade-off |
| --- | --- | --- |
| `pmset -a sleep 0` | `0` | Prevents macOS from suspending the host while SSH or background agents are idle. |
| `pmset -a disksleep 0` | `0` | Keeps APFS volumes and attached storage awake. |
| `pmset -a displaysleep 0` | `0` | Keeps the display pipeline awake for Screen Sharing / Computer Use. |
| `pmset -a standby 0` | `0` | Disables deep standby transitions that drop VPN/TCP tunnels. |
| `pmset -a powernap 0` | `0` | Stops periodic Power Nap sync wakeups. |
| `pmset -a womp 1` | `1` | Enables Wake-on-LAN to wake the Mac from sleep (note: WoL does **not** power on a fully shut-down Mac; `autorestart 1` handles power-loss recovery). |
| `pmset -a autorestart 1` | `1` | Powers the Mac back on automatically after a mains power outage. |
| `pmset -a tcpkeepalive 1` | `1` | Keeps TCP keepalives active for Tailscale/SSH tunnels. |
| `pmset -a ttyskeepawake 1` | `1` | Prevents sleep while a remote SSH TTY is open. |
| `systemsetup -setrestartfreeze on` | `on` | Reboots the Mac automatically if the OS freezes. |
| `SoftwareUpdate AutomaticDownload` / `AutomaticallyInstallMacOSUpdates` | `false` | Stops multi-GB macOS upgrades and surprise overnight reboots. **Trade-off:** security fixes shipped inside point macOS releases wait for manual installation (`softwareupdate -i -a`). |
| `SoftwareUpdate CriticalUpdateInstall` / `ConfigDataInstall` | `true` | Keeps XProtect and Apple system data files updated automatically. |

**Revert:** `./macos-agent-server uninstall --restore`.

---

## <a id="sysctl"></a>2. `sysctl` — Kernel Socket Backlog, Kernel Maxfiles & launchd Soft Limit

**Default module (sudo).** Installs one deterministic `RunAtLoad` root LaunchDaemon (`/Library/LaunchDaemons/<prefix>.sysctl.plist`) that raises `launchctl limit maxfiles` first and then applies kernel `sysctl -w` (running `launchctl limit maxfiles` afterwards would overwrite `kern.maxfilesperproc` down to the soft limit):

| Parameter | Stock macOS | Configured | Why it exists |
| --- | --- | --- | --- |
| `kern.ipc.somaxconn` | `128` | `2048` | Prevents silent socket backlog drops when local dev servers, MCP servers, or agents burst concurrently. |
| `kern.maxfiles` | ~`12288`–`49152` | `524288` | System-wide open file descriptor ceiling. |
| `kern.maxfilesperproc` | ~`10240` | `262144` | Per-process kernel ceiling. |
| `launchctl limit maxfiles` | `256` soft | `65536` soft / `524288` hard | Raising `kern.maxfiles` alone leaves macOS's `launchd` soft limit at `256`, which still causes `EMFILE` inside LaunchAgents and shells. Setting `launchctl limit maxfiles` lifts the actual inherited limit. |

**Revert:** `./macos-agent-server uninstall` + reboot.

---

## <a id="spotlight"></a>3. `spotlight` — Persistent Spotlight Disable

**Default module (sudo).** Runs `mdutil -a -i off` now and at every boot, through `/Library/LaunchDaemons/<prefix>.headless-boot.plist`. This keeps `mds_stores` from indexing temporary agent worktrees.

**Why at every boot?** The setting survives a reboot on its own (tested on macOS 27.3). The daemon covers volumes added later and macOS updates that turn indexing back on.

**Why no `mdutil -X`?** It erases the index together with the "disabled" setting, so indexing comes back after the next reboot (tested on macOS 27.3).

**Trade-off:** Disables Spotlight indexing on all mounted volumes. Skip with `--skip spotlight` if you rely on Spotlight GUI search.

**Revert:** `./macos-agent-server uninstall --restore`. Only the volumes indexed before the module was applied are indexed again.

---

## <a id="ui"></a>4. `ui` — Deterministic Headless GUI & Screensaver (`-currentHost`)

**Default module (user).**
- Disables window, QuickLook, Dock, Mission Control, and Finder animations (`NSAutomaticWindowAnimationsEnabled`, `QLPanelAnimationDuration`, `autohide-delay`, `autohide-time-modifier`, `expose-animation-duration`, `launchanim`, `DisableAllAnimations`).
- Sets `com.apple.CrashReporter DialogType = none` so crash modals do not block GUI automation.
- Sets `DSDontWriteNetworkStores` and `DSDontWriteUSBStores` to `true`.
- Sets `defaults -currentHost write com.apple.screensaver idleTime -int 0` — **the `-currentHost` flag is essential** because macOS reads screensaver idle time from the ByHost preference domain and ignores writes to the global domain.

**Revert:** `./macos-agent-server uninstall --restore`.

---

## <a id="git"></a>5. `git` — Global Settings for Parallel Agent Worktrees

**Default module (user).**
- `core.fsmonitor = false`: prevents Git from spawning a persistent `git fsmonitor--daemon` for every temporary agent worktree.
- `core.untrackedcache = true` and `core.commitgraph = true`: keeps `git status` and `git log` fast without `fsmonitor`.

**Revert:** `./macos-agent-server uninstall --restore`.

---

## <a id="fseventsd"></a>6. `fseventsd` (Opt-in) — Two-Strike Physical Footprint Watchdog

**Opt-in module (sudo).** Installs `/Library/Application Support/<prefix>/fseventsd-recycle` (`root:wheel`, `0755` — **never** under user-writable `/usr/local/bin`) and a root LaunchDaemon running every 15 minutes.

- Measures actual Mach VM physical footprint via `/usr/bin/footprint -p <pid> -j` (more accurate than `ps` RSS).
- Requires **two consecutive readings** above `fseventsd_max_bytes` (default 1 GiB) before restarting `fseventsd`, avoiding false triggers on short spikes.
- Logs any `footprint`/`plutil` errors explicitly to `/var/log/fseventsd-recycle.log`.
- **Trade-off:** restarting `fseventsd` briefly drops active FSEvents streams; well-behaved watchers reconnect, though older watchers may need a restart.

---

## <a id="tidy"></a>7. `tidy` (Opt-in) — Threshold-Driven Disk, Cache & Log Janitor

**Opt-in module (user, requires `gui/<uid>` session). Always run `./macos-agent-server preview` before enabling.**

### What it never removes
1. **Anything `lsof` cannot vouch for:** each step that deletes files itself takes a fresh snapshot of open files, and does nothing when `lsof` fails or times out. Package caches are pruned by their own tool (`uv`, `brew`, `pnpm`…), which handles its own locking.
2. **Local work in `/tmp` and `$TMPDIR`:** your other temp entries are pruned after **24 hours** without a change (**3 hours** under disk pressure). An `.env*` file is kept, whatever its age, and so is a directory that holds one or a git repository with:
   - no network remote, or commits not pushed to one;
   - stashed, modified, untracked, or hidden (`skip-worktree`) files;
   - linked worktrees, whose index lives in that repository;
   - git-ignored files outside known build and cache directories, such as a local database;
   - a failing git command.
3. **Build directories git does not ignore:** a worktree directory is eligible only when it is untracked, git-ignored, idle, closed, and free of nested repositories, mount points, and `.env*` files. A repository nested in an ignored folder is left alone.
4. **`.env*` files, with one exception:** those inside `node_modules` do not count, because published packages ship their own.
5. **Docker and Podman data:** containers, volumes, images, and build cache are left alone. Docker limits its own build cache.

### Also good to know
- **Logs** are trimmed in place, so `launchd` keeps writing to them. Only `macos-agent-server-*.log` is trimmed unless you set `trim_all_user_logs`.
- **Low-disk alerts (`ntfy_url`)** send the hostname and the 8 largest `~/` directory names and sizes to that URL. Use a private, authenticated topic.

---

## <a id="reaper"></a>8. `reaper` (Opt-in) — Idle AI CLIs & Optional GUI Cleanup

**Opt-in module (user, requires `gui/<uid>` session). Always run `./macos-agent-server preview` before enabling.**

- **Own processes only:** reads `ps -U <uid>`, never signals parent shells or `tmux`, and re-checks the process identity right before stopping it.
- **Major CLIs supported:** `claude`, `codex`, `gemini`, `opencode`, `aider`, `cursor-agent`, `copilot` (+ `reaper.extra_agents`).
- **Most recent activity wins:** takes the latest of session log, TTY, CPU, and tool activity. A running tool protects its session, and the idle clock restarts when the tool ends. Shells, MCP servers started with the session, and the CLI's own helpers (Claude Code's git watcher, Codex's `node_repl` and `codex-code-mode-host`) protect it only while they use CPU. An MCP server is recognised by the name of its program, such as `mail-mcp`. Any other child process counts as a running tool. Sessions under a supervisor (`vscode-server`, `cursor-server`, `conductor`, `superset`, `crystal`, `zed-remote-server`, T3 Code) are skipped.
- **Unknown means keep:** when `ps` or `lsof` fails, or a terminal or session log cannot be read, the session is kept.
- **Privacy-safe logs:** logs only PID, agent name, and idle hours (never full command lines).
- **GUI cleanup is opt-in (empty lists by default):** `ephemeral_gui_apps` and `window_close_apps` default to `[]`. When explicitly configured, GUI cleanup runs only if:
  1. `IOHIDSystem HIDIdleTime >= gui_idle_hours` (fail-safe on `ioreg` error),
  2. `screen.lock` is neither recently touched nor `flock`-locked, AND
  3. Apple Screen Sharing is inactive (`pgrep -x screensharingd` / `ScreensharingAgent`, visible without root; fail-safe on error). *(Note: third-party VNC servers may not spawn `screensharingd`.)*

---

## <a id="pf"></a>9. `pf` (Opt-in) — LAN Admin Port Blocking via Apple PF Anchor

**Opt-in module (sudo).** Blocks inbound TCP `22` and `5900` on configured LAN interfaces while leaving Tailscale (`utun*`) and loopback untouched.

- Loads into Apple's `com.apple/250.<prefix>` anchor without editing `/etc/pf.conf` (survives macOS updates).
- Validates syntax via `pfctl -nf` before loading.
- Refuses to activate if Tailscale is inactive **and** `pf.rescue_lan_ip` is empty.
- Refuses to run from a LAN session that the rules would cut. Connect through Tailscale or from `pf.rescue_lan_ip`.
- Asks you to confirm within 60 seconds (`--pf-rollback-seconds`). Otherwise a detached root process puts the previous state back, even if your terminal is gone. A second change is refused until the first one is confirmed or rolled back.

---

## <a id="ssh"></a>10. `ssh` (Opt-in) — Key-Only SSH Hardening Drop-In

**Opt-in module (sudo).** Installs `/etc/ssh/sshd_config.d/050-<prefix>.conf`:
- Uses prefix `050-` so it sorts **before** Apple's `100-macos.conf` (OpenSSH uses first-match-wins).
- Validates `~/.ssh/authorized_keys` with `ssh-keygen -lf`, verifies non-group/world-writable permissions on `~`, `~/.ssh`, and `~/.ssh/authorized_keys` (`StrictModes`), checks that `ssh.allow_users` includes the current user, and runs `sshd -t` after writing (removing the drop-in automatically if validation fails).
- Sets `PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `PermitRootLogin no`, `PubkeyAuthentication yes`, and `AllowUsers`.
- Refuses to install if `~/.ssh/authorized_keys` is missing/empty, and automatically removes the drop-in if `sshd -t` fails.
- **FileVault note:** on macOS 26+ Apple Silicon, pre-boot FileVault SSH unlock uses password authentication at the pre-boot environment (separate from runtime `sshd`).

---

## <a id="tmux"></a>11. `tmux` (Opt-in) — LaunchAgent-Managed Persistent `tmux` Server

**Opt-in module (no sudo, requires `tmux` installed).** Installs `~/Library/LaunchAgents/<prefix>.tmux.plist`:
- **Why:** when an AI coding session or supervisor (T3 Code, Conductor, SSH wrapper) forks the first `tmux` server, that server inherits the session's tracking environment/process tree and gets killed when the session exits — taking down every other agent's panes with it.
- **How:** launches `tmux -D` directly under `launchd` (`ProcessType: Interactive`, `KeepAlive: true`, `SoftResourceLimits.NumberOfFiles: 1048576` so builds inside panes never hit launchd's 256-FD default). If a `tmux` server is already running, the wrapper waits for it to exit (checked every 30 s).

---

## <a id="mdm"></a>12. `mdm` — Role-Scoped PPPC, Managed Login Items & Quiet Notifications

- **Role-scoped PPPC (`mdm-profiles`):**
  - Terminals (`Terminal`, `iTerm`, `Ghostty`, `WezTerm`, `Warp`, `Alacritty`) & `/usr/libexec/sshd-keygen-wrapper`: Accessibility, Full Disk Access, PostEvent, AppleEvents, and `AllowStandardUserToSetSystemService` for ScreenCapture/ListenEvent (pass `--no-builtins` if you do not want default `sshd-keygen-wrapper`/`osascript`/`python3` entries).
  - System scripts (`/usr/bin/osascript`, `/usr/bin/python3` — inspected live via `codesign -dr -`, yielding `com.apple.dt.xcode_select.tool-shim-public` on Apple CLT): AppleEvents + Accessibility (no blanket Full Disk Access unless `--grant-fda-to-apps` is explicitly passed).
  - Browsers (`Safari`, `Chrome`, `Chromium`, `Firefox`, `Arc`, `Brave`, `Edge`, `Opera`, `Vivaldi`, `Orion`, `Dia`, `Zen`): **only** `ScreenCapture` (`AllowStandardUserToSetSystemService`) — never Full Disk Access or Accessibility.
- **`ScreenCapture` & `ListenEvent`** use `Authorization: AllowStandardUserToSetSystemService` (macOS rejects `Allowed: true` with `NSPOSIXErrorDomain Code=22`). A local user still toggles the switch once in System Settings.
- **PPPC on macOS 27:** Apple deprecates its keys in favour of the declarative `app.settings` configuration, which only suggests defaults the user must accept. The profiles still apply; for Accessibility, macOS 27 shows a notification for each app.
- **No Siri or Apple Intelligence restrictions:** a user-approved enrollment does make the Mac [supervised](https://support.apple.com/guide/deployment/about-device-supervision-dep1d89f0bff/web), so an MDM may set them. But Apple moved these keys to declarative management in macOS 26.4, and we have not measured any gain from them.
- **Self-hosted NanoMDM:** see [`mdm/nanomdm-docker/README.md`](../mdm/nanomdm-docker/README.md) for the verified multi-arch image, `-storage filekv`, CA-before-startup order, LibreSSL PKCS#12 notes, and security warning.

---

## <a id="inspect"></a>13. Host Readiness Diagnostics (`inspect`)

`./macos-agent-server inspect [--readiness] [--json] [--redact]` checks read-only items that commonly break unattended Mac servers and outputs a structured `readiness` checklist with security trade-offs and exact remediation steps (see [`docs/SETUP-GUIDE.md`](SETUP-GUIDE.md) for the complete A-to-Z walkthrough):
- **FileVault, `autoLoginUser` & Screen Lock:** flags whether power-loss reboots will pause at pre-boot unlock, whether user LaunchAgents won't start until login, or whether `sysadminctl -screenLock status` is still active.
- **Remote Login (SSH) & Screen Sharing:** checks `launchctl print system/com.openssh.sshd` and `system/com.apple.screensharing` (without requiring `sudo`) alongside valid OpenSSH public keys in `~/.ssh/authorized_keys`.
- **Tailscale:** checks `tailscale status --json` (`KeyExpiry` so the host doesn't silently expire after 180 days), whether Tailscale runs as a boot-time root daemon (`tailscaled` / Standalone `sysext`) vs user-session app (`user-app`), and a strict RFC 6598 (`100.64.0.0/10` on `utun*`) + running Tailscale daemon fallback.
- **Primary network interface:** checks `route -n get default` against `networksetup -listallhardwareports` to warn if a 24/7 server is running primarily on Wi-Fi instead of wired Ethernet.
- **Remote Management (ARD) & Legacy VNC:** warns if `ARDAgent` is active (overrides Screen Sharing ACLs) or `VNCLegacyConnectionsEnabled` (8-char DES password) is enabled.
- **OrbStack (when installed):** reads `orbctl config get memory_mib`/`cpu` and checks `/Applications/OrbStack.app` for an unapproved `com.apple.quarantine` flag (which can block unattended login-item startup after reboot; open OrbStack once to approve it).
- **APFS local snapshots:** counts `tmutil listlocalsnapshots /` (read-only; never auto-deleted).
- **Headless display:** checks `system_profiler SPDisplaysDataType` and warns only if no display is active (modern Apple Silicon Macs often provide a native 1080p virtual display without any HDMI dongle; older macOS/Intel hosts or cold boots may still need a virtual display or dummy plug for GUI automation).
- **SSH keys, Homebrew in `~/.zshenv`, `gui/<uid>` session, `launchctl limit maxfiles`, `tmux`, and MDM status.**

---

## <a id="not-included"></a>14. Tested and Left Out

We measure before adding a tweak. These were tested on macOS 27.3 with SIP on, or measured on a live Mac mini over 3.8 days, and are left out on purpose.

| Popular tweak | What happens |
| --- | --- |
| `launchctl disable` + kill for Photos analysis, Siri, Apple Intelligence, Tips, widgets | No lasting effect. With 29 agents disabled and killed, 19 of the 30 we track were running 46 seconds later, against 14 before. Every override is gone after a reboot, and `launchctl bootout` is refused by SIP. |
| Turning off Siri, Apple Intelligence, suggestions, Tips, and personalised ads with `defaults write` | No effect on what runs. In two VMs, each rebooted with and without the settings, the same 16 of 24 agents were running a minute later, with similar CPU and memory. Turn the features off in System Settings if you do not use them. |
| Blocking Apple's agents with the MDM `DeniedBinaries` list (macOS 27) | Not tested, on purpose. Independent write-ups report that [any such list, even an empty one, also blocks unsigned and ad hoc signed programs](https://northpole.security/blog/macos-27-app-settings), which covers most locally compiled code, and that it cannot reach most of the system anyway. |
| Removing widgets and animated wallpaper to save CPU | Real but tiny: about 18 CPU seconds each over 3.8 days, and 40 MB of RAM for the Weather widget. Remove them by hand in System Settings if you like. |
| Purging unified logs or Time Machine snapshots | macOS already limits both. Erasing them destroys diagnostic history or recovery points. |
