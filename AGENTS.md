# macos-agent-server

A CLI that turns an Apple Silicon Mac into an always-on headless server for AI agents. It changes power, boot, firewall, and SSH settings on the Mac it runs on.

## Working on a Mac

**Before setting up, auditing, changing, or uninstalling anything on a Mac (this one or a remote one over SSH), read [`skills/macos-agent-server-setup/SKILL.md`](skills/macos-agent-server-setup/SKILL.md) and follow it.** It holds the consent gates, the lockout risks, and the command order. Until you have read it, run only `inspect`, `list-modules`, `explain`, `preview`, `check`, `bootstrap --dry-run`, and `apply --dry-run`, as the normal user (never `sudo ./macos-agent-server`).

- [`docs/SETUP-GUIDE.md`](docs/SETUP-GUIDE.md): threat model, `bootstrap` vs human-only macOS steps, SSH/PF lockdown, reboot drill.
- [`docs/RATIONALE.md`](docs/RATIONALE.md): what each module changes, why, its trade-off, and how to revert it (`./macos-agent-server explain <module>` for the short version).
- [`mdm/nanomdm-docker/README.md`](mdm/nanomdm-docker/README.md): self-hosted MDM, only for pre-approved privacy prompts and quiet notifications.

## Changing this repository

- Runtime code is Python standard library only and must run on Apple's `/usr/bin/python3` (3.9).
- `tidy` deletes files and `reaper` stops processes: when a probe fails or times out, they keep the target. Preserve that in every change.
- Use placeholder users, hosts, and IPs in code, tests, and docs. Share `inspect` output publicly only with `--redact`.
- Run the checks in [`README.md`](README.md#development--tests).
