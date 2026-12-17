"""Vehicle state built from websocket updates.

Both push formats are supported:
  * vepUpdates              (older format)
  * vehicle_status_updates  (VSU, newer cars) - normalized via vsu_helper (from mbapi2020)
Both end up as {"attributes": {name: {...}}, "full_update": bool}.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_VALUE_KEYS = ("value", "int_value", "double_value", "bool_value", "string_value")
_UNIT_KEYS = (
    "distance_unit", "ratio_unit", "pressure_unit", "speed_unit", "temperature_unit",
    "combustion_consumption_unit", "electricity_consumption_unit", "gas_consumption_unit",
    "clock_hour_unit", "unit",
)
_VALID_STATUS = (None, 0, "0", "VALID", "VALUE_VALID")


def _to_number(v: Any) -> Any:
    """MessageToJson renders int64 as strings - turn them back into numbers."""
    if isinstance(v, str):
        try:
            return int(v)
        except ValueError:
            try:
                return float(v)
            except ValueError:
                return v
    return v


@dataclass
class Attribute:
    value: Any
    display_value: str | None
    unit: str | None
    status: Any
    timestamp: int

    @property
    def valid(self) -> bool:
        return self.status in _VALID_STATUS


@dataclass
class VehicleState:
    vin: str
    attributes: dict[str, Attribute] = field(default_factory=dict)
    raw: dict[str, dict] = field(default_factory=dict)
    last_command: dict[str, Any] | None = None
    full_update_received: bool = False

    def get(self, name: str, default: Any = None) -> Any:
        attr = self.attributes.get(name)
        if attr is None or not attr.valid:
            return default
        return attr.value

    def apply(self, car: dict[str, Any]) -> None:
        """Apply one normalized car payload."""
        if car.get("full_update"):
            self.attributes.clear()
            self.raw.clear()
            self.full_update_received = True
        for name, a in (car.get("attributes") or {}).items():
            if not isinstance(a, dict):
                continue
            self.raw[name] = a
            value = next((a[k] for k in _VALUE_KEYS if k in a), None)
            if value is None and "nil_value" not in a:
                # complex value (charge programs, weekly profiles ...) - keep the dict
                value = {k: v for k, v in a.items() if k.endswith("_value")} or None
            self.attributes[name] = Attribute(
                value=_to_number(value),
                display_value=a.get("display_value"),
                unit=next((a[k] for k in _UNIT_KEYS if k in a), None),
                status=a.get("status"),
                timestamp=int(_to_number(a.get("timestamp", 0)) or 0),
            )

    # ------------------------------------------------------------------ dashboard view
    def summary(self) -> dict[str, Any]:
        """Flatten the most useful values (same fields as the HA dashboard)."""
        g = self.get
        lock = g("doorlockstatusvehicle")
        ignition = g("ignitionstate")
        return {
            "vin": self.vin,
            "fuel_percent": g("tanklevelpercent"),
            "range_km": g("rangeliquid"),
            "odometer_km": g("odo"),
            # doorlockstatusvehicle: 0 unlocked, 1 locked internal, 2 locked external, 3 selective unlocked
            "locked": None if lock is None else int(lock) in (1, 2),
            "engine_running": g("engineState"),
            "remote_start_active": g("remoteStartActive"),
            "ignition": {0: "lock", 1: "off", 2: "accessory", 4: "on", 5: "start"}.get(ignition, ignition),
            "parking_brake": g("parkbrakestatus"),
            "decklid_open": g("decklidstatus"),
            "doors_overall": g("doorStatusOverall"),
            "windows_overall": g("windowStatusOverall"),
            "windows": {
                "fl": g("windowstatusfrontleft"),
                "fr": g("windowstatusfrontright"),
                "rl": g("windowstatusrearleft"),
                "rr": g("windowstatusrearright"),
            },
            "doors": {
                "fl": {"open": g("doorstatusfrontleft"), "locked": g("doorlockstatusfrontleft")},
                "fr": {"open": g("doorstatusfrontright"), "locked": g("doorlockstatusfrontright")},
                "rl": {"open": g("doorstatusrearleft"), "locked": g("doorlockstatusrearleft")},
                "rr": {"open": g("doorstatusrearright"), "locked": g("doorlockstatusrearright")},
            },
            "sunroof": {0: "closed", 1: "open", 2: "tilted", 3: "intermediate"}.get(
                g("sunroofstatus"), g("sunroofstatus")),
            "gas_flap_open": g("doorstatusgas"),
            "hood_open": g("hoodstatus"),
            "oil_level_percent": g("oilLevel"),
            "service_km": g("serviceintervaldistance"),
            "washwater_warning": g("warningwashwater"),
            "starter_battery": {0: "unknown", 1: "green", 2: "yellow", 3: "red"}.get(
                g("starterBatteryState"), g("starterBatteryState")),
            "tires": {k: self._display(n) for k, n in (
                ("fl", "tirepressureFrontLeft"), ("fr", "tirepressureFrontRight"),
                ("rl", "tirepressureRearLeft"), ("rr", "tirepressureRearRight"))},
            "tire_warning": g("tirewarninglamp"),
            "trip_reset": {"distance": g("distanceReset"), "avg_speed": g("averageSpeedReset"),
                           "consumption": g("liquidconsumptionreset")},
            "trip_start": {"distance": g("distanceStart"), "avg_speed": g("averageSpeedStart"),
                           "consumption": g("liquidconsumptionstart")},
            "position": {"lat": g("positionLat"), "lon": g("positionLong"), "heading": g("positionHeading")},
            "last_command": self.last_command,
        }

    def _display(self, name: str) -> Any:
        a = self.attributes.get(name)
        if a is None or not a.valid:
            return None
        return a.display_value or a.value
