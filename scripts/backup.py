"""Create timestamped database backups for Money Tracker.

Supports the existing MySQL local-dev workflow (mysqldump) and PostgreSQL
(pg_dump) for Render deployment.

Usage:
    python scripts/backup.py                 # back up configured DB from env/.env
    python scripts/backup.py --db money_tracker_test
    python scripts/backup.py --keep 30

Passwords are read only from env/.env and are never printed and never passed on
command-line arguments.
"""

import argparse
import glob
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BASE_DIR / ".env", override=False)

DEFAULT_BACKUP_DIR = Path(os.getenv("BACKUP_DIR", str(BASE_DIR / "backups")))
KEEP_LAST = int(os.getenv("BACKUP_KEEP", "14"))

#: Common locations for MySQL/PostgreSQL client tools.
_TOOL_DIRS = [
    r"C:\Program Files\MySQL\MySQL Server 8.0\bin",
    r"C:\Program Files\MySQL\MySQL Server 8.4\bin",
    r"C:\Program Files\MySQL\MySQL Server 8.0",
    r"C:\Program Files\PostgreSQL\17\bin",
    r"C:\Program Files\PostgreSQL\16\bin",
    r"C:\Program Files\PostgreSQL\15\bin",
    r"C:\Program Files\PostgreSQL\19\bin",
    "/usr/local/mysql/bin",
    "/usr/bin",
    "/usr/local/bin",
    "/opt/homebrew/bin",
]


def _normalize_backend(value):
    raw = (value or "").strip().lower()
    if raw in ("", "mysql"):
        return "mysql"
    if raw in ("postgres", "postgresql", "psql", "pg"):
        return "postgresql"
    return raw


def find_tool(name):
    """Locate a database client executable."""
    exe = f"{name}.exe" if os.name == "nt" else name

    from shutil import which
    found = which(exe) or which(name)
    if found:
        return found

    for directory in _TOOL_DIRS:
        candidate = Path(directory) / exe
        if candidate.exists():
            return str(candidate)

    for pattern in (
        r"C:\Program Files\MySQL\MySQL Server *\bin",
        r"C:\Program Files\PostgreSQL\*\bin",
        "/usr/local/mysql*/bin",
    ):
        for directory in glob.glob(pattern):
            candidate = Path(directory) / exe
            if candidate.exists():
                return str(candidate)
    return None


def _mask_credentials(message, config=None):
    """Remove credentials (plain and URL-encoded) from any tool error text."""
    text = str(message)
    config = config or {}
    password = config.get("password") or ""
    if password:
        for form in (password, quote(password), quote_plus(password), unquote(password)):
            if form:
                text = text.replace(form, "***")
    return re.sub(r"(://[^:/@\s]+:)[^@\s]+@", r"\1***@", text)


def read_config():
    """Connection settings from environment (.env loaded at import).

    Supports DATABASE_URL (mysql/postgresql) or DB_* variables. Credentials in
    a URL are percent-decoded because they are passed to libpq/libmysql via
    environment variables. sslmode is taken from the URL query first, then
    DB_SSLMODE.
    """
    url = (os.getenv("DATABASE_URL") or "").strip()
    if url:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        if scheme in ("postgres", "postgresql", "postgresql+psycopg", "postgresql+psycopg2"):
            backend = "postgresql"
        elif scheme in ("mysql", "mysql+pymysql"):
            backend = "mysql"
        else:
            backend = _normalize_backend(os.getenv("DB_BACKEND") or "mysql")
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        name = (
            unquote((parsed.path or "").lstrip("/"))
            or os.getenv("DB_NAME", "money_tracker")
        )
        default_port = "5432" if backend == "postgresql" else "3306"
        sslmode = query.get("sslmode") or (os.getenv("DB_SSLMODE") or "").strip()
        return {
            "backend": backend,
            "host": unquote(parsed.hostname or os.getenv("DB_HOST", "127.0.0.1")),
            "port": str(parsed.port or os.getenv("DB_PORT", default_port)),
            "user": unquote(parsed.username or os.getenv("DB_USER", "postgres" if backend == "postgresql" else "root")),
            "password": unquote(parsed.password) if parsed.password else (os.getenv("DB_PASSWORD") or ""),
            "name": name,
            "sslmode": sslmode,
        }

    backend = _normalize_backend(os.getenv("DB_BACKEND") or "mysql")
    default_port = "5432" if backend == "postgresql" else "3306"
    default_user = "postgres" if backend == "postgresql" else "root"
    return {
        "backend": backend,
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": os.getenv("DB_PORT", default_port),
        "user": os.getenv("DB_USER", default_user),
        "password": os.getenv("DB_PASSWORD") or "",
        "name": os.getenv("DB_NAME", "money_tracker"),
        "sslmode": (os.getenv("DB_SSLMODE") or "").strip(),
    }


def dump_to_bytes(db_name=None, config=None):
    """Run a database dump and return it as bytes.

    MySQL: uses mysqldump with MYSQL_PWD env.
    PostgreSQL: uses pg_dump with PGPASSWORD env.
    Passwords never appear in command-line arguments.
    """
    config = config or read_config()
    db_name = db_name or config["name"]
    backend = config.get("backend") or "mysql"
    tool_name = "pg_dump" if backend == "postgresql" else "mysqldump"
    tool = find_tool(tool_name)
    if not tool:
        hint = (
            "Install PostgreSQL client tools (pg_dump) and add them to PATH."
            if backend == "postgresql"
            else "Install the MySQL Server client tools or add them to PATH."
        )
        raise RuntimeError(f"{tool_name} was not found. {hint}")

    if backend == "postgresql":
        cmd = [
            tool,
            f"--host={config['host']}",
            f"--port={config['port']}",
            f"--username={config['user']}",
            "--format=plain",
            "--no-owner",
            "--no-privileges",
            "--dbname=" + db_name,
        ]
        env = dict(os.environ)
        env["PGPASSWORD"] = config.get("password") or ""
        if config.get("sslmode"):
            env["PGSSLMODE"] = config["sslmode"]
    else:
        cmd = [
            tool,
            f"--host={config['host']}",
            f"--port={config['port']}",
            f"--user={config['user']}",
            "--single-transaction",
            "--quick",
            "--routines",
            "--triggers",
            "--events",
            "--set-gtid-purged=OFF",
            "--default-character-set=utf8mb4",
            "--databases",
            db_name,
        ]
        env = dict(os.environ)
        env["MYSQL_PWD"] = config.get("password") or ""

    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        message = _mask_credentials(
            result.stderr.decode("utf-8", "replace").strip(), config
        )
        raise RuntimeError(f"{tool_name} failed: {message}")
    if not result.stdout.strip():
        raise RuntimeError(f"{tool_name} produced an empty dump.")
    return result.stdout


def prune_old_backups(keep=KEEP_LAST, backup_dir=DEFAULT_BACKUP_DIR):
    """Keep only the newest `keep` dumps. Returns the removed paths."""
    backup_dir = Path(backup_dir)
    dumps = sorted(
        backup_dir.glob("*.sql"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = []
    for old in dumps[keep:]:
        old.unlink()
        removed.append(old)
    return removed


def backup_database(db_name=None, keep=KEEP_LAST, backup_dir=DEFAULT_BACKUP_DIR):
    """Write a timestamped .sql dump into backup_dir and prune old ones."""
    from datetime import datetime

    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)

    config = read_config()
    db_name = db_name or config["name"]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = backup_dir / f"{db_name}_{stamp}.sql"

    data = dump_to_bytes(db_name=db_name, config=config)
    target.write_bytes(data)
    removed = prune_old_backups(keep=keep, backup_dir=backup_dir)
    return target, removed


def main():
    parser = argparse.ArgumentParser(description="Back up the Money Tracker database.")
    parser.add_argument("--db", default=None, help="database name (default: DB_NAME)")
    parser.add_argument("--keep", type=int, default=KEEP_LAST, help="how many dumps to keep")
    parser.add_argument("--dir", default=str(DEFAULT_BACKUP_DIR), help="backup directory")
    args = parser.parse_args()

    try:
        target, removed = backup_database(
            db_name=args.db, keep=args.keep, backup_dir=args.dir
        )
    except Exception as exc:
        print(f"BACKUP FAILED: {_mask_credentials(exc, read_config())}")
        return 1

    size_kb = target.stat().st_size / 1024
    print(f"Backup written: {target} ({size_kb:.1f} KB)")
    for old in removed:
        print(f"  removed old backup: {old.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
