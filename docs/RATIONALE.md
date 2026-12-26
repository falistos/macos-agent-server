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
6. [`bloat` (Opt-in) — Consumer, Photos & Apple Intelligence Daemons](#bloat)
7. [`fseventsd` (Opt-in) — Two-Strike Physical Footprint Watchdog](#fseventsd)
8. [`tidy` (Opt-in) — Threshold-Driven Disk, Cache & Log Janitor](#tidy)
9. [`reaper` (Opt-in) — Idle AI CLIs & Optional GUI Cleanup](#reaper)
10. [`pf` (Opt-in) — LAN Admin Port Blocking via Apple PF Anchor](#pf)
11. [`ssh` (Opt-in) — Key-Only SSH Hardening Drop-In](#ssh)
12. [`tmux` (Opt-in) — LaunchAgent-Owned Persistent tmux Server](#tmux)
13. [`mdm` — Least-Privilege PPPC, Managed Login Items & Quiet Notifications](#mdm)
14. [Host Readiness Diagnostics (`inspect`)](#inspect)

---

## <a id="power"></a>1. `power` — 24/7 Uptime, Crash Recovery & SoftwareUpdate

**Default module (sudo).**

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
| `systemsetup -setrestartpowerfailure on` | `on` | Parity with `autorestart 1` for power-loss recovery. |
| `systemsetup -setrestartfreeze on` | `on` | Reboots the Mac automatically if the OS freezes. |
| `SoftwareUpdate AutomaticDownload` / `AutomaticallyInstallMacOSUpdates` | `false` | Stops multi-GB macOS upgrades and surprise overnight reboots. **Trade-off:** security fixes shipped inside point macOS releases wait for manual installation (`softwareupdate -i -a`). |
| `SoftwareUpdate CriticalUpdateInstall` / `ConfigDataInstall` | `true` | Keeps XProtect and Apple system data files updated automatically. |

**Revert:** `./macos-agent-server uninstall --restore` (restores pre-apply `pmset` and `SoftwareUpdate` backup).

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

**Default module (sudo).** Installs `/Library/LaunchDaemons/<prefix>.headless-boot.plist` (`RunAtLoad: true`):

```sh
/usr/bin/mdutil -a -i off >/dev/null 2>&1 || true
/usr/bin/mdutil -X /System/Volumes/Data >/dev/null 2>&1 || true
```

**Why at every boot?** On recent macOS releases (observed on macOS 27), a one-shot `mdutil -a -i off` does not survive reboot — `/System/Volumes/Data` silently re-enables indexing after restart. Re-applying it at boot prevents `mds_stores` from indexing ephemeral agent worktrees.

**Trade-off:** Disables Spotlight indexing on all mounted volumes. Skip with `--skip spotlight` if you rely on Spotlight GUI search.

**Revert:** `./macos-agent-server uninstall --re-enable-spotlight`.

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

## <a id="bloat"></a>6. `bloat` (Opt-in) — Consumer, Photos & Apple Intelligence Daemons

**Opt-in module (user, requires active `gui/<uid>` session).** Installs `~/.local/bin/<prefix>-headless-harden` + `RunAtLoad` LaunchAgent.

Disables 24 Apple consumer, Photos, Siri, Screen Time, Spotlight-knowledge, and Apple Intelligence user agents (`photoanalysisd`, `mediaanalysisd`, `cloudphotod`, `photolibraryd`, `parsecd`, `parsec-fbf`, `suggestd`, `intelligenceplatformd`, `intelligencetasksd`, `intelligenceflowd`, `intelligencecontextd`, `knowledgeconstructiond`, `spotlightknowledged`, `hybridsearchd`, `peopled`, `ap.promotedcontentd`, `tipsd`, `triald`, `duetexpertd`, `gamed`, `ScreenTimeAgent`, `Siri.agent`, `assistantd`, `siriknowledged`) at every login because recent macOS releases reset SIP-protected disable overrides on reboot.

**Why opt-in?** It disrupts Photos, iCloud Photos sync, Siri, and Screen Time if you also use this Mac as a personal desktop.

**Revert:** `./macos-agent-server uninstall --restore` (re-enables all 24 agents via `launchctl enable` when `bloat` was applied).

---

## <a id="fseventsd"></a>7. `fseventsd` (Opt-in) — Two-Strike Physical Footprint Watchdog

**Opt-in module (sudo).** Installs `/Library/Application Support/<prefix>/fseventsd-recycle` (`root:wheel`, `0755` — **never** under user-writable `/usr/local/bin`) and a root LaunchDaemon running every 15 minutes.

- Measures actual Mach VM physical footprint via `/usr/bin/footprint -p <pid> -j` (more accurate than `ps` RSS).
- Requires **two consecutive readings** above `fseventsd_max_bytes` (default 1 GiB) before restarting `fseventsd`, avoiding false triggers on short spikes.
- Logs any `footprint`/`plutil` errors explicitly to `/var/log/fseventsd-recycle.log`.
- **Trade-off:** restarting `fseventsd` briefly drops active FSEvents streams; well-behaved watchers reconnect, though older watchers may need a restart.

---

## <a id="tidy"></a>8. `tidy` (Opt-in) — Threshold-Driven Disk, Cache & Log Janitor

**Opt-in module (user, requires `gui/<uid>` session). Always run `./macos-agent-server preview` before enabling.**

### Strict non-deletion guarantees
1. **Fail-safe `lsof`:** if `lsof` fails or times out, all open-file-dependent steps (`tidy_tmp`, `tidy_artifacts`, `stop_idle_fsmonitors`, `chrome-clone`) abort cleanly instead of assuming nothing is open.
2. **Unbounded git protection in `/tmp` & `$TMPDIR`:** non-git temp entries owned by your UID are pruned after **24 hours** of inactivity (**3 hours** under disk pressure). Any directory containing a `.git` repository (or a bare repo / raw `.git` directory copy) with no network remote, commits not pushed to a network remote on any branch, stashed work, dirty/untracked/skip-worktree files, sensitive `.env*` files, or a failing git command is kept **indefinitely** (no 7-day expiry).
3. **Explicit `git check-ignore` for worktree build dirs:** a directory in a worktree is only eligible if `git ls-files` succeeds and is empty, `git check-ignore -q` returns `0`, and it contains no nested git repo, mount point, or `.env*` file. An untracked, unignored `build/release.sh` or `target/.env` is never removed.
4. **Docker containers and volumes are NEVER pruned (Podman excluded):** `docker_builder_prune` is `false` by default; when explicitly enabled, it prunes **only** the Docker build cache, **only** under disk pressure, and **only** after verifying the active Docker endpoint is a local `unix://` socket (`docker context inspect`). Podman is excluded because `podman builder prune -af` aliases `image prune -af`.
5. **Bounded EOF log trimming:** reads from EOF in 64 KiB chunks (capped at 4 MiB RAM) and rewrites in-place so `launchd` file descriptors stay valid. By default trims only `macos-agent-server-*.log` (`trim_all_user_logs: false`).
6. **Homebrew CLI cask unquarantine is OFF by default** (`unquarantine_casks: "off"`). Set `"auto"` or an explicit list only if you hit headless Gatekeeper stalls on Homebrew CLI casks.
7. **Privacy note for `ntfy_url`:** low-disk alerts send the hostname and the 8 largest `~/` directory names/sizes to your configured URL — use a private authenticated topic.

---

## <a id="reaper"></a>9. `reaper` (Opt-in) — Idle AI CLIs & Optional GUI Cleanup

**Opt-in module (user, requires `gui/<uid>` session). Always run `./macos-agent-server preview` before enabling.**

- **Own UID only:** queries `ps -U <uid>`, catches vanished PIDs cleanly, never sends `SIGHUP` to parent shells, and never kills generic unknown processes (such as `tmux` servers).
- **Major CLIs supported:** `claude`, `codex`, `gemini`, `opencode`, `aider`, `cursor-agent`, `copilot` (+ `reaper.extra_agents`).
- **Most recent activity wins:** computes `max(native_session_log_mtime, tty_activity_mtime, last_cpu_progress_time)`. An old session log never overrides a live terminal or growing CPU usage. Agents with any active non-shell child process or protected ancestor (`vscode-server`, `cursor-server`, `conductor`, `superset`, `crystal`, `zed-remote-server`, `T3 Code` / `t3 serve`) are skipped.
- **Privacy-safe logs:** logs only PID, agent name, and idle hours (never full command lines).
- **GUI cleanup is opt-in (empty lists by default):** `ephemeral_gui_apps` and `window_close_apps` default to `[]`. When explicitly configured, GUI cleanup runs only if:
  1. `IOHIDSystem HIDIdleTime >= gui_idle_hours` (fail-safe on `ioreg` error),
  2. `screen.lock` is neither recently touched nor `flock`-locked, AND
  3. Apple Screen Sharing is inactive (`pgrep -x screensharingd` / `ScreensharingAgent`, visible without root; fail-safe on error). *(Note: third-party VNC servers may not spawn `screensharingd`.)*

---

## <a id="pf"></a>10. `pf` (Opt-in) — LAN Admin Port Blocking via Apple PF Anchor

**Opt-in module (sudo).** Blocks inbound TCP `22` and `5900` on configured LAN interfaces while leaving Tailscale (`utun*`) and loopback untouched.

- Loads into Apple's `com.apple/250.<prefix>` anchor without editing `/etc/pf.conf` (survives macOS updates).
- Validates syntax via `pfctl -nf` before loading.
- Refuses to activate if Tailscale is inactive **and** `pf.rescue_lan_ip` is empty.
- Supports `--pf-rollback-seconds 60` to auto-flush the anchor if a new connection fails to verify.

---

## <a id="ssh"></a>11. `ssh` (Opt-in) — Key-Only SSH Hardening Drop-In

**Opt-in module (sudo).** Installs `/etc/ssh/sshd_config.d/050-<prefix>.conf`:
- Uses prefix `050-` so it sorts **before** Apple's `100-macos.conf` (OpenSSH uses first-match-wins).
- Validates `~/.ssh/authorized_keys` with `ssh-keygen -lf`, verifies non-group/world-writable permissions on `~`, `~/.ssh`, and `~/.ssh/authorized_keys` (`StrictModes`), checks that `ssh.allow_users` includes the current user, and runs `sshd -t` after writing (removing the drop-in automatically if validation fails).
- Sets `PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `PermitRootLogin no`, `PubkeyAuthentication yes`, and `AllowUsers`.
- Refuses to install if `~/.ssh/authorized_keys` is missing/empty, and automatically removes the drop-in if `sshd -t` fails.
- **FileVault note:** on macOS 26+ Apple Silicon, pre-boot FileVault SSH unlock uses password authentication at the pre-boot environment (separate from runtime `sshd`).

---

## <a id="tmux"></a>12. `tmux` (Opt-in) — LaunchAgent-Managed Persistent `tmux` Server

**Opt-in module (no sudo, requires `tmux` installed).** Installs `~/Library/LaunchAgents/<prefix>.tmux.plist`:
- **Why:** when an AI coding session or supervisor (T3 Code, Conductor, SSH wrapper) forks the first `tmux` server, that server inherits the session's tracking environment/process tree and gets killed when the session exits — taking down every other agent's panes with it.
- **How:** launches `tmux -D` directly under `launchd` (`ProcessType: Interactive`, `KeepAlive: true`, `SoftResourceLimits.NumberOfFiles: 1048576` so builds inside panes never hit launchd's 256-FD default). If a `tmux` server is already running, the wrapper waits cleanly instead of clobbering it.

---

## <a id="mdm"></a>13. `mdm` — Role-Scoped PPPC, Managed Login Items & Quiet Notifications

- **Role-scoped PPPC (`mdm-profiles`):**
  - Terminals (`Terminal`, `iTerm`, `Ghostty`, `WezTerm`, `Warp`, `Alacritty`) & `/usr/libexec/sshd-keygen-wrapper`: Accessibility, Full Disk Access, PostEvent, AppleEvents, and `AllowStandardUserToSetSystemService` for ScreenCapture/ListenEvent (pass `--no-builtins` if you do not want default `sshd-keygen-wrapper`/`osascript`/`python3` entries).
  - System scripts (`/usr/bin/osascript`, `/usr/bin/python3` — inspected live via `codesign -dr -`, yielding `com.apple.dt.xcode_select.tool-shim-public` on Apple CLT): AppleEvents + Accessibility (no blanket Full Disk Access unless `--grant-fda-to-apps` is explicitly passed).
  - Browsers (`Safari`, `Chrome`, `Chromium`, `Firefox`, `Arc`, `Brave`, `Edge`, `Opera`, `Vivaldi`, `Orion`, `Dia`, `Zen`): **only** `ScreenCapture` (`AllowStandardUserToSetSystemService`) — never Full Disk Access or Accessibility.
- **`ScreenCapture` & `ListenEvent`** use `Authorization: AllowStandardUserToSetSystemService` (macOS rejects `Allowed: true` with `NSPOSIXErrorDomain Code=22`). A local user still toggles the switch once in System Settings.
- **No `com.apple.applicationaccess` AI keys:** rejected on unsupervised Macs with `CPProfileManager 134030`.
- **Self-hosted NanoMDM:** see [`mdm/nanomdm-docker/README.md`](../mdm/nanomdm-docker/README.md) for the verified multi-arch image, `-storage filekv`, CA-before-startup order, LibreSSL PKCS#12 notes, and security warning.

---

## <a id="inspect"></a>14. Host Readiness Diagnostics (`inspect`)

`./macos-agent-server inspect [--readiness] [--json] [--redact]` checks read-only items that commonly break unattended Mac servers and outputs a structured `readiness` checklist with security trade-offs and exact remediation steps (see [`docs/SETUP-GUIDE.md`](SETUP-GUIDE.md) for the complete A-to-Z walkthrough):
- **FileVault, `autoLoginUser` & Screen Lock:** flags whether power-loss reboots will pause at pre-boot unlock, whether user LaunchAgents won't start until login, or whether `sysadminctl -screenLock status` is still active.
- **Remote Login (SSH) & Screen Sharing:** checks `launchctl print system/com.openssh.sshd` and `system/com.apple.screensharing` (without requiring `sudo`) alongside valid OpenSSH public keys in `~/.ssh/authorized_keys`.
- **Tailscale:** checks `tailscale status --json` (`KeyExpiry` so the host doesn't silently expire after 180 days), whether Tailscale runs as a boot-time root daemon (`tailscaled` / Standalone `sysext`) vs user-session app (`user-app`), and a strict RFC 6598 (`100.64.0.0/10` on `utun*`) + running Tailscale daemon fallback.
- **Primary network interface:** checks `route -n get default` against `networksetup -listallhardwareports` to warn if a 24/7 server is running primarily on Wi-Fi instead of wired Ethernet.
- **Remote Management (ARD) & Legacy VNC:** warns if `ARDAgent` is active (overrides Screen Sharing ACLs) or `VNCLegacyConnectionsEnabled` (8-char DES password) is enabled.
- **OrbStack (when installed):** reads `orbctl config get memory_mib`/`cpu` and checks `/Applications/OrbStack.app` for an unapproved `com.apple.quarantine` flag (which can block unattended login-item startup after reboot; fix with a clean `ditto` copy + `xattr -dr com.apple.quarantine` swap).
- **APFS local snapshots:** counts `tmutil listlocalsnapshots /` (read-only; never auto-deleted).
- **Headless display:** checks `system_profiler SPDisplaysDataType` and warns only if no display is active (modern Apple Silicon Macs often provide a native 1080p virtual display without any HDMI dongle; older macOS/Intel hosts or cold boots may still need a virtual display or dummy plug for GUI automation).
- **SSH keys, Homebrew in `~/.zshenv`, `gui/<uid>` session, `launchctl limit maxfiles`, `tmux`, MDM status, and Docker context.**
