"""Test configuration.

The TESTING flag selects a separate database so the suite can never touch
the real money_tracker database. The flag is set BEFORE app.py or db.py is
imported, because both of them read DB_NAME at import time.

If DB_NAME is explicitly set to the production database in the environment,
the whole suite refuses to start.

Supports both MySQL (default/local) and PostgreSQL (set DB_BACKEND=postgresql
or provide a postgresql DATABASE_URL).
"""

import os
import sys
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# --- 1. the TESTING flag --------------------------------------------------
os.environ["TESTING"] = "1"

# --- 2. refuse to run against the production database ---------------------
_PRODUCTION_NAMES = {"money_tracker", "prod", "production", "money_tracker_prod"}
_requested = (os.environ.get("DB_NAME") or "").strip().lower()
if _requested in _PRODUCTION_NAMES:
    raise RuntimeError(
        "Refusing to run the test suite against the production database "
        f"'{os.environ.get('DB_NAME')}'. Unset DB_NAME, or point it at "
        "'money_tracker_test'."
    )

TEST_DB_NAME = (os.environ.get("TEST_DB_NAME") or "money_tracker_test").strip()
if TEST_DB_NAME.lower() in _PRODUCTION_NAMES:
    raise RuntimeError(
        f"TEST_DB_NAME must not be the production database (got '{TEST_DB_NAME}')."
    )

# This wins over .env because python-dotenv never overrides an existing
# environment variable.
os.environ["DB_NAME"] = TEST_DB_NAME

import db as app_db  # noqa: E402

TEST_DB_NAME = (os.environ.get("TEST_DB_NAME") or app_db.TEST_DB_NAME).strip()


def _verify_test_target():
    """Fail before ANY cleanup if the resolved target is not the test DB.

    DATABASE_URL is authoritative over DB_NAME in db._require_env(), so it
    must be validated here too. No connection or destructive operation is
    allowed until this check passes.
    """
    config, error = app_db._require_env()
    if error:
        raise RuntimeError(f"Invalid test database configuration: {error}")
    guard_error = app_db._guard_database(config)
    if guard_error:
        raise RuntimeError(f"Refusing to run tests: {guard_error}")
    if config.get("name") != TEST_DB_NAME:
        raise RuntimeError(
            f"Refusing to run tests against database '{config.get('name')}'; "
            f"only '{TEST_DB_NAME}' is allowed."
        )
    return config


_VERIFIED_TEST_CONFIG = _verify_test_target()


def _ensure_test_database_exists():
    """Best-effort create the test DB before test modules import app.py.

    Some tests import app at module level; app.py initializes the DB at import
    time, so the test database must already exist.
    """
    config = _VERIFIED_TEST_CONFIG
    backend = config.get("backend") or "mysql"
    try:
        if backend == "postgresql":
            import psycopg
            conn = psycopg.connect(
                host=config["host"],
                port=config["port"],
                user=config["user"],
                password=config["password"],
                dbname="postgres",
                autocommit=True,
            )
        else:
            import pymysql
            conn = pymysql.connect(
                host=config["host"],
                port=config["port"],
                user=config["user"],
                password=config["password"],
                charset="utf8mb4",
                autocommit=True,
            )
    except Exception:
        return
    try:
        if backend == "postgresql":
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB_NAME,))
                exists = cur.fetchone() is not None
                if not exists:
                    cur.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
        else:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
                )
    finally:
        conn.close()


_ensure_test_database_exists()


def _server_connect():
    """Connect to the DB server without selecting the test database."""
    config = _VERIFIED_TEST_CONFIG
    backend = config.get("backend") or "mysql"
    if backend == "postgresql":
        import psycopg
        return psycopg.connect(
            host=config["host"],
            port=config["port"],
            user=config["user"],
            password=config["password"],
            dbname="postgres",
            autocommit=True,
        )
    import pymysql
    return pymysql.connect(
        host=config["host"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
        charset="utf8mb4",
        autocommit=True,
    )


@pytest.fixture(scope="session", autouse=True)
def test_database():
    """Create the test database if it does not exist yet."""
    config = _VERIFIED_TEST_CONFIG
    backend = config.get("backend") or "mysql"
    conn = _server_connect()
    try:
        if backend == "postgresql":
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB_NAME,))
                exists = cur.fetchone() is not None
                if not exists:
                    cur.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
        else:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
                )
    finally:
        conn.close()
    return TEST_DB_NAME


@pytest.fixture()
def app(test_database):
    """The Flask app, wired to the test database, with empty tables."""
    from app import app as flask_app

    flask_app.config.update(TESTING=True)
    with flask_app.app_context():
        _empty_tables()
        yield flask_app
        app_db.db.session.rollback()


def _empty_tables():
    """Wipe the TEST tables so each test starts from a known state."""
    from sqlalchemy import text

    tables = [
        "piggy_statements",
        "piggy_entries",
        "piggy_banks",
        "transactions",
        "budget_alerts",
        "monthly_budgets",
        "budgets",
        "category_deletions",
        "categories",
        "users",
    ]
    backend = getattr(app_db.db.engine.dialect, "name", "mysql")
    conn = app_db.db.engine.connect()
    try:
        if backend == "postgresql":
            existing = [t for t in tables if app_db._table_exists(t)]
            if existing:
                joined = ", ".join(f'"{t}"' for t in existing)
                conn.execute(text(f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE"))
            conn.commit()
        else:
            conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            for table in tables:
                conn.execute(text(f"DELETE FROM `{table}`"))
                conn.execute(text(f"ALTER TABLE `{table}` AUTO_INCREMENT = 1"))
            conn.commit()
    finally:
        conn.close()
    app_db.db.session.rollback()


def cat_id(name):
    """Return the id of a seeded category by name (never hard-code ids)."""
    from helpers import cat_id as _cat_id

    return _cat_id(name)


@pytest.fixture()
def client(app):
    return app.test_client()
