# Render deployment (Free Web Service + Free PostgreSQL)

Render PostgreSQL is the deployment database for this app. Local MySQL development remains fully supported; no existing local/MySQL workflow was removed. This guide uses only free Render services.

## 1. Services

1. Create a **Free PostgreSQL** database in Render.
2. Create a **Free Web Service** from this repository (Python runtime).
3. Point the web service's `DATABASE_URL` at the Render PostgreSQL database (Render provides the value; do not invent or commit credentials).

No paid plans or additional infrastructure are required.

## 2. Build and start commands

- **Build:** `python -m pip install -r requirements.txt`
- **Start:** `gunicorn wsgi:app --bind 0.0.0.0:$PORT`

`wsgi.py` exposes `app` (and `application` for Gunicorn conventions). Do not use the Flask development server in production.

## 3. Environment variables

Required:

| Variable | Purpose |
| --- | --- |
| `FLASK_SECRET_KEY` | Session signing key. Must be long/random and set in Render's environment, never committed. Production startup refuses missing/weak values. |
| `DATABASE_URL` | Render PostgreSQL URL. `postgres://` and `postgresql+psycopg://` are both normalized to the psycopg v3 driver. The URL scheme selects the backend. |
| `APP_ENV=production` | Enables production cookie hardening and disables startup backup by default. |

Optional (only if needed):

| Variable | Purpose |
| --- | --- |
| `RUN_STARTUP_BACKUP=false` | Explicitly disables the startup dump. Recommended on Render, where `pg_dump` may not be installed. |
| `DB_SSLMODE` | Only if the PostgreSQL URL does not already carry `sslmode` and your provider requires it (for example `require`). |
| `STATEMENTS_DIR` | Path for generated PDF statements; defaults to `statements/` beside `app.py`. |
| `LOG_LEVEL`, `MAX_CONTENT_LENGTH` | Logging verbosity and upload size limit; defaults are in `app.py`. |

Do not set `DB_BACKEND` on Render unless you intentionally want to override the backend implied by `DATABASE_URL`. Leaving it unset lets the PostgreSQL URL select PostgreSQL.

## 4. Health checks

Configure the Render health check path as:

- `/healthz` — liveness (process is serving HTTP, no DB call), or
- `/health` / `/readyz` — readiness (returns 200 only when the database is reachable; 503 otherwise).

## 5. Schema initialization

On first start, the app connects, creates only missing tables from the SQLAlchemy models, and applies idempotent, dialect-aware upgrades. It never drops tables, truncates data, or resets existing rows. Money columns are `NUMERIC(12,2)` and remain `Decimal` values. No manual schema step is required for an empty Render PostgreSQL database.

## 6. Backups on Render

- `scripts/backup.py` uses `pg_dump` and `scripts/restore.py` uses `psql` when the backend is PostgreSQL. Passwords are supplied via `PGPASSWORD`, never on the command line.
- `sslmode` from `DATABASE_URL` (or `DB_SSLMODE`) is forwarded to the PostgreSQL client tools.
- `/export/backup.sql` returns a plain SQL dump; on Render it requires the PostgreSQL client tools to be available. Leave `RUN_STARTUP_BACKUP=false` if they are not installed.
- Restore refuses production-target names unless `--force` is given, and `--dry-run` performs no writes.

## 7. Data migration

This repository does **not** perform an automatic MySQL-to-PostgreSQL data migration. Keep a verified MySQL dump as the rollback source, then move data with an explicit, reviewed, manual procedure. Never point the app at a target database that has not been verified first.

## 8. Local development

Local MySQL remains the default: copy `.env.example` to `.env`, set the local `DB_*` values, and run `python app.py`. Running the same tests against PostgreSQL requires a designated local PostgreSQL test database named `money_tracker_test`; the suite refuses any other target.
