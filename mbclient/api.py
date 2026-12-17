"""FastAPI backend for mbclient.

Single-account, auto-reconnecting Mercedes me gateway.

Run:
    uvicorn mbclient.api:app --host 0.0.0.0 --port 8000 --reload

Env vars:
    MBCLIENT_KEY        Fernet key for encrypting tokens + credentials (required for encryption)
    MBCLIENT_STORE      Path to token file        (default: tokens/account.json)
    MBCLIENT_CRED_STORE Path to credentials file  (default: tokens/credentials.json)
    MBCLIENT_REGION     eu / na / ap              (default: eu)
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field as _dc_field
from pathlib import Path
from typing import Any

import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel


# ── in-memory log buffer ──────────────────────────────────────────────────────
_LOG_BUFFER: collections.deque[dict] = collections.deque(maxlen=500)

class _MemoryLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            _LOG_BUFFER.append({
                "ts": record.created,
                "level": record.levelname,
                "name": record.name,
                "msg": self.format(record),
            })
        except Exception:  # noqa: BLE001
            pass

_mem_handler = _MemoryLogHandler()
_mem_handler.setFormatter(logging.Formatter("%(message)s"))
_mem_handler.setLevel(logging.DEBUG)
logging.getLogger().addHandler(_mem_handler)

from .credential_store import CredentialStore
from .ha_client import HAClient, HAError, SIGPOS_LIGHT_ONLY, SIGPOS_HORN_ONLY
from . import account_manager as _acct_mgr
from .const import (
    REST_API_BASE,
    RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION, RIS_APPLICATION_VERSION,
    DEFAULT_LOCALE, WEBSOCKET_USER_AGENT,
)

LOGGER = logging.getLogger(__name__)

_CRED_PATH    = os.environ.get("MBCLIENT_CRED_STORE", "tokens/credentials.json")
_AUTO_PATH    = Path("tokens/auto_settings.json")
_CATALOG_DIR  = Path("tokens")

_HA_URL    = os.environ.get("HA_URL",    "")
_HA_VIN    = os.environ.get("HA_VIN",    "")
_HA_PREFIX = os.environ.get("HA_PREFIX", "")


async def _bff_headers() -> dict[str, str]:
    """Build BFF REST headers using the active BFF account's access token."""
    import uuid as _uuid
    active_id = _acct_mgr.get_active_account_id()
    if not active_id:
        raise HTTPException(400, detail="Aktif Mercedes hesabı seçilmemiş. Dashboard → Hesaplar kartından seçin.")
    try:
        access_token = await _acct_mgr.get_access_token(active_id)
    except Exception as exc:
        raise HTTPException(401, detail=f"Token alınamadı: {exc}")
    return {
        "Authorization": f"Bearer {access_token}",
        "Ris-Os-Name": RIS_OS_NAME,
        "Ris-Os-Version": RIS_OS_VERSION,
        "Ris-Sdk-Version": RIS_SDK_VERSION,
        "Ris-Application-Version": RIS_APPLICATION_VERSION,
        "X-Applicationname": "mycar-store-ece",
        "X-Locale": "tr-TR",
        "X-Trackingid": str(_uuid.uuid4()),
        "X-Sessionid": str(_uuid.uuid4()),
        "User-Agent": WEBSOCKET_USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": "tr-TR",
    }


def _catalog_path() -> Path:
    active = _acct_mgr.get_active_account_id() or "default"
    return _CATALOG_DIR / f"apps_catalog_{active}.json"


def _load_catalog() -> list[dict]:
    p = _catalog_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data:
                return data
        except Exception:
            pass
    # fall back to global catalog (older installs / first switch)
    global_p = _CATALOG_DIR / "apps_catalog.json"
    if global_p.exists():
        try:
            return json.loads(global_p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _save_catalog(catalog: list[dict]) -> None:
    p = _catalog_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")


def _catalog_set_status(uid: str, status: str) -> None:
    catalog = _load_catalog()
    for app in catalog:
        if app.get("uid") == uid:
            app["status"] = status
            break
    _save_catalog(catalog)

# ── dashboard auth ────────────────────────────────────────────────────────────

_SESS_NAME = "mb_session"
_SESS_DAYS = 90
_USERS_PATH = Path("tokens/users.json")
_SESS_PATH  = Path("tokens/session_token")


def _get_or_create_session_token() -> str:
    """Return the persistent session token, creating it once if missing."""
    if _SESS_PATH.exists():
        try:
            t = _SESS_PATH.read_text().strip()
            if t:
                return t
        except Exception:
            pass
    new_tok = secrets.token_hex(32)
    try:
        _SESS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SESS_PATH.write_text(new_tok)
    except Exception:
        pass
    return new_tok


# Single persistent token shared by all devices — never regenerated on login
_session_token: str = _get_or_create_session_token()

# Paths that don't require authentication
_OPEN_PATHS = {"/login", "/api/login", "/apple-touch-icon.png", "/sw.js"}


def _get_admin_creds() -> tuple[str, str]:
    """Return (username, pass_hash) for the single admin user."""
    if _USERS_PATH.exists():
        try:
            users = json.loads(_USERS_PATH.read_text(encoding="utf-8"))
            if users:
                u = users[0]
                return u.get("username", "admin"), u.get("pass_hash", "")
        except Exception:
            pass
    return os.environ.get("DASH_USER", "admin"), os.environ.get("DASH_PASS_HASH", "")


def _valid_session(request: Request) -> bool:
    tok = request.cookies.get(_SESS_NAME, "")
    return bool(tok) and tok == _session_token


def _require_session_user(request: Request) -> str:
    if not _valid_session(request):
        raise HTTPException(401)
    uname, _ = _get_admin_creds()
    return uname


# ── push notifications ────────────────────────────────────────────────────────
_VAPID_PATH    = Path("tokens/vapid_keys.json")
_PUSH_SUB_PATH = Path("tokens/push_subs.json")
_vapid_pub_key: str = ""


def _ensure_vapid() -> tuple[str, str]:
    """Return (private_b64url, public_b64url). Generate and persist if missing.

    pywebpush 2.x expects vapid_private_key as a base64url-encoded raw 32-byte
    EC scalar (NOT a PEM string). We store it in that format.
    """
    global _vapid_pub_key
    if _VAPID_PATH.exists():
        try:
            d = json.loads(_VAPID_PATH.read_text(encoding="utf-8"))
            priv, pub = d["private"], d["public"]
            # Reject old PEM-format keys so they get regenerated
            if priv.startswith("-----"):
                raise ValueError("old PEM format — regenerating")
            _vapid_pub_key = pub
            return priv, pub
        except Exception:
            pass
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    import base64
    key = ec.generate_private_key(ec.SECP256R1())
    priv_bytes = key.private_numbers().private_value.to_bytes(32, "big")
    priv = base64.urlsafe_b64encode(priv_bytes).rstrip(b"=").decode()
    pub_bytes = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    pub = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode()
    _VAPID_PATH.parent.mkdir(parents=True, exist_ok=True)
    _VAPID_PATH.write_text(json.dumps({"private": priv, "public": pub}, indent=2), encoding="utf-8")
    _vapid_pub_key = pub
    LOGGER.info("New VAPID keys generated (raw base64url format)")
    return priv, pub


def _load_push_subs() -> list[dict]:
    if _PUSH_SUB_PATH.exists():
        try:
            return json.loads(_PUSH_SUB_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _save_push_subs(subs: list[dict]) -> None:
    _PUSH_SUB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _PUSH_SUB_PATH.write_text(json.dumps(subs, ensure_ascii=False, indent=2), encoding="utf-8")


async def _send_push_notification(title: str, body: str, extra: dict | None = None) -> None:
    """Send push to all subscribed clients."""
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        LOGGER.warning("pywebpush not installed; push notifications disabled")
        return
    subs = _load_push_subs()
    if not subs:
        return
    priv, _ = _ensure_vapid()
    payload: dict = {"title": title, "body": body, "icon": "/apple-touch-icon.png"}
    if extra:
        payload.update(extra)
    data = json.dumps(payload)
    dead: list[str] = []
    for sub in subs:
        try:
            await asyncio.to_thread(
                webpush,
                subscription_info=sub,
                data=data,
                vapid_private_key=priv,
                vapid_claims={"sub": os.environ.get("VAPID_CONTACT", "mailto:admin@example.com")},
                content_encoding="aes128gcm",
                ttl=86400,
            )
            LOGGER.info("Push OK → %s…", sub.get("endpoint", "?")[:50])
        except Exception as exc:
            LOGGER.warning("Push failed for %s: %s", sub.get("endpoint", "?")[:60], exc)
            resp = getattr(exc, "response", None)
            status = getattr(resp, "status_code", None)
            if status in (400, 404, 410):
                dead.append(sub.get("endpoint"))
    if dead:
        _save_push_subs([s for s in subs if s.get("endpoint") not in dead])


# ── client state ──────────────────────────────────────────────────────────────

@dataclass
class _UserState:
    username: str
    token_path: str
    cred_path: str
    auto_path: Path
    is_admin: bool
    creds: CredentialStore
    client: HAClient | None = None
    lock: asyncio.Lock = _dc_field(default_factory=asyncio.Lock)
    auto_relogin_last: float = 0.0
    watch_task: asyncio.Task | None = None
    refresh_task: asyncio.Task | None = None


_state: _UserState | None = None

# SSE: set of asyncio.Queue, one per connected client
_sse_queues: set[asyncio.Queue] = set()


def _notify_sse() -> None:
    for q in list(_sse_queues):
        try:
            q.put_nowait("u")
        except asyncio.QueueFull:
            pass


async def _build_client(force_login: bool = False) -> HAClient:
    """(Re)create and start HA client. Call with _state.lock held."""
    global _state
    if _state is None:
        raise RuntimeError("State not initialized")
    if _state.client is not None:
        await _state.client.stop()
        _state.client = None

    ha_url = _HA_URL or os.environ.get("HA_URL", "")
    ha_token = os.environ.get("HA_TOKEN", "")
    if not ha_url:
        raise RuntimeError("HA_URL environment variable not set")
    if not ha_token:
        raise RuntimeError("HA_TOKEN environment variable not set")

    client = HAClient(ha_url=ha_url, ha_token=ha_token, vin=_HA_VIN, ha_prefix=_HA_PREFIX)
    await client.start()
    client._car.on_update = _notify_sse
    _state.client = client
    LOGGER.info("HA client started (VIN=%s)", _HA_VIN)
    return client


async def _watch_loop() -> None:
    """Restart client + run automations (auto-lock, scheduled start/stop)."""
    _al_prev_fl:       dict[str, bool] = {}
    _al_door_was_open: dict[str, bool] = {}
    _al_tasks:         dict[str, asyncio.Task] = {}
    _al_ignition_prev: dict[str, str] = {}   # ignition-change trigger
    _sched_last_minute = ''
    _sched_fired: set[str] = set()
    # Custom automations: per-vin per-auto-id state
    _ca_state:    dict[str, dict] = {}  # vin -> {aid: {edge_idx, fired, task}}
    _ca_door_prev: dict[str, dict] = {}  # vin -> {door_fl: bool, ...}
    # Vehicle state alert edge detection (notify once on change)
    _alert_prev: dict[str, dict] = {}  # vin -> {field: last_value}
    # Fuel level tracking for fuel_increased edge condition
    _fuel_prev: dict[str, float | None] = {}  # vin -> last fuel %

    while True:
        await asyncio.sleep(2)
        try:
            _now = time.time()
            _st = _state
            if _st is None:
                continue
            _client = _st.client

            # ── watchdog: restart dead client ─────────────────────────────────
            if _client is not None and _client._task is not None and _client._task.done():
                LOGGER.warning("HA client task ended unexpectedly — restarting")
                async with _st.lock:
                    await _build_client()

            if _client is None or not _client.cars:
                continue

            # ── load automation settings ──────────────────────────────────────
            settings: dict = {}
            _auto_path = _st.auto_path
            if _auto_path.exists():
                try:
                    settings = json.loads(_auto_path.read_text(encoding="utf-8"))
                except Exception:
                    pass

            if not settings:
                continue

            # ── Turkey time (UTC+3, no DST since 2016) ────────────────────────
            import datetime as _dt
            _TR = _dt.timezone(_dt.timedelta(hours=3))
            _now = _dt.datetime.now(_TR)
            hhmm = _now.strftime('%H:%M')
            dow = _now.weekday()   # 0=Mon … 6=Sun (matches frontend mapping)

            if hhmm != _sched_last_minute:
                _sched_fired.clear()
                _sched_last_minute = hhmm

            for vin, car in list(_client.cars.items()):
                s = car.summary()

                # ── auto-lock ─────────────────────────────────────────────────
                # HA sensor updates can be delayed by minutes (Mercedes cloud
                # polling). Door-open is recorded if parking_brake=1 OR ignition
                # is not 'on' (covers stale HA data). The lock task waits up to
                # _AL_HA_WAIT seconds for HA to confirm parked state before locking.
                _AL_HA_WAIT = 300  # max seconds to wait for HA confirmation
                if settings.get('alEnabled'):
                    delay        = max(1, int(settings.get('alDelay', 2)))
                    fl_open      = bool(s.get('doors', {}).get('fl', {}).get('open'))
                    ignition_now = s.get('ignition')
                    park_brake   = s.get('parking_brake')
                    cond_ok      = (ignition_now in ('lock', 'off') and park_brake == 1)
                    prev         = _al_prev_fl.get(vin, False)
                    door_was_open = _al_door_was_open.get(vin, False)

                    # Shared lock task factory — used by both ignition and door triggers.
                    # wait_for_door=True: first waits for a door open event (user exit),
                    # falls through after 10 min if HA missed the door event entirely.
                    def _make_lock_task(_v=vin, _d=delay, wait_for_door=False):
                        import sys as _sys2

                        async def _task():
                            def _cond_ok_now():
                                try:
                                    _car = _state.client.cars.get(_v)
                                    if _car is None:
                                        return False
                                    _s = _car.summary()
                                    return (_s.get('ignition') in ('lock', 'off')
                                            and _s.get('parking_brake') == 1)
                                except Exception:
                                    return False

                            def _is_unlocked():
                                try:
                                    _car = _state.client.cars.get(_v)
                                    if _car is None:
                                        return False
                                    _s = _car.summary()
                                    return _s.get('lock_status', 0) == 0
                                except Exception:
                                    return False

                            try:
                                # Ignition trigger: wait for door open (user exit),
                                # or proceed after 10 min (HA may have missed door event).
                                if wait_for_door:
                                    _dw = 0
                                    while _dw < 600:
                                        await asyncio.sleep(5)
                                        _dw += 5
                                        if _al_door_was_open.get(_v, False):
                                            print(f"[AL] ateşleme-task: kapı açıldı ({_dw}s sonra)", file=_sys2.stderr, flush=True)
                                            break
                                        try:
                                            _cur_ign = (_state.client.cars.get(_v) or type('', (), {'summary': dict})()).summary().get('ignition')
                                        except Exception:
                                            _cur_ign = None
                                        if _cur_ign == 'on':
                                            print(f"[AL] ateşleme-task: motor yeniden çalıştı, iptal", file=_sys2.stderr, flush=True)
                                            return
                                    else:
                                        print(f"[AL] ateşleme-task: 10 dk kapı açılmadı, iptal (CA devralır)", file=_sys2.stderr, flush=True)
                                        return

                                await asyncio.sleep(_d)

                                if not _cond_ok_now():
                                    print(f"[AL] HA gecikiyor, park koşulları bekleniyor (maks {_AL_HA_WAIT}s)…", file=_sys2.stderr, flush=True)
                                    waited = 0
                                    while waited < _AL_HA_WAIT:
                                        await asyncio.sleep(5)
                                        waited += 5
                                        if _cond_ok_now():
                                            print(f"[AL] koşullar {waited}s sonra doğrulandı", file=_sys2.stderr, flush=True)
                                            break
                                    else:
                                        print(f"[AL] {_AL_HA_WAIT}s içinde park koşulları sağlanmadı → iptal", file=_sys2.stderr, flush=True)
                                        return

                                print(f"[AL] lock() çağrılıyor {_v}", file=_sys2.stderr, flush=True)
                                asyncio.create_task(_send_push_notification("🔒 Otomatik Kilitleme", "Kapılar kilitleniyor…"))
                                await _state.client.lock(_v)
                                print(f"[AL] lock() gönderildi, 15s doğrulama bekleniyor", file=_sys2.stderr, flush=True)
                                await asyncio.sleep(15)
                                if _is_unlocked():
                                    print(f"[AL] hâlâ açık, 2. deneme", file=_sys2.stderr, flush=True)
                                    await _state.client.lock(_v)
                                    await asyncio.sleep(15)
                                    if _is_unlocked():
                                        print(f"[AL] 2. deneme sonrası hâlâ açık", file=_sys2.stderr, flush=True)
                                        asyncio.create_task(_send_push_notification("⚠️ Araç Kilitlenemedi", "Otomatik kilitleme 2 kez denendi ama kapılar hâlâ açık!"))
                                    else:
                                        print(f"[AL] 2. denemede kilitlendi", file=_sys2.stderr, flush=True)
                                        asyncio.create_task(_send_push_notification("🔒 Kapılar Kilitlendi", "Araç 2. denemede otomatik kilitlendi."))
                                else:
                                    print(f"[AL] kilitlenme doğrulandı", file=_sys2.stderr, flush=True)
                                    asyncio.create_task(_send_push_notification("🔒 Kapılar Kilitlendi", "Araç otomatik kilitleme ile kilitlendi."))
                            except asyncio.CancelledError:
                                print(f"[AL] task iptal edildi", file=_sys2.stderr, flush=True)
                            except HAError as exc:
                                print(f"[AL] HA hatası: {exc}", file=_sys2.stderr, flush=True)
                            except Exception as exc:
                                print(f"[AL] lock hatası: {exc}", file=_sys2.stderr, flush=True)
                            finally:
                                _al_tasks.pop(_v, None)
                        return _task()

                    # Ignition-change trigger: 'on'/'accessory' → 'lock'/'off'
                    # Catches initial exit even when door sensor update is missed.
                    _ign_prev = _al_ignition_prev.get(vin)
                    _al_ignition_prev[vin] = ignition_now or ''
                    if (_ign_prev in ('on', 'accessory')
                            and ignition_now in ('lock', 'off')
                            and vin not in _al_tasks):
                        import sys as _sys
                        print(f"[AL] ateşleme kapandı {_ign_prev}→{ignition_now} pb={park_brake} → task başlatılıyor", file=_sys.stderr, flush=True)
                        _al_door_was_open[vin] = False
                        _al_tasks[vin] = asyncio.create_task(_make_lock_task(wait_for_door=True))

                    # Door just opened — record if car is likely parked.
                    # Use parking_brake as primary signal; ignition may be stale.
                    parked_likely = (park_brake == 1) or (ignition_now != 'on')
                    if not prev and fl_open and parked_likely:
                        _al_door_was_open[vin] = True
                        import sys as _sys
                        print(f"[AL] kapı açıldı ign={ignition_now} pb={park_brake}", file=_sys.stderr, flush=True)

                    # Door just closed → start task (backup if ignition trigger missed)
                    if prev and not fl_open and door_was_open and vin not in _al_tasks:
                        _al_door_was_open[vin] = False
                        import sys as _sys
                        print(f"[AL] kapı kapandı ign={ignition_now} pb={park_brake} cond_ok={cond_ok} → task başlatılıyor", file=_sys.stderr, flush=True)
                        _al_tasks[vin] = asyncio.create_task(_make_lock_task())

                    # Cancel only when ignition is definitely ON (car started) —
                    # brief sensor glitches or accessories must NOT cancel the task
                    if ignition_now == 'on':
                        _al_door_was_open[vin] = False
                        if vin in _al_tasks:
                            _al_tasks.pop(vin).cancel()
                            import sys as _sys
                            print(f"[AL] iptal: motor çalıştı ({vin})", file=_sys.stderr, flush=True)

                    _al_prev_fl[vin] = fl_open
                else:
                    if vin in _al_tasks:
                        _al_tasks.pop(vin).cancel()
                    _al_prev_fl[vin] = False
                    _al_door_was_open[vin] = False

                # ── scheduled engine stop ─────────────────────────────────────
                if settings.get('apEnabled'):
                    for i, sched in enumerate(settings.get('stopScheds', [])):
                        k = f'p{vin}{i}'
                        if (sched.get('time') == hhmm
                                and dow in (sched.get('days') or [])
                                and k not in _sched_fired):
                            _sched_fired.add(k)
                            async def _do_stop(_v=vin):
                                try:
                                    await _state.client.engine_stop(_v)
                                    LOGGER.info("Scheduled stop fired for %s", _v)
                                except HAError as exc:
                                    LOGGER.warning("Scheduled stop skipped — HA error (%s)", exc)
                                    return
                                except Exception:
                                    LOGGER.exception("Scheduled stop failed for %s", _v)
                                    return
                                asyncio.create_task(_send_push_notification("⚡ Motor Durduruldu", "Motor zamanlamaya göre durduruldu."))
                            asyncio.create_task(_do_stop())

                # ── scheduled engine start ────────────────────────────────────
                if settings.get('asEnabled'):
                    _pin = _st.creds.get("pin", "")
                    if _pin:
                        for i, sched in enumerate(settings.get('startScheds', [])):
                            k = f's{vin}{i}'
                            if (sched.get('time') == hhmm
                                    and dow in (sched.get('days') or [])
                                    and k not in _sched_fired):
                                _sched_fired.add(k)
                                async def _do_start(_v=vin, _p=_pin):
                                    try:
                                        await _state.client.engine_start(_v, _p)
                                        LOGGER.info("Scheduled start fired for %s", _v)
                                    except HAError as exc:
                                        LOGGER.warning("Scheduled start skipped — HA error (%s)", exc)
                                        return
                                    except Exception:
                                        LOGGER.exception("Scheduled start failed for %s", _v)
                                        return
                                    asyncio.create_task(_send_push_notification("⚡ Motor Çalıştırıldı", "Motor zamanlamaya göre çalıştırıldı."))
                                asyncio.create_task(_do_start())
                    else:
                        LOGGER.warning("Scheduled start skipped — PIN not configured")

                # ── custom automations ─────────────────────────────────────────
                door_curr = {
                    'door_fl': bool(s.get('doors', {}).get('fl', {}).get('open')),
                    'door_fr': bool(s.get('doors', {}).get('fr', {}).get('open')),
                    'door_rl': bool(s.get('doors', {}).get('rl', {}).get('open')),
                    'door_rr': bool(s.get('doors', {}).get('rr', {}).get('open')),
                }
                _ca_state.setdefault(vin, {})

                for auto in settings.get('customAutomations', []):
                    if not auto.get('enabled'):
                        continue
                    aid = auto.get('id', '')
                    if not aid:
                        continue

                    astate = _ca_state[vin].setdefault(aid, {'edge_idx': 0, 'fired': False, 'task': None})

                    conds = auto.get('conditions', [])
                    static_conds = [c for c in conds if not _ca_is_edge(c)]
                    edge_conds   = [c for c in conds if _ca_is_edge(c)]

                    static_ok = all(_ca_eval_static(c, s, hhmm, dow) for c in static_conds)

                    if not static_ok:
                        astate['edge_idx'] = 0
                        astate['fired'] = False
                        if astate.get('task'):
                            astate['task'].cancel()
                            astate['task'] = None
                    else:
                        if not edge_conds:
                            # Pure static/time automation — fire once per conditions-true session
                            if not astate['fired']:
                                astate['fired'] = True
                                delay = max(0, int(auto.get('delay', 0)))
                                import sys as _sys
                                print(f"[CA] '{auto.get('name')}' tetiklendi delay={delay}s", file=_sys.stderr, flush=True)
                                async def _do_ca_static(_v=vin, _a=auto, _d=delay):
                                    import sys as _sys2
                                    try:
                                        if _d:
                                            await asyncio.sleep(_d)
                                        print(f"[CA] '{_a.get('name')}' eylemler çalışıyor: {[x.get('type') for x in _a.get('actions', [])]}", file=_sys2.stderr, flush=True)
                                        for act in _a.get('actions', []):
                                            await _ca_exec_action(_state, act, _v)
                                        print(f"[CA] '{_a.get('name')}' tamamlandı", file=_sys2.stderr, flush=True)
                                    except asyncio.CancelledError:
                                        print(f"[CA] '{_a.get('name')}' iptal edildi", file=_sys2.stderr, flush=True)
                                    except HAError as exc:
                                        _aid2 = _a.get('id', '')
                                        print(f"[CA] '{_a.get('name')}' HA hatası: {exc}", file=_sys2.stderr, flush=True)
                                        if _aid2 and _v in _ca_state and _aid2 in _ca_state[_v]:
                                            _ca_state[_v][_aid2]['fired'] = False
                                    except Exception as exc:
                                        _n = _a.get('name', '?')
                                        print(f"[CA] '{_n}' hata: {type(exc).__name__}: {exc}", file=_sys2.stderr, flush=True)
                                        asyncio.create_task(_send_push_notification(
                                            "⚠️ Otomasyon Hatası",
                                            f"'{_n}' çalışmadı: {type(exc).__name__}",
                                        ))
                                astate['task'] = asyncio.create_task(_do_ca_static())
                        else:
                            # Sequential edge events
                            ei = astate['edge_idx']
                            if ei < len(edge_conds):
                                ec = edge_conds[ei]
                                dtype = ec.get('type', '')
                                if dtype == 'fuel_increased':
                                    prev_f = _fuel_prev.get(vin)
                                    curr_f = s.get('fuel_percent')
                                    try:    threshold = float(ec.get('value', 20))
                                    except (TypeError, ValueError): threshold = 20.0
                                    edge_ok = (prev_f is not None and curr_f is not None
                                               and (curr_f - prev_f) >= threshold)
                                else:
                                    prev_open = _ca_door_prev.get(vin, {}).get(dtype, door_curr.get(dtype, False))
                                    curr_open = door_curr.get(dtype, False)
                                    edge_ok = (ec.get('event') == 'opened' and not prev_open and curr_open) or \
                                              (ec.get('event') == 'closed'  and prev_open and not curr_open)
                                if edge_ok:
                                    astate['edge_idx'] += 1
                                    if astate['edge_idx'] >= len(edge_conds):
                                        astate['edge_idx'] = 0
                                        delay = max(0, int(auto.get('delay', 0)))
                                        import sys as _sys
                                        print(f"[CA] '{auto.get('name')}' edge tetiklendi delay={delay}s", file=_sys.stderr, flush=True)
                                        async def _do_ca_edge(_v=vin, _a=auto, _d=delay):
                                            import sys as _sys2
                                            try:
                                                if _d:
                                                    await asyncio.sleep(_d)
                                                print(f"[CA] '{_a.get('name')}' eylemler: {[x.get('type') for x in _a.get('actions', [])]}", file=_sys2.stderr, flush=True)
                                                for act in _a.get('actions', []):
                                                    await _ca_exec_action(_state, act, _v)
                                                print(f"[CA] '{_a.get('name')}' tamamlandı", file=_sys2.stderr, flush=True)
                                            except asyncio.CancelledError:
                                                pass
                                            except HAError as exc:
                                                _n = _a.get('name', '?')
                                                print(f"[CA] '{_n}' HA hatası (retry 10s): {exc}", file=_sys2.stderr, flush=True)
                                                await asyncio.sleep(10)
                                                try:
                                                    for act in _a.get('actions', []):
                                                        await _ca_exec_action(_state, act, _v)
                                                    print(f"[CA] '{_n}' retry tamamlandı", file=_sys2.stderr, flush=True)
                                                except Exception as retry_exc:
                                                    print(f"[CA] '{_n}' retry hata: {retry_exc}", file=_sys2.stderr, flush=True)
                                                    asyncio.create_task(_send_push_notification(
                                                        "⚠️ Otomasyon Hatası",
                                                        f"'{_n}' çalışmadı: {type(retry_exc).__name__}",
                                                    ))
                                            except Exception as exc:
                                                _n = _a.get('name', '?')
                                                print(f"[CA] '{_n}' hata: {type(exc).__name__}: {exc}", file=_sys2.stderr, flush=True)
                                                asyncio.create_task(_send_push_notification(
                                                    "⚠️ Otomasyon Hatası",
                                                    f"'{_n}' çalışmadı: {type(exc).__name__}",
                                                ))
                                        astate['task'] = asyncio.create_task(_do_ca_edge())

                _ca_door_prev[vin] = door_curr
                _fuel_prev[vin] = s.get('fuel_percent')

                # ── vehicle state alerts ───────────────────────────────────────
                prev_a = _alert_prev.setdefault(vin, {})
                _alert_checks = [
                    ("washwater_warning", lambda v: v,                        "🧴 Silecek Suyu Az",        "Silecek suyu seviyesi düşük!"),
                    ("hood_open",         lambda v: bool(v),                  "🚗 Kaput Açık",              "Araç kaputu açık!"),
                    ("tire_warning",      lambda v: v is not None and v > 0,  "🚨 Lastik Basıncı Uyarısı", "Lastik basıncı düşük, kontrol edin!"),
                ]
                for field, is_alert, title, body in _alert_checks:
                    cur = s.get(field)
                    was = prev_a.get(field)
                    if cur is not None and cur != was:
                        if is_alert(cur) and not is_alert(was) if was is not None else is_alert(cur):
                            asyncio.create_task(_send_push_notification(title, body))
                    prev_a[field] = cur

        except Exception:
            LOGGER.exception("Error in watch loop")


# ── Custom automation helpers ─────────────────────────────────────────────────

def _ca_is_edge(c: dict) -> bool:
    if c.get('type') == 'fuel_increased':
        return True
    return c.get('type') in ('door_fl', 'door_fr', 'door_rl', 'door_rr') \
        and c.get('event') in ('opened', 'closed')


def _ca_eval_static(c: dict, s: dict, hhmm: str, dow: int) -> bool:
    t = c.get('type')
    if t == 'ignition':
        return s.get('ignition') == c.get('value')
    if t == 'parking_brake':
        return s.get('parking_brake') == (1 if c.get('value') in (True, 'true', 1) else 0)
    if t == 'engine':
        exp = c.get('value') in (True, 'true', 1)
        return bool(s.get('engine_running')) == exp
    if t == 'locked':
        exp = c.get('value') in (True, 'true', 1)
        return s.get('locked') == exp
    if t in ('door_fl', 'door_fr', 'door_rl', 'door_rr'):
        dk = t.replace('door_', '')
        curr = bool(s.get('doors', {}).get(dk, {}).get('open'))
        ev = c.get('event', '')
        if ev == 'is_open':   return curr
        if ev == 'is_closed': return not curr
        return True  # edge conditions aren't static — handled separately
    if t in ('window_fl', 'window_fr', 'window_rl', 'window_rr'):
        wk = t.replace('window_', '')
        wval = s.get('windows', {}).get(wk)
        ev = c.get('event', 'is_closed')
        if ev == 'is_open':   return wval is not None and wval != 0
        if ev == 'is_closed': return wval == 0
        return True
    if t == 'sunroof':
        return s.get('sunroof') == c.get('value')
    if t == 'decklid':
        val = bool(s.get('decklid_open'))
        ev = c.get('event', 'is_open')
        if ev == 'is_open':   return val
        if ev == 'is_closed': return not val
        return True
    if t == 'fuel_percent':
        val = s.get('fuel_percent')
        if val is None: return True
        try: threshold = float(c.get('value', 0))
        except (TypeError, ValueError): return True
        return val < threshold if c.get('op', 'below') == 'below' else val > threshold
    if t == 'range_km':
        val = s.get('range_km')
        if val is None: return True
        try: threshold = float(c.get('value', 0))
        except (TypeError, ValueError): return True
        return val < threshold if c.get('op', 'below') == 'below' else val > threshold
    if t == 'days':
        return dow in (c.get('value') or [])
    if t == 'time_range':
        return (c.get('from', '00:00') or '00:00') <= hhmm <= (c.get('to', '23:59') or '23:59')
    return True


async def _ca_exec_action(state: "_UserState", action: dict, vin: str) -> None:
    c = state.client
    creds = state.creds
    at = action.get('type')
    if at == 'lock':
        await c.lock(vin)
    elif at == 'unlock':
        pin = creds.get('pin', '')
        if pin:
            await c.unlock(vin, pin)
        else:
            LOGGER.warning("Custom automation unlock: PIN not configured")
    elif at == 'engine_start':
        pin = creds.get('pin', '')
        if pin:
            import sys as _sys
            print(f"[CA] engine_start gönderiliyor {vin}", file=_sys.stderr, flush=True)
            await c.engine_start(vin, pin)
        else:
            import sys as _sys
            print(f"[CA] engine_start ATILDI: PIN tanımlanmamış", file=_sys.stderr, flush=True)
    elif at == 'engine_stop':
        await c.engine_stop(vin)
    elif at == 'flash_lights':
        await c.sigpos(vin, SIGPOS_LIGHT_ONLY)
    elif at == 'horn':
        await c.sigpos(vin, SIGPOS_HORN_ONLY)
    elif at == 'sunroof_open':
        pin = creds.get('pin', '')
        if pin:
            await c.sunroof_open(vin, pin)
        else:
            LOGGER.warning("Custom automation sunroof_open: PIN not configured")
    elif at == 'sunroof_close':
        await c.sunroof_close(vin)
    elif at == 'sunroof_vent':
        pin = creds.get('pin', '')
        if pin:
            await c.sunroof_vent(vin, pin)
        else:
            LOGGER.warning("Custom automation sunroof_vent: PIN not configured")
    elif at == 'window_open':
        pin = creds.get('pin', '')
        if pin:
            await c.windows_open(vin, pin)
        else:
            LOGGER.warning("Custom automation window_open: PIN not configured")
    elif at == 'window_close':
        await c.windows_close(vin)
    elif at == 'window_vent':
        pin = creds.get('pin', '')
        if pin:
            await c.windows_vent(vin, pin)
        else:
            LOGGER.warning("Custom automation window_vent: PIN not configured")
    elif at == 'notify':
        title = action.get('title') or 'Mercedes Dashboard'
        body  = action.get('body')  or 'Otomasyon çalıştı'
        await _send_push_notification(title, body)
    else:
        LOGGER.warning("Unknown custom automation action: %s", at)


def _require_client() -> HAClient:
    if _state is None or _state.client is None:
        raise HTTPException(503, detail="HA client not running. Check HA_URL and HA_TOKEN env vars.")
    return _state.client


async def _ready_client(timeout: float = 20.0) -> HAClient:
    c = _require_client()
    try:
        await asyncio.wait_for(asyncio.shield(c.ready.wait()), timeout)
    except asyncio.TimeoutError:
        raise HTTPException(503, detail="Vehicle data not ready yet, retry in a moment")
    return c


# ── lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _state
    _ensure_vapid()
    uname, _ = _get_admin_creds()
    _state = _UserState(
        username=uname,
        token_path="tokens/account.json",
        cred_path=_CRED_PATH,
        auto_path=_AUTO_PATH,
        is_admin=True,
        creds=CredentialStore(_CRED_PATH),
        lock=asyncio.Lock(),
    )
    if _HA_URL:
        try:
            async with _state.lock:
                await _build_client()
        except Exception as exc:
            LOGGER.error("HA client auto-start failed: %s", exc)
    else:
        LOGGER.warning("HA_URL not set — configure HA_URL and HA_TOKEN environment variables")
    _state.watch_task = asyncio.create_task(_watch_loop())
    try:
        yield
    finally:
        if _state.watch_task:
            _state.watch_task.cancel()
        if _state.client is not None:
            await _state.client.stop()


# ── app ───────────────────────────────────────────────────────────────────────

app = FastAPI(title="mbclient API", version="0.1.0", lifespan=lifespan)

_STATIC = Path(__file__).parent / "static"
if _STATIC.exists():
    app.mount("/static", StaticFiles(directory=_STATIC), name="static")



# ── service worker (must be at root scope) ────────────────────────────────────
@app.get("/sw.js", include_in_schema=False)
async def serve_sw():
    return FileResponse(
        _STATIC / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


# ── app icon served from Docker image (not volume mount) ──────────────────────
_ICON_OVERRIDE = Path("/app/icon-override/apple-touch-icon.png")


@app.get("/apple-touch-icon.png", include_in_schema=False)
async def serve_app_icon():
    p = _ICON_OVERRIDE if _ICON_OVERRIDE.exists() else (_STATIC / "apple-touch-icon.png")
    return FileResponse(p, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })




@app.get("/apple-touch-icon.png", include_in_schema=False)
async def serve_app_icon():
    from fastapi.responses import Response
    return Response(
        content=_APP_ICON_BYTES,
        media_type="image/png",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path in _OPEN_PATHS or path.startswith("/static"):
        return await call_next(request)
    if not _valid_session(request):
        if path == "/" or "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/login")
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/login", include_in_schema=False)
async def login_page() -> FileResponse:
    return FileResponse(_STATIC / "login.html")


class _LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login", include_in_schema=False)
async def do_login(body: _LoginBody):
    ph = hashlib.sha256(body.password.encode()).hexdigest()
    uname, uhash = _get_admin_creds()
    if body.username != uname or not uhash or not secrets.compare_digest(ph, uhash):
        raise HTTPException(401, detail="Hatalı kullanıcı adı veya şifre")
    # Use the persistent token — same value for every device, never regenerated
    resp = JSONResponse({"status": "ok"})
    resp.set_cookie(
        _SESS_NAME, _session_token,
        max_age=_SESS_DAYS * 86400,
        httponly=True, samesite="lax",
    )
    return resp


@app.get("/", include_in_schema=False)
async def root() -> FileResponse:
    return FileResponse(_STATIC / "index.html")


# ── push notifications ────────────────────────────────────────────────────────

@app.get("/api/push/vapid-public-key")
async def get_vapid_public_key(request: Request):
    _require_session_user(request)
    _, pub = _ensure_vapid()
    return {"public_key": pub}


class _PushSub(BaseModel):
    endpoint: str
    keys: dict[str, str]
    expirationTime: float | None = None


@app.post("/api/push/subscribe")
async def push_subscribe(sub: _PushSub, request: Request):
    _require_session_user(request)
    subs = _load_push_subs()
    for existing in subs:
        if existing.get("endpoint") == sub.endpoint:
            existing["keys"] = sub.keys
            _save_push_subs(subs)
            return {"status": "updated"}
    subs.append({"endpoint": sub.endpoint, "keys": sub.keys})
    _save_push_subs(subs)
    return {"status": "subscribed"}


@app.delete("/api/push/subscribe")
async def push_unsubscribe(sub: _PushSub, request: Request):
    _require_session_user(request)
    subs = _load_push_subs()
    _save_push_subs([s for s in subs if s.get("endpoint") != sub.endpoint])
    return {"status": "unsubscribed"}


@app.post("/api/push/test")
async def push_test(request: Request):
    _require_session_user(request)
    subs = _load_push_subs()
    if not subs:
        raise HTTPException(400, detail="Kayıtlı abonelik yok. Önce Ayarlar → Bildirimler'den etkinleştirin.")
    await _send_push_notification("Test Bildirimi ✓", "Push bildirimleri çalışıyor!")
    return {"status": "sent", "subscribers": len(subs)}


@app.get("/api/push/status")
async def push_status(request: Request):
    _require_session_user(request)
    subs = _load_push_subs()
    _, pub = _ensure_vapid()
    return {"subscribers": len(subs), "vapid_ok": bool(pub)}


@app.get("/api/system/status")
async def system_status(request: Request):
    _require_session_user(request)
    _c = _state.client if _state else None
    car_summary: dict = {}
    if _c is not None and _c.cars:
        vin = next(iter(_c.cars))
        car_summary = _c.cars[vin].summary()
    return {
        "client_ok": _c is not None,
        "ha_url": _HA_URL,
        "data_mode": car_summary.get("data_mode", ""),
        "last_message_received": car_summary.get("last_message_received"),
        "last_command_state": car_summary.get("last_command_state"),
        "last_command_type": car_summary.get("last_command_type"),
    }


# ── SSE push ──────────────────────────────────────────────────────────────────

@app.get("/events")
async def sse_events(request: Request):
    _require_session_user(request)
    queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    _sse_queues.add(queue)

    async def generate():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    await asyncio.wait_for(queue.get(), timeout=25)
                    yield "data: u\n\n"
                except asyncio.TimeoutError:
                    yield ": ka\n\n"  # keepalive comment
        finally:
            _sse_queues.discard(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── status ────────────────────────────────────────────────────────────────────

@app.get("/status", summary="All vehicles")
async def get_status(request: Request) -> list[dict[str, Any]]:
    _require_session_user(request)
    c = await _ready_client()
    return [car.summary() for car in c.cars.values()]


@app.get("/status/{vin}", summary="Single vehicle")
async def get_status_vin(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    c = await _ready_client()
    if vin not in c.cars:
        raise HTTPException(404, detail=f"VIN {vin} not assigned to this account")
    return c.cars[vin].summary()


@app.get("/debug/raw/{vin}", summary="All raw attributes received from vehicle")
async def debug_raw(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    c = await _ready_client()
    if vin not in c.cars:
        raise HTTPException(404, detail=f"VIN {vin} not assigned to this account")
    car = c.cars[vin]
    return {k: {"value": a.value, "display": a.display_value, "unit": a.unit, "valid": a.valid}
            for k, a in car.attributes.items()}


@app.get("/explore/digital-extras/{vin}", summary="Discover BFF REST endpoints for digital extras")
async def explore_digital_extras(vin: str, request: Request) -> dict[str, Any]:
    """Not available in HA mode — requires direct Mercedes OAuth."""
    _require_session_user(request)
    raise HTTPException(503, detail="Bu endpoint HA modunda kullanılamaz (Mercedes OAuth gerektirir).")


@app.get("/ota/{vin}", summary="OTA / yazılım güncelleme durumu kontrolü (read-only)")
async def check_ota(vin: str, request: Request) -> dict[str, Any]:
    """OTA kontrolü HA modunda kullanılamaz."""
    _require_session_user(request)
    raise HTTPException(503, detail="Bu endpoint HA modunda kullanılamaz (Mercedes OAuth gerektirir).")
    import uuid as _uuid  # noqa: F401 — dead code below kept for reference
    import aiohttp as _aiohttp
    from .const import (REST_API_BASE, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION,  # type: ignore[import]
                        RIS_APPLICATION_VERSION, DEFAULT_LOCALE, WEBSOCKET_USER_AGENT)
    c = _require_client()
    access_token = await c.oauth.async_get_access_token()  # type: ignore[attr-defined]

    def _hdr() -> dict:
        return {
            "Authorization": f"Bearer {access_token}",
            "Ris-Os-Name": RIS_OS_NAME,
            "Ris-Os-Version": RIS_OS_VERSION,
            "Ris-Sdk-Version": RIS_SDK_VERSION,
            "Ris-Application-Version": RIS_APPLICATION_VERSION,
            "X-Applicationname": "mycar-store-ece",
            "X-Locale": DEFAULT_LOCALE,
            "X-Trackingid": str(_uuid.uuid4()),
            "X-Sessionid": str(_uuid.uuid4()),
            "User-Agent": WEBSOCKET_USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-GB",
        }

    # 1 — BFF REST OTA endpoint'leri dene (GET-only)
    ota_paths = [
        f"/v1/vehicles/{vin}/ota",
        f"/v2/vehicles/{vin}/ota",
        f"/v1/vehicles/{vin}/fota",
        f"/v1/vehicles/{vin}/software-update",
        f"/v2/vehicles/{vin}/software-update",
        f"/v1/vehicles/{vin}/firmware",
        f"/v1/vehicles/{vin}/downloads",
        f"/v1/vehicles/{vin}/ota/status",
        f"/v2/vehicles/{vin}/ota/status",
        f"/v1/vehicles/{vin}/ota/updates",
    ]

    bff_results: dict[str, Any] = {}
    async with _aiohttp.ClientSession() as session:
        for path in ota_paths:
            url = REST_API_BASE + path
            try:
                async with session.get(url, headers=_hdr(), timeout=_aiohttp.ClientTimeout(total=8)) as r:
                    if r.status == 200:
                        try:
                            body = await r.json(content_type=None)
                        except Exception:
                            body = await r.text()
                        bff_results[path] = {"status": 200, "data": body}
                    elif r.status == 429:
                        bff_results[path] = {"status": 429, "data": "RATE LIMIT — durduruldu"}
                        break
                    else:
                        bff_results[path] = {"status": r.status}
            except Exception as e:
                bff_results[path] = {"error": str(e)}
            await asyncio.sleep(0.5)

    # 2 — Websocket VSU attribute taraması
    ota_keywords = {
        "ota", "fota", "update", "reprog", "download", "firmware", "software",
        "install", "version", "ecu", "swv",
    }
    vsu_hits: dict[str, Any] = {}
    if vin in c.cars:
        car = c.cars[vin]
        for attr_name, attr in car.attributes.items():
            name_lower = attr_name.lower()
            if any(kw in name_lower for kw in ota_keywords):
                vsu_hits[attr_name] = {
                    "value": attr.value,
                    "display": attr.display_value,
                    "unit": attr.unit,
                    "valid": attr.valid,
                }

    # OTA enum yorumla (vsu_enums.py DOWNLOAD/REPROG değerleri)
    _ota_state_map = {
        0: "unknown",
        1: "await_reprogramming",
        2: "await_reprogramming_startable",
        3: "reprog_active",
        9: "confirmed_started",
        10: "download_startable",
        11: "download_background_installation",
    }
    # Araçta hangi attribute ile geldiğini bilmiyoruz — tüm olası isimleri dene
    _candidate_keys = [
        "ecuOtaUpdateStatus", "otaUpdateStatus", "softwareUpdateStatus",
        "downloadStatus", "reprogrammingStatus", "updateStatus",
    ]
    ota_state_value = None
    ota_state_name = None
    for key in _candidate_keys:
        v = c.cars.get(vin, None)
        if v:
            attr = v.attributes.get(key)
            if attr and attr.valid:
                ota_state_value = attr.value
                ota_state_name = _ota_state_map.get(int(attr.value), str(attr.value))
                vsu_hits[key] = {"value": attr.value, "display": attr.display_value,
                                 "valid": attr.valid, "interpreted": ota_state_name}
                break

    return {
        "vin": vin,
        "bff_rest": bff_results,
        "vsu_attributes": vsu_hits,
        "ota_state": ota_state_name,
        "note": (
            "BFF REST endpoint'leri sadece 200 döndürürse OTA verisi var demektir. "
            "VSU attribute'ları araç telemetrisinden gelir. "
            "Güncelleme zorlamak için önce Reso onayı gerekir."
        ),
    }


@app.get("/features/{vin}", summary="Digital servisler & aktifleştirilebilir özellikler (read-only)")
async def get_features(vin: str, request: Request) -> dict[str, Any]:
    """
    Araç için mevcut dijital servisleri, abonelikleri ve aktivasyon durumlarını gösterir.
    - BFF REST üzerinden service listesi çeker
    - Websocket'ten gelen servis durumlarını raporlar
    - Servis ID'lerini döner (aktifleştirme araştırması için)
    Tamamen read-only.
    """
    _require_session_user(request)
    raise HTTPException(503, detail="Bu endpoint HA modunda kullanılamaz (Mercedes OAuth gerektirir).")
    import uuid as _uuid  # noqa: F401
    import aiohttp as _aiohttp
    from .const import (REST_API_BASE, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION,  # type: ignore[import]
                        RIS_APPLICATION_VERSION, DEFAULT_LOCALE, WEBSOCKET_USER_AGENT)
    c = _require_client()
    access_token = await c.oauth.async_get_access_token()  # type: ignore[attr-defined]

    # FIN çöz (bazı endpoint'ler VIN yerine FIN istiyor)
    fin = vin
    def _hdr() -> dict:
        return {
            "Authorization": f"Bearer {access_token}",
            "Ris-Os-Name": RIS_OS_NAME,
            "Ris-Os-Version": RIS_OS_VERSION,
            "Ris-Sdk-Version": RIS_SDK_VERSION,
            "Ris-Application-Version": RIS_APPLICATION_VERSION,
            "X-Applicationname": "mycar-store-ece",
            "X-Locale": DEFAULT_LOCALE,
            "X-Trackingid": str(_uuid.uuid4()),
            "X-Sessionid": str(_uuid.uuid4()),
            "User-Agent": WEBSOCKET_USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-GB",
        }

    async with _aiohttp.ClientSession() as _sess:
        try:
            async with _sess.get(REST_API_BASE + "/v2/vehicles", headers=_hdr(),
                                 timeout=_aiohttp.ClientTimeout(total=8)) as _r:
                if _r.status == 200:
                    _body = await _r.json(content_type=None)
                    for _v in _body.get("assignedVehicles", []):
                        if _v.get("vin") == vin:
                            fin = _v.get("fin", vin)
                            break
        except Exception:
            pass

    # Service discovery endpoint'leri
    service_paths = [
        f"/v1/vehicles/{fin}/digital-vehicle-services",
        f"/v2/vehicles/{fin}/digital-vehicle-services",
        f"/v3/vehicles/{fin}/digital-vehicle-services",
        f"/v1/vehicles/{vin}/digital-vehicle-services",
        f"/v2/vehicles/{vin}/digital-vehicle-services",
        f"/v1/vehicles/{fin}/services",
        f"/v2/vehicles/{fin}/services",
        f"/v1/vehicles/{fin}/subscriptions",
        f"/v2/vehicles/{fin}/subscriptions",
        f"/v1/vehicles/{fin}/remote-vehicle-services",
        f"/v2/vehicles/{fin}/remote-vehicle-services",
        f"/v1/vehicles/{fin}/activation",
        f"/v2/vehicles/{fin}/activation",
        # Marketplace / store
        f"/v1/vehicles/{fin}/marketplace",
        f"/v2/vehicles/{fin}/marketplace",
        f"/v1/vehicles/{fin}/store",
        # ACP feature flags (bazı araçlarda)
        f"/v1/vehicles/{fin}/feature-flags",
        f"/v1/vehicles/{fin}/packages",
        f"/v2/vehicles/{fin}/packages",
    ]

    bff_results: dict[str, Any] = {}
    async with _aiohttp.ClientSession() as session:
        for path in service_paths:
            url = REST_API_BASE + path
            try:
                async with session.get(url, headers=_hdr(), timeout=_aiohttp.ClientTimeout(total=8)) as r:
                    if r.status == 200:
                        try:
                            body = await r.json(content_type=None)
                        except Exception:
                            body = await r.text()
                        bff_results[path] = {"status": 200, "data": body}
                    elif r.status == 429:
                        bff_results[path] = {"status": 429, "note": "RATE LIMIT — durduruldu"}
                        break
                    else:
                        bff_results[path] = {"status": r.status}
            except Exception as e:
                bff_results[path] = {"error": str(e)}
            await asyncio.sleep(0.5)

    # Websocket'ten gelen servis durumları
    ws_services = dict(c.service_status.get(vin, {}))
    ws_services.update(c.service_status.get(fin, {}))

    # Aktif/inaktif servis özeti
    _svc_200 = {p: v["data"] for p, v in bff_results.items() if v.get("status") == 200}
    active_services: list[dict] = []
    inactive_services: list[dict] = []
    for path, data in _svc_200.items():
        entries = []
        if isinstance(data, list):
            entries = data
        elif isinstance(data, dict):
            # Olası wrapper key'leri
            for k in ("services", "subscriptions", "digitalVehicleServices",
                      "activations", "features", "packages", "items"):
                if k in data and isinstance(data[k], list):
                    entries = data[k]
                    break
        for svc in entries:
            if not isinstance(svc, dict):
                continue
            status = str(svc.get("status", svc.get("activationStatus", ""))).upper()
            item = {"source": path, **svc}
            if "ACTIVE" in status:
                active_services.append(item)
            elif "INACTIVE" in status or "NOT" in status or "AVAILABLE" in status:
                inactive_services.append(item)

    return {
        "vin": vin,
        "fin": fin,
        "bff_rest": {
            "found": {p: v for p, v in bff_results.items() if v.get("status") == 200},
            "not_found": [f"{v['status']} {p}" for p, v in bff_results.items()
                          if isinstance(v.get("status"), int) and v["status"] != 200],
        },
        "websocket_service_status": {
            str(svc_id): status for svc_id, status in ws_services.items()
        },
        "summary": {
            "active_count": len(active_services),
            "inactive_count": len(inactive_services),
            "active": active_services,
            "inactive": inactive_services,
        },
        "developer_mode_note": (
            "In-car MBUX developer mode: Settings → System → About → "
            "yazılım versiyonuna 7 kez dokun (Android developer options gibi). "
            "API üzerinden developer mode bulunmuyor. "
            "Servis aktifleştirme için Mercedes sunucu tarafı lisans doğrulaması yapar; "
            "satın almadan aktifleştirmek mümkün değil. "
            "Satın alınan servislerin ID'leri ve durumları bu endpoint'ten görülebilir."
        ),
    }


@app.get("/features/{vin}/raw/{service_path:path}", summary="Ham BFF servis endpoint sorgusu")
async def get_feature_raw(vin: str, service_path: str, request: Request) -> dict[str, Any]:
    """
    Belirtilen BFF path'ine GET atar; query parametreleri aynen iletilir.
    Örnek: /features/W1K.../raw/v1/apps?filter=others&finOr=W1K...
    """
    _require_session_user(request)
    raise HTTPException(503, detail="Bu endpoint HA modunda kullanılamaz (Mercedes OAuth gerektirir).")
    import uuid as _uuid  # noqa: F401
    import aiohttp as _aiohttp
    from .const import (REST_API_BASE, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION,  # type: ignore[import]
                        RIS_APPLICATION_VERSION, DEFAULT_LOCALE, WEBSOCKET_USER_AGENT)
    c = _require_client()
    access_token = await c.oauth.async_get_access_token()  # type: ignore[attr-defined]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Ris-Os-Name": RIS_OS_NAME,
        "Ris-Os-Version": RIS_OS_VERSION,
        "Ris-Sdk-Version": RIS_SDK_VERSION,
        "Ris-Application-Version": RIS_APPLICATION_VERSION,
        "X-Applicationname": "mycar-store-ece",
        "X-Locale": DEFAULT_LOCALE,
        "X-Trackingid": str(_uuid.uuid4()),
        "X-Sessionid": str(_uuid.uuid4()),
        "User-Agent": WEBSOCKET_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "en-GB",
    }
    url = f"{REST_API_BASE}/{service_path}"
    # Forward any query params the caller passed (e.g. ?finOr=W1K..., ?filter=others)
    qs = str(request.url.query)
    if qs:
        url = f"{url}?{qs}"
    async with _aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, timeout=_aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 200:
                try:
                    body = await r.json(content_type=None)
                except Exception:
                    body = await r.text()
                return {"status": 200, "url": url, "data": body}
            if r.status == 429:
                raise HTTPException(429, detail="BFF rate limit")
            body_text = await r.text()
            raise HTTPException(r.status, detail=f"BFF {r.status}: {body_text[:300]}")


@app.get("/apps/catalog", summary="MBUX app catalog (yerel önbellek)")
async def get_apps_catalog() -> list[dict]:
    """tokens/apps_catalog.json içindeki uygulama kataloğunu döner."""
    return _load_catalog()


@app.get("/apps/{vin}/sync", summary="BFF'den kurulu uygulamaları çekip catalog'u güncelle")
async def sync_apps_from_bff(vin: str, request: Request) -> list[dict]:
    """Active account's BFF token ile uygulama listesini çeker, catalog status'unu günceller."""
    import aiohttp as _aiohttp
    _require_session_user(request)
    headers = await _bff_headers()
    url = f"{REST_API_BASE}/v1/apps?filter=others&finOr={vin}"
    async with _aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, timeout=_aiohttp.ClientTimeout(total=15)) as r:
            if r.status == 429:
                raise HTTPException(429, detail="BFF rate limit")
            if r.status != 200:
                raise HTTPException(r.status, detail=f"BFF {r.status}")
            bff_apps: list[dict] = await r.json(content_type=None)
    # bff_apps is a list of app objects; each has at least uid+status
    catalog = _load_catalog()
    # Build uid→status map from BFF
    bff_map = {a.get("uid") or a.get("id", ""): a.get("status", "UNINSTALLED") for a in bff_apps}
    # Update catalog statuses from BFF
    for app in catalog:
        uid = app.get("uid", "")
        if uid in bff_map:
            app["status"] = bff_map[uid]
        else:
            # App in catalog but not in BFF response → not installed on this account
            if app.get("status") == "INSTALLED":
                app["status"] = "UNINSTALLED"
    # Also add any BFF apps not in catalog
    catalog_uids = {a.get("uid") for a in catalog}
    for bff_app in bff_apps:
        uid = bff_app.get("uid") or bff_app.get("id", "")
        if uid and uid not in catalog_uids:
            catalog.append(bff_app)
    _save_catalog(catalog)
    return catalog


@app.get("/apps/{vin}", summary="List MBUX headunit apps for vehicle")
async def get_apps(vin: str, request: Request) -> list[dict[str, Any]]:
    """Aktif Mercedes hesabının BFF token'ı ile MBUX uygulama listesini çeker."""
    import aiohttp as _aiohttp
    _require_session_user(request)
    headers = await _bff_headers()
    url = f"{REST_API_BASE}/v1/apps?filter=others&finOr={vin}"
    async with _aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, timeout=_aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 200:
                return await r.json(content_type=None)
            if r.status == 429:
                raise HTTPException(429, detail="BFF rate limit — bekle")
            raise HTTPException(r.status, detail=f"BFF returned {r.status}")


async def _bff_headers_for(account_id: str) -> dict[str, str]:
    """Build BFF headers using the given account's token."""
    import uuid as _uuid
    access_token = await _acct_mgr.get_access_token(account_id)
    return {
        "Authorization": f"Bearer {access_token}",
        "Ris-Os-Name": RIS_OS_NAME,
        "Ris-Os-Version": RIS_OS_VERSION,
        "Ris-Sdk-Version": RIS_SDK_VERSION,
        "Ris-Application-Version": RIS_APPLICATION_VERSION,
        "X-Applicationname": "mycar-store-ece",
        "X-Locale": "tr-TR",
        "X-Trackingid": str(_uuid.uuid4()),
        "X-Sessionid": str(_uuid.uuid4()),
        "User-Agent": WEBSOCKET_USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": "tr-TR",
    }


@app.post("/apps/{vin}/{uid}", summary="Install MBUX headunit app")
async def install_app(vin: str, uid: str, request: Request) -> dict[str, Any]:
    """Aktif Mercedes hesabıyla MBUX uygulaması kur; 404 gelince diğer hesapları da dene."""
    import aiohttp as _aiohttp
    import sys as _sys
    _require_session_user(request)
    url = f"{REST_API_BASE}/v1/vehicle/{vin}/headunitapp/{uid}"

    # Denenecek hesaplar: aktif önce, sonra diğerleri
    active_id = _acct_mgr.get_active_account_id()
    all_ids = [a["id"] for a in _acct_mgr.list_accounts()]
    ordered_ids = [active_id] + [i for i in all_ids if i != active_id]

    last_status = 0
    for acct_id in ordered_ids:
        try:
            headers = await _bff_headers_for(acct_id)
        except Exception:
            continue
        h2 = {k: v for k, v in headers.items() if k != "Content-Type"}
        variants = [
            ("empty",  dict(data=b"", headers={**h2, "Content-Length": "0"})),
            ("finOr",  dict(json={"finOr": vin}, headers=headers)),
            ("vinKey", dict(json={"vin": vin},   headers=headers)),
        ]
        got_404 = False
        for tag, kwargs in variants:
            h = kwargs.pop("headers")
            print(f"BFF install [{tag}|{acct_id}] → POST {url}", flush=True, file=_sys.stderr)
            async with _aiohttp.ClientSession() as session:
                async with session.post(url, headers=h, timeout=_aiohttp.ClientTimeout(total=15), **kwargs) as r:
                    body = await r.text()
                    print(f"BFF install [{tag}|{acct_id}] ← {r.status} body={body[:200]!r}", flush=True, file=_sys.stderr)
                    last_status = r.status
                    if r.status in (200, 201, 202, 204):
                        _catalog_set_status(uid, "INSTALLATION_PENDING")
                        return {"status": "ok", "uid": uid}
                    if r.status == 404:
                        got_404 = True
                        break  # bu hesapla olmadı, bir sonrakini dene
                    if r.status == 429:
                        raise HTTPException(429, detail="BFF rate limit — bekle")
        if not got_404:
            break  # 404 dışında başka hata → döngüyü kes

    if last_status == 404:
        raise HTTPException(404, detail="Bu uygulama hiçbir hesapla kurulamadı (zaten kurulu veya bölgede mevcut değil)")
    raise HTTPException(500, detail=f"BFF install başarısız (HTTP {last_status}) — log'a bak")


@app.delete("/apps/{vin}/{uid}", summary="Uninstall MBUX headunit app")
async def uninstall_app(vin: str, uid: str, request: Request) -> dict[str, Any]:
    """Aktif Mercedes hesabıyla MBUX uygulaması kaldır."""
    import aiohttp as _aiohttp
    import sys as _sys
    _require_session_user(request)
    headers = await _bff_headers()
    h2 = {k: v for k, v in headers.items() if k not in ("Content-Type", "Content-Length")}
    h2["Content-Length"] = "0"
    url = f"{REST_API_BASE}/v1/vehicle/{vin}/headunitapp/{uid}"
    print(f"BFF uninstall → DELETE {url}", flush=True, file=_sys.stderr)
    async with _aiohttp.ClientSession() as session:
        async with session.delete(url, headers=h2, data=b"", timeout=_aiohttp.ClientTimeout(total=15)) as r:
            body = await r.text()
            print(f"BFF uninstall ← {r.status} body={body[:400]!r}", flush=True, file=_sys.stderr)
            if r.status in (200, 204):
                _catalog_set_status(uid, "UNINSTALLED")
                return {"status": "ok", "uid": uid}
            if r.status == 429:
                raise HTTPException(429, detail="BFF rate limit — bekle")
            raise HTTPException(status_code=r.status, detail=f"BFF {r.status}: {body[:300]}")


# ── commands ──────────────────────────────────────────────────────────────────

async def _verify_cmd(vin: str, wait: float, check_fn,
                      ok_title: str, ok_body: str,
                      fail_title: str, fail_body: str,
                      cmd: str = "") -> None:
    """Background task: wait, check actual car state, send appropriate notification."""
    import sys as _sys
    await asyncio.sleep(wait)
    try:
        ok = check_fn()
    except Exception as exc:
        print(f"[CMD] doğrulama hatası: {exc}", file=_sys.stderr, flush=True)
        ok = False
    print(f"[CMD] doğrulama sonucu: {'OK' if ok else 'FAIL'} → {ok_title if ok else fail_title}", file=_sys.stderr, flush=True)
    extra = {"cmd": cmd, "success": ok} if cmd else None
    await _send_push_notification(ok_title if ok else fail_title, ok_body if ok else fail_body, extra=extra)


def _car_summary(vin: str) -> dict:
    if _state is None or _state.client is None:
        return {}
    car = _state.client.cars.get(vin)
    return car.summary() if car else {}


@app.post("/commands/lock/{vin}", summary="Lock doors")
async def cmd_lock(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    try:
        result = await _require_client().lock(vin, pin)
        asyncio.create_task(_verify_cmd(
            vin, 25, lambda: bool(_car_summary(vin).get('locked')),
            "🔒 Kapılar Kilitlendi", "Araç kapıları uzaktan kilitlendi.",
            "⚠️ Kilitleme Başarısız", "Komut gönderildi ama kapılar kilitlenmedi. Ağ bağlantısını kontrol edin.",
            cmd="lock",
        ))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/unlock/{vin}", summary="Unlock doors (uses stored PIN)")
async def cmd_unlock(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    if not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().unlock(vin, pin)
        asyncio.create_task(_verify_cmd(
            vin, 25, lambda: not _car_summary(vin).get('locked', True),
            "🔓 Kapılar Açıldı", "Araç kapıları uzaktan açıldı.",
            "⚠️ Açma Başarısız", "Komut gönderildi ama kapılar açılmadı. Ağ bağlantısını kontrol edin.",
            cmd="unlock",
        ))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/flash/{vin}", summary="Flash lights")
async def cmd_flash(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    try:
        result = await _require_client().sigpos(vin)
        asyncio.create_task(_send_push_notification("💡 Farlar Yakıldı", "Araç farları sinyal için yakıldı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/horn/{vin}", summary="Horn only")
async def cmd_horn(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    try:
        result = await _require_client().sigpos(vin, SIGPOS_HORN_ONLY)
        asyncio.create_task(_send_push_notification("📯 Korna", "Araç kornası çalıştırıldı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/start/{vin}", summary="Remote engine start (uses stored PIN)")
async def cmd_start(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    if not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().engine_start(vin, pin)
        asyncio.create_task(_verify_cmd(
            vin, 35, lambda: bool(_car_summary(vin).get('engine_running')),
            "⚡ Motor Çalıştırıldı", "Motor uzaktan çalıştırıldı.",
            "⚠️ Motor Çalıştırılamadı", "Komut gönderildi ama motor çalışmadı. Ağ bağlantısını kontrol edin.",
            cmd="start",
        ))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/stop/{vin}", summary="Remote engine stop")
async def cmd_stop(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    try:
        result = await _require_client().engine_stop(vin)
        asyncio.create_task(_verify_cmd(
            vin, 35, lambda: not _car_summary(vin).get('engine_running', False),
            "⚡ Motor Durduruldu", "Motor uzaktan durduruldu.",
            "⚠️ Motor Durdurulamadı", "Komut gönderildi ama motor durmadı. Ağ bağlantısını kontrol edin.",
            cmd="stop",
        ))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/sunroof_open/{vin}", summary="Open sunroof (uses stored PIN)")
async def cmd_sunroof_open(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    if not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().sunroof_open(vin, pin)
        asyncio.create_task(_send_push_notification("🌞 Sunroof Açıldı", "Sunroof uzaktan açıldı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/sunroof_close/{vin}", summary="Close sunroof")
async def cmd_sunroof_close(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    try:
        result = await _require_client().sunroof_close(vin)
        asyncio.create_task(_send_push_notification("🌞 Sunroof Kapatıldı", "Sunroof uzaktan kapatıldı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/sunroof_vent/{vin}", summary="Sunroof ventilation position (uses stored PIN)")
async def cmd_sunroof_vent(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    if not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().sunroof_vent(vin, pin)
        asyncio.create_task(_send_push_notification("🌞 Sunroof Havalandırma", "Sunroof havalandırma konumuna alındı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/window_open/{vin}", summary="Open all windows (uses stored PIN)")
async def cmd_window_open(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    if not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().windows_open(vin, pin)
        asyncio.create_task(_send_push_notification("🪟 Camlar Açıldı", "Tüm camlar uzaktan açıldı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/window_close/{vin}", summary="Close all windows")
async def cmd_window_close(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    try:
        result = await _require_client().windows_close(vin)
        asyncio.create_task(_send_push_notification("🪟 Camlar Kapatıldı", "Tüm camlar uzaktan kapatıldı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/window_vent/{vin}", summary="Ventilate windows (uses stored PIN)")
async def cmd_window_vent(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    pin = _state.creds.get("pin", "") if _state else ""
    if not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().windows_vent(vin, pin)
        asyncio.create_task(_send_push_notification("🪟 Camlar Havalandırma", "Camlar havalandırma konumuna alındı."))
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


@app.post("/commands/window_control/{vin}", summary="Control individual or all windows")
async def cmd_window_control(vin: str, request: Request) -> dict[str, Any]:
    _require_session_user(request)
    body = await request.json()
    window = body.get("window", "all")   # fl/fr/rl/rr/all
    position = int(body.get("position", 0))  # 0=close 10=vent 100=open
    if window not in ("fl", "fr", "rl", "rr", "all"):
        raise HTTPException(400, detail="Invalid window")
    if position not in (0, 10, 100):
        raise HTTPException(400, detail="Invalid position")
    pin = _state.creds.get("pin", "") if _state else ""
    if position != 0 and not pin:
        raise HTTPException(400, detail="PIN not configured — set via PUT /settings")
    try:
        result = await _require_client().window_control(vin, window, position, pin)
        return result
    except HAError as e:
        raise HTTPException(400, detail=str(e))


# ── automation settings ───────────────────────────────────────────────────────

@app.get("/auto-settings", summary="Get automation settings")
async def get_auto_settings(request: Request) -> dict:
    _require_session_user(request)
    if _state and _state.auto_path.exists():
        try:
            return json.loads(_state.auto_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


@app.put("/auto-settings", summary="Save automation settings")
async def put_auto_settings(request: Request) -> dict:
    _require_session_user(request)
    body = await request.json()
    if _state:
        _state.auto_path.parent.mkdir(parents=True, exist_ok=True)
        _state.auto_path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return {"status": "saved"}


# ── settings ──────────────────────────────────────────────────────────────────

# ── accounts (multi-account BFF token management) ─────────────────────────────

@app.get("/accounts", summary="Mercedes hesaplarını listele")
async def list_accounts(request: Request) -> list[dict]:
    _require_session_user(request)
    return _acct_mgr.list_accounts()


class AccountActiveIn(BaseModel):
    account_id: str


@app.put("/accounts/active", summary="Aktif BFF hesabını ayarla")
async def set_active_account(body: AccountActiveIn, request: Request) -> dict:
    _require_session_user(request)
    accounts = _acct_mgr.list_accounts()
    ids = [a["id"] for a in accounts]
    if body.account_id not in ids:
        raise HTTPException(404, detail=f"Hesap bulunamadı: {body.account_id}")
    _acct_mgr.set_active_account(body.account_id)
    email = next((a["email"] for a in accounts if a["id"] == body.account_id), body.account_id)
    return {"status": "ok", "active": body.account_id, "email": email}


# ── settings ──────────────────────────────────────────────────────────────────

class SettingsIn(BaseModel):
    pin: str | None = None


@app.get("/settings", summary="View current settings")
async def get_settings(request: Request) -> dict[str, str]:
    _require_session_user(request)
    if _state is None:
        raise HTTPException(503)
    s = _state.creds.load()
    return {
        "pin":    "***" if s.get("pin") else "",
        "ha_url": _HA_URL,
        "ha_vin": _HA_VIN,
    }


@app.put("/settings", summary="Update PIN")
async def put_settings(body: SettingsIn, request: Request) -> dict[str, str]:
    _require_session_user(request)
    if _state is None:
        raise HTTPException(503)
    current = _state.creds.load()
    if body.pin is not None:
        current["pin"] = body.pin
    _state.creds.save(current)
    return {"status": "saved"}


@app.post("/auth/reconnect", summary="Force reconnect to Home Assistant")
async def reconnect(request: Request) -> dict[str, str]:
    _require_session_user(request)
    if _state is None:
        raise HTTPException(503)
    if not _HA_URL:
        raise HTTPException(400, detail="HA_URL not configured")
    try:
        async with _state.lock:
            await _build_client()
    except Exception as exc:
        raise HTTPException(502, detail=str(exc))
    return {"status": "reconnected"}


# ── log viewer ────────────────────────────────────────────────────────────────

@app.get("/api/logs", summary="Recent in-memory log entries")
async def api_logs(request: Request, n: int = 200, level: str = ""):
    _require_session_user(request)
    entries = list(_LOG_BUFFER)
    if level:
        lvl = level.upper()
        entries = [e for e in entries if e["level"] == lvl]
    return entries[-n:]


@app.get("/logs", include_in_schema=False)
async def logs_page(request: Request):
    if not _valid_session(request):
        return RedirectResponse("/login")
    html = """<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Loglar — mbclient</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:monospace;font-size:13px;background:#0d0d0d;color:#ccc;display:flex;flex-direction:column;height:100vh}
#toolbar{display:flex;gap:8px;align-items:center;padding:8px 12px;background:#1a1a1a;border-bottom:1px solid #2a2a2a;flex-shrink:0;flex-wrap:wrap}
#toolbar a{color:#888;text-decoration:none;font-size:12px;padding:4px 8px;border:1px solid #333;border-radius:4px}
#toolbar a:hover{color:#ccc;border-color:#555}
.btn{background:#1f1f1f;border:1px solid #333;color:#aaa;padding:4px 10px;border-radius:4px;cursor:pointer;font-size:12px;font-family:monospace}
.btn:hover{background:#2a2a2a;color:#eee}
.btn.active{border-color:#555;color:#fff;background:#2a2a2a}
#status{margin-left:auto;font-size:11px;color:#555}
#log-wrap{flex:1;overflow-y:auto;padding:8px 12px}
.row{display:flex;gap:8px;padding:2px 0;border-bottom:1px solid #161616;line-height:1.5}
.ts{color:#444;white-space:nowrap;flex-shrink:0}
.lv{width:52px;flex-shrink:0;font-weight:bold;text-align:center;border-radius:3px;padding:0 4px}
.lv.DEBUG{color:#555}
.lv.INFO{color:#4a9eff}
.lv.WARNING{color:#e8a000}
.lv.ERROR{color:#e05050}
.lv.CRITICAL{color:#ff4444;background:#2a0000}
.msg{flex:1;white-space:pre-wrap;word-break:break-all;color:#bbb}
.msg.has-429{color:#e8a000}
.msg.has-relogin{color:#4fc38a}
.msg.has-error{color:#e05050}
#count{color:#555;font-size:11px}
</style>
</head>
<body>
<div id="toolbar">
  <a href="/">← Dashboard</a>
  <button class="btn active" id="btn-all" onclick="setLevel('')">Tümü</button>
  <button class="btn" id="btn-info" onclick="setLevel('INFO')">INFO</button>
  <button class="btn" id="btn-warn" onclick="setLevel('WARNING')">WARN</button>
  <button class="btn" id="btn-err" onclick="setLevel('ERROR')">ERROR</button>
  <button class="btn" id="btn-scroll" onclick="toggleScroll()">↓ Otomatik</button>
  <button class="btn" onclick="clearView()">Temizle</button>
  <span id="count"></span>
  <span id="status">bağlanıyor…</span>
</div>
<div id="log-wrap"></div>

<script>
let level='', autoScroll=true, cleared=0, lastTs=0;
const wrap=document.getElementById('log-wrap');
const status=document.getElementById('status');
const countEl=document.getElementById('count');

function fmt(ts){
  const d=new Date(ts*1000);
  return d.toLocaleTimeString('tr-TR',{hour12:false,hour:'2-digit',minute:'2-digit',second:'2-digit'});
}
function colorClass(msg){
  if(/429/i.test(msg)) return 'has-429';
  if(/relogin|auto-relogin|login success/i.test(msg)) return 'has-relogin';
  if(/error|failed|exception/i.test(msg)) return 'has-error';
  return '';
}
function appendRows(entries){
  entries.forEach(e=>{
    if(e.ts<=lastTs) return;
    lastTs=e.ts;
    const row=document.createElement('div');
    row.className='row';
    row.innerHTML=`<span class="ts">${fmt(e.ts)}</span><span class="lv ${e.level}">${e.level}</span><span class="msg ${colorClass(e.msg)}">${escHtml(e.msg)}</span>`;
    wrap.appendChild(row);
  });
  if(autoScroll) wrap.scrollTop=wrap.scrollHeight;
}
function escHtml(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function setLevel(l){
  level=l;
  ['all','info','warn','err'].forEach(id=>{
    document.getElementById('btn-'+id).classList.remove('active');
  });
  const map={'':'btn-all','INFO':'btn-info','WARNING':'btn-warn','ERROR':'btn-err'};
  if(map[l]) document.getElementById(map[l]).classList.add('active');
  wrap.innerHTML=''; lastTs=0; cleared=Date.now()/1000; fetch_logs();
}
function toggleScroll(){
  autoScroll=!autoScroll;
  document.getElementById('btn-scroll').classList.toggle('active',autoScroll);
}
function clearView(){wrap.innerHTML='';lastTs=0;cleared=Date.now()/1000}

async function fetch_logs(){
  try{
    const url='/api/logs?n=300'+(level?'&level='+level:'');
    const r=await fetch(url);
    if(r.status===401){location.href='/login';return}
    const data=await r.json();
    appendRows(data);
    countEl.textContent=wrap.children.length+' satır';
    status.textContent='güncellendi '+new Date().toLocaleTimeString('tr-TR',{hour12:false});
  }catch(e){status.textContent='hata: '+e.message}
}

fetch_logs();
setInterval(fetch_logs, 3000);
</script>
</body>
</html>"""
    return HTMLResponse(html)


# ── logout ────────────────────────────────────────────────────────────────────

@app.post("/api/logout", include_in_schema=False)
async def do_logout(request: Request):
    # Only clears the browser cookie; persistent token stays valid for other devices
    resp = JSONResponse({"status": "ok"})
    resp.delete_cookie(_SESS_NAME)
    return resp
