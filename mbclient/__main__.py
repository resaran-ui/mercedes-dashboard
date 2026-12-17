"""Command line test tool.

  python -m mbclient add-account --email you@example.com
  python -m mbclient login  --email you@example.com   (legacy, single account)
  python -m mbclient status
  python -m mbclient watch
  python -m mbclient lock   <VIN>
  python -m mbclient unlock <VIN>      (asks for the PIN)
  python -m mbclient start  <VIN>      (remote engine start, asks for the PIN)
  python -m mbclient stop   <VIN>
  python -m mbclient flash  <VIN>      (flash the lights)
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging

from . import MercedesClient, FileTokenStore, MBError, REGION_EUROPE, REGION_NORAM, REGION_APAC
from . import account_manager as _acct_mgr

REGIONS = {"eu": REGION_EUROPE, "na": REGION_NORAM, "ap": REGION_APAC}


async def main() -> int:
    ap = argparse.ArgumentParser(prog="mbclient")
    ap.add_argument("--store", default="tokens/account.json", help="token file (one per Mercedes account)")
    ap.add_argument("--region", choices=REGIONS, default="eu")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add-account", help="Yeni Mercedes hesabı ekle (uygulama yönetimi için)")
    p.add_argument("--email", required=True)
    p = sub.add_parser("login"); p.add_argument("--email", required=True)
    sub.add_parser("status"); sub.add_parser("watch")
    for name in ("lock", "unlock", "start", "stop", "flash"):
        sub.add_parser(name).add_argument("vin")
    a = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # ── add-account: login and save to tokens/{safe_id}.json ─────────────────
    if a.cmd == "add-account":
        account_id = _acct_mgr.safe_id(a.email)
        store_path = f"tokens/{account_id}.json"
        store = FileTokenStore(store_path)
        client = MercedesClient(store, region=REGIONS[a.region])
        try:
            await client.login(a.email, getpass.getpass(f"Mercedes me password ({a.email}): "))
            # Save email inside token file so the UI can display it
            data = store.load()
            data["email"] = a.email
            store.save(data)
            print(f"OK - token saved to {store_path}")
            print(f"Hesap ID: {account_id}")
            print(f"Aktif yapmak için: dashboard'da Hesaplar kartından seçin")
        finally:
            await client.stop()
        return 0

    client = MercedesClient(FileTokenStore(a.store), region=REGIONS[a.region])
    try:
        if a.cmd == "login":
            await client.login(a.email, getpass.getpass("Mercedes me password: "))
            print(f"OK - token saved to {a.store} (password not stored)")
            return 0

        if a.cmd == "watch":
            client.on_update = lambda s: print(json.dumps(s.summary(), ensure_ascii=False))
            await client.start()
            await asyncio.Event().wait()

        await client.start()
        await client.wait_ready(90)

        if a.cmd == "status":
            print(json.dumps([c.summary() for c in client.cars.values()], indent=2, ensure_ascii=False))
        elif a.cmd == "lock":
            print(await client.lock(a.vin))
        elif a.cmd == "unlock":
            print(await client.unlock(a.vin, getpass.getpass("Mercedes me PIN: ")))
        elif a.cmd == "start":
            print(await client.engine_start(a.vin, getpass.getpass("Mercedes me PIN: ")))
        elif a.cmd == "stop":
            print(await client.engine_stop(a.vin))
        elif a.cmd == "flash":
            print(await client.sigpos(a.vin))
        return 0
    except MBError as err:
        print(f"ERROR: {type(err).__name__}: {err}")
        return 1
    except asyncio.TimeoutError:
        print("ERROR: no data from Mercedes within 90 s")
        return 1
    finally:
        await client.stop()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
