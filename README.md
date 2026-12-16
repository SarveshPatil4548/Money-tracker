# MoneyWise

MoneyWise is a Flask + MySQL money tracker (Jinja2 templates + vanilla JS/CSS).

## Main stack
- Backend: Python 3 + Flask 3 (`app.py`, `wsgi.py`)
- DB: MySQL 8 + SQLAlchemy/Flask-SQLAlchemy + PyMySQL (`db.py`, `schema.sql`)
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
- `DATABASE_URL` (recommended for production/managed MySQL), or
- `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`

Important production vars:
- `APP_ENV=production`
- `FLASK_SECRET_KEY=<strong-random-secret>`
- `RUN_STARTUP_BACKUP=false` (use scheduled backups instead)
- `BACKUP_DIR=/var/lib/moneywise/backups`
- `STATEMENTS_DIR=/var/lib/moneywise/statements`

## Tests

Tests use a separate MySQL DB (`money_tracker_test` by default) and refuse production DB names.

```powershell
$env:TESTING='1'
$env:DB_HOST='localhost'; $env:DB_PORT='3306'; $env:DB_USER='root'; $env:DB_PASSWORD='<local-db-password>'
.\.venv\Scripts\python.exe -m pytest tests -v
```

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

Production backup/restore details: `deployment/oracle/README.md`.