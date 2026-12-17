"""Home Assistant-backed client that mimics the MercedesClient interface.

Data comes from HA REST API (initial load) + WebSocket (real-time push).
Commands go through HA service calls → mbapi2020 / standard HA domains.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from typing import Any

import aiohttp

LOGGER = logging.getLogger(__name__)

SIGPOS_LIGHT_ONLY = 0
SIGPOS_HORN_ONLY = 1

# Default values discovered from HA Developer Tools → States
_DEFAULT_HA_PREFIX = ""
_DEFAULT_VIN = ""

# mbapi2020 ignition sensor value → string used by automations
_IGNITION_MAP: dict[int, str] = {
    0: "lock",       # fully off, no power
    1: "lock",
    2: "off",        # key off (accessories may be on)
    4: "accessory",  # keep-alive / parked but connected
    5: "accessory",
    8: "on",         # engine running
}


class HAError(Exception):
    pass


class _AttrProxy:
    """Compatibility shim for /debug/raw endpoint."""
    __slots__ = ("value", "display_value", "unit", "valid", "attributes")

    def __init__(self, state: str, attributes: dict) -> None:
        self.value = state
        self.display_value = state
        self.unit = attributes.get("unit_of_measurement", "")
        self.valid = True
        self.attributes = attributes


class HACarProxy:
    """
    Wraps HA entity states and provides car.summary() / car.attributes
    with the same structure MercedesClient's Car objects used.
    """

    def __init__(self, vin: str, ha_prefix: str) -> None:
        self.vin = vin
        self._prefix = ha_prefix
        # entity_id → {state: str, attributes: dict}
        self._entities: dict[str, dict] = {}
        self.on_update = None  # optional callable(), called on every state change

    def _update(self, entity_id: str, state: str, attributes: dict) -> None:
        self._entities[entity_id] = {"state": state, "attributes": dict(attributes)}
        if self.on_update:
            try:
                self.on_update()
            except Exception:
                pass

    def _s(self, eid: str) -> str:
        return self._entities.get(eid, {}).get("state") or ""

    def _a(self, eid: str) -> dict:
        return self._entities.get(eid, {}).get("attributes") or {}

    def _int(self, eid: str, default: int = 0) -> int:
        try:
            return int(float(self._s(eid)))
        except (ValueError, TypeError):
            return default

    def _float(self, eid: str) -> float | None:
        try:
            return float(self._s(eid))
        except (ValueError, TypeError):
            return None

    def summary(self) -> dict[str, Any]:
        p = self._prefix
        lock_a    = self._a(f"sensor.{p}_lock")
        tracker_a = self._a(f"device_tracker.{p}_device_tracker")
        tire_a    = self._a(f"binary_sensor.{p}_tire_warning")
        car_a     = self._a(f"sensor.{p}_car")
        odo_a     = self._a(f"sensor.{p}_odometer")

        # Ignition
        ign_raw = self._int(f"sensor.{p}_ignition_state")
        ignition = _IGNITION_MAP.get(ign_raw, "lock")

        # Doors (from sensor.{p}_lock attributes)
        def _dopen(key: str) -> bool:
            try: return int(lock_a.get(key, 0)) != 0
            except (ValueError, TypeError): return False

        def _dlock(key: str) -> bool:
            try: return int(lock_a.get(key, 0)) != 0
            except (ValueError, TypeError): return False

        doors = {
            "fl": {"open": _dopen("doorstatusfrontleft"),  "lock": _dlock("doorlockstatusfrontleft")},
            "fr": {"open": _dopen("doorstatusfrontright"), "lock": _dlock("doorlockstatusfrontright")},
            "rl": {"open": _dopen("doorstatusrearleft"),   "lock": _dlock("doorlockstatusrearleft")},
            "rr": {"open": _dopen("doorstatusrearright"),  "lock": _dlock("doorlockstatusrearright")},
        }

        # Windows — 0 = closed, non-zero = open (original VSU code)
        windows = {
            "fl": self._int(f"sensor.{p}_window_status_front_left"),
            "fr": self._int(f"sensor.{p}_window_status_front_right"),
            "rl": self._int(f"sensor.{p}_window_status_rear_left"),
            "rr": self._int(f"sensor.{p}_window_status_rear_right"),
        }

        # Tire warning — max of individual tire markers
        try:
            tire_warning = max(
                int(tire_a.get("tireMarkerFrontLeft",  0)),
                int(tire_a.get("tireMarkerFrontRight", 0)),
                int(tire_a.get("tireMarkerRearLeft",   0)),
                int(tire_a.get("tireMarkerRearRight",  0)),
            )
        except (ValueError, TypeError):
            tire_warning = 1 if self._s(f"binary_sensor.{p}_tire_warning") == "on" else 0

        lat = tracker_a.get("latitude")
        lon = tracker_a.get("longitude")

        # doors_overall from lock sensor attributes
        doors_overall = lock_a.get("doorStatusOverall")

        # windows_overall: individual sensors first (0=init,1=open,2=closed,3=vent,4=ajar)
        win_vals = [windows["fl"], windows["fr"], windows["rl"], windows["rr"]]
        known = [v for v in win_vals if v is not None and v != 0]
        if known:
            open_vals = [v for v in known if v != 2]  # anything not closed
            if any(v == 1 for v in open_vals):
                windows_overall = 2  # fully open
            elif open_vals:
                windows_overall = 3  # 3=vent/tilted, 4=ajar → havalandırma
            else:
                windows_overall = 0
        else:
            # fall back to binary sensor when individual sensors unavailable
            wins_closed = self._s(f"binary_sensor.{p}_windows_closed")
            windows_overall = 0 if wins_closed == "on" else 2

        # sunroof as string (frontend compares === 'closed' / === 'open')
        sunroof_raw = lock_a.get("sunroofstatus") if lock_a.get("sunroofstatus") is not None \
            else self._int(f"sensor.{p}_sunroof_status")
        try:
            sunroof_raw = int(sunroof_raw)
        except (ValueError, TypeError):
            sunroof_raw = 0
        sunroof = {0: "closed", 1: "open", 2: "tilted", 3: "intermediate"}.get(sunroof_raw, "closed")

        # starter_battery as string (frontend maps to labels)
        bat_raw = self._int(f"sensor.{p}_starter_battery_state")
        # mbapi2020: 0=green,1=yellow,2=red,3=serviceDisabled,4=green(vehicleOk)
        starter_battery = {0: "green", 1: "yellow", 2: "red", 3: "unknown", 4: "green"}.get(bat_raw, "unknown")

        # last_message_received as Unix timestamp (frontend does Date.now()/1000 - ts)
        last_msg_ts = None
        last_msg_raw = car_a.get("last_message_received")
        if last_msg_raw:
            try:
                dt = datetime.datetime.fromisoformat(last_msg_raw.replace("Z", "+00:00"))
                last_msg_ts = dt.timestamp()
            except (ValueError, AttributeError):
                pass

        return {
            "vin": self.vin,
            "ignition": ignition,
            "engine_running": self._s("binary_sensor.w1klf4bb4ta274534_engine_state") == "on",
            "remote_start_active": self._s("binary_sensor.w1klf4bb4ta274534_remote_start_active") == "on",
            "parking_brake": 1 if self._s(f"binary_sensor.{p}_park_brake_status") == "on" else 0,
            "locked": self._s(f"lock.{p}_lock") == "locked",
            "lock_status": self._int(f"sensor.{p}_lock"),
            "doors_overall": doors_overall,
            "doors": doors,
            "windows_overall": windows_overall,
            "windows": windows,
            "sunroof": sunroof,
            "decklid_open": self._s(f"binary_sensor.{p}_deck_lid") == "on",
            "decklid_locked": self._s(f"binary_sensor.{p}_deck_lid_lock") != "off",
            "fuel_percent": self._float(f"sensor.{p}_fuel_level"),
            "range_km": self._float(f"sensor.{p}_range_liquid"),
            "odometer_km": self._float(f"sensor.{p}_odometer"),
            "oil_level_percent": self._float(f"sensor.{p}_oil_level"),
            "washwater_warning": self._s(f"binary_sensor.{p}_low_wash_water_warning") == "on",
            "low_brake_fluid": self._s(f"binary_sensor.{p}_low_brake_fluid_warning") == "on",
            "low_coolant": self._s(f"binary_sensor.{p}_low_coolant_level_warning") == "on",
            "hood_open": bool(lock_a.get("engineHoodStatus", 0)),
            "tire_warning": tire_warning,
            "tires": {
                "fl": self._float(f"sensor.{p}_tire_pressure_front_left"),
                "fr": self._float(f"sensor.{p}_tire_pressure_front_right"),
                "rl": self._float(f"sensor.{p}_tire_pressure_rear_left"),
                "rr": self._float(f"sensor.{p}_tire_pressure_rear_right"),
            },
            "position": {"lat": lat, "lon": lon,
                         "heading": tracker_a.get("positionHeading")} if lat is not None else None,
            "eco_score": {
                "acceleration": self._float(f"sensor.{p}_eco_score_acceleration"),
                "constant":     self._float(f"sensor.{p}_eco_score_constant"),
                "free_wheel":   self._float(f"sensor.{p}_eco_score_free_wheel"),
                "total":        self._float(f"sensor.{p}_eco_score_total"),
                "bonus_range_km": self._float(f"sensor.{p}_eco_score_bonus_range"),
            },
            "trip_reset": {
                "distance":    self._float(f"sensor.{p}_distance_reset"),
                "avg_speed":   self._float(f"sensor.{p}_average_speed_reset"),
                "consumption": self._float(f"sensor.{p}_liquid_consumption_reset"),
            },
            "trip_start": {
                "distance":    self._float(f"sensor.{p}_distance_start"),
                "avg_speed":   self._float(f"sensor.{p}_average_speed_start"),
                "consumption": self._float(f"sensor.{p}_liquid_consumption_start"),
            },
            "data_mode":        self._s(f"sensor.{p}_data_mode"),
            "last_message_received": last_msg_ts,
            "last_command": {
                "type":  car_a.get("last_command_type"),
                "state": car_a.get("last_command_state"),
                "error": car_a.get("last_command_error_message"),
            } if car_a.get("last_command_type") else None,
            "starter_battery": starter_battery,
            "service_km":      odo_a.get("serviceintervaldistance"),
        }

    @property
    def attributes(self) -> dict[str, _AttrProxy]:
        """Compatibility shim for /debug/raw — returns all known HA entities."""
        return {
            eid: _AttrProxy(d["state"], d.get("attributes", {}))
            for eid, d in self._entities.items()
        }


class HAClient:
    """
    Home Assistant-backed Mercedes client.
    Mimics MercedesClient: .cars dict, .ready event, command methods.
    Uses HA REST API for initial state + WebSocket for real-time updates.
    Commands → HA service calls (lock domain, mbapi2020 domain, etc.).
    """

    def __init__(
        self,
        ha_url: str,
        ha_token: str,
        vin: str = _DEFAULT_VIN,
        ha_prefix: str = _DEFAULT_HA_PREFIX,
    ) -> None:
        self._ha_url   = ha_url.rstrip("/")
        self._ha_token = ha_token
        self._vin      = vin
        self._prefix   = ha_prefix
        self._headers  = {
            "Authorization": f"Bearer {ha_token}",
            "Content-Type": "application/json",
        }
        self._car      = HACarProxy(vin, ha_prefix)
        self._ready    = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._rest_task: asyncio.Task | None = None
        self._running  = False
        self._last_ws_update: float = 0.0  # timestamp of last WS entity update
        # Compatibility stubs (always 0 — HA never rate-limits us)
        self.blocked_until  = 0.0
        self.blocked_count  = 0

    @property
    def cars(self) -> dict[str, HACarProxy]:
        return {self._vin: self._car}

    @property
    def ready(self) -> asyncio.Event:
        return self._ready

    # ── lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self._running = True
        await self._fetch_all_states()
        self._ready.set()
        self._task      = asyncio.create_task(self._ws_loop())
        self._rest_task = asyncio.create_task(self._rest_fallback_loop())
        LOGGER.info("HA client started (VIN=%s, prefix=%s)", self._vin, self._prefix)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._ready.clear()
        LOGGER.info("HA client stopped")

    # ── REST: initial state load ──────────────────────────────────────────────

    async def _fetch_all_states(self) -> None:
        url = f"{self._ha_url}/api/states"
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(url, headers=self._headers,
                                    timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status == 401:
                        raise HAError("HA authentication failed — check HA_TOKEN")
                    if r.status != 200:
                        raise HAError(f"HA REST API returned {r.status}")
                    states = await r.json()
            count = 0
            for s in states:
                eid = s.get("entity_id", "")
                if self._is_car_entity(eid):
                    self._car._update(eid, s.get("state", ""), s.get("attributes", {}))
                    count += 1
            LOGGER.info("Loaded %d car entities from HA", count)
        except HAError:
            raise
        except Exception as exc:
            raise HAError(f"Failed to fetch HA states: {exc}") from exc

    def _is_car_entity(self, eid: str) -> bool:
        p = self._prefix
        return (
            eid.startswith(f"binary_sensor.{p}_")
            or eid.startswith(f"sensor.{p}_")
            or eid.startswith(f"lock.{p}_")
            or eid.startswith(f"cover.{p}_")
            or eid.startswith(f"button.{p}_")
            or eid.startswith(f"device_tracker.{p}_")
            or eid.startswith("binary_sensor.w1klf4bb4ta274534_")
            or eid.startswith("sensor.w1klf4bb4ta274534_")
        )

    # ── WebSocket: real-time updates ──────────────────────────────────────────

    async def _ws_loop(self) -> None:
        ws_url = (
            self._ha_url
            .replace("https://", "wss://")
            .replace("http://", "ws://")
            + "/api/websocket"
        )
        reconnect_delay = 5.0
        msg_id = 1

        while self._running:
            try:
                LOGGER.debug("Connecting to HA WebSocket")
                async with aiohttp.ClientSession() as sess:
                    async with sess.ws_connect(ws_url, heartbeat=30) as ws:
                        reconnect_delay = 5.0  # reset on successful connect

                        # Authenticate
                        auth_req = await ws.receive_json(timeout=15)
                        if auth_req.get("type") != "auth_required":
                            raise HAError(f"Unexpected WS type: {auth_req.get('type')}")
                        await ws.send_json({"type": "auth", "access_token": self._ha_token})
                        auth_resp = await ws.receive_json(timeout=10)
                        if auth_resp.get("type") != "auth_ok":
                            raise HAError("HA WebSocket authentication failed")
                        LOGGER.info("HA WebSocket authenticated")

                        # Subscribe to state_changed events
                        await ws.send_json({
                            "id": msg_id,
                            "type": "subscribe_events",
                            "event_type": "state_changed",
                        })
                        sub_resp = await ws.receive_json(timeout=10)
                        msg_id += 1
                        if not sub_resp.get("success"):
                            raise HAError(f"Subscribe failed: {sub_resp}")
                        LOGGER.info("HA WebSocket subscribed to state_changed")

                        async for msg in ws:
                            if not self._running:
                                return
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    data = json.loads(msg.data)
                                    if data.get("type") == "event":
                                        event = data.get("event", {})
                                        if event.get("event_type") == "state_changed":
                                            ed  = event.get("data", {})
                                            eid = ed.get("entity_id", "")
                                            if self._is_car_entity(eid):
                                                ns = ed.get("new_state") or {}
                                                self._car._update(
                                                    eid,
                                                    ns.get("state", ""),
                                                    ns.get("attributes", {}),
                                                )
                                                self._last_ws_update = time.time()
                                except Exception:
                                    pass
                            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                                LOGGER.warning("HA WebSocket closed")
                                break

            except asyncio.CancelledError:
                return
            except Exception as exc:
                LOGGER.warning("HA WebSocket error: %s — reconnect in %.0fs", exc, reconnect_delay)

            if not self._running:
                return
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 2, 120)

    # ── REST fallback polling ─────────────────────────────────────────────────

    async def _rest_fallback_loop(self) -> None:
        """Every 15s, if WS hasn't pushed an update recently, refresh via REST."""
        while self._running:
            await asyncio.sleep(15)
            if not self._running:
                return
            age = time.time() - self._last_ws_update
            if age < 12:
                continue  # WS is fresh
            try:
                url = f"{self._ha_url}/api/states"
                async with aiohttp.ClientSession() as sess:
                    async with sess.get(
                        url, headers=self._headers,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as r:
                        if r.status == 200:
                            states = await r.json(content_type=None)
                            count = 0
                            for s in states:
                                eid = s.get("entity_id", "")
                                if self._is_car_entity(eid):
                                    self._car._update(
                                        eid,
                                        s.get("state", ""),
                                        s.get("attributes", {}),
                                    )
                                    count += 1
                            if count:
                                LOGGER.info("REST fallback: %d entities refreshed (WS age %.0fs)", count, age)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                LOGGER.debug("REST fallback error: %s", exc)

    # ── REST: service calls ───────────────────────────────────────────────────

    async def _call_service(self, domain: str, service: str, data: dict) -> dict:
        url = f"{self._ha_url}/api/services/{domain}/{service}"
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    url, headers=self._headers, json=data,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as r:
                    if r.status == 401:
                        raise HAError("HA authentication failed — check HA_TOKEN")
                    if r.status not in (200, 201):
                        body = await r.text()
                        raise HAError(f"HA service {domain}.{service} failed ({r.status}): {body[:200]}")
                    result = await r.json()
                    n = len(result) if isinstance(result, list) else 1
                    return {"status": "ok", "state": "FINISHED", "states_updated": n}
        except HAError:
            raise
        except Exception as exc:
            raise HAError(f"HA service call error: {exc}") from exc

    # ── Commands (same signatures as MercedesClient) ──────────────────────────

    async def lock(self, vin: str, pin: str = "") -> dict:
        return await self._call_service("mbapi2020", "doors_lock", {"vin": vin})

    async def unlock(self, vin: str, pin: str = "") -> dict:
        data: dict = {"vin": vin}
        if pin:
            data["pin"] = pin
        return await self._call_service("mbapi2020", "doors_unlock", data)

    async def engine_start(self, vin: str, pin: str = "") -> dict:
        return await self._call_service("mbapi2020", "engine_start", {"vin": vin, "pin": pin})

    async def engine_stop(self, vin: str) -> dict:
        return await self._call_service("mbapi2020", "engine_stop", {"vin": vin})

    async def sigpos(self, vin: str, type_: int = SIGPOS_LIGHT_ONLY) -> dict:
        p = self._prefix
        if type_ == SIGPOS_HORN_ONLY:
            return await self._call_service("button", "press", {"entity_id": f"button.{p}_sound_horn"})
        return await self._call_service("button", "press", {"entity_id": f"button.{p}_signal_position"})

    async def windows_open(self, vin: str, pin: str = "") -> dict:
        data: dict = {"vin": vin}
        if pin:
            data["pin"] = pin
        return await self._call_service("mbapi2020", "windows_open", data)

    async def windows_close(self, vin: str) -> dict:
        return await self._call_service("mbapi2020", "windows_close", {"vin": vin})

    async def windows_vent(self, vin: str, pin: str = "") -> dict:
        data: dict = {"vin": vin, "front_left": "10", "front_right": "10", "rear_left": "10", "rear_right": "10"}
        if pin:
            data["pin"] = pin
        return await self._call_service("mbapi2020", "windows_move", data)

    _WIN_PARAM = {"fl": "front_left", "fr": "front_right", "rl": "rear_left", "rr": "rear_right"}

    async def window_control(self, vin: str, window: str, position: int, pin: str = "") -> dict:
        """window: fl/fr/rl/rr/all  position: 0=close, 10=vent, 100=open"""
        if position == 0:
            return await self._call_service("mbapi2020", "windows_close", {"vin": vin})
        params = self._WIN_PARAM if window == "all" else {window: self._WIN_PARAM.get(window, window)}
        data: dict = {"vin": vin}
        for key in params.values():
            data[key] = str(position)
        if pin:
            data["pin"] = pin
        return await self._call_service("mbapi2020", "windows_move", data)

    async def sunroof_open(self, vin: str, pin: str = "") -> dict:
        return await self._call_service("mbapi2020", "sunroof_open", {"vin": vin, "pin": pin})

    async def sunroof_close(self, vin: str) -> dict:
        return await self._call_service("mbapi2020", "sunroof_close", {"vin": vin})

    async def sunroof_vent(self, vin: str, pin: str = "") -> dict:
        return await self._call_service("mbapi2020", "sunroof_tilt", {"vin": vin, "pin": pin})
