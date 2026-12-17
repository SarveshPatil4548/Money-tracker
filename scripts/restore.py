"""Restore a database backup into a MySQL or PostgreSQL database.

Usage:
    python scripts/restore.py backups/money_tracker_20261022_003000.sql --target money_tracker_test
    python scripts/restore.py <file> --target money_tracker --force     # dangerous
    python scripts/restore.py <file> --target money_tracker_test --dry-run

Safety rules:
  * The production database ('money_tracker') is refused unless --force is
    given, because restoring a dump can replace data.
  * --dry-run shows what would happen without touching anything.
  * Passwords are read only from env/.env and are never printed.

MySQL dumps created with '--databases' may contain CREATE DATABASE/USE
statements. Those are rewritten to point at the target database.
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BASE_DIR / ".env")

from backup import find_tool, read_config, _mask_credentials  # noqa: E402
from db import PRODUCTION_DB_NAME  # noqa: E402

#: Names that must never be restored over without --force.
_PRODUCTION_TARGETS = {PRODUCTION_DB_NAME, "prod", "production", "money_tracker_prod"}


def _rewrite_target(sql_text, target_db):
    """Point MySQL dump CREATE DATABASE / USE statements at the target."""
    text = re.sub(
        r"CREATE DATABASE /\*!\d+ IF NOT EXISTS\*/ `[^`]+`",
        f"CREATE DATABASE /*!32312 IF NOT EXISTS*/ `{target_db}`",
        sql_text,
    )
    text = re.sub(
        r"^USE `[^`]+`;$",
        f"USE `{target_db}`;",
        text,
        flags=re.MULTILINE,
    )
    return text


def summarise(sql_text):
    """(tables, transaction rows) mentioned in a dump."""
    tables = set(re.findall(r"CREATE TABLE `([^`]+)`", sql_text))
    tables.update(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?public\.([A-Za-z_][A-Za-z0-9_]*)", sql_text))
    tables.update(re.findall(r'CREATE TABLE (?:IF NOT EXISTS )?"?([A-Za-z_][A-Za-z0-9_]*)"? \(', sql_text))
    rows = 0
    for match in re.finditer(r"INSERT INTO `transactions` VALUES (.+?);\n", sql_text, re.S):
        rows += match.group(1).count("),(") + 1
    for match in re.finditer(r'INSERT INTO (?:public\.)?"?transactions"? .*?VALUES (.+?);', sql_text, re.S):
        rows += match.group(1).count("),(") + 1
    tables = {t for t in tables if t and not t.lower().startswith('pg_')}
    return sorted(tables), rows


def _run(cmd, env, input_bytes=None):
    return subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
    )


def main():
    parser = argparse.ArgumentParser(description="Restore a database backup.")
    parser.add_argument("backup", help="path to the .sql dump")
    parser.add_argument("--target", required=True, help="database to restore into")
    parser.add_argument(
        "--force",
        action="store_true",
        help=f"required to restore over the production database '{PRODUCTION_DB_NAME}'",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would happen, change nothing",
    )
    args = parser.parse_args()

    dump_path = Path(args.backup)
    if not dump_path.exists():
        print(f"ERROR: backup file not found: {dump_path}")
        return 1

    target = args.target
    if target in _PRODUCTION_TARGETS and not args.force:
        print(
            f"REFUSED: restoring over the production database '{target}' "
            f"replaces its tables and loses anything saved since the backup.\n"
            f"         Restore into a copy instead, or pass --force if you are sure."
        )
        return 1

    sql_text = dump_path.read_text(encoding="utf-8", errors="replace")
    tables, txn_rows = summarise(sql_text)
    config = read_config()
    backend = (config.get("backend") or "mysql").lower()

    print(f"Backup file : {dump_path}")
    print(f"Target      : {target}")
    print(f"Backend     : {backend}")
    print(f"Tables      : {', '.join(tables) or '(none found)'}")
    print(f"Transaction rows in dump : {txn_rows}")

    if args.dry_run:
        print("\nDRY RUN - nothing was changed.")
        return 0

    env = dict(os.environ)
    if backend == "postgresql":
        psql = find_tool("psql")
        if not psql:
            print("ERROR: the psql client was not found on this machine.")
            return 1
        env["PGPASSWORD"] = config.get("password") or ""
        if config.get("sslmode"):
            env["PGSSLMODE"] = config["sslmode"]
        result = _run([
            psql,
            f"--host={config['host']}",
            f"--port={config['port']}",
            f"--username={config['user']}",
            "--dbname=" + target,
            "--set", "ON_ERROR_STOP=1",
            "--file", str(dump_path),
        ], env)
    else:
        mysql = find_tool("mysql")
        if not mysql:
            print("ERROR: the mysql client was not found on this machine.")
            return 1
        env["MYSQL_PWD"] = config.get("password") or ""
        payload = _rewrite_target(sql_text, target)
        result = _run([
            mysql,
            f"--host={config['host']}",
            f"--port={config['port']}",
            f"--user={config['user']}",
            "--default-character-set=utf8mb4",
        ], env, input_bytes=payload.encode("utf-8", errors="replace"))

    if result.returncode != 0:
        message = _mask_credentials(
            result.stderr.decode("utf-8", "replace").strip(), config
        )
        print(f"RESTORE FAILED: {message}")
        return 1

    print(f"\nRestored into '{target}'.")
    print("Row counts after restore:")
    for table in tables:
        if backend == "postgresql":
            check = _run([
                psql,
                f"--host={config['host']}",
                f"--port={config['port']}",
                f"--username={config['user']}",
                "--dbname=" + target,
                "-t", "-A",
                "-c", f'SELECT COUNT(*) FROM \"{table}\";',
            ], env)
        else:
            check = _run([
                mysql,
                f"--host={config['host']}",
                f"--port={config['port']}",
                f"--user={config['user']}",
                "--batch",
                "--skip-column-names",
                "-e",
                f"SELECT COUNT(*) FROM {target}.{table};",
            ], env)
        if check.returncode == 0:
            print(f"  {table:24} {check.stdout.decode('utf-8', 'replace').strip()}")
    return 0
