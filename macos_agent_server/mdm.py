"""Apple MDM Configuration Profile (.mobileconfig) builders with least-privilege PPPC."""
from __future__ import annotations

import plistlib
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .config import validate_label_prefix

UUID_NAMESPACE = uuid.UUID("6f7a8f28-23a1-4a76-b592-12f38ef6e104")

AUTO_MDM_APP_CANDIDATES: tuple[str, ...] = (
    "/System/Applications/Utilities/Terminal.app",
    "/Applications/iTerm.app",
    "/Applications/Ghostty.app",
    "/Applications/WezTerm.app",
    "/Applications/Warp.app",
    "/Applications/Alacritty.app",
    "/Applications/Google Chrome.app",
    "/Applications/Chromium.app",
    "/Applications/Arc.app",
    "/Applications/Brave Browser.app",
    "/Applications/Visual Studio Code.app",
    "/Applications/Cursor.app",
    "/Applications/Zed.app",
    "/Applications/T3 Code.app",
    "/Applications/T3 Code (Beta).app",
)

SILENCED_NOTIFICATION_BUNDLES: tuple[str, ...] = (
    "com.apple.AppStore",
    "com.apple.AppStoreDaemon",
    "com.apple.SoftwareUpdateNotificationManager",
    "com.apple.SoftwareUpdate",
    "com.apple.tips",
    "com.apple.TipsNotificationExtension",
    "com.apple.ScreenTimeAgent",
    "com.apple.FollowUpUI",
    "com.apple.CoreFollowUp",
    "com.apple.AskPermissionUI",
    "com.apple.UserNotificationCenter",
    "com.apple.TMHelperAgent",
    "com.apple.DiskArbitrationAgent",
    "com.apple.storagekitd",
    "com.apple.icloud.fmfd",
    "com.apple.iCloudNotificationAgent",
    "com.apple.MobileSMS",
    "com.apple.FaceTime",
    "com.apple.mail",
    "com.apple.iCal",
    "com.apple.reminders",
    "com.apple.Notes",
    "com.apple.Photos",
    "com.apple.news",
    "com.apple.stocks",
    "com.apple.weather",
    "com.apple.podcasts",
    "com.apple.Music",
    "com.apple.TV",
    "com.apple.GameCenterUI",
    "com.apple.Home",
    "com.apple.findmy",
    "com.google.Chrome",
    "dev.kdrag0n.MacVirt",
    "com.docker.docker",
)

APPLE_EVENT_TARGETS: list[tuple[str, str]] = [
    ("com.apple.finder", 'identifier "com.apple.finder" and anchor apple'),
    ("com.apple.mail", 'identifier "com.apple.mail" and anchor apple'),
    ("com.apple.iCal", 'identifier "com.apple.iCal" and anchor apple'),
    ("com.apple.Notes", 'identifier "com.apple.Notes" and anchor apple'),
    ("com.apple.reminders", 'identifier "com.apple.reminders" and anchor apple'),
    ("com.apple.systemevents", 'identifier "com.apple.systemevents" and anchor apple'),
    ("com.apple.Safari", 'identifier "com.apple.Safari" and anchor apple'),
]

TERMINAL_BUNDLE_IDS = {
    "com.apple.Terminal",
    "com.googlecode.iterm2",
    "com.mitchellh.ghostty",
    "com.github.wez.wezterm",
    "dev.warp.Warp-Stable",
    "org.alacritty",
}
BROWSER_BUNDLE_IDS = {
    "com.apple.Safari",
    "com.apple.SafariTechnologyPreview",
    "com.google.Chrome",
    "com.google.Chrome.canary",
    "org.chromium.Chromium",
    "org.mozilla.firefox",
    "org.mozilla.firefoxdeveloperedition",
    "company.thebrowser.Browser",
    "company.thebrowser.dia",
    "com.brave.Browser",
    "com.microsoft.edgemac",
    "com.operasoftware.Opera",
    "com.vivaldi.Vivaldi",
    "com.kagi.kagimacOS",
    "app.zen-browser.zen",
}


SERVICE_APP_BUNDLE_IDS = {
    "dev.kdrag0n.MacVirt",
    "com.docker.docker",
    "io.tailscale.ipn.macsys",
    "io.tailscale.ipn.macos",
}


def deterministic_uuid(name: str) -> str:
    return str(uuid.uuid5(UUID_NAMESPACE, name)).upper()


def discover_installed_mdm_apps(applications_dir: Path = Path("/Applications")) -> list[str]:
    found = [p for p in AUTO_MDM_APP_CANDIDATES if Path(p).exists()]
    if applications_dir.is_dir():
        for extra in sorted(applications_dir.glob("T3 Code*.app")):
            s = str(extra)
            if s not in found:
                found.append(s)
    return found


def classify_role(identifier: str) -> str:
    if identifier in TERMINAL_BUNDLE_IDS or identifier == "/usr/libexec/sshd-keygen-wrapper":
        return "terminal"
    if identifier in BROWSER_BUNDLE_IDS:
        return "browser"
    if identifier in SERVICE_APP_BUNDLE_IDS:
        return "service"
    if identifier in ("/usr/bin/osascript", "/usr/bin/python3"):
        return "script"
    return "app"


def extract_code_identity(path_str: str) -> dict[str, str] | None:
    """Inspect a macOS .app bundle or binary and return TCC Identifier + CodeRequirement."""
    p = Path(path_str)
    if not p.exists():
        return None
    ident = str(p)
    ident_type = "path"
    if p.suffix == ".app":
        info_plist = p / "Contents/Info.plist"
        if info_plist.exists():
            try:
                info = plistlib.loads(info_plist.read_bytes())
                if info.get("CFBundleIdentifier"):
                    ident = str(info["CFBundleIdentifier"])
                    ident_type = "bundleID"
            except Exception:
                pass
    try:
        r = subprocess.run(["/usr/bin/codesign", "-dr", "-", str(p)], capture_output=True, text=True, timeout=15)
        out = (r.stdout + "\n" + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"designated\s*=>\s*(.+)", out)
    if r.returncode != 0 or not m:
        return None
    return {
        "Identifier": ident,
        "IdentifierType": ident_type,
        "CodeRequirement": m.group(1).strip(),
        "Role": classify_role(ident),
    }


def _tcc_entry(
    ident: str,
    ident_type: str,
    code_req: str,
    *,
    authorization: str | None = None,
    allowed: bool | None = None,
    ae_receiver_id: str | None = None,
    ae_receiver_req: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "Identifier": ident,
        "IdentifierType": ident_type,
        "CodeRequirement": code_req,
        "StaticCode": False,
    }
    if authorization is not None:
        # ScreenCapture and ListenEvent require Authorization ("AllowStandardUserToSetSystemService");
        # macOS rejects Allowed=True with NSPOSIXErrorDomain Code=22.
        entry["Authorization"] = authorization
    elif allowed is not None:
        entry["Allowed"] = allowed
    if ae_receiver_id and ae_receiver_req:
        entry["AEReceiverIdentifier"] = ae_receiver_id
        entry["AEReceiverIdentifierType"] = "bundleID"
        entry["AEReceiverCodeRequirement"] = ae_receiver_req
    return entry


def default_builtin_identities() -> list[dict[str, str]]:
    """Inspect real macOS system binaries via codesign when present (fallback to verified Apple DRs)."""
    specs = [
        ("/usr/libexec/sshd-keygen-wrapper", 'identifier "com.apple.sshd-keygen-wrapper" and anchor apple'),
        ("/usr/bin/osascript", 'identifier "com.apple.osascript" and anchor apple'),
        ("/usr/bin/python3", 'identifier "com.apple.dt.xcode_select.tool-shim-public" and anchor apple'),
    ]
    out: list[dict[str, str]] = []
    for path_str, fallback_req in specs:
        inspected = extract_code_identity(path_str)
        if inspected:
            out.append(inspected)
        else:
            out.append({
                "Identifier": path_str,
                "IdentifierType": "path",
                "CodeRequirement": fallback_req,
                "Role": classify_role(path_str),
            })
    return out


def build_pppc_profile(
    *,
    org_name: str,
    profile_prefix: str,
    identities: list[dict[str, str]],
    include_builtins: bool = True,
    grant_fda_to_apps: bool = False,
) -> dict[str, Any]:
    """Build a least-privilege PPPC profile scoped by app role.

    - terminal & sshd-keygen-wrapper: Accessibility, SystemPolicyAllFiles, PostEvent, AppleEvents,
      and AllowStandardUserToSetSystemService for ScreenCapture/ListenEvent.
    - script (osascript, python3): AppleEvents + Accessibility (no blanket FDA unless requested).
    - browser (Chrome/Arc/Brave): AllowStandardUserToSetSystemService for ScreenCapture ONLY
      (never Full Disk Access or Accessibility).
    - other apps: Accessibility + PostEvent + AllowStandardUserToSetSystemService for ScreenCapture
      (Full Disk Access only when grant_fda_to_apps=True).
    """
    prefix = validate_label_prefix(profile_prefix)
    services: dict[str, list[dict[str, Any]]] = {
        "Accessibility": [],
        "SystemPolicyAllFiles": [],
        "PostEvent": [],
        "ScreenCapture": [],
        "ListenEvent": [],
        "AppleEvents": [],
    }
    seen: set[tuple[str, str]] = set()
    all_identities = list(identities)
    if include_builtins:
        all_identities.extend(default_builtin_identities())

    for item in all_identities:
        key = (item["Identifier"], item["IdentifierType"])
        if key in seen:
            continue
        seen.add(key)
        ident, itype, req = item["Identifier"], item["IdentifierType"], item["CodeRequirement"]
        role = item.get("Role") or classify_role(ident)

        if role == "service":
            # Container/VPN apps (OrbStack, Docker, Tailscale) do not need Accessibility,
            # PostEvent, ScreenCapture, or Full Disk Access TCC grants.
            continue

        if role == "browser":
            services["ScreenCapture"].append(
                _tcc_entry(ident, itype, req, authorization="AllowStandardUserToSetSystemService")
            )
            continue

        if role == "script":
            services["Accessibility"].append(_tcc_entry(ident, itype, req, allowed=True))
            if grant_fda_to_apps:
                services["SystemPolicyAllFiles"].append(_tcc_entry(ident, itype, req, allowed=True))
            for target_id, target_req in APPLE_EVENT_TARGETS:
                services["AppleEvents"].append(
                    _tcc_entry(ident, itype, req, allowed=True, ae_receiver_id=target_id, ae_receiver_req=target_req)
                )
            continue

        if role == "terminal":
            services["Accessibility"].append(_tcc_entry(ident, itype, req, allowed=True))
            services["SystemPolicyAllFiles"].append(_tcc_entry(ident, itype, req, allowed=True))
            services["PostEvent"].append(_tcc_entry(ident, itype, req, allowed=True))
            services["ScreenCapture"].append(
                _tcc_entry(ident, itype, req, authorization="AllowStandardUserToSetSystemService")
            )
            services["ListenEvent"].append(
                _tcc_entry(ident, itype, req, authorization="AllowStandardUserToSetSystemService")
            )
            if ident in TERMINAL_BUNDLE_IDS:
                for target_id, target_req in APPLE_EVENT_TARGETS:
                    services["AppleEvents"].append(
                        _tcc_entry(ident, itype, req, allowed=True, ae_receiver_id=target_id, ae_receiver_req=target_req)
                    )
            continue

        # General explicitly requested app
        services["Accessibility"].append(_tcc_entry(ident, itype, req, allowed=True))
        services["PostEvent"].append(_tcc_entry(ident, itype, req, allowed=True))
        services["ScreenCapture"].append(
            _tcc_entry(ident, itype, req, authorization="AllowStandardUserToSetSystemService")
        )
        services["ListenEvent"].append(
            _tcc_entry(ident, itype, req, authorization="AllowStandardUserToSetSystemService")
        )
        if grant_fda_to_apps:
            services["SystemPolicyAllFiles"].append(_tcc_entry(ident, itype, req, allowed=True))

    services = {k: v for k, v in services.items() if v}

    payload_id = f"{prefix}.pppc"
    return {
        "PayloadContent": [
            {
                "PayloadDisplayName": "Privacy Preferences Policy Control",
                "PayloadIdentifier": f"{payload_id}.tcc",
                "PayloadOrganization": org_name,
                "PayloadType": "com.apple.TCC.configuration-profile-policy",
                "PayloadUUID": deterministic_uuid(f"{payload_id}.tcc"),
                "PayloadVersion": 1,
                "Services": services,
            }
        ],
        "PayloadDescription": (
            "Least-privilege PPPC rules for headless AI agent tooling (Accessibility, AppleEvents, "
            "terminal/SSH Full Disk Access, and standard-user Screen Recording / Input Monitoring)."
        ),
        "PayloadDisplayName": f"{org_name} — Agent PPPC",
        "PayloadIdentifier": payload_id,
        "PayloadOrganization": org_name,
        "PayloadScope": "System",
        "PayloadType": "Configuration",
        "PayloadUUID": deterministic_uuid(payload_id),
        "PayloadVersion": 1,
    }


def build_server_quiet_profile(
    *,
    org_name: str,
    profile_prefix: str,
    managed_label_prefixes: list[str],
) -> dict[str, Any]:
    prefix = validate_label_prefix(profile_prefix)
    payload_id = f"{prefix}.server-quiet"
    login_rules = [
        {"RuleType": "LabelPrefix", "RuleValue": p, "Comment": f"Managed server agent ({p})"}
        for p in managed_label_prefixes
        if p.strip()
    ]
    notif_settings = [
        {
            "BundleIdentifier": bundle,
            "NotificationsEnabled": False,
            "ShowInNotificationCenter": False,
            "ShowInLockScreen": False,
            "AlertType": 0,
            "BadgesEnabled": False,
            "SoundsEnabled": False,
        }
        for bundle in SILENCED_NOTIFICATION_BUNDLES
    ]
    return {
        "PayloadContent": [
            {
                "PayloadDisplayName": "Managed Login Items",
                "PayloadIdentifier": f"{payload_id}.servicemanagement",
                "PayloadOrganization": org_name,
                "PayloadType": "com.apple.servicemanagement",
                "PayloadUUID": deterministic_uuid(f"{payload_id}.servicemanagement"),
                "PayloadVersion": 1,
                "Rules": login_rules,
            },
            {
                "PayloadDisplayName": "Silence Noisy Notifications",
                "PayloadIdentifier": f"{payload_id}.notifications",
                "PayloadOrganization": org_name,
                "PayloadType": "com.apple.notificationsettings",
                "PayloadUUID": deterministic_uuid(f"{payload_id}.notifications"),
                "PayloadVersion": 1,
                "NotificationSettings": notif_settings,
            },
        ],
        "PayloadDescription": (
            "Authorizes managed background login items and disables noisy macOS / app notifications."
        ),
        "PayloadDisplayName": f"{org_name} — Server Quiet",
        "PayloadIdentifier": payload_id,
        "PayloadOrganization": org_name,
        "PayloadScope": "System",
        "PayloadType": "Configuration",
        "PayloadUUID": deterministic_uuid(payload_id),
        "PayloadVersion": 1,
    }
