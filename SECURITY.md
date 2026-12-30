# Security Policy

`macos-agent-server` runs commands as root and changes SSH, firewall, and login settings, so security reports are welcome.

**Report a vulnerability privately** through [GitHub security advisories](https://github.com/falistos/macos-agent-server/security/advisories/new). Please do not open a public issue. Include the macOS version, the command, and `inspect --redact` output.

Only the latest release gets fixes.

In scope: privilege escalation, SSH or firewall rules weaker than documented, a lockout despite the rollback, and deletion of data the documentation says is kept.
