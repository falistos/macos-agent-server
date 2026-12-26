# Headless Mac Setup Guide

This guide covers one-time unattended-boot preparation (`bootstrap` + the remaining human-only Apple/OAuth steps), SSH and firewall lockdown, and the reboot drill. For the module commands, see the [README Quickstart](../README.md#quickstart).

`./macos-agent-server inspect --readiness` shows which settings below still need attention. The names in parentheses match its output.

---

## Threat Model First

Several settings trade **physical security** for **recovery without a human**. Decide which case applies before changing any of them:

- **Physically secured Mac (home, lab):** FileVault off, Automatic Login on, and Screen Lock off let everything restart after a power cut. Compensate with key-only SSH and admin ports closed on the LAN.
- **Exposed Mac (laptop, shared office, colocation):** keep FileVault on and Automatic Login off. After a reboot, unlock the disk over SSH (macOS 26+), then log in once through Screen Sharing to start user LaunchAgents.

---

## Automated One-Time Prep (`bootstrap`)

Six unattended-boot settings are automated via explicit opt-in flags on `./macos-agent-server bootstrap` (supports `--dry-run`, works over `ssh -t` without a monitor, never reads or stores passwords). Run only the flags you accept after reviewing each trade-off below.

### Ethernet (`primary_network`)

Plug in Ethernet, then move it above Wi-Fi:

```bash
./macos-agent-server bootstrap --ethernet-first
```

Wi-Fi can drop or fail to reconnect with nobody there to fix it.

### FileVault (`filevault`)

- **Off (interactive TTY — Apple prompts directly):** `./macos-agent-server bootstrap --disable-filevault` (runs `sudo fdesetup disable`). The Mac boots straight through after a power cut. Anyone who takes the Mac can read its disk.
- **On:** the disk stays encrypted, and every reboot waits for a password. On macOS 26+ Apple Silicon with Remote Login on, you can enter it over SSH: connect with the account password, get disconnected while the disk mounts, then reconnect. Tailscale is not running yet at that point, so connect from the LAN. See `man apple_ssh_and_filevault`.

### Automatic Login (`auto_login`, `gui_session`)

Requires FileVault off. Interactive TTY (runs `sudo sysadminctl -autologin set -userName <user> -password - interactive`):

```bash
./macos-agent-server bootstrap --auto-login
```

- **Why:** user LaunchAgents (`bloat`, `tidy`, `reaper`, `tmux`), login items such as OrbStack, and GUI automation start only once a user has logged in.
- **Trade-off:** anyone with a display and keyboard gets an unlocked desktop.

### Screen Lock (`screen_lock`)

Interactive TTY (runs `sysadminctl -screenLock off -password -`):

```bash
./macos-agent-server bootstrap --disable-screen-lock
```

- **Why:** a locked screen blocks GUI automation and Computer Use. If you use neither, leave it on.
- **Trade-off:** same as Automatic Login.

### Screen Sharing (`screen_sharing`, `remote_management`)

Enables Apple Screen Sharing, deactivates ARD (`kickstart`), and disables legacy 8-char DES VNC:

```bash
./macos-agent-server bootstrap --screen-sharing
```

- **Why:** Screen Sharing is the way in when a macOS prompt needs a click; legacy VNC truncates passwords to 8 characters; Remote Management (ARD) overrides Screen Sharing's access list and can reject valid logins.
- **Trade-off:** port 5900 (SRP account auth) is open on the LAN until the [lockdown](#ssh-and-pf-lockdown).

### Homebrew PATH (`zshenv_homebrew`)

`ssh <host> 'tmux ls'` reads `~/.zshenv` and skips `~/.zshrc` and `~/.zprofile`. Adds a delimited block (removed cleanly by `uninstall`):

```bash
./macos-agent-server bootstrap --zshenv-homebrew
```

---

## Human-Only Steps (Apple & OAuth Limits)

### Remote Login and SSH Keys (`ssh_enabled`, `ssh_keys`)

macOS requires Full Disk Access to toggle Remote Login from CLI, so enable it once at the console: **System Settings → General → Sharing → Remote Login → On**.

Then, from your workstation, install a key and prove that it works without a password:

```bash
ssh-copy-id -i ~/.ssh/id_ed25519.pub <user>@<mac-ip>
ssh <user>@<mac-ip> 'chmod go-w ~ && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys'
ssh -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no <user>@<mac-ip> hostname
```

**Trade-off:** port 22 accepts passwords from the LAN until the [lockdown](#ssh-and-pf-lockdown).

### Tailscale (`tailscale`)

Run it as a root daemon so it connects at boot, before anyone logs in. The Mac App Store app connects only after login.

```bash
brew install tailscale
sudo brew services start tailscale
tailscale up
```

Tailscale's Standalone app with Unattended Mode also works. Then turn off key expiry in the **Tailscale admin console → Machines → this Mac → Disable key expiry**; otherwise the Mac drops off the tailnet after about 180 days.

- **Trade-off:** without expiry, access depends on your ACLs and on revoking lost devices yourself.
- **Remote work:** restart `tailscaled` remotely only with a tested rescue path, such as a verified `pf.rescue_lan_ip` or someone at the Mac.
- **Moving from `Tailscale.app` to Homebrew:** disable the leftover VPN service with `sudo networksetup -setnetworkserviceenabled "Tailscale" off`. If the old `macsys` system extension is still registered, point the CLI at `/var/run/tailscaled.socket`.

### Passwordless `sudo` (optional)

An agent without a terminal needs it to apply root modules and fully check `pf` and `ssh`. **Trade-off:** every process running as your user can become root. Scope it in `/etc/sudoers.d/`.

### First-Launch Approvals (`orbstack_quarantine`)

Open each login item (OrbStack, Docker, desktop agents) once through Screen Sharing so Gatekeeper approves it. Until then it can hang after a reboot.

Homebrew 7 quarantines every cask it downloads. If an app stays quarantined after you open it, check its signature, then swap in a clean copy:

```bash
codesign -dvv /Applications/OrbStack.app   # confirm the developer before continuing
ditto /Applications/OrbStack.app /Applications/OrbStack-clean.app
xattr -dr com.apple.quarantine /Applications/OrbStack-clean.app
rm -rf /Applications/OrbStack.app && mv /Applications/OrbStack-clean.app /Applications/OrbStack.app
```

CLI casks such as `codex` can hang silently for the same reason. Clear them by hand, or set `tidy.unquarantine_casks` to `"auto"`, which removes the Gatekeeper check on Homebrew CLI casks.

### External Disks

The first access to `/Volumes/<disk>` from an agent or SSH session can block until someone clicks **Allow** on the console. Trigger it once through Screen Sharing, or pre-approve it with an MDM profile.

### Display (`display`)

Screen Sharing usually provides a virtual display. If `inspect` reports no display and GUI automation stalls after a cold boot, use BetterDisplay or an HDMI dummy plug.

### MDM (`mdm`, optional)

Only an MDM can pre-approve privacy prompts and silence Notification Center. **Trade-off:** whoever controls the MDM server controls the Mac. Follow [`mdm/nanomdm-docker/README.md`](../mdm/nanomdm-docker/README.md); Screen Recording and Input Monitoring still need one manual toggle.

---

## SSH and PF Lockdown

Do this last, one module at a time. Keep your current session open, and test each step from a second terminal.

**1. Key-only SSH.** Requires the key login test [above](#remote-login-and-ssh-keys-ssh_enabled-ssh_keys) to have passed.

```bash
./macos-agent-server apply --dry-run --only ssh --config config.json
./macos-agent-server apply --only ssh --config config.json
```

Open a new SSH session before continuing.

**2. Close ports 22 and 5900 on the LAN.** Requires working SSH over Tailscale, or a `pf.rescue_lan_ip` you have connected from.

```bash
./macos-agent-server apply --dry-run --only pf --config config.json
./macos-agent-server apply --only pf --pf-rollback-seconds 60 --config config.json
```

Open a new SSH session over Tailscale, or from the rescue address, then press Enter in the first terminal within 60 seconds. Otherwise the rules are removed, including when the first session disconnects. The confirmation needs an interactive terminal: without one, the rules are removed immediately and the command fails.

**3. Verify.** `check` does not accept `--pf-rollback-seconds`.

```bash
./macos-agent-server check --only ssh,pf --config config.json
```

---

## Reboot Drill

Run it once while you can still reach the Mac:

1. `sudo reboot`, then leave the keyboard and mouse alone.
2. After 60 to 90 seconds, reconnect with SSH over Tailscale. With FileVault on, unlock it from the LAN first.
3. Run both commands, passing `check` the module flags you applied:

```bash
./macos-agent-server inspect --readiness
./macos-agent-server check --config config.json <selection>
```

The drill passes when `check` reports 0 failures and `inspect` warns only about settings you chose to leave. With Automatic Login off, user LaunchAgents fail the check until you log in through Screen Sharing.
