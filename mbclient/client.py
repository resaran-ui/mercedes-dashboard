"""Standalone Mercedes me client (no Home Assistant).

One MercedesClient == one Mercedes me account (may hold several cars).

Connection strategy:
  - Her WebSocket bağlantısında yeni session_id üretilir (_ws_headers içinde).
    Mercedes aynı session_id ile reconnect'i 429 ile blokluyor; yeni UUID → "yeni bağlantı".
    Bu "Tekrar Bağlan" butonunun neden her zaman çalıştığını açıklar (yeni MercedesClient = yeni UUID).
  - idle_disconnect_s=30: araç 30s sessiz kalırsa soketi kapat (keep_alive=False iken).
  - reconnect_delay_s=300: bağlantı kesildikten sonra 5 dk bekle. Komutlar _wake.set() ile anında bağlanır.
  - max_keep_alive_s=1800: keep_alive=True bile olsa 30 dk veri gelmezse soketi kapat → taze VEP al.
    Motor durunca telemetri kesilir ama ignitionstate cache'de hâlâ açık görünebilir; bu parametre
    "sonsuza kadar açık bekleme" tuzağını önler. 180s çok agresifti (2 user × her 3dk = 429 fırtınası).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import logging
import random
import time
from typing import Any
import uuid

import aiohttp
from google.protobuf.json_format import MessageToJson

from .app_version import AppVersionManager
from .const import REGION_EUROPE, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION, SYSTEM_PROXY, \
    WEBSOCKET_USER_AGENT
from .errors import MBAuthError, MBBlockedError, MBCommandError
from .oauth import Oauth
from .proto import client_pb2, vehicle_commands_pb2 as pb2_commands, vehicle_events_pb2
from .state import VehicleState
from .token_store import TokenStore
from .urls import UrlHelper as helper
from .vsu_helper import normalize_vsu_car

LOGGER = logging.getLogger(__name__)

# msg type -> ClientMessage ack field (sequence-number acks)
_SEQ_ACKS = {
    "vepUpdates": "acknowledge_vep_updates_by_vin",
    "service_status_updates": "acknowledge_service_status_update",
    "user_data_update": "acknowledge_user_data_update",
    "user_picture_update": "acknowledge_user_picture_update",
    "user_pin_update": "acknowledge_user_pin_update",
    "vehicle_updated": "acknowledge_vehicle_updated",
    "preferred_dealer_change": "acknowledge_preferred_dealer_change",
    "apptwin_command_status_updates_by_vin": "acknowledge_apptwin_command_status_update_by_vin",
    "data_change_event": "acknowledge_data_change_event",
    "vehicle_status_updates": "acknowledge_vehicle_status_updates",
}
# fixed-byte acks used by the app
_RAW_ACKS = {"assigned_vehicles": "ba0100", "apptwin_pending_command_request": "aa0100"}

FINAL_OK = {"FINISHED"}
FINAL_FAIL = {"FAILED"}

SIGPOS_LIGHT_ONLY = pb2_commands.SigPosStart.LIGHT_ONLY
SIGPOS_HORN_ONLY = pb2_commands.SigPosStart.HORN_ONLY
SIGPOS_LIGHT_AND_HORN = pb2_commands.SigPosStart.LIGHT_AND_HORN
_SIGPOS_DEFAULTS = {  # (horn_repeat, horn_type, light_type) as sent by the app
    SIGPOS_LIGHT_ONLY: (0, pb2_commands.SigPosStart.HORN_OFF, pb2_commands.SigPosStart.DIPPED_HEAD_LIGHT),
    SIGPOS_HORN_ONLY: (1, pb2_commands.SigPosStart.HORN_LOW_VOLUME, pb2_commands.SigPosStart.LIGHT_OFF),
    SIGPOS_LIGHT_AND_HORN: (1, pb2_commands.SigPosStart.HORN_LOW_VOLUME, pb2_commands.SigPosStart.WARNING_LIGHT),
}


class MercedesClient:
    def __init__(
        self,
        store: TokenStore,
        region: str = REGION_EUROPE,
        on_update: Callable[[VehicleState], None] | None = None,
        idle_disconnect_s: float = 30,
        reconnect_delay_s: float = 300,
        max_keep_alive_s: float = 1800,
        on_blocked: Callable[[], None] | None = None,
    ) -> None:
        self.region = region
        self.app_version = AppVersionManager(region)
        self.oauth = Oauth(region, store, self.app_version)
        self.on_update = on_update
        self.on_blocked = on_blocked  # çağrılır: her yeni 429 olduğunda (ilk kez) → api.py relogin kararı verir
        self.cars: dict[str, VehicleState] = {}
        self.idle_disconnect_s = idle_disconnect_s
        self.reconnect_delay_s = reconnect_delay_s
        self.max_keep_alive_s = max_keep_alive_s

        self.session_id = str(uuid.uuid4()).upper()
        self.connected = asyncio.Event()
        self.ready = asyncio.Event()  # assigned vehicles + a full update for each
        self.blocked_until: float = 0
        self.blocked_count: int = 0  # consecutive 429 count, reset on successful connect

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._running = False
        self._pending: dict[str, asyncio.Future] = {}  # request_id -> future
        self._assigned: set[str] = set()
        # service_status_updates: vin -> {service_id_int -> "ACTIVE"/"INACTIVE"/...}
        self.service_status: dict[str, dict[int, str]] = {}

    # ================================================================== lifecycle
    async def login(self, email: str, password: str) -> None:
        await self.oauth.async_login(email, password)

    async def start(self) -> None:
        if not self.oauth.has_token:
            raise MBAuthError("No token - call login() first")
        self._running = True
        self._session = aiohttp.ClientSession()
        self._task = asyncio.create_task(self._run(), name="mbclient.ws")

    async def stop(self) -> None:
        self._running = False
        self._wake.set()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if self._session:
            await self._session.close()
        await self.oauth.close()

    async def wait_ready(self, timeout: float = 60) -> None:
        await asyncio.wait_for(self.ready.wait(), timeout)

    # ================================================================== commands
    async def lock(self, vin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.doors_lock.doors.extend([])
        return await self._execute(msg)

    async def unlock(self, vin: str, pin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.doors_unlock.pin = self._require_pin(pin)
        return await self._execute(msg)

    async def engine_start(self, vin: str, pin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.engine_start.pin = self._require_pin(pin)
        return await self._execute(msg)

    async def engine_stop(self, vin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.engine_stop.CopyFrom(pb2_commands.EngineStop())
        return await self._execute(msg)

    async def sunroof_open(self, vin: str, pin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.sunroof_open.pin = self._require_pin(pin)
        return await self._execute(msg)

    async def sunroof_close(self, vin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.sunroof_close.CopyFrom(pb2_commands.SunroofClose())
        return await self._execute(msg)

    async def sunroof_vent(self, vin: str, pin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.sunroof_lift.pin = self._require_pin(pin)
        return await self._execute(msg)

    async def windows_open(self, vin: str, pin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.windows_open.pin = self._require_pin(pin)
        return await self._execute(msg)

    async def windows_close(self, vin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.windows_close.CopyFrom(pb2_commands.WindowsClose())
        return await self._execute(msg)

    async def windows_vent(self, vin: str, pin: str) -> dict:
        msg = self._command(vin)
        msg.commandRequest.windows_ventilate.pin = self._require_pin(pin)
        return await self._execute(msg)

    async def sigpos(self, vin: str, sigpos_type: int = SIGPOS_LIGHT_ONLY, duration_s: int = 8) -> dict:
        """Flash lights (default) / honk. sigpos_type: SIGPOS_LIGHT_ONLY / HORN_ONLY / LIGHT_AND_HORN."""
        repeat, horn, light = _SIGPOS_DEFAULTS[sigpos_type]
        msg = self._command(vin)
        s = msg.commandRequest.sigpos_start
        s.horn_repeat, s.horn_type, s.light_type = repeat, horn, light
        s.sigpos_duration, s.sigpos_type = duration_s, sigpos_type
        return await self._execute(msg)

    @staticmethod
    def _require_pin(pin: str) -> str:
        if not pin or not pin.strip():
            raise MBCommandError("PIN required (the Mercedes me app PIN)")
        return pin.strip()

    @staticmethod
    def _command(vin: str) -> client_pb2.ClientMessage:
        msg = client_pb2.ClientMessage()
        msg.commandRequest.vin = vin
        msg.commandRequest.request_id = str(uuid.uuid4())
        return msg

    async def _execute(self, msg: client_pb2.ClientMessage, timeout: float = 120) -> dict:
        """Send a command and wait until the car reports FINISHED / FAILED."""
        vin = msg.commandRequest.vin
        if self._assigned and vin not in self._assigned:
            raise MBCommandError("VIN is not assigned to this account")
        if time.time() < self.blocked_until:
            raise MBBlockedError(f"Account blocked (HTTP 429) for {int(self.blocked_until - time.time())} s more")

        req_id = msg.commandRequest.request_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            self._wake.set()  # skip any reconnect delay
            await asyncio.wait_for(self.connected.wait(), 30)
            await self._ws.send_bytes(msg.SerializeToString())
            LOGGER.info("Command %s sent (%s)", msg.commandRequest.WhichOneof("command"), req_id)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as err:
            raise MBCommandError("Command timed out") from err
        finally:
            self._pending.pop(req_id, None)

    # ================================================================== websocket loop
    async def _run(self) -> None:
        backoff = 10
        while self._running:
            try:
                await self._connect_once()
                backoff, self.blocked_count = 10, 0
                delay = self.reconnect_delay_s  # normal idle cycle
            except aiohttp.WSServerHandshakeError as err:
                if err.status == 429:
                    self.blocked_count += 1
                    delay = min(10 * self.blocked_count * self.blocked_count * 60, 3600)
                    self.blocked_until = time.time() + delay
                    LOGGER.warning("HTTP 429 - blocked, next try in %s s", delay)
                    if self.on_blocked:
                        try:
                            self.on_blocked()
                        except Exception:  # noqa: BLE001
                            pass
                elif err.status in (401, 403):
                    LOGGER.info("Handshake %s - refreshing token", err.status)
                    try:
                        await self.oauth.async_refresh()
                        delay = 1
                    except MBAuthError:
                        LOGGER.error("Refresh failed - login required, stopping")
                        self._fail_pending(MBAuthError("Login required"))
                        return
                else:
                    delay = backoff
                    backoff = min(backoff * 2, 120)
                    LOGGER.warning("Handshake error %s, retry in %s s", err.status, delay)
            except MBAuthError as err:
                LOGGER.error("Auth error: %s - stopping", err)
                self._fail_pending(err)
                return
            except (aiohttp.ClientError, ConnectionResetError, asyncio.TimeoutError) as err:
                delay = backoff
                backoff = min(backoff * 2, 120)
                LOGGER.warning("Connection error %s, retry in %s s", err, delay)

            self.connected.clear()
            if not self._running:
                break
            if self._pending:
                delay = min(delay, 1) if time.time() >= self.blocked_until else delay
            else:
                # Jitter: farklı kullanıcıların aynı anda reconnect yapmasını önler.
                delay += random.uniform(0, 60)
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)

    async def _connect_once(self) -> None:
        headers = await self._ws_headers()
        url = helper.Websocket_url(self.region)
        LOGGER.debug("Connecting %s", url)
        try:
            await self._ws_loop(url, headers)
        finally:
            self.connected.clear()
            self._ws = None

    async def _ws_loop(self, url: str, headers: dict[str, str]) -> None:
        async with self._session.ws_connect(url, headers=headers, proxy=SYSTEM_PROXY) as ws:
            self._ws = ws
            self.connected.set()
            LOGGER.info("Websocket connected")
            last_data = time.time()
            ping_task = asyncio.create_task(self._ping_loop(ws))
            try:
                while True:
                    keep = self._keep_alive()
                    since_data = time.time() - last_data
                    # Araç telemetriyi keserse (motor durdu ama ignitionstate cache'de hâlâ açık
                    # görünüyor) soketi kapatıp reconnect ile taze VEP al.
                    if keep and since_data > self.max_keep_alive_s:
                        LOGGER.info(
                            "No data for %.0fs despite keep_alive — closing to force fresh VEP",
                            since_data,
                        )
                        break
                    idle_timeout = None if keep else max(0.5, self.idle_disconnect_s - since_data)
                    try:
                        msg = await asyncio.wait_for(ws.receive(), idle_timeout)
                    except asyncio.TimeoutError:
                        if not self._keep_alive():
                            LOGGER.debug("Idle timeout — closing socket cleanly")
                            break
                        continue
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        await self._handle(msg.data)
                        last_data = time.time()
                    elif msg.type == aiohttp.WSMsgType.PING:
                        pass  # aiohttp auto-responds with PONG
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                      aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                        LOGGER.debug("Socket closed by server (%s)", msg.type)
                        break
            finally:
                ping_task.cancel()

    async def _ping_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Send a WebSocket ping every 30 s to keep connection alive (like mbapi2020)."""
        while not ws.closed:
            await asyncio.sleep(30)
            if not ws.closed:
                try:
                    await ws.ping()
                except Exception:
                    break

    def _keep_alive(self) -> bool:
        """Stay connected while a command is running or a car's ignition is on."""
        if self._pending:
            return True
        return any(c.get("ignitionstate") in (2, 4, 5) for c in self.cars.values())

    async def _ws_headers(self) -> dict[str, str]:
        self.session_id = str(uuid.uuid4()).upper()  # yeni bağlantı = yeni session ID → 429'u engeller
        await self.app_version.async_refresh(self._session)
        token = await self.oauth.async_get_access_token()
        header = {
            "Authorization": token,
            "APP-SESSION-ID": self.session_id,
            "OUTPUT-FORMAT": "PROTO",
            "X-SessionId": self.session_id,
            "X-TrackingId": str(uuid.uuid4()).upper(),
            "ris-os-name": RIS_OS_NAME,
            "ris-os-version": RIS_OS_VERSION,
            "ris-sdk-version": RIS_SDK_VERSION,
            "X-Locale": "de-DE",
            "User-Agent": WEBSOCKET_USER_AGENT,
        }
        return self.app_version.apply_websocket_headers(header)

    # ================================================================== message handling
    async def _handle(self, data: bytes) -> None:
        msg = vehicle_events_pb2.PushMessage()
        try:
            msg.ParseFromString(data)
        except Exception as err:  # noqa: BLE001
            LOGGER.error("Could not decode push message: %s", err)
            return
        kind = msg.WhichOneof("msg")
        LOGGER.debug("Push: %s", kind)

        try:
            if kind == "assigned_vehicles":
                self._assigned = set(msg.assigned_vehicles.vins)
                for vin in self._assigned:
                    self.cars.setdefault(vin, VehicleState(vin))
            elif kind == "vepUpdates":
                j = json.loads(MessageToJson(msg, preserving_proto_field_name=True))
                for vin, car in j["vepUpdates"].get("updates", {}).items():
                    self._apply(vin, car)
            elif kind == "vehicle_status_updates":
                j = json.loads(MessageToJson(msg, preserving_proto_field_name=True))
                vsu_payload = j["vehicle_status_updates"].get("vehicle_status_updates", {})
                if isinstance(vsu_payload, list):
                    entries = [(car.get("fin_or_vin"), car) for car in vsu_payload if car.get("fin_or_vin")]
                else:
                    entries = list(vsu_payload.items())
                # W214 and newer cars skip the assigned_vehicles message; populate
                # _assigned from the VSU so the ready-check in _apply can fire.
                if not self._assigned:
                    self._assigned = {vin for vin, _ in entries}
                    for vin in self._assigned:
                        self.cars.setdefault(vin, VehicleState(vin))
                for vin, car in entries:
                    self._apply(vin, normalize_vsu_car(car))
            elif kind == "service_status_updates":
                self._handle_service_status(msg)
            elif kind == "apptwin_command_status_updates_by_vin":
                self._handle_command_status(msg)
        except Exception:  # noqa: BLE001 - a bad payload must not kill the socket
            LOGGER.exception("Error processing %s", kind)

        await self._ack(msg, kind)

    async def _ack(self, msg, kind: str | None) -> None:
        if self._ws is None or self._ws.closed:
            return
        if kind in _SEQ_ACKS:
            ack = client_pb2.ClientMessage()
            getattr(ack, _SEQ_ACKS[kind]).sequence_number = getattr(msg, kind).sequence_number
            await self._ws.send_bytes(ack.SerializeToString())
        elif kind in _RAW_ACKS:
            await self._ws.send_bytes(bytes.fromhex(_RAW_ACKS[kind]))

    def _apply(self, vin: str, car: dict) -> None:
        state = self.cars.setdefault(vin, VehicleState(vin))
        state.apply(car)
        if self._assigned and all(self.cars.get(v) and self.cars[v].full_update_received for v in self._assigned):
            self.ready.set()
        if self.on_update:
            try:
                self.on_update(state)
            except Exception:  # noqa: BLE001
                LOGGER.exception("on_update callback failed")

    def _handle_command_status(self, msg) -> None:
        j = json.loads(MessageToJson(msg, preserving_proto_field_name=True))
        by_vin = j["apptwin_command_status_updates_by_vin"].get("updates_by_vin", {})
        for vin, entry in by_vin.items():
            for cmd in (entry.get("updates_by_pid") or {}).values():
                state, req_id = cmd.get("state"), cmd.get("request_id")
                info = {
                    "type": cmd.get("type"),
                    "state": state,
                    "request_id": req_id,
                    "errors": cmd.get("errors", []),
                    "timestamp_ms": int(cmd.get("timestamp_in_ms", 0)),
                }
                LOGGER.info("Command %s -> %s", info["type"], state)
                if vin in self.cars:
                    self.cars[vin].last_command = info
                fut = self._pending.get(req_id)
                if fut and not fut.done():
                    if state in FINAL_OK:
                        fut.set_result(info)
                    elif state in FINAL_FAIL:
                        errs = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in info["errors"])
                        fut.set_exception(MBCommandError(f"{info['type']} failed: {errs or state}"))

    def _handle_service_status(self, msg) -> None:
        """Store service status updates from websocket (service_status_updates message)."""
        try:
            from google.protobuf.json_format import MessageToDict
            j = MessageToDict(msg, preserving_proto_field_name=True, including_default_value_fields=False)
            updates_by_vin = j.get("service_status_updates", {}).get("updates", {})
            for vin_key, svc_update in updates_by_vin.items():
                vin = svc_update.get("vin") or vin_key
                svc_map = self.service_status.setdefault(vin, {})
                for str_id, status_int in (svc_update.get("updates") or {}).items():
                    _STATUS_NAMES = {0: "UNKNOWN", 1: "ACTIVE", 2: "INACTIVE",
                                     3: "ACTIVATION_PENDING", 4: "DEACTIVATION_PENDING"}
                    svc_map[int(str_id)] = _STATUS_NAMES.get(status_int, str(status_int))
                LOGGER.info("Service status update for %s: %s services", vin, len(svc_map))
        except Exception:
            LOGGER.exception("Error processing service_status_updates")

    def _fail_pending(self, err: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
