"""
Mercedes W214 OTA (Over The Air) yazılım güncelleme durumu kontrolü.
Sadece okuma — araca hiçbir komut gönderilmez.

Kullanım:
    python check_ota.py
"""

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from mbclient.const import (
    REST_API_BASE, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION,
    RIS_APPLICATION_VERSION, DEFAULT_LOCALE, WEBSOCKET_USER_AGENT,
)
from mbclient.token_store import FileTokenStore
from mbclient.oauth import Oauth
from mbclient.app_version import AppVersionManager

import aiohttp

VIN = os.environ.get("HA_VIN", "YOUR_VIN_HERE")
TOKEN_PATH = "tokens/account.json"
BASE = REST_API_BASE

OTA_ENDPOINTS = [
    # OTA / FOTA güncelleme
    ("GET", f"/v1/vehicles/{VIN}/ota"),
    ("GET", f"/v2/vehicles/{VIN}/ota"),
    ("GET", f"/v1/vehicles/{VIN}/fota"),
    ("GET", f"/v2/vehicles/{VIN}/fota"),
    ("GET", f"/v1/vehicles/{VIN}/software-update"),
    ("GET", f"/v2/vehicles/{VIN}/software-update"),
    ("GET", f"/v1/vehicles/{VIN}/firmware"),
    ("GET", f"/v1/vehicles/{VIN}/downloads"),
    ("GET", f"/v1/vehicles/{VIN}/ota/status"),
    ("GET", f"/v1/vehicles/{VIN}/ota/updates"),
    ("GET", f"/v1/vehicles/{VIN}/ota/available"),
    ("GET", f"/v2/vehicles/{VIN}/ota/status"),
    # Araç verisi (mevcut yazılım versiyonu)
    ("GET", f"/v1/vehicles/{VIN}"),
    ("GET", f"/v2/vehicles/{VIN}"),
    ("GET", f"/v3/vehicles/{VIN}"),
    # Kullanıcı ayarları / bağlı servisler
    ("GET", f"/v1/vehicles/{VIN}/dynamic"),
    ("GET", f"/v1/vehicles/{VIN}/static"),
    ("GET", f"/v1/vehicles/{VIN}/services"),
]


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Ris-Os-Name": RIS_OS_NAME,
        "Ris-Os-Version": RIS_OS_VERSION,
        "Ris-Sdk-Version": RIS_SDK_VERSION,
        "Ris-Application-Version": RIS_APPLICATION_VERSION,
        "X-Applicationname": "mycar-store-ece",
        "X-Locale": DEFAULT_LOCALE,
        "X-Trackingid": str(uuid.uuid4()),
        "X-Sessionid": str(uuid.uuid4()),
        "User-Agent": WEBSOCKET_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "en-GB",
    }


async def check():
    store = FileTokenStore(TOKEN_PATH)
    app_ver = AppVersionManager("Europe")
    oauth = Oauth("Europe", store, app_ver)

    if not oauth.has_token:
        print("❌ Token bulunamadı. Önce login yapın.")
        return

    access_token = await oauth.async_get_access_token()
    print(f"✅ Token alındı\n")

    found = {}
    async with aiohttp.ClientSession() as session:
        for method, path in OTA_ENDPOINTS:
            url = BASE + path
            hdrs = _headers(access_token)
            try:
                async with session.request(
                    method, url, headers=hdrs,
                    timeout=aiohttp.ClientTimeout(total=10)
                ) as r:
                    status = r.status
                    if status == 200:
                        try:
                            body = await r.json(content_type=None)
                        except Exception:
                            body = await r.text()
                        found[path] = body
                        print(f"✅ 200  {path}")
                        # İlgili kısmı hemen göster
                        snippet = json.dumps(body, ensure_ascii=False)
                        print(f"     → {snippet[:300]}\n")
                    elif status == 429:
                        print(f"⚠️  429  {path}  — RATE LIMIT! Duruyorum.")
                        break
                    elif status == 404:
                        print(f"⬜ 404  {path}")
                    elif status in (401, 403):
                        print(f"🔒 {status}  {path}")
                    else:
                        try:
                            err_body = await r.text()
                        except Exception:
                            err_body = ""
                        print(f"❓ {status}  {path}  → {err_body[:120]}")
            except Exception as e:
                print(f"💥 ERR  {path}  → {e}")

            await asyncio.sleep(0.6)  # rate limit koruması

    await oauth.close()

    # Sonuçları kaydet
    out = Path("tokens/ota_check.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(found, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✅ Sonuçlar → {out}")

    # OTA'ya özel anahtar kelimeleri ara
    full = json.dumps(found).lower()
    ota_keywords = ["update", "version", "download", "install", "reprog", "firmware",
                    "software", "pending", "available", "ota", "fota"]
    hits = [k for k in ota_keywords if k in full]
    if hits:
        print(f"\n🔍 OTA'ya ilgili anahtar kelimeler bulundu: {hits}")
    else:
        print("\nℹ️  Bulunan endpoint'lerde belirgin OTA verisi yok.")


if __name__ == "__main__":
    asyncio.run(check())
