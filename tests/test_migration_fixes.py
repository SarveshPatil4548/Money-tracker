"""Targeted regression tests for the dual-backend migration fixes.

These tests do not connect to a database unless the surrounding suite is
already running against a designated local test database. URL parsing,
guards, SQL selection and client command construction are pure functions.
"""

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

BASE_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BASE_DIR / "scripts"
for _path in (str(BASE_DIR), str(SCRIPTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import backup as backup_tool
import conftest
import db as app_db
import restore as restore_tool


@pytest.fixture()
def clean_active_config():
    """Restore the process-wide active config after each backend test."""
    saved = dict(app_db._ACTIVE_CONFIG)
    app_db._clear_active_config()
    yield
    app_db._clear_active_config()
    app_db._ACTIVE_CONFIG.update(saved)


# ---------------------------------------------------------------------------
# URL normalization / backend detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected_url,expected_backend",
    [
        ("postgres://u@h/d", "postgresql+psycopg://u@h/d", "postgresql"),
        ("postgresql://u@h/d", "postgresql+psycopg://u@h/d", "postgresql"),
        ("postgresql+psycopg://u@h/d", "postgresql+psycopg://u@h/d", "postgresql"),
        ("mysql://u@h/d", "mysql+pymysql://u@h/d", "mysql"),
        ("mysql+pymysql://u@h/d", "mysql+pymysql://u@h/d", "mysql"),
    ],
)
def test_url_normalization(raw, expected_url, expected_backend):
    normalized, backend = app_db._normalize_database_url(raw)
    assert normalized == expected_url
    assert backend == expected_backend


def test_postgres_url_query_is_preserved(monkeypatch):
    monkeypatch.delenv("DB_SSLMODE", raising=False)
    normalized, backend = app_db._normalize_database_url(
        "postgres://u@h/money_tracker_test?sslmode=require"
    )
    assert backend == "postgresql"
    assert "sslmode=require" in normalized


def test_active_backend_infers_postgres_from_url_only(monkeypatch, clean_active_config):
    monkeypatch.setenv("DATABASE_URL", "postgres://u@h/money_tracker_test")
    monkeypatch.delenv("DB_BACKEND", raising=False)
    assert app_db.active_backend() == "postgresql"
    assert app_db.is_postgres() is True
    assert app_db.is_mysql() is False


def test_explicit_mysql_backend_still_wins(monkeypatch, clean_active_config):
    monkeypatch.setenv("DATABASE_URL", "postgres://u@h/money_tracker_test")
    monkeypatch.setenv("DB_BACKEND", "mysql")
    assert app_db.active_backend() == "mysql"


def test_active_config_is_published_before_schema_operations(monkeypatch, clean_active_config):
    """init_db must know the backend before create/upgrade/query decisions."""
    calls = []

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, *_args, **_kwargs):
            return None

    class FakeEngine:
        def connect(self):
            return FakeConn()

        def dispose(self):
            pass

    fake_db = SimpleNamespace(
        engine=FakeEngine(),
        init_app=lambda _app: None,
        session=SimpleNamespace(execute=lambda *_a, **_k: None, rollback=lambda: None),
        metadata=SimpleNamespace(tables={}),
    )
    monkeypatch.setattr(app_db, "db", fake_db)
    monkeypatch.setenv("DATABASE_URL", "postgres://u@h/money_tracker_test")
    monkeypatch.delenv("DB_BACKEND", raising=False)
    monkeypatch.setattr(
        app_db,
        "_create_missing_tables",
        lambda: calls.append(("create", app_db.active_backend())) or [],
    )
    monkeypatch.setattr(
        app_db,
        "_ensure_schema",
        lambda: calls.append(("schema", app_db.active_backend())) or [],
    )
    monkeypatch.setattr(app_db, "_seed_categories", lambda: 0)

    app_db.init_db(Flask("backend-detection"))

    assert calls == [("create", "postgresql"), ("schema", "postgresql")]


# ---------------------------------------------------------------------------
# Test-database safety
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url,allowed",
    [
        ("postgresql://u@h/money_tracker_test", True),
        ("postgresql://u@h/render_prod_db", False),
        ("mysql://u@h/money_tracker_test", True),
        ("mysql://u@h/wrong_database", False),
        ("postgresql://u@h/money_tracker", False),
        ("mysql://u@h/prod", False),
    ],
)
def test_guard_validates_database_url_target(monkeypatch, url, allowed):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("TEST_DB_NAME", "money_tracker_test")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("DB_BACKEND", raising=False)
    config, error = app_db._require_env()
    assert config is not None, error
    guard = app_db._guard_database(config)
    if allowed:
        assert guard is None
    else:
        assert guard is not None
        assert "Only the designated test database" in guard


def test_conftest_verify_accepts_pg_test_url(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("TEST_DB_NAME", "money_tracker_test")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@h/money_tracker_test")
    monkeypatch.delenv("DB_BACKEND", raising=False)
    config = conftest._verify_test_target()
    assert config["backend"] == "postgresql"
    assert config["name"] == "money_tracker_test"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u@h/render_prod_db",
        "mysql://u@h/production",
    ],
)
def test_conftest_verify_rejects_wrong_url(monkeypatch, url):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("TEST_DB_NAME", "money_tracker_test")
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(RuntimeError, match="Refusing"):
        conftest._verify_test_target()


def test_production_names_are_refused_under_testing(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("TEST_DB_NAME", "money_tracker_test")
    for name in ("money_tracker", "prod", "production", "money_tracker_prod"):
        assert app_db._guard_database({"name": name}) is not None
    assert app_db._guard_database({"name": "money_tracker_test"}) is None


def test_missing_or_invalid_test_configuration_is_rejected(monkeypatch):
    for var in (
        "DATABASE_URL", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD",
        "DB_NAME", "DB_BACKEND",
    ):
        monkeypatch.delenv(var, raising=False)
    config, error = app_db._require_env()
    assert config is None
    assert "DB_HOST" in error

    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    config, error = app_db._require_env()
    assert config is None
    assert "supported scheme" in error

    monkeypatch.setenv("DATABASE_URL", "postgresql://u@h/bad/name")
    config, error = app_db._require_env()
    assert config is None
    assert "invalid database name" in error


# ---------------------------------------------------------------------------
# Dialect-specific queries and upgrades
# ---------------------------------------------------------------------------

def _fake_monthly_result():
    return SimpleNamespace(
        all=lambda: [
            SimpleNamespace(ym="2026-01", type="expense", total=Decimal("12.34"))
        ]
    )


@pytest.mark.parametrize(
    "backend,function_name",
    [("postgresql", "to_char"), ("mysql", "date_format")],
)
def test_monthly_series_uses_dialect_function(monkeypatch, backend, function_name):
    captured = {}

    class FakeSession:
        def execute(self, stmt, *_args, **_kwargs):
            captured["stmt"] = str(stmt)
            return _fake_monthly_result()

    monkeypatch.setattr(app_db, "active_backend", lambda: backend)
    monkeypatch.setattr(app_db.db, "session", FakeSession())

    rows = app_db.monthly_series("2026-01-01")

    assert function_name in captured["stmt"].lower()
    assert rows == [{"ym": "2026-01", "type": "expense", "total": 12.34}]


@pytest.mark.parametrize(
    "backend,constraint_names,expected",
    [
        (
            "postgresql",
            {"uq_budgets_category"},
            'ALTER TABLE budgets DROP CONSTRAINT IF EXISTS "uq_budgets_category"',
        ),
        (
            "postgresql",
            set(),
            'DROP INDEX IF EXISTS "uq_budgets_category"',
        ),
        (
            "mysql",
            {"uq_budgets_category"},
            "ALTER TABLE budgets DROP INDEX uq_budgets_category",
        ),
    ],
)
def test_legacy_unique_index_drop_sql(backend, constraint_names, expected):
    assert (
        app_db._drop_unique_index_sql(
            "budgets", "uq_budgets_category", backend, constraint_names
        )
        == expected
    )


# ---------------------------------------------------------------------------
# Backup / restore credential handling
# ---------------------------------------------------------------------------

def _capture_run(monkeypatch, result):
    seen = {}

    class FakeResult:
        returncode = result[0]
        stdout = result[1]
        stderr = result[2]

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env", {})
        return FakeResult()

    monkeypatch.setattr(backup_tool.subprocess, "run", fake_run)
    monkeypatch.setattr(backup_tool, "find_tool", lambda name: f"/fake/{name}")
    return seen


def test_pg_backup_decodes_credentials_and_reads_url_sslmode(monkeypatch):
    seen = _capture_run(monkeypatch, (0, b"-- dump", b""))
    monkeypatch.delenv("DB_SSLMODE", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://de%40mo:p%40ss%2Fword@host.example:5432/money_tracker?sslmode=require",
    )
    config = backup_tool.read_config()
    backup_tool.dump_to_bytes(db_name="money_tracker", config=config)

    assert seen["env"]["PGPASSWORD"] == "p@ss/word"
    assert seen["env"]["PGSSLMODE"] == "require"
    assert "--username=de@mo" in seen["cmd"]
    assert "--dbname=money_tracker" in seen["cmd"]
    assert all(
        "p@ss/word" not in part and "p%40ss%2Fword" not in part
        for part in seen["cmd"]
    )


def test_mysql_backup_decodes_credentials(monkeypatch):
    seen = _capture_run(monkeypatch, (0, b"-- dump", b""))
    monkeypatch.setenv("DATABASE_URL", "mysql://u:p%23x@host.example:3306/money_tracker")
    config = backup_tool.read_config()
    backup_tool.dump_to_bytes(db_name="money_tracker", config=config)

    assert seen["env"]["MYSQL_PWD"] == "p#x"
    assert all("p#x" not in part and "p%23x" not in part for part in seen["cmd"])


def test_backup_error_masks_plain_and_encoded_passwords(monkeypatch):
    _capture_run(
        monkeypatch,
        (1, b"", b"failed for p@ss/word and p%40ss%2Fword"),
    )
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u:p%40ss%2Fword@h/money_tracker_test"
    )
    config = backup_tool.read_config()

    with pytest.raises(RuntimeError) as exc_info:
        backup_tool.dump_to_bytes(db_name="money_tracker_test", config=config)

    message = str(exc_info.value)
    assert "p@ss/word" not in message
    assert "p%40ss%2Fword" not in message


@pytest.mark.parametrize(
    "target", ["money_tracker", "prod", "production", "money_tracker_prod"]
)
def test_restore_refuses_production_targets(app, tmp_path, capsys, monkeypatch, target):
    dump = tmp_path / "dump.sql"
    dump.write_text("-- dump\n", encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["restore.py", str(dump), "--target", target]
    )
    assert restore_tool.main() == 1
    assert "REFUSED" in capsys.readouterr().out


def test_restore_dry_run_never_starts_a_client(app, tmp_path, capsys, monkeypatch):
    dump = tmp_path / "dump.sql"
    dump.write_text("-- dump\n", encoding="utf-8")
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u@h/money_tracker_test?sslmode=require"
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a restore client must not run in dry-run mode")

    monkeypatch.setattr(restore_tool, "_run", forbidden)
    monkeypatch.setattr(
        sys,
        "argv",
        ["restore.py", str(dump), "--target", "money_tracker_test", "--dry-run"],
    )

    assert restore_tool.main() == 0
    assert "DRY RUN" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Backup download route
# ---------------------------------------------------------------------------

def test_backup_download_uses_url_database_name(app, client, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u@h/money_tracker_test")
    monkeypatch.setattr(backup_tool, "dump_to_bytes", lambda **_k: b"-- dump")

    response = client.get("/export/backup.sql")

    assert response.status_code == 200
    assert "money_tracker_test_" in response.headers["Content-Disposition"]


def test_backup_download_does_not_show_raw_tool_errors(app, client, monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", "postgres://u:secretpass@h/money_tracker_test"
    )

    def boom(**_kwargs):
        raise RuntimeError(
            "pg_dump failed for secretpass at postgres://u:secretpass@h/db"
        )

    monkeypatch.setattr(backup_tool, "dump_to_bytes", boom)

    response = client.get("/export/backup.sql", follow_redirects=True)
    body = response.get_data(as_text=True)

    assert "secretpass" not in body
    assert "Check the server logs" in body
