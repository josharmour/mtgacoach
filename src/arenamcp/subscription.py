"""Optional Pro trial / Patreon subscription check & upgrade handoff for MTGA Coach Open."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

WEBSITE_BASE = "https://mtgacoach.com"
TRIAL_URL = "https://mtgacoach.com/trial"
SUBSCRIBE_URL = "https://mtgacoach.com/subscribe"


@dataclass
class SubscriptionStatus:
    status: str = "invalid"
    message: str = ""
    kind: str = ""
    name: str = ""
    tier_slug: str = ""
    pro_access: bool = False
    pro_downloads_url: str = ""

    @property
    def is_valid(self) -> bool:
        return self.status in ("active", "trial")


def platform_rid(plat: str | None = None) -> str:
    p = plat or sys.platform
    if p == "win32":
        return "win-x64"
    if p == "darwin":
        return "osx-arm64"
    return "linux-x64"


def check_subscription(license_key: str, *, base_url: str = WEBSITE_BASE) -> SubscriptionStatus:
    key = (license_key or "").strip()
    if not key:
        return SubscriptionStatus(status="invalid", message="No license key configured.")

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/subscription/check",
        data=json.dumps({"license_key": key}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "mtgacoach-open/4.2",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return SubscriptionStatus(
            status=str(data.get("status") or "unknown"),
            message=str(data.get("message") or ""),
            kind=str(data.get("kind") or ""),
            name=str(data.get("name") or ""),
            tier_slug=str(data.get("tier_slug") or ""),
            pro_access=bool(data.get("pro_access", False)),
            pro_downloads_url=str(data.get("pro_downloads_url") or ""),
        )
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads((exc.read() or b"{}").decode("utf-8"))
        except Exception:
            body = {}
        return SubscriptionStatus(
            status="invalid" if exc.code == 401 else "expired",
            message=str(body.get("message") or f"HTTP {exc.code}"),
            pro_access=False,
        )
    except Exception as exc:
        return SubscriptionStatus(status="unknown", message=f"Could not reach mtgacoach.com: {exc}")


class _StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip sensitive auth headers when following cross-origin redirects (e.g. to R2)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        orig = urllib.parse.urlparse(req.full_url)
        dest = urllib.parse.urlparse(new_req.full_url)
        if (orig.scheme.lower(), orig.netloc.lower()) != (dest.scheme.lower(), dest.netloc.lower()):
            for hdrs in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdrs.keys()):
                    if key.lower() in ("authorization", "x-mtgacoach-redirect-safe"):
                        hdrs.pop(key, None)
        return new_req


def _download_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_StripAuthRedirectHandler())


def download_pro_installer(
    license_key: str,
    dest_dir: Path,
    *,
    lane: str = "master",
    rid: str | None = None,
    base_url: str = WEBSITE_BASE,
    progress_cb: Callable[[int, int | None], None] | None = None,
    opener=None,
) -> Path:
    """Download the authenticated Pro installer for an active Pro trial or Patron to ``dest_dir``."""
    key = (license_key or "").strip()
    if not key:
        raise ValueError("A Pro trial or Patreon license key is required to download MTGA Coach Pro.")
    target_rid = rid or platform_rid()
    ext = {"win-x64": "Setup.exe", "osx-arm64": "Setup.pkg", "linux-x64": ".AppImage"}[target_rid]
    sep = "-" if target_rid != "linux-x64" else ""
    filename = f"MTGACoach{lane.title()}-{lane}-{target_rid}{sep}{ext}"
    url = f"{base_url.rstrip('/')}/v1/pro/download/{lane}/{target_rid}"

    dest_dir.mkdir(parents=True, exist_ok=True)
    out_path = dest_dir / filename
    tmp_path = out_path.with_name(f"{out_path.name}.part")
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {key}",
            "User-Agent": "mtgacoach-open/4.2",
            "X-MTGACoach-Redirect-Safe": "1",
        },
        method="GET",
    )
    open_fn = opener or _download_opener().open
    try:
        with open_fn(req, timeout=120) as resp:
            hdrs = getattr(resp, "headers", None)
            raw_len = hdrs.get("Content-Length") if hdrs is not None else None
            total_bytes = int(raw_len) if raw_len and str(raw_len).strip().isdigit() else None
            downloaded = 0
            with tmp_path.open("wb") as handle:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    handle.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total_bytes)
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    if target_rid == "linux-x64":
        os.chmod(out_path, 0o755)
    return out_path


def launch_installer(installer_path: Path) -> None:
    """Open the downloaded Pro installer with the OS default handler."""
    if sys.platform == "win32":
        os.startfile(str(installer_path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(installer_path)])
    else:
        subprocess.Popen([str(installer_path)])
