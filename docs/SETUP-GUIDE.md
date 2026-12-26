# End-to-End Headless Mac Server Setup Guide (A to Z)

This guide covers **everything** needed to turn a fresh Apple Silicon Mac (Mac mini / Mac Studio) into a 24/7, self-recovering headless server for AI coding agents — including the **manual macOS settings that Apple prevents scripts from automating**, their **security trade-offs**, and a **post-reboot verification drill**.

Run `./macos-agent-server inspect --readiness` at any point to see which prerequisites are green and which still need attention.

---

## Threat Model First (Read Before Changing Boot Security)

Several headless prerequisites deliberately trade **physical console security** for **zero-touch reboot recovery**:

- **Dedicated home / physically secured Mac mini:** turning off FileVault, enabling Automatic Login, and disabling Screen Lock lets the Mac recover automatically after a power cut — including user-domain `launchd` agents (`tidy`, `reaper`, `tmux`, `bloat`), OrbStack, and Computer Use apps. Compensate with **key-only SSH**, **Tailscale-only admin access (`pf`)**, and physical security.
- **Shared office, colocation, or laptop:** **keep FileVault ON** and **do not enable Automatic Login**. On **macOS 26+ Apple Silicon**, you can unlock FileVault remotely over pre-boot SSH after a reboot, then log in once via Screen Sharing if you need GUI/user LaunchAgents.

---

## Phase 0 — Unattended Boot & Remote Access (Manual macOS Settings)

Apple protects disk encryption, `/etc/kcpassword` (Auto-Login), and Sharing toggles behind System Settings / Full Disk Access. Configure these once on the Mac (directly with a monitor/keyboard or over Screen Sharing):

### 1. Wired Ethernet (Recommended)
- Plug in Ethernet and move it above Wi-Fi in **System Settings → Network → `...` → Set Service Order**.
- **Why:** Wi-Fi drops, power-save pauses, and pre-boot reconnect failures are the #1 cause of flaky headless Macs.

### 2. FileVault (Disk Encryption vs Zero-Touch Reboot)
- **System Settings → Privacy & Security → FileVault**.
- **Trade-off:**
  - **FileVault OFF:** power-loss reboots go straight through to macOS with zero human action, **but the internal SSD is unencrypted at rest** (anyone with physical access to the Mac can read disk contents).
  - **FileVault ON:** internal disk stays encrypted at rest, **but reboots pause at the pre-boot unlock screen** until unlocked locally or via macOS 26+ Apple Silicon pre-boot SSH unlock (which uses password auth at the pre-boot stage, independent of runtime `sshd`).

### 3. Automatic Login (`autoLoginUser`)
- **System Settings → Users & Groups → Automatically log in as `<your user>`** (requires FileVault OFF).
- **Why:** macOS only starts `gui/<uid>` LaunchAgents (`tidy`, `reaper`, `bloat`, `tmux`), Login Items (OrbStack, desktop agent hosts), and GUI/Computer Use sessions once a user logs in. Without Auto-Login, a reboot leaves all user LaunchAgents stopped until someone logs in.
- **Security implication:** Anyone who plugs a display and keyboard into the Mac gets an unlocked desktop session. Only enable on a physically secured host.

### 4. Screen Lock Off (If Running Headless GUI / Computer Use)
- **System Settings → Lock Screen → Require password after screen saver begins or display is turned off → Never**.
- Note: the baseline `power` + `ui` modules already set `displaysleep 0` and `screensaver idleTime 0` (`-currentHost`), so the console will not auto-lock on idle; setting Lock Screen to **Never** ensures a display wake or manual screensaver trigger does not lock out GUI automation.
- **Security implication:** Same physical-console warning as Automatic Login.

### 5. Remote Login (SSH) + SSH Keys
- **System Settings → General → Sharing → Remote Login → ON**.
- From your workstation, copy your Ed25519 key and verify key login before ever disabling passwords:
  ```bash
  ssh-copy-id -i ~/.ssh/id_ed25519.pub <user>@<mac-ip>
  ssh <user>@<mac-ip> 'chmod go-w ~ && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys'
  ssh -o PasswordAuthentication=no <user>@<mac-ip> hostname
  ```
- **Security implication:** Enabling Remote Login opens port 22 on LAN until you apply the opt-in `ssh` (key-only) and `pf` (LAN block) modules in Phase 4.

### 6. Apple Screen Sharing (GUI Fallback) — Without ARD or Legacy VNC
- **System Settings → General → Sharing → Screen Sharing → ON**.
- Click the `(i)` button next to Screen Sharing and confirm **"VNC viewers may control screen with password" is OFF** (legacy VNC truncates passwords to an 8-character DES hash).
- Confirm **Remote Management (ARD)** is **OFF** (ARD silently overrides Screen Sharing ACLs and breaks logins if privileges drift).
- **Security implication:** Screen Sharing listens on port 5900 (SRP account auth). Block LAN port 5900 with the opt-in `pf` module once Tailscale is running.

### 7. Tailscale as a Boot-Time System Daemon + Key Expiry OFF
- **Prefer a boot-time root daemon** over the sandboxed Mac App Store GUI app:
  ```bash
  brew install tailscale
  sudo brew services start tailscale
  tailscale up --ssh=false   # or your preferred flags
  ```
  *(Alternatively, use Tailscale's official Standalone macOS System Extension with Unattended Mode enabled.)*
- **Why:** The sandboxed GUI app only connects *after* a user logs into the console. A root `tailscaled` LaunchDaemon brings the tailnet up **at boot before login**, so you can still SSH in even if Auto-Login breaks after a macOS update.
- **Disable Key Expiry:** in the Tailscale Admin Console → **Machines → this Mac → Disable key expiry**. Otherwise the server silently disconnects after ~180 days.
- **Security implication:** Disabling key expiry shifts trust to your Tailscale ACLs and manual device revocation. Never run `launchctl kickstart` on `tailscaled` remotely without a tested rescue path (`pf.rescue_lan_ip` or physical access).
- **Migration gotcha:** If you previously installed `Tailscale.app` and later switched to Homebrew `tailscaled`, disable the leftover macOS VPN service (`sudo networksetup -setnetworkserviceenabled "Tailscale" off`) and pin `/var/run/tailscaled.socket` if an old `macsys` system extension is still registered.

### 8. Command Line Tools, Homebrew, and `~/.zshenv`
- Install Xcode Command Line Tools (`xcode-select --install`) and Homebrew (`/opt/homebrew`).
- Add Homebrew to **`~/.zshenv`** (not only `~/.zshrc` / `~/.zprofile`), because non-interactive SSH commands (`ssh macmini 'tmux ls'`) and LaunchAgents read `~/.zshenv` and skip interactive shell configs:
  ```bash
  grep -q '/opt/homebrew/bin' ~/.zshenv 2>/dev/null || \
    echo 'export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:$PATH"' >> ~/.zshenv
  ```
- **Optional — passwordless `sudo`:** only if you want unattended admin automation or agent-driven `apply`/`check`. If you enable it, scope it tightly in `/etc/sudoers.d/` and understand that any process running as your user gains root access.

### 9. First-Launch Approvals (Gatekeeper, Login Items, External SSDs & Display)
- **GUI Login Items (OrbStack, Docker, desktop agent apps):** launch each app **once** via Screen Sharing so macOS approves its first-launch Gatekeeper check.
  - **Homebrew 7 quarantine trap:** Homebrew 7 marks every downloaded cask with `com.apple.quarantine` (even CLI casks like `codex`), which can hang headless invocations silently on `syspolicyd`. If an app in `/Applications` stays quarantined (`inspect` warns on `/Applications/OrbStack.app`), swap in a clean copy:
    ```bash
    ditto /Applications/OrbStack.app /Applications/OrbStack-clean.app
    xattr -dr com.apple.quarantine /Applications/OrbStack-clean.app
    rm -rf /Applications/OrbStack.app && mv /Applications/OrbStack-clean.app /Applications/OrbStack.app
    ```
  - For CLI casks under `/opt/homebrew/Caskroom/`, you can clear quarantine manually or opt into `tidy.unquarantine_casks: "auto"` (review security trade-off: removes Gatekeeper quarantine only on Homebrew-managed CLI casks).
- **External USB/Thunderbolt SSDs:** if an agent or SSH session accesses `/Volumes/<Disk>`, macOS may block I/O indefinitely (`__WAITING_ON_APPROVAL_FROM_SANDBOXD__`) until someone clicks **Allow** on the console or deploys an MDM PPPC profile.
- **Headless Display:** modern Apple Silicon Macs usually expose a virtual display when Screen Sharing connects; if `inspect` reports `Displays=0` and GUI/Computer Use stalls after a cold boot, use BetterDisplay or an inexpensive HDMI dummy plug.

---

## Phase 1 — Inspect & Generate Tailored Config

```bash
git clone https://github.com/falistos/macos-agent-server.git
cd macos-agent-server

# Read-only discovery + full readiness checklist (no sudo)
./macos-agent-server inspect --readiness

# Generate config.json scaled to your disk size, checkouts, worktrees, and LAN interfaces
./macos-agent-server init-config --output config.json
```

Review `config.json` before applying anything.

---

## Phase 2 — Apply Non-Destructive System Baseline

Applies only the 5 safe default modules (`power`, `sysctl`, `spotlight`, `ui`, `git`):

```bash
./macos-agent-server apply --dry-run --config config.json
./macos-agent-server apply --config config.json
./macos-agent-server check --config config.json
```

*(Laptop users: add `--skip power`. Users who rely on Spotlight GUI search: add `--skip spotlight`.)*

---

## Phase 3 — Opt-In Maintenance & Session Resilience

Always preview `tidy` and `reaper` before enabling them:

```bash
./macos-agent-server preview --config config.json
./macos-agent-server preview --only tidy --level pressure --config config.json
```

Then enable only what fits this machine:
- `--include-maintenance` adds `bloat` (disables Photos/Siri/Screen Time/Apple Intelligence agents — **dedicated servers only**), `fseventsd` (1 GiB physical-footprint watchdog), `tidy` (3-tier disk janitor), and `reaper` (idle AI CLI reaper).
- `--include-tmux` (requires `brew install tmux`) adds a LaunchAgent-owned `tmux` server so exiting an AI agent session never kills shared panes.

```bash
./macos-agent-server apply --include-maintenance --include-tmux --config config.json
./macos-agent-server check --include-maintenance --include-tmux --config config.json
```

---

## Phase 4 — Opt-In Network & SSH Lockdown

Only after verifying **SSH key login** AND **Tailscale connectivity** (or setting `pf.rescue_lan_ip` in `config.json`):

```bash
# 1. Key-only SSH drop-in (validates authorized_keys + StrictModes + sshd -t)
./macos-agent-server apply --only ssh --config config.json

# 2. LAN PF anchor blocking TCP 22 & 5900 on LAN (Tailscale stays open)
#    Use --pf-rollback-seconds 60: verify SSH over Tailscale in a second terminal,
#    then press ENTER; otherwise PF automatically rolls back (including on SIGHUP/disconnect).
./macos-agent-server apply --only pf --pf-rollback-seconds 60 --config config.json
```

---

## Phase 5 — Optional Local MDM (Zero TCC Popups & Quiet Notifications)

If you run autonomous agents or Computer Use and want zero TCC privacy popups and zero Notification Center banners:

1. Stand up local NanoMDM following [`mdm/nanomdm-docker/README.md`](../mdm/nanomdm-docker/README.md) (User-Approved MDM is sufficient — no Apple Business Manager required).
2. Generate least-privilege `.mobileconfig` profiles:
   ```bash
   ./macos-agent-server mdm-profiles --out-dir ./profiles --config config.json
   plutil -lint ./profiles/*.mobileconfig
   ```
3. Push both profiles via NanoMDM. Note: Apple requires a human to toggle **Screen Recording** and **Input Monitoring** once in System Settings even with MDM PPPC (`AllowStandardUserToSetSystemService`).

---

## Phase 6 — Unattended Reboot Verification Drill

Never assume a headless server recovers after a power cut until you prove it once while you can still reach the machine physically:

```bash
# 1. Reboot the Mac
sudo reboot
```

Wait ~60–90 seconds, then reconnect over Tailscale SSH (without touching the keyboard/mouse on the Mac) and run:

```bash
cd ~/macos-agent-server
./macos-agent-server inspect --readiness
./macos-agent-server check --config config.json [your applied flags]
launchctl print gui/$(id -u) | head -n 5   # confirms Auto-Login opened gui/<uid>
tmux ls 2>&1 || true                       # confirms launchd tmux if enabled
```

If every check passes and `inspect --readiness` reports zero unexpected warnings, your Mac is genuinely ready for 24/7 unattended operation.
