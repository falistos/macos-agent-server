# Self-Hosted NanoMDM (Minimal Docker Image)

A minimal multi-arch `FROM scratch` Docker image running [micromdm/nanomdm](https://github.com/micromdm/nanomdm) (`v0.9.0`, ~2–10 MB RAM) to enroll your Mac mini under **User-Approved MDM** — no Apple Business Manager or Supervision required.

> **Security warning:** An enrolled MDM server has remote administrative control over the Mac (profile installation, commands, lock/wipe). Host NanoMDM strictly on a private network (e.g., Tailscale behind HTTPS with a strong API key), protect your CA private key and APNs push certificate, and never expose NanoMDM directly to the public internet without authentication.

---

## 1. Generate Device Identity CA & Client PKCS#12 (Before Starting NanoMDM)

NanoMDM requires `-ca /data/ca.pem` to exist at startup, and macOS MDM enrollment requires a client identity certificate signed by that CA.

> **macOS PKCS#12 Gotcha (`SecKeychainItemImport Code=-323`):**
> Homebrew OpenSSL 3+ defaults to AES-256-CBC / PBKDF2 algorithms rejected by macOS when importing `.p12` MDM identities. Always generate the `.p12` using macOS's built-in LibreSSL (`/usr/bin/openssl`), or pass `-legacy` on OpenSSL 3.

```bash
mkdir -p ./data

# 1. Create a 10-year self-signed CA (keep ca.key private outside ./data!)
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout ca.key -out data/ca.pem -days 3650 \
  -subj "/CN=Homelab MDM Device CA"

# 2. Issue a client certificate for this Mac
/usr/bin/openssl req -newkey rsa:2048 -nodes \
  -keyout device.key -out device.csr \
  -subj "/CN=homelab-mac-01"
/usr/bin/openssl x509 -req -in device.csr -CA data/ca.pem -CAkey ca.key \
  -CAcreateserial -out device.crt -days 3650

# 3. Export PKCS#12 using macOS LibreSSL (/usr/bin/openssl)
/usr/bin/openssl pkcs12 -export \
  -inkey device.key -in device.crt -certfile data/ca.pem \
  -out device.p12 -passout pass:CHANGE_ME_P12_PASSWORD
```

---

## 2. Build & Run NanoMDM

```bash
docker build -t nanomdm:0.9.0 .

# /data must be writable by non-root UID 65532
sudo chown -R 65532:65532 ./data

docker run -d --name nanomdm --restart unless-stopped \
  -p 127.0.0.1:9000:9000 \
  -v "$(pwd)/data:/data" \
  nanomdm:0.9.0 \
  -listen :9000 \
  -api "CHANGE_ME_STRONG_RANDOM_API_KEY" \
  -storage filekv \
  -storage-dsn /data \
  -ca /data/ca.pem
```

Put a TLS reverse proxy (Caddy, nginx, or `tailscale serve`) in front of `127.0.0.1:9000` — macOS requires HTTPS with a trusted certificate for MDM check-in and server URLs.

---

## 3. Obtain & Upload an Apple Push Notification (APNs) MDM Certificate

1. Generate a Push CSR and private key (or obtain a signed vendor CSR via [mdmcert.download](https://mdmcert.download/)).
2. Sign in to [Apple Push Certificates Portal](https://identity.apple.com/pushcert/), upload the signed CSR, and download `MDM_*_Certificate.pem`.
3. Upload **both** the certificate and private key concatenated together (NanoMDM requires cert + key in one body):

```bash
cat MDM_*_Certificate.pem push.key | curl -fsS \
  -u "nanomdm:CHANGE_ME_STRONG_RANDOM_API_KEY" \
  -T - \
  https://mdm.example.ts.net/v1/pushcert
```

---

## 4. Enroll Your Mac & Push Profiles

1. Build an enrollment `.mobileconfig` containing:
   - `com.apple.security.pkcs12` payload embedding `device.p12` (base64) + password,
   - `com.apple.mdm` payload referencing that identity UUID, `SignMessage` set to `true` (required by NanoMDM), your HTTPS `ServerURL` (`https://mdm.example.ts.net/mdm`), `CheckInURL` (`https://mdm.example.ts.net/mdm`), and your APNs certificate's `Topic` (`com.apple.mgmt.External.<uuid>`).
   *(The upstream NanoMDM release archive includes a reference `enroll.mobileconfig` template.)*
2. Install the enrollment profile in **System Settings → General → Device Management** (interactive local approval grants **User-Approved MDM**).
3. Generate role-scoped PPPC & quiet-notification profiles with `macos-agent-server` (pass `--no-builtins` if you do not want default `sshd-keygen-wrapper` / `osascript` / `python3` entries):

```bash
./macos-agent-server mdm-profiles \
  --out-dir ./profiles \
  --config config.json \
  --app /System/Applications/Utilities/Terminal.app
plutil -lint ./profiles/*.mobileconfig
```

4. Base64-encode each `.mobileconfig` inside an `InstallProfile` MDM command plist and enqueue it to your device UDID via `PUT https://mdm.example.ts.net/v1/enqueue/<UDID>` (NanoMDM triggers the APNs push automatically on enqueue; you can also force a push with `GET https://mdm.example.ts.net/v1/push/<UDID>`).
