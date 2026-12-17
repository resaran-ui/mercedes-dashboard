"""
Mercedes me BFF REST API endpoint explorer.
Tries various endpoints with the existing token to discover available data.

Usage:
    python explore_api.py
"""

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import aiohttp

# ── mbclient altyapısını kullan ───────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent))

from mbclient.const import (
    REST_API_BASE, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION,
    RIS_APPLICATION_VERSION, DEFAULT_LOCALE, WEBSOCKET_USER_AGENT,
)
from mbclient.token_store import FileTokenStore
from mbclient.oauth import Oauth
from mbclient.app_version import AppVersionManager

VIN = os.environ.get("HA_VIN", "YOUR_VIN_HERE")
TOKEN_PATH = "tokens/account.json"
BASE = REST_API_BASE  # https://bff.emea-prod.mobilesdk.mercedes-benz.com

ENDPOINTS = [
    # Araç listesi / detayı
    ("GET",  "/v1/vehicles"),
    ("GET",  "/v2/vehicles"),
    ("GET",  f"/v1/vehicles/{VIN}"),
    ("GET",  f"/v2/vehicles/{VIN}"),
    ("GET",  f"/v3/vehicles/{VIN}"),
    # Kullanıcı
    ("GET",  "/v1/users/me"),
    ("GET",  "/v2/users/me"),
    # Digital / uygulama servisleri
    ("GET",  f"/v1/vehicles/{VIN}/digital-vehicle-services"),
    ("GET",  f"/v2/vehicles/{VIN}/digital-vehicle-services"),
    ("GET",  f"/v1/vehicles/{VIN}/services"),
    ("GET",  f"/v1/vehicles/{VIN}/digital-services"),
    ("GET",  f"/v1/vehicles/{VIN}/subscriptions"),
    ("GET",  f"/v1/vehicles/{VIN}/incar-apps"),
    ("GET",  f"/v1/vehicles/{VIN}/remote-vehicle-services"),
    ("GET",  f"/v1/vehicles/{VIN}/dynamic"),
    ("GET",  f"/v1/vehicles/{VIN}/static"),
    # AppTwin
    ("GET",  f"/v1/vehicles/{VIN}/apptwin"),
    ("GET",  f"/v1/vehicles/{VIN}/apptwin/appservice"),
    # Multimedia / MBUX
    ("GET",  f"/v1/vehicles/{VIN}/multimedia"),
    ("GET",  f"/v1/vehicles/{VIN}/mbux-apps"),
    # Digital extras (farklı path varyasyonları)
    ("GET",  "/v1/digital-vehicle-services"),
    ("GET",  "/v1/digital-extras"),
    ("GET",  f"/v1/digital-extras/{VIN}"),
    ("GET",  f"/v1/vehicles/{VIN}/digital-extras"),
    # Activation / store
    ("GET",  f"/v1/vehicles/{VIN}/activation"),
    ("GET",  f"/v1/vehicles/{VIN}/store"),
    ("GET",  f"/v1/vehicles/{VIN}/marketplace"),
    # Config
    ("GET",  "/v1/config"),
]


def _build_headers(access_token: str) -> dict:
    return {
        "Authorization": f"Bearer {access_token}",
        "Ris-Os-Name": RIS_OS_NAME,
        "Ris-Os-Version": RIS_OS_VERSION,
        "Ris-Sdk-Version": RIS_SDK_VERSION,
        "Ris-Application-Version": RIS_APPLICATION_VERSION,
        "X-Applicationname": "mycar-store-ece",
        "X-Locale": DEFAULT_LOCALE,
        "X-Trackingid": str(uuid.uuid4()),
        "X-Sessionid": str(uuid.uuid4()),
        "User-Agent": WEBSOCKET_USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": "en-GB",
    }


async def explore():
    store = FileTokenStore(TOKEN_PATH)
    app_ver = AppVersionManager("Europe")
    oauth = Oauth("Europe", store, app_ver)

    if not oauth.has_token:
        print("❌ Token bulunamadı. Önce login yapın.")
        return

    access_token = await oauth.async_get_access_token()

    results = {}
    async with aiohttp.ClientSession() as session:
        for method, path in ENDPOINTS:
            url = BASE + path
            headers = _build_headers(access_token)
            try:
                async with session.request(method, url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    status = r.status
                    if status == 200:
                        try:
                            body = await r.json(content_type=None)
                        except Exception:
                            body = await r.text()
                        results[path] = {"status": status, "data": body}
                        print(f"✅ {status}  {path}")
                    elif status in (401, 403):
                        print(f"🔒 {status}  {path}  (yetki yok)")
                    elif status == 404:
                        print(f"⬜ {status}  {path}  (bulunamadı)")
                    elif status == 429:
                        print(f"⚠️  429  {path}  (rate limit!)")
                        break
                    else:
                        print(f"❓ {status}  {path}")
            except Exception as e:
                print(f"💥 ERR  {path}  → {e}")

            await asyncio.sleep(0.5)  # sunucuyu yavaşlatma

    await oauth.close()

    # Başarılı sonuçları kaydet
    out = Path("tokens/api_discovery.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✅ Sonuçlar → {out} ({len(results)} endpoint bulundu)")


if __name__ == "__main__":
    asyncio.run(explore())
