# Smart Energy Manager – Django Backend

AI-Powered Smart Energy Monitoring and Automation System for Educational Institutions.

## Architecture & Technology Stack
- **Communication:** HTTP REST API over Wi-Fi / Internet (React Native App → Django REST API → PostgreSQL; ESP32 → HTTP REST API → Django Backend → PostgreSQL)
- **Framework:** Python 3.10+ / Django 5.2 / Django REST Framework (`config.wsgi`)
- **Database:** PostgreSQL with `psycopg` (v3)
- **Authentication:** JWT (`djangorestframework-simplejwt`) for mobile/users; `DeviceTokenAuthentication` (`X-Device-Token` + `X-Device-ID`) for ESP32 devices
- **API Docs:** OpenAPI 3 via `drf-spectacular` (`/api/v1/schema/`, `/api/v1/docs/`, `/api/v1/redoc/`)

---

## Modular Structure

```text
backend/
├── config/                  # Core Django WSGI configuration
│   ├── settings.py          # Environment-driven settings (python-decouple)
│   ├── settings_test.py     # In-memory SQLite settings for pytest/test runs
│   ├── urls.py              # Root routing with /api/v1/ prefix
│   └── wsgi.py              # WSGI entry point (PythonAnywhere compatible)
├── apps/
│   ├── accounts/            # Users, JWT auth, email/password OTP flows, StaffProfile
│   ├── rooms/               # Rooms, occupancy states, Building/Floor hierarchy
│   ├── devices/             # ESP32 nodes, relay channels, device token auth, sync
│   ├── sensors/             # Sensors, heartbeat & telemetry ingestion
│   ├── telemetry/           # TelemetryReading & DeviceHeartbeat models
│   ├── energy/              # Energy ingestion (idempotent event_id) & analytics
│   ├── alerts/              # AI-detected anomalies & alerts
│   └── automation/          # Manual control, rules, command queue & ACK
├── tests/                   # Pytest suite
├── requirements.txt         # Project dependencies
├── .env.example             # Template environment variables
└── manage.py                # Django CLI management script
```

---

## Local Development Setup

1. **Create & activate virtual environment:**
   ```powershell
   .\venv\Scripts\Activate.ps1
   ```
2. **Copy `.env.example` to `.env` and configure secrets & PostgreSQL:**
   ```env
   DEBUG=True
   SECRET_KEY=<your-50-plus-char-secret>
   ALLOWED_HOSTS=localhost,127.0.0.1,10.0.2.2,<LAN_IP>
   DB_NAME=smart_energy_db
   DB_USER=smart_energy_user
   DB_PASSWORD=<db-password>
   DB_HOST=127.0.0.1
   DB_PORT=5432
   ```
   *(For local Wi-Fi ESP32/mobile testing, set a static IP or router DHCP reservation for your host PC and run `python manage.py runserver 0.0.0.0:8000`.)*
3. **Run checks, migrations, and tests:**
   ```powershell
   python manage.py check
   python manage.py migrate
   pytest
   ```

---

## ESP32 HTTP REST API Contract

All ESP32 requests authenticate using `X-Device-Token: <raw_token>` (or `Authorization: Device <raw_token>`) and `X-Device-ID: <hardware_id>`:
- `GET /api/v1/devices/sync/` – Reboot/reconnect state synchronization
- `POST /api/v1/sensors/ingest/heartbeat/` – Device heartbeat & online status
- `POST /api/v1/sensors/ingest/telemetry/` – Sensor telemetry ingestion
- `POST /api/v1/energy/ingest/` – Energy reading ingestion (`event_id` idempotent)
- `GET /api/v1/automation/commands/pending/` – Poll pending relay commands
- `POST /api/v1/automation/commands/acknowledge/` – Acknowledge command execution & physical relay state

Device tokens are stored hashed (`auth_token_hash`) and managed via admin-only endpoints:
- `POST /api/v1/devices/{id}/rotate-token/`
- `POST /api/v1/devices/{id}/revoke-token/`

---

## PythonAnywhere Deployment Guide

### Important PythonAnywhere Plan & Database Compatibility Notes
- **PostgreSQL Requirement:** PythonAnywhere **free (Beginner) accounts only include MySQL and SQLite**. Running this PostgreSQL-configured backend on PythonAnywhere requires either:
  1. A **paid PythonAnywhere plan with the PostgreSQL add-on**, OR
  2. An external managed PostgreSQL database (reachable from your PythonAnywhere paid account; free accounts restrict outbound connections to an allowlist).
- **Caching:** PythonAnywhere standard plans do not provide Redis. Set `USE_DB_CACHE=True` in `.env` and run `python manage.py createcachetable` (or `ALLOW_IN_MEMORY_CACHE=True` if running a single WSGI worker).

### Deployment Steps
1. **Upload / clone repository** to `/home/<username>/Smart-Energy-Manager`.
2. **Create Python 3.10+ virtualenv & install dependencies:**
   ```bash
   mkvirtualenv --python=/usr/bin/python3.10 smart-energy-env
   pip install -r /home/<username>/Smart-Energy-Manager/backend/requirements.txt
   ```
3. **Create `/home/<username>/Smart-Energy-Manager/backend/.env`** (never commit `.env`):
   ```env
   DEBUG=False
   SECRET_KEY=<strong-random-50-plus-char-secret>
   ALLOWED_HOSTS=<username>.pythonanywhere.com
   CSRF_TRUSTED_ORIGINS=https://<username>.pythonanywhere.com
   SECURE_SSL_REDIRECT=True
   SESSION_COOKIE_SECURE=True
   CSRF_COOKIE_SECURE=True

   DB_NAME=<pg-db-name>
   DB_USER=<pg-user>
   DB_PASSWORD=<pg-password>
   DB_HOST=<pg-host>
   DB_PORT=<pg-port>

   USE_REDIS_CACHE=False
   USE_DB_CACHE=True
   DB_CACHE_TABLE=django_cache_table
   ```
4. **Run database setup & static collection:**
   ```bash
   cd /home/<username>/Smart-Energy-Manager/backend
   python manage.py check --deploy
   python manage.py migrate
   python manage.py createcachetable
   python manage.py collectstatic --noinput
   ```
5. **Configure PythonAnywhere Web Tab:**
   - Source code: `/home/<username>/Smart-Energy-Manager/backend`
   - Working directory: `/home/<username>/Smart-Energy-Manager/backend`
   - Virtualenv: `/home/<username>/.virtualenvs/smart-energy-env`
   - Static files mapping: URL `/static/` → `/home/<username>/Smart-Energy-Manager/backend/staticfiles`
   - WSGI configuration file:
     ```python
     import os
     import sys
     from dotenv import load_dotenv  # or python-decouple reads .env from cwd

     path = '/home/<username>/Smart-Energy-Manager/backend'
     if path not in sys.path:
         sys.path.insert(0, path)

     os.chdir(path)
     os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'

     from django.core.wsgi import get_wsgi_application
     application = get_wsgi_application()
     ```
6. **Reload the Web App** from the PythonAnywhere dashboard and verify `https://<username>.pythonanywhere.com/api/v1/schema/`.
