# KrishiMitra (prototype)

A WhatsApp-first farm money tracker for agricultural input shops.
**Prototype only.** All demo data is sample data. Design: [docs/00-scope-and-design.md](docs/00-scope-and-design.md).

## Status

| Step | What | State |
|---|---|---|
| 0 | Scope and design | done |
| 1 | Docker Compose, FastAPI, PostgreSQL, Redis, migrations, health check | done |
| 2 | Shops, branches, roles, row-level security, MOCK OTP login | done |
| 3 | Farmers, shop links, consent, farms, plots, crop seasons | done |
| 4 | Shop products, sales, udhaar repayments, linked farmer expenses, manual expenses | done |
| 5–12 | see design doc §12 build order | pending |

## Run it (Windows, PowerShell)

Prerequisites: Docker Desktop (running), Python 3.12.

```powershell
# 1. Create .env with random passwords (once). .env is git-ignored.
.\.venv\Scripts\python.exe scripts\make_env.py

# 2. Start everything: postgres, redis, migrate (one-shot), api, worker
docker compose up --build
```

- Liveness: http://localhost:8000/health/live
- Readiness (DB as `km_app`, migrations at head, Redis): http://localhost:8000/health/ready
- API docs (dev only): http://localhost:8000/docs

All ports bind to `127.0.0.1`, so nothing is exposed to your local network.
Postgres is reachable from Windows on **port 5433** (`POSTGRES_HOST_PORT` in `.env`), because a
native Windows PostgreSQL may already use 5432. Inside Docker the services still use 5432.

**Start Docker Desktop yourself from the Start menu.** If it is launched from the Claude desktop
app's shell it crashes with "The file cannot be accessed by the system"
([anthropics/claude-code#100901](https://github.com/anthropics/claude-code/issues/100901)).

## Test

```powershell
docker compose run --rm api pytest
```

Tests use a separate `krishimitra_test` database and Redis DB 15. 196 tests after Step 4.

## Shop login (MOCK)

Shop login is a **mock one-time password**: the code is printed to the API log, not sent anywhere.

```powershell
# 1. register a shop (open registration in the prototype)
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/shops/register -ContentType application/json `
  -Body '{"shop_name":"Sample Seeds","owner_name":"Sample Owner","owner_login":"owner@example.test"}'
# 2. ask for a code
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/auth/otp/request -ContentType application/json `
  -Body '{"login":"owner@example.test"}'
# 3. read the code from the log
docker compose logs api | Select-String MOCK_OTP
# 4. exchange it for a session token (then send it as "Authorization: Bearer <token>")
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/auth/otp/verify -ContentType application/json `
  -Body '{"login":"owner@example.test","code":"<6 digits>"}'
```

The API refuses to start with `APP_ENV=prod` while login is mocked. Or use the Swagger UI at
http://localhost:8000/docs (click **Authorize** and paste the token).

| Endpoint | Who |
|---|---|
| `POST /api/shops/register` | anyone (prototype) |
| `POST /api/auth/otp/request`, `/verify`, `/logout` | anyone |
| `GET /api/me` | any shop user |
| `GET /api/branches` | owner: all; manager/staff: their branch |
| `POST /api/branches` | owner |
| `GET /api/staff` | owner: all; manager: their branch; staff: themselves |
| `POST /api/staff` | owner: managers/staff; manager: staff in their branch |
| `PATCH /api/staff/{id}` | owner: role/branch/active; manager: activate/deactivate their branch's staff |
| `GET /api/customers` | any shop user (with each farmer's consent flags) |
| `POST /api/customers` | any shop user (walk-in customer; never messaged on WhatsApp) |
| `GET /api/customers/{id}/seasons` | owner/manager, **only** with the farmer's `season_summary` consent |
| `GET /api/products` | any shop user |
| `POST /api/products`, `PATCH /api/products/{id}` | owner/manager |
| `GET /api/sales`, `POST /api/sales` | any shop user, for their branch (owner passes `branch_id`) |
| `POST /api/sales/{id}/reverse` | owner/manager, reason required |
| `GET /api/payments`, `POST /api/payments` | any shop user, for their branch (udhaar repayments) |
| `POST /api/payments/{id}/reverse` | owner/manager, reason required |
| `GET /api/udhaar` | owner: whole shop; manager/staff: their branch |

**Money rules:**
- **Computed by code, checked by the database.** The API calculates every total with `backend/app/money.py` (exact `Decimal`, round half up). Postgres checks it again (`amount = round(quantity × price, 2)`).
- **Nothing is ever edited or deleted.** A mistake is fixed with a reversal (a negated copy) plus a new entry.
- **Credit sales count in full.** A sale with `paid_amount = 0` is a full expense for the farmer and full udhaar for the shop.

Farmers have no HTTP API. They use WhatsApp (Step 6), which calls `backend/app/farmers.py`.

Lint (from the local venv):

```powershell
cd backend; ..\.venv\Scripts\ruff.exe check .; ..\.venv\Scripts\ruff.exe format --check .
```

## Reset the database

The Postgres init script (roles and databases) only runs when the data volume is empty.
If you change passwords in `.env`, wipe the volumes:

```powershell
docker compose down -v
```

## Database roles

| Role | Used by | Can |
|---|---|---|
| `postgres` | first-start init script only | everything (superuser) |
| `km_migrator` | `migrate` service (Alembic) | owns tables; not superuser; cannot bypass RLS |
| `km_app` | API and worker | only what migrations grant per table; `NOBYPASSRLS`; no `CREATE`, no temp tables |

Row-level security context (`app.actor`, `app.shop_id`, `app.branch_id`, `app.shop_role`,
`app.farmer_id`) is set per transaction with `set_config(..., true)` in `backend/app/db.py`,
so it cannot leak between requests through the connection pool.
