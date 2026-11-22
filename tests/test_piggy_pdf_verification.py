"""Piggy PDF statement regression checks (test database only)."""

import pytest
import pymupdf

import app as flask_app_module
import db as app_db


def _cleanup_statement_files():
    for statement in app_db.list_piggy_statements():
        path = flask_app_module._statement_path(statement["file_path"])
        if path is not None:
            path.unlink(missing_ok=True)


def _assert_pdf(data, expected_pages):
    assert data.startswith(b"%PDF-")
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        assert doc.page_count == expected_pages
    finally:
        doc.close()


def _add_november_entries():
    for day in range(1, 31):
        app_db.add_piggy_entry(
            "me", "deposit", "10.00", f"2026-11-{day:02d}", f"Entry {day}"
        )
    app_db.add_piggy_entry(
        "her", "withdrawal", "25.00", "2026-11-15", "Monthly withdrawal"
    )


def _add_150_entries():
    for index in range(150):
        app_db.add_piggy_entry(
            "me" if index % 2 == 0 else "her",
            "deposit",
            "5.00",
            f"2026-11-{1 + index % 30:02d}",
            f"Auto entry {index + 1}",
            allow_duplicate=True,
        )


@pytest.mark.parametrize(
    "setup,expected_pages",
    [
        (lambda: None, 1),
        (_add_november_entries, 2),
        (_add_150_entries, 2),
    ],
)
def test_statement_pdf_scenarios(app, client, setup, expected_pages):
    setup()
    try:
        for preview in (True, False):
            suffix = "&preview=1" if preview else ""
            response = client.get(f"/piggy/statement.pdf?month=2026-11{suffix}")
            assert response.status_code == 200
            assert response.mimetype == "application/pdf"
            _assert_pdf(response.data, expected_pages)
    finally:
        _cleanup_statement_files()


def test_pdf_failure_shows_html_preview_and_toast(app, client, monkeypatch, capsys):
    monkeypatch.setenv("DB_PASSWORD", "super-secret-123")

    def boom(*_args, **_kwargs):
        raise RuntimeError("PDF engine exploded super-secret-123")

    monkeypatch.setattr(flask_app_module, "_build_piggy_statement_pdf_new", boom)

    preview = client.get("/piggy/statement.pdf?month=2026-11&preview=1")
    assert preview.status_code == 500
    assert preview.mimetype == "text/html"
    assert b"Back to Piggy Bank" in preview.data
    assert b"We couldn't create your PDF statement" in preview.data

    captured = capsys.readouterr()
    assert "Traceback (most recent call last)" in captured.err
    assert "PDF engine exploded" in captured.err
    assert "super-secret-123" not in captured.err
    assert "***REDACTED***" in captured.err

    download = client.get("/piggy/statement.pdf?month=2026-11", follow_redirects=True)
    assert download.status_code == 200
    assert download.mimetype == "text/html"
    assert b"couldn&#39;t create the PDF statement" in download.data


def test_missing_dependency_warns_and_disables_button(app, client, monkeypatch, capsys):
    monkeypatch.setattr(flask_app_module, "PDF_MISSING", [])
    monkeypatch.setattr(flask_app_module, "PDF_DEPENDENCIES_OK", True)
    monkeypatch.setattr(
        flask_app_module,
        "_check_pdf_dependencies",
        lambda: [
            {
                "module": "qrcode",
                "package": "qrcode",
                "install": "qrcode==8.2",
            }
        ],
    )

    assert flask_app_module.check_pdf_dependencies() is False
    output = capsys.readouterr().out
    assert "required library 'qrcode'" in output
    assert "python -m pip install qrcode==8.2" in output
    assert "python -m pip install -r requirements.txt" in output

    page = client.get("/piggy")
    assert b"PDF statement unavailable" in page.data
    assert b"Missing: qrcode" in page.data
