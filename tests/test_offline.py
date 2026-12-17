"""Offline test: a fake Mercedes websocket server speaking the same protobuf protocol.

Run:  python -m tests.test_offline
"""

from __future__ import annotations

import asyncio
import time

from aiohttp import WSMsgType, web

from mbclient import MemoryTokenStore, MercedesClient, MBCommandError
from mbclient import client as client_mod
from mbclient.proto import client_pb2, vehicle_events_pb2

VIN = "W1K2140001A000001"
acks: list[str] = []


def assigned() -> bytes:
    m = vehicle_events_pb2.PushMessage()
    m.assigned_vehicles.vins.append(VIN)
    return m.SerializeToString()


def vep(full: bool, **values) -> bytes:
    m = vehicle_events_pb2.PushMessage()
    m.vepUpdates.sequence_number = 7
    u = m.vepUpdates.updates[VIN]
    u.vin, u.full_update, u.sequence_number = VIN, full, 7
    for name, v in values.items():
        a = u.attributes[name]
        a.timestamp = int(time.time())
        if isinstance(v, bool):
            a.bool_value = v
        elif isinstance(v, int):
            a.int_value = v
        elif isinstance(v, float):
            a.double_value = v
        else:
            a.display_value = v[1]
            a.double_value = v[0]
            a.pressure_unit = 2  # BAR
    return m.SerializeToString()


def vsu_partial() -> bytes:
    """New-format (VSU) update: an empty message for the VIN still parses."""
    m = vehicle_events_pb2.PushMessage()
    m.vehicle_status_updates.sequence_number = 9
    return m.SerializeToString()


def command_status(req_id: str, ctype: int, state: str, error: str | None = None) -> bytes:
    m = vehicle_events_pb2.PushMessage()
    s = m.apptwin_command_status_updates_by_vin
    s.sequence_number = 11
    byvin = s.updates_by_vin[VIN]
    byvin.vin = VIN
    st = byvin.updates_by_pid[42]
    st.process_id, st.request_id, st.type = 42, req_id, ctype
    st.state = st.DESCRIPTOR.fields_by_name["state"].enum_type.values_by_name[state].number
    if error:
        e = st.errors.add(); e.code, e.message = "4711", error
    return m.SerializeToString()


async def ws_handler(request):
    assert request.headers["Authorization"] == "fake-access"
    assert request.headers["OUTPUT-FORMAT"] == "PROTO"
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_bytes(assigned())
    await ws.send_bytes(vep(True, tanklevelpercent=97, rangeliquid=789, odo=22863, doorlockstatusvehicle=2,
                            ignitionstate=0, tirepressureFrontLeft=(234.0, "2.3"), engineState=False))
    await ws.send_bytes(vsu_partial())
    async for msg in ws:
        if msg.type != WSMsgType.BINARY:
            continue
        if msg.data in (bytes.fromhex("ba0100"), bytes.fromhex("aa0100")):
            acks.append(msg.data.hex()); continue
        cm = client_pb2.ClientMessage(); cm.ParseFromString(msg.data)
        kind = cm.WhichOneof("msg")
        if kind != "commandRequest":
            acks.append(kind); continue
        cr = cm.commandRequest
        cmd = cr.WhichOneof("command")
        ctype = 1  # any enum value
        await ws.send_bytes(command_status(cr.request_id, ctype, "ENQUEUED"))
        await asyncio.sleep(0.2)
        if cmd == "doors_unlock" and cr.doors_unlock.pin != "1234":
            await ws.send_bytes(command_status(cr.request_id, ctype, "FAILED", "wrong pin"))
            continue
        await ws.send_bytes(command_status(cr.request_id, ctype, "FINISHED"))
        if cmd == "doors_unlock":
            await ws.send_bytes(vep(False, doorlockstatusvehicle=0))
    return ws


async def main() -> None:
    app = web.Application(); app.router.add_get("/v2/ws", ws_handler)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 8765); await site.start()

    # point the client at the fake server, skip network calls
    client_mod.helper.Websocket_url = staticmethod(lambda region: "ws://127.0.0.1:8765/v2/ws")
    store = MemoryTokenStore()
    store.save({"token": {"access_token": "fake-access", "refresh_token": "r", "expires_in": 3600,
                          "expires_at": int(time.time()) + 3600}, "device_guid": "dev-1"})
    c = MercedesClient(store, idle_disconnect_s=2, reconnect_delay_s=1)

    async def no_refresh(*a, **k): return False
    c.app_version.async_refresh = no_refresh

    await c.start()
    await c.wait_ready(5)
    s = c.cars[VIN].summary()
    print("summary:", {k: s[k] for k in ("fuel_percent", "range_km", "odometer_km", "locked", "ignition")},
          "tire_fl:", s["tires"]["fl"])
    assert s["fuel_percent"] == 97 and s["range_km"] == 789 and s["locked"] is True
    assert s["tires"]["fl"] == "2.3"

    r = await c.lock(VIN); print("lock ->", r["state"])
    try:
        await c.unlock(VIN, "0000"); raise AssertionError("should fail")
    except MBCommandError as e:
        print("unlock wrong pin ->", e)
    r = await c.unlock(VIN, "1234"); print("unlock ->", r["state"])
    await asyncio.sleep(0.3)
    assert c.cars[VIN].summary()["locked"] is False

    try:
        await c.lock("WDD000OTHER00000"); raise AssertionError("foreign VIN accepted")
    except MBCommandError as e:
        print("foreign VIN ->", e)

    # idle disconnect + automatic reconnect for a command
    await asyncio.sleep(3)
    print("connected after idle:", c.connected.is_set())
    r = await c.engine_start(VIN, "1234"); print("engine_start after idle ->", r["state"])

    print("acks seen:", sorted(set(acks)))
    assert "acknowledge_vep_updates_by_vin" in acks and "ba0100" in acks
    assert "acknowledge_apptwin_command_status_update_by_vin" in acks
    await c.stop(); await runner.cleanup()
    print("ALL OK")


if __name__ == "__main__":
    asyncio.run(main())
