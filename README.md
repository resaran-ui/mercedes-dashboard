# Mercedes Dashboard

A self-hosted Progressive Web App (PWA) dashboard for Mercedes-Benz vehicles, built on top of the [mbapi2020](https://github.com/ReneNulschDE/mbapi2020) Home Assistant integration. Runs as a Docker container and connects to your car through Home Assistant.

> **Disclaimer:** Uses an unofficial Mercedes me API. Mercedes may change or block it at any time. Use at your own risk. A dedicated Mercedes account (separate from your personal one) is recommended.

---

## Features

- **Real-time status** — ignition, lock state, doors, windows, engine, fuel, mileage, tire pressure
- **Remote commands** — lock/unlock, engine start/stop, flash lights, horn, sunroof, windows
- **Command verification** — push notification confirms whether the command actually took effect (not just that it was accepted)
- **Auto-lock** — automatically locks the car after you exit; triggered by ignition-off and/or door open/close events
- **Custom automations** — time-based, edge-triggered, and condition-based rules (e.g. "lock if doors open > 60 s")
- **Push notifications** — web push (VAPID) for alerts and automation results
- **PWA** — installable on Android/iOS, works offline for last-known state

---

## Architecture

```
Mercedes Cloud
      │  WebSocket / REST (mbapi2020)
      ▼
Home Assistant  ──── Long-lived token ────▶  FastAPI backend (api.py)
                                                     │
                                              SSE /events
                                                     │
                                             Browser / PWA (index.html)
```

- **`mbclient/`** — standalone Mercedes me client extracted from mbapi2020 (OAuth, WebSocket, protobuf)
- **`mbclient/api.py`** — FastAPI backend; serves the dashboard, proxies commands to HA
- **`mbclient/ha_client.py`** — reads car state from Home Assistant REST + WebSocket
- **`mbclient/static/index.html`** — single-file PWA dashboard

---

## Requirements

- **Home Assistant** with [mbapi2020](https://github.com/ReneNulschDE/mbapi2020) integration configured
- **Docker** (or Docker Compose) on the host machine
- Mercedes me account with the vehicle added

---

## Installation

### 1. Clone

```bash
git clone https://github.com/your-username/mercedes-dashboard.git
cd mercedes-dashboard
```

### 2. Configure

Copy the example env file and fill in your values:

```bash
cp .env.example .env
```

| Variable | Description |
|---|---|
| `DASH_USER` | Dashboard login username |
| `DASH_PASS_HASH` | SHA-256 hex hash of your dashboard password |
| `HA_URL` | Home Assistant URL (e.g. `https://homeassistant.local:8123`) |
| `HA_VIN` | Your vehicle's 17-character VIN |
| `HA_PREFIX` | 8-char entity prefix used by mbapi2020 in HA |
| `HA_TOKEN` | HA Long-Lived Access Token |
| `VAPID_CONTACT` | Email for push notification VAPID claims |

**Generate password hash:**
```bash
python -c "import hashlib; print(hashlib.sha256(b'yourpassword').hexdigest())"
```

**Find your HA prefix:**  
In HA → Developer Tools → States, search for your car. Entity names look like `sensor.ab12cd34_ignition_state` — the prefix is `ab12cd34`.

### 3. Build and run

```bash
docker compose up -d --build
```

The dashboard will be available at `http://localhost:8000`.

---

## Mercedes account login

The dashboard reads car state from Home Assistant (which handles the Mercedes connection). You do **not** need to log in to Mercedes from the dashboard itself.

If you want to use the standalone `mbclient` CLI (without HA):

```bash
# Inside the container or with Python 3.11+
docker run --rm -it -v $PWD/tokens:/app/tokens mercedes-dashboard python -m mbclient login --email your@email.com
```

The password is never stored — only the refresh token is kept in `tokens/`.

---

## Push notifications

1. Open the dashboard in your browser
2. Go to **Settings → Push Notifications** and click **Subscribe**
3. Grant notification permission when prompted
4. Test with the **Send test notification** button

Push notifications use VAPID keys stored in `tokens/vapid_keys.json` (auto-generated on first run).

---

## Auto-lock

Enable in **Settings → Auto-lock**. When enabled:

1. **Ignition-off trigger** — when HA detects the ignition switching off, the system waits for a door open/close event confirming you have exited, then locks after the configured delay
2. **Door trigger** (backup) — if HA misses the ignition event, door open→close while parked also starts the lock sequence
3. **HA delay tolerance** — waits up to 5 minutes for HA sensors to confirm parked state before locking (Mercedes → HA can lag several minutes)
4. **Verification** — after sending the lock command, checks that the car actually locked; retries once if not

The auto-lock cancels if the ignition goes back to `on` (car started again).

---

## Custom automations

Reachable from **Settings → Custom automations**. Each rule has:

- **Trigger** — a sensor condition (e.g. doors unlocked, engine running, fuel below 20%)
- **Mode** — `static` (fires while condition is true) or `edge` (fires once when condition becomes true)
- **Duration** — condition must hold for this many seconds before firing
- **Actions** — `lock`, `notify`, or both
- **Schedule** — optional time window and day-of-week restriction

---

## QNAP deployment

If you run on a QNAP NAS with Container Station:

```bash
# Set your QNAP host/user in .env or environment, then:
QNAP_HOST=192.168.1.x QNAP_USER=admin python deploy_qnap.py
```

This copies the project over SSH and rebuilds the container in place.

---

## Security notes

- **Password and PIN are never stored or logged.** The dashboard password is a SHA-256 hash. The Mercedes PIN is entered per-command and never persisted.
- **Token files** (`tokens/`) are excluded from git. Mount them as a Docker volume.
- **Session cookie** is `httponly`, `samesite=lax`, 90-day expiry.
- If you expose the dashboard to the internet, use HTTPS (e.g. via Cloudflare Tunnel or a reverse proxy).

---

## Base library

The `mbclient/` package is a standalone extraction of the Mercedes me client from [mbapi2020](https://github.com/ReneNulschDE/mbapi2020) (MIT license). See [`LICENSE-mbapi2020`](LICENSE-mbapi2020) for the original license.

```
mbclient/oauth.py        OAuth2 / PKCE login, token refresh
mbclient/client.py       WebSocket connection, protobuf, commands
mbclient/ha_client.py    Home Assistant adapter (reads state from HA)
mbclient/state.py        Car state aggregation, summary()
mbclient/token_store.py  Token persistence (file, optionally encrypted)
mbclient/proto/          Protobuf definitions (from mbapi2020)
```

CLI usage:
```bash
python -m mbclient login --email your@email.com
python -m mbclient status
python -m mbclient watch
python -m mbclient lock   <VIN>
python -m mbclient unlock <VIN>   # prompts for PIN
python -m mbclient start  <VIN>   # prompts for PIN
python -m mbclient stop   <VIN>
python -m mbclient flash  <VIN>
```

---

## Rate limits

Mercedes enforces rate limits on the cloud API. The client backs off automatically (up to 1 hour) on HTTP 429. Do not add polling loops or retry commands in rapid succession.

---

## License

MIT — see [LICENSE](LICENSE) if present, otherwise the project is provided as-is.  
mbapi2020 components: MIT — see [LICENSE-mbapi2020](LICENSE-mbapi2020).
