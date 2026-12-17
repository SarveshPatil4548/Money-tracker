# MoneyWise

MoneyWise is a Flask money tracker (Jinja2 templates + vanilla JS/CSS). Local development uses MySQL; Render deployments use PostgreSQL.

## Main stack
- Backend: Python 3 + Flask 3 (`app.py`, `wsgi.py`)
- DB: MySQL 8 (local) or PostgreSQL (Render) via SQLAlchemy/Flask-SQLAlchemy (`db.py`); PyMySQL + psycopg drivers. `schema.sql` is the MySQL reference schema.
- Frontend: Jinja2 templates (`templates/`) + static JS/CSS (`static/`)
- PDF statements: ReportLab, qrcode, Pillow, PyMuPDF
- Tests: pytest (`tests/`)

The `src/` folder is a legacy Node/Express prototype and is not the deployed app.

## Local development

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# edit .env with local MySQL settings
python app.py
```

Open http://localhost:5000

## Environment variables

See `.env.example`. Supported DB config:
- `DATABASE_URL` (managed/production): the URL scheme selects the backend when `DB_BACKEND` is unset — `mysql://`/`mysql+pymysql://` for MySQL, `postgres://`/`postgresql://`/`postgresql+psycopg://` for PostgreSQL. Render supplies a `postgres://` URL; the app normalizes it.
- `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` (local/dev; MySQL by default, or PostgreSQL with `DB_BACKEND=postgresql`).
- `DB_BACKEND` is optional and only overrides the scheme-derived backend. No SQLite/other fallback exists.

Important production vars:
- `APP_ENV=production`
- `FLASK_SECRET_KEY=<strong-random-secret>`
- `RUN_STARTUP_BACKUP=false` (use scheduled backups instead)
- `BACKUP_DIR=/var/lib/moneywise/backups`
- `STATEMENTS_DIR=/var/lib/moneywise/statements`

## Tests

Tests use a separate DB (`money_tracker_test` by default) and refuse any target other than that designated test database, including when `DATABASE_URL` is set. MySQL is the default; set `DB_BACKEND=postgresql` (with local PostgreSQL `DB_*` values or a `postgresql://.../money_tracker_test` URL) to run the same suite on PostgreSQL.

```powershell
$env:TESTING='1'
$env:DB_HOST='localhost'; $env:DB_PORT='3306'; $env:DB_USER='root'; $env:DB_PASSWORD='<local-db-password>'
.\.venv\Scripts\python.exe -m pytest tests -v
```

## Production (Render Free Web Service + Render Free PostgreSQL)

Render PostgreSQL is the deployment database; local MySQL remains supported. Full setup: `deployment/render/README.md`.

- Build command: `python -m pip install -r requirements.txt`
- Start command: `gunicorn wsgi:app --bind 0.0.0.0:$PORT`
- Required env: `FLASK_SECRET_KEY`, `DATABASE_URL` (Render PostgreSQL URL), `APP_ENV=production`
- Health check path: `/healthz` (liveness) or `/health` / `/readyz` (database reachability)
- Startup creates only missing tables and applies idempotent upgrades; it never drops tables or deletes rows. Set `RUN_STARTUP_BACKUP=false` on Render.

## Production (Oracle Cloud)

Use Gunicorn + Nginx behind HTTPS. Do not use `flask run`/debug server in production.

- WSGI entry point: `wsgi:app`
- Gunicorn config: `deployment/oracle/gunicorn.conf.py`
- systemd template: `deployment/oracle/moneywise.service`
- Nginx template: `deployment/oracle/nginx-moneywise.conf`
- Full guide: `deployment/oracle/README.md`

## Backups

Manual backup:
```powershell
python scripts\backup.py
```

Restore (test target first):
```powershell
python scripts\restore.py backups\<file>.sql --target money_tracker_test --dry-run
python scripts\restore.py backups\<file>.sql --target money_tracker_test
```

The backup/restore tools support both backends: MySQL uses `mysqldump`/`mysql`; PostgreSQL uses `pg_dump`/`psql`, with passwords supplied only via `MYSQL_PWD`/`PGPASSWORD`. Production backup/restore details: `deployment/oracle/README.md` (MySQL) and `deployment/render/README.md` (PostgreSQL).