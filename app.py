import csv
import hashlib
import hmac
import importlib
import io
import json
import logging
import os
import secrets
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, redirect, session, url_for, flash
from werkzeug.middleware.proxy_fix import ProxyFix

# Load .env from next to this file, regardless of the working directory.
# Existing environment variables always win (important for OCI/production).
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
# Keep generated files out of temp dirs; allow persistent mount/path in production.
STATEMENTS_DIR = Path(os.getenv("STATEMENTS_DIR", str(BASE_DIR / "statements")))
load_dotenv(ENV_FILE, override=False)

import db

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))

#: Values that must never be used as a real session key.
_SECRET_PLACEHOLDERS = {
    "",
    "dev",
    "dev-secret-key-change-me",
    "replace-with-a-long-random-secret",
    "change-me",
}


def _is_production():
    return (os.getenv("APP_ENV") or os.getenv("FLASK_ENV") or "").strip().lower() in {
        "prod", "production"
    }


def _load_or_create_secret_key():
    """Return a stable strong key.

    Production: require FLASK_SECRET_KEY from the environment (never auto-write).
    Development: keep the existing convenience behavior of generating and saving
    a stable key to .env on first run.
    """
    key = (os.getenv("FLASK_SECRET_KEY") or "").strip()
    if key not in _SECRET_PLACEHOLDERS and len(key) >= 32:
        return key

    if _is_production():
        raise SystemExit(
            "\n[FATAL] FLASK_SECRET_KEY is missing/weak. Set a strong random "
            "FLASK_SECRET_KEY in the environment before starting production.\n"
        )

    key = secrets.token_urlsafe(48)
    lines = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()

    indexes = [
        i for i, line in enumerate(lines)
        if line.strip().startswith("FLASK_SECRET_KEY=")
    ]
    if indexes:
        lines[indexes[0]] = f"FLASK_SECRET_KEY={key}"
        for i in reversed(indexes[1:]):
            del lines[i]
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Auto-generated once; keep this key stable so sessions survive restarts.")
        lines.append(f"FLASK_SECRET_KEY={key}")

    try:
        ENV_FILE.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    except OSError as exc:
        raise SystemExit(
            f"\n[FATAL] Could not save a stable FLASK_SECRET_KEY to {ENV_FILE}: {exc}\n"
        )
    os.environ["FLASK_SECRET_KEY"] = key
    return key


app = Flask(__name__)
app.secret_key = _load_or_create_secret_key()
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=_is_production(),
    SESSION_REFRESH_EACH_REQUEST=True,
    MAX_CONTENT_LENGTH=int(os.getenv("MAX_CONTENT_LENGTH", str(1024 * 1024))),
    PREFERRED_URL_SCHEME="https" if _is_production() else "http",
    TRAP_HTTP_EXCEPTIONS=False,
    PROPAGATE_EXCEPTIONS=False,
)

# Behind Nginx/OCI load balancer, trust a single proxy hop for scheme/host.
# This makes url_for(..., _external=True) and redirects use HTTPS in production.
if _is_production():
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)


def csrf_token():
    """Per-session CSRF token for the category action JSON routes."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _csrf_ok():
    payload = request.get_json(silent=True) or {}
    sent = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("csrf_token")
        or payload.get("csrf_token")
    )
    expected = session.get("_csrf_token")
    return bool(
        expected
        and sent
        and hmac.compare_digest(str(expected), str(sent))
    )


def _csrf_error(message="Your session expired. Refresh the page and try again."):
    return jsonify(ok=False, code="csrf_expired", error=message), 403


#: Every library needed to build or validate a piggy-bank PDF statement.
#: Each entry is (import candidates, pip package name, exact pinned install).
PDF_DEPENDENCIES = (
    (("reportlab",), "reportlab", "reportlab==4.2.5"),
    (("qrcode",), "qrcode", "qrcode==8.2"),
    (("PIL",), "Pillow", "Pillow==13.0.0"),
    (("pymupdf", "fitz"), "PyMuPDF", "PyMuPDF==2.1"),
)
PDF_MISSING = []
PDF_DEPENDENCIES_OK = True

PDF_ERROR_MESSAGE = "We couldn't create the PDF statement. Please try again shortly."
PDF_DATA_ERROR_MESSAGE = "We couldn't prepare the statement data. Please try again shortly."
PDF_UNAVAILABLE_MESSAGE = (
    "PDF statements are unavailable because a required library is missing. "
    "Check the server terminal for the install command."
)


def _check_pdf_dependencies():
    """Return details for every PDF library that cannot be imported."""
    missing = []
    for modules, package, install in PDF_DEPENDENCIES:
        for module in modules:
            try:
                importlib.import_module(module)
                break
            except Exception:  # noqa: BLE001 - any import failure disables PDFs
                continue
        else:
            missing.append(
                {
                    "module": modules[0],
                    "package": package,
                    "install": install,
                }
            )
    return missing


def check_pdf_dependencies():
    """Warn in the terminal and remember which PDF libraries are missing."""
    global PDF_MISSING, PDF_DEPENDENCIES_OK

    PDF_MISSING = _check_pdf_dependencies()
    PDF_DEPENDENCIES_OK = not PDF_MISSING
    if PDF_DEPENDENCIES_OK:
        print("PDF statement dependencies: OK", flush=True)
        return True

    for item in PDF_MISSING:
        print(
            "WARNING: PDF statements are disabled - required library "
            f"'{item['package']}' (import '{item['module']}') is missing.",
            flush=True,
        )
        print(f"  Install it with: python -m pip install {item['install']}", flush=True)
    print(
        "  Or install every dependency with: python -m pip install -r requirements.txt",
        flush=True,
    )
    return False


def check_pdf_assets():
    """Warn about missing local fonts/logo files; PDF generation has fallbacks."""
    from piggy_statement_pdf import missing_pdf_assets

    missing = missing_pdf_assets()
    if missing:
        print(
            "WARNING: some PDF statement assets are missing; built-in fallbacks will be used:",
            flush=True,
        )
        for path in missing:
            print(f"  {path}", flush=True)
    return missing


def _redact_secrets(text):
    """Remove known secret values before an exception is written to the terminal."""
    result = str(text)
    for key in ("DB_PASSWORD", "FLASK_SECRET_KEY"):
        value = os.getenv(key) or ""
        if len(value) >= 3:
            result = result.replace(value, "***REDACTED***")
    return result


def _log_pdf_exception(context):
    """Print the full traceback to the server terminal, with secrets masked."""
    detail = _redact_secrets(traceback.format_exc())
    print(f"[PDF ERROR] {context}\n{detail}", file=sys.stderr, flush=True)


@app.before_request
def _session_and_host_guard():
    """Keep the session cookie alive and on one host.

    Development convenience only: use http://localhost:5000 as the canonical
    local URL. In production (behind Nginx/HTTPS) no host rewrite is performed.
    JSON/fetch requests are left alone so an AJAX call never turns into a
    cross-origin redirect.
    """
    session.permanent = True
    if request.method not in ("GET", "HEAD"):
        return None
    if "application/json" in (request.headers.get("Accept") or ""):
        return None
    if not _is_production() and request.host.startswith("127.0.0.1"):
        return redirect(request.url.replace("://127.0.0.1", "://localhost", 1), code=308)
    return None


@app.after_request
def _security_headers(response):
    # Keep these conservative; app uses same-origin forms/fetch and local assets.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    if _is_production():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.route("/csrf-token")
def get_csrf_token():
    """Return the current CSRF token so the JS can recover from an expired one."""
    response = jsonify(ok=True, csrf_token=csrf_token())
    response.headers["Cache-Control"] = "no-store"
    return response


app.jinja_env.globals["csrf_token"] = csrf_token


def format_inr(amount):
    """Format a number as Indian Rupees with Indian digit grouping (₹1,25,000.00)."""
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return "₹0.00"
    negative = amount < 0
    if negative:
        amount = -amount
    rupees, paise = f"{amount:.2f}".split(".")
    if len(rupees) > 3:
        head, tail = rupees[:-3], rupees[-3:]
        groups = []
        while head:
            groups.append(head[-2:])
            head = head[:-2]
        grouped = ",".join(reversed(groups)) + "," + tail
    else:
        grouped = rupees
    return ("-" if negative else "") + f"₹{grouped}.{paise}"


app.jinja_env.filters["inr"] = format_inr

# Connect to MySQL up front and fail loudly if it is unreachable. The app
# never falls back to an in-memory or SQLite store. Config comes from
# DATABASE_URL or DB_* env vars (.env is loaded for local/dev convenience).
# Startup creates only missing tables/columns/indexes and seeds default
# categories only when the categories table is empty; it never deletes/reset data.
try:
    db.init_db(app)
except db.DatabaseUnavailable as exc:
    raise SystemExit(f"\n[FATAL] {exc}\n")


@app.context_processor
def inject_globals():
    try:
        alerts = db.list_alerts(limit=6)
    except Exception:  # noqa: BLE001 - a notification must never break a page
        app.logger.exception("could not load budget alerts")
        db.db.session.rollback()
        alerts = []
    return {
        "categories": db.list_categories(),
        "today": date.today().isoformat(),
        "budget_alerts": alerts,
        "budget_alert_count": len(alerts),
        "pdf_ready": PDF_DEPENDENCIES_OK,
        "pdf_missing": [item["package"] for item in PDF_MISSING],
    }


def icon_for(category_name):
    """Lucide icon name for a known category (fallback: 'tag')."""
    return CATEGORY_ICONS.get(category_name, "tag")


# Lucide icon names for known categories (fallback: "tag").
CATEGORY_ICONS = {
    "Salary": "banknote",
    "Freelance": "laptop",
    "Other Income": "circle-dollar-sign",
    "Rent": "house",
    "Groceries": "shopping-cart",
    "Transport": "bus",
    "Utilities": "lightbulb",
    "Entertainment": "gamepad-2",
    "Dining Out": "utensils",
    "Shopping": "shopping-bag",
    "Health": "heart-pulse",
    "Other Expense": "package",
    "Books": "book-open",
    "Coffee": "coffee",
    "Tuition": "graduation-cap",
    "Snacks": "popcorn",
}

app.jinja_env.globals["icon_for"] = icon_for


def safe_redirect(target, endpoint):
    """Only ever bounce back to a local path."""
    if target and target.startswith("/") and not target.startswith("//"):
        return redirect(target)
    return redirect(url_for(endpoint))


def save_or_report(label, action):
    """Run a write and turn any failure into a visible error message.

    Returns (saved, result). saved is False when the write failed; the
    database layer has already rolled back, so the user's data is never
    half-written and we tell them plainly that nothing was saved.
    """
    try:
        return True, action()
    except db.DuplicateKeyError as exc:
        flash(str(exc), "error")
        return False, None
    except db.SaveError as exc:
        flash(f"Could not save the {label} - your change was NOT saved. {exc}.", "error")
        return False, None
    except Exception:  # noqa: BLE001 - never show a bare 500 for a save
        db.db.session.rollback()
        flash(
            f"Could not save the {label} - your change was NOT saved. "
            f"Please check the database connection and try again.",
            "error",
        )
        app.logger.exception("failed to save %s", label)
        return False, None


def validate_transaction_form(form, allow_existing_category_id=None):
    """Return (values, error_message). values is None when invalid.

    Archived categories cannot be chosen for new entries, but an existing
    transaction may keep the archived category it already had when edited.
    """
    category_id = form.get("category_id", "").strip()
    amount = form.get("amount", "").strip()
    txn_date = form.get("txn_date", "").strip()
    description = form.get("description", "").strip()

    if not category_id or not amount or not txn_date:
        return None, "Amount, category and date are all required."

    try:
        amount_val = float(amount)
    except ValueError:
        return None, "Amount must be a number."
    if amount_val <= 0:
        return None, "Amount must be greater than 0."

    try:
        date.fromisoformat(txn_date)
    except ValueError:
        return None, "Date must be a valid calendar date."

    if not db.get_category(category_id):
        keeps_existing = (
            allow_existing_category_id is not None
            and str(category_id) == str(allow_existing_category_id)
            and db.get_category_any(category_id) is not None
        )
        if not keeps_existing:
            return None, "That category no longer exists."

    return {
        "category_id": category_id,
        "amount": round(amount_val, 2),
        "description": description,
        "txn_date": txn_date,
    }, None


def last_six_months(today=None):
    """[(year, month)] oldest → newest for the current month and the five before it."""
    today = today or date.today()
    months = []
    year, month = today.year, today.month
    for _ in range(6):
        months.append((year, month))
        month -= 1
        if month == 0:
            month, year = 12, year - 1
    months.reverse()
    return months


def group_transactions(txns):
    """Group transactions by date, newest first, with human labels and day totals."""
    groups = []
    index = {}
    today = date.today()
    yesterday = date.fromordinal(today.toordinal() - 1)
    for t in txns:
        key = t["txn_date"]
        if key not in index:
            try:
                parsed = date.fromisoformat(key)
            except ValueError:
                parsed = None
            if parsed == today:
                label = "Today"
            elif parsed == yesterday:
                label = "Yesterday"
            elif parsed is not None:
                label = parsed.strftime("%A, %d %B %Y")
            else:
                label = key
            index[key] = {"date": key, "label": label, "items": [], "net": Decimal("0")}
            groups.append(index[key])
        index[key]["items"].append(t)
        index[key]["net"] += t["amount"] if t["type"] == "expense" else -t["amount"]
    for g in groups:
        g["items"] = list(g["items"])
    return groups


@app.route("/health")
def health():
    """Backward-compatible health endpoint (readiness-style)."""
    ok, detail = db.ping()
    if ok:
        return jsonify({"status": "ok"}), 200
    app.logger.warning("health check failed: %s", detail)
    return jsonify({"status": "error"}), 503


@app.route("/healthz")
def healthz():
    """Liveness: process is up and can serve HTTP."""
    return jsonify({"status": "ok"}), 200


@app.route("/readyz")
def readyz():
    """Readiness: app can reach the database."""
    ok, detail = db.ping()
    if ok:
        return jsonify({"status": "ok"}), 200
    app.logger.warning("readiness check failed: %s", detail)
    return jsonify({"status": "error"}), 503


@app.route("/")
def dashboard():
    today = date.today()
    month_start = today.replace(day=1).isoformat()

    income = db.sum_by_type("income", month_start)
    expenses = db.sum_by_type("expense", month_start)

    all_time_income = db.sum_by_type("income")
    all_time_expenses = db.sum_by_type("expense")

    balance = all_time_income - all_time_expenses

    txn_count = db.count_transactions()

    spending = db.spending_by_category(month_start)

    budgets = db.list_budgets_with_spent(month_start)
    budget_overview = db.budget_overview(month_start)
    _refresh_alerts_safely(month_start)
    alerts = db.list_alerts(limit=6)

    recent = db.recent_transactions(8)

    try:
        piggy_overview = db.piggy_overview()
    except Exception:  # noqa: BLE001 - the piggy banner must never break the dashboard
        app.logger.exception("could not load the piggy bank overview")
        db.db.session.rollback()
        piggy_overview = None

    # Income vs expenses, one point per month for the last six months.
    series_start = date(last_six_months()[0][0], last_six_months()[0][1], 1).isoformat()
    rows = db.monthly_series(series_start)
    by_key = {(r["ym"], r["type"]): r["total"] for r in rows}
    months = last_six_months(today)
    chart_labels, chart_periods, series_income, series_expenses = [], [], [], []
    for year, month in months:
        key = f"{year:04d}-{month:02d}"
        first = date(year, month, 1)
        chart_labels.append(first.strftime("%b"))
        chart_periods.append(first.strftime("%B %Y"))
        series_income.append(round(by_key.get((key, "income"), 0), 2))
        series_expenses.append(round(by_key.get((key, "expense"), 0), 2))

    return render_template(
        "dashboard.html",
        income=income,
        expenses=expenses,
        balance=balance,
        txn_count=txn_count,
        spending_by_category=spending,
        budgets=budgets,
        budget_overview=budget_overview,
        budget_alerts=alerts,
        recent=recent,
        piggy=piggy_overview,
        chart_labels=chart_labels,
        chart_periods=chart_periods,
        series_income=series_income,
        series_expenses=series_expenses,
    )


@app.route("/transactions")
def transactions():
    all_txns = db.list_transactions()
    return render_template(
        "transactions.html",
        transactions=all_txns,
        groups=group_transactions(all_txns),
        deleted=db.list_deleted_transactions(),
    )


@app.route("/transactions/add", methods=["GET", "POST"])
def add_transaction():
    if request.method == "POST":
        values, error = validate_transaction_form(request.form)
        if error:
            flash(error, "error")
            if request.form.get("next"):
                return safe_redirect(request.form.get("next"), "transactions")
            return render_template(
                "add_transaction.html",
                today=date.today().isoformat(),
                form=request.form,
            )

        saved, _ = save_or_report(
            "transaction",
            lambda: db.add_transaction(
                values["category_id"],
                values["amount"],
                values["description"],
                values["txn_date"],
            ),
        )
        if not saved:
            return safe_redirect(request.form.get("next"), "transactions")
        _refresh_alerts_safely(values["txn_date"])
        flash("Transaction added.", "success")
        return safe_redirect(request.form.get("next"), "dashboard")

    return render_template(
        "add_transaction.html",
        today=date.today().isoformat(),
        form={},
    )


@app.route("/transactions/<txn_id>/edit", methods=["POST"])
def edit_transaction(txn_id):
    existing = db.get_transaction(txn_id)
    if not existing:
        flash("That transaction no longer exists.", "error")
        return safe_redirect(request.form.get("next"), "transactions")

    values, error = validate_transaction_form(
        request.form, allow_existing_category_id=existing.get("category_id")
    )
    if error:
        flash(error, "error")
        return safe_redirect(request.form.get("next"), "transactions")

    saved, _ = save_or_report(
        "transaction",
        lambda: db.update_transaction(
            txn_id,
            values["category_id"],
            values["amount"],
            values["description"],
            values["txn_date"],
        ),
    )
    if not saved:
        return safe_redirect(request.form.get("next"), "transactions")
    _refresh_alerts_safely(values["txn_date"])
    flash("Transaction updated.", "success")
    return safe_redirect(request.form.get("next"), "transactions")


@app.route("/transactions/<txn_id>/delete", methods=["POST"])
def delete_transaction(txn_id):
    """SOFT delete. The row stays in the table and can be undone."""
    existing = db.get_transaction(txn_id)
    ok, restored = save_or_report("deletion", lambda: db.delete_transaction(txn_id))
    if not ok:
        return safe_redirect(request.form.get("next"), "transactions")
    if restored:
        _refresh_alerts_safely(existing["txn_date"] if existing else None)
        flash("Transaction moved to Recently deleted. You can undo this.", "success")
    else:
        flash("That transaction was not found.", "error")
    return safe_redirect(request.form.get("next"), "transactions")


@app.route("/transactions/<txn_id>/undo", methods=["POST"])
def undo_transaction(txn_id):
    ok, restored = save_or_report("undo", lambda: db.undo_transaction(txn_id))
    if not ok:
        return safe_redirect(request.form.get("next"), "transactions")
    if restored:
        _refresh_alerts_safely()
        flash("Transaction restored.", "success")
    else:
        flash("Nothing to undo for that transaction.", "error")
    return safe_redirect(request.form.get("next"), "transactions")


def _budget_month(value=None):
    raw = value or request.values.get("month") or request.args.get("month")
    try:
        return db.month_key(raw)
    except (TypeError, ValueError):
        return db.month_key()


def _is_json_request():
    if request.is_json:
        return True
    if request.headers.get("X-Requested-With") == "fetch":
        return True
    return request.accept_mimetypes.best == "application/json"


def _budget_payload():
    return request.get_json(silent=True) or request.form


def _as_bool(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _budget_failure(message, month, status=400):
    if _is_json_request():
        return jsonify(ok=False, error=message), status
    flash(message, "error")
    return redirect(url_for("budgets", month=month))


def _budget_ok(message, month, **extra):
    if _is_json_request():
        payload = {"ok": True, "message": message, "month": month}
        payload.update(extra)
        return jsonify(payload)
    flash(message, "success")
    return redirect(url_for("budgets", month=month))


def _refresh_alerts_safely(month=None):
    """Generate budget alerts after a write without ever failing that write."""
    try:
        return db.refresh_budget_alerts(month)
    except Exception:  # noqa: BLE001 - alerts are secondary to the saved data
        app.logger.exception("could not refresh budget alerts")
        db.db.session.rollback()
        return []


@app.route("/budgets")
def budgets():
    month = _budget_month()
    overview = db.budget_overview(month)
    _refresh_alerts_safely(month)
    alerts = db.list_alerts(limit=8)
    expense_categories = db.list_categories_by_type("expense")
    budgeted_ids = {b["category_id"] for b in overview["budgets"]}
    available_categories = [
        c for c in expense_categories if str(c["id"]) not in budgeted_ids
    ]
    copy_preview = db.preview_copy_budgets(month)
    return render_template(
        "budgets.html",
        overview=overview,
        budgets=overview["budgets"],
        month=month,
        month_label=overview["month_label"],
        previous_month=overview["previous_month"],
        next_month=overview["next_month"],
        categories=expense_categories,
        available_categories=available_categories,
        copy_preview=copy_preview,
        alerts=alerts,
        chart_labels=[b["name"] for b in overview["budgets"]],
        chart_spent=[float(b["spent"]) for b in overview["budgets"]],
        chart_limits=[float(b["effective_limit"]) for b in overview["budgets"]],
    )


@app.route("/budgets/add", methods=["POST"])
def add_budget():
    if not _csrf_ok():
        return _csrf_error()
    payload = _budget_payload()
    month = _budget_month(payload.get("month"))
    category_id = payload.get("category_id")
    monthly_limit = payload.get("monthly_limit")
    if not category_id or monthly_limit in (None, ""):
        return _budget_failure("Category and limit are required.", month)
    try:
        budget_id = db.upsert_budget(
            category_id,
            monthly_limit,
            month=month,
            rollover=_as_bool(payload.get("rollover")),
            alert_threshold=payload.get("alert_threshold"),
        )
    except ValueError as exc:
        return _budget_failure(str(exc), month)
    except db.SaveError as exc:
        return _budget_failure(f"Could not save the budget. {exc}.", month, 500)
    _refresh_alerts_safely(month)
    return _budget_ok("Budget saved.", month, id=budget_id)


@app.route("/budgets/<budget_id>/edit", methods=["POST"])
def edit_budget(budget_id):
    if not _csrf_ok():
        return _csrf_error()
    payload = _budget_payload()
    month = _budget_month(payload.get("month"))
    try:
        updated = db.update_budget(
            budget_id,
            monthly_limit=payload.get("monthly_limit"),
            rollover=_as_bool(payload.get("rollover")),
            alert_threshold=payload.get("alert_threshold"),
        )
    except ValueError as exc:
        return _budget_failure(str(exc), month)
    except db.SaveError as exc:
        return _budget_failure(f"Could not save the budget. {exc}.", month, 500)
    if updated is None:
        return _budget_failure("That budget no longer exists.", month, 404)
    _refresh_alerts_safely(updated["month"])
    return _budget_ok("Budget updated.", updated["month"], id=updated["id"])


@app.route("/budgets/<budget_id>/delete", methods=["POST"])
def delete_budget(budget_id):
    if not _csrf_ok():
        return _csrf_error()
    month = _budget_month(_budget_payload().get("month"))
    try:
        removed = db.delete_budget(budget_id)
    except db.SaveError as exc:
        return _budget_failure(f"Could not remove the budget. {exc}.", month, 500)
    if not removed:
        return _budget_failure("That budget no longer exists.", month, 404)
    return _budget_ok("Budget removed.", month)


@app.route("/budgets/<budget_id>/undo", methods=["POST"])
def undo_budget_delete(budget_id):
    if not _csrf_ok():
        return _csrf_error()
    month = _budget_month(_budget_payload().get("month"))
    try:
        restored = db.undo_delete_budget(budget_id)
    except db.SaveError as exc:
        return _budget_failure(f"Could not restore the budget. {exc}.", month, 500)
    if not restored:
        return _budget_failure("That budget could not be restored.", month, 404)
    _refresh_alerts_safely(month)
    return _budget_ok("Budget restored.", month)


@app.route("/budgets/overall", methods=["POST"])
def save_overall_budget():
    if not _csrf_ok():
        return _csrf_error()
    payload = _budget_payload()
    month = _budget_month(payload.get("month"))
    monthly_limit = payload.get("monthly_limit")
    if monthly_limit in (None, ""):
        return _budget_failure("Enter an overall monthly limit.", month)
    try:
        budget_id = db.upsert_overall_budget(
            month,
            monthly_limit,
            alert_threshold=payload.get("alert_threshold"),
        )
    except ValueError as exc:
        return _budget_failure(str(exc), month)
    except db.SaveError as exc:
        return _budget_failure(f"Could not save the overall budget. {exc}.", month, 500)
    _refresh_alerts_safely(month)
    return _budget_ok("Overall budget saved.", month, id=budget_id)


@app.route("/budgets/overall/<budget_id>/delete", methods=["POST"])
def delete_overall_budget(budget_id):
    if not _csrf_ok():
        return _csrf_error()
    month = _budget_month(_budget_payload().get("month"))
    try:
        removed = db.delete_overall_budget(budget_id)
    except db.SaveError as exc:
        return _budget_failure(f"Could not remove the overall budget. {exc}.", month, 500)
    if not removed:
        return _budget_failure("That overall budget no longer exists.", month, 404)
    return _budget_ok("Overall budget removed.", month)


@app.route("/budgets/overall/<budget_id>/undo", methods=["POST"])
def undo_overall_budget_delete(budget_id):
    if not _csrf_ok():
        return _csrf_error()
    month = _budget_month(_budget_payload().get("month"))
    try:
        restored = db.undo_delete_overall_budget(budget_id)
    except db.SaveError as exc:
        return _budget_failure(f"Could not restore the overall budget. {exc}.", month, 500)
    if not restored:
        return _budget_failure("That overall budget could not be restored.", month, 404)
    _refresh_alerts_safely(month)
    return _budget_ok("Overall budget restored.", month)


@app.route("/budgets/copy-last-month", methods=["GET", "POST"])
def copy_last_month_budgets():
    month = _budget_month(_budget_payload().get("month"))
    if request.method == "GET":
        return jsonify(ok=True, preview=db.preview_copy_budgets(month))
    if not _csrf_ok():
        return _csrf_error()
    try:
        result = db.copy_budgets_from_last_month(month)
    except db.SaveError as exc:
        return _budget_failure(f"Could not copy last month's budgets. {exc}.", month, 500)
    count = result["copied"]
    if not count:
        return _budget_ok("Every category already has a budget this month.", month, copied=0)
    return _budget_ok(
        f"Copied {count} budget{'s' if count != 1 else ''} from last month.",
        month,
        copied=count,
    )


@app.route("/budgets/alerts")
def budget_alerts_feed():
    return jsonify(ok=True, alerts=db.list_alerts(limit=20))


@app.route("/budgets/alerts/<alert_id>/dismiss", methods=["POST"])
def dismiss_budget_alert(alert_id):
    if not _csrf_ok():
        return _csrf_error()
    try:
        dismissed = db.dismiss_alert(alert_id)
    except db.SaveError as exc:
        return _budget_failure(f"Could not dismiss the alert. {exc}.", _budget_month(), 500)
    if not dismissed:
        return jsonify(ok=False, error="That alert is already dismissed."), 404
    return jsonify(ok=True)


@app.route("/budgets/alerts/dismiss-all", methods=["POST"])
def dismiss_all_budget_alerts():
    if not _csrf_ok():
        return _csrf_error()
    try:
        count = db.dismiss_all_alerts()
    except db.SaveError as exc:
        return _budget_failure(f"Could not dismiss alerts. {exc}.", _budget_month(), 500)
    return jsonify(ok=True, dismissed=count)


@app.route("/categories")
def categories():
    all_categories = db.list_categories()
    return render_template(
        "categories.html",
        categories=all_categories,
        archived_categories=db.list_archived_categories(),
        deleted_categories=db.list_deleted_categories(),
    )


@app.route("/categories/add", methods=["POST"])
def add_category():
    name = request.form.get("name", "").strip()
    cat_type = request.form.get("type")

    if not name or cat_type not in ("income", "expense"):
        flash("Valid name and type are required.", "error")
        return redirect(url_for("categories"))

    try:
        db.add_category(name, cat_type)
        flash("Category added.", "success")
    except db.DuplicateKeyError:
        flash("That category already exists.", "error")

    return redirect(url_for("categories"))


@app.route("/categories/<category_id>/edit", methods=["POST"])
def edit_category(category_id):
    """Rename a category (JSON). Only categories.name is ever written."""
    if not _csrf_ok():
        return _csrf_error()

    payload = request.get_json(silent=True) or request.form
    name = payload.get("name", "")

    try:
        result = db.rename_category(category_id, name)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc), field="name"), 400
    except db.CategoryNotFoundError as exc:
        db.db.session.rollback()
        return jsonify(ok=False, error=str(exc)), 404
    except db.DuplicateKeyError as exc:
        db.db.session.rollback()
        return jsonify(ok=False, error=str(exc), field="name"), 409
    except db.CategoryActionError as exc:
        db.db.session.rollback()
        return jsonify(ok=False, error=str(exc)), 409
    except db.SaveError as exc:
        db.db.session.rollback()
        return jsonify(
            ok=False,
            error=f"Nothing was changed. The category could not be renamed: {exc}.",
        ), 500
    except Exception:  # noqa: BLE001 - always tell the UI, never a bare 500 page
        db.db.session.rollback()
        app.logger.exception("failed to rename category %s", category_id)
        return jsonify(
            ok=False,
            error="Nothing was changed. Please check the database connection and try again.",
        ), 500

    category = result["category"]
    message = (
        f"Category renamed to '{category['name']}'."
        if result["changed"]
        else "No changes to save."
    )
    return jsonify(
        ok=True,
        changed=result["changed"],
        message=message,
        category=category,
        edit_url=url_for("edit_category", category_id=category_id, _external=True),
    )


def _category_action_urls(category_id):
    """Absolute URLs the browser needs to act on a category without a reload."""
    return {
        "edit_url": url_for("edit_category", category_id=category_id, _external=True),
        "usage_url": url_for("category_usage", category_id=category_id, _external=True),
        "delete_url": url_for("delete_category", category_id=category_id, _external=True),
        "undo_url": url_for("undo_category_delete", category_id=category_id, _external=True),
        "restore_url": url_for("restore_category", category_id=category_id, _external=True),
    }


@app.route("/categories/<category_id>/usage")
def category_usage(category_id):
    """JSON counts for the delete dialog (transactions + budgets)."""
    usage = db.category_usage(category_id)
    if usage is None:
        return jsonify(ok=False, error="That category does not exist."), 404
    usage.update(_category_action_urls(category_id))
    return jsonify(ok=True, usage=usage)


@app.route("/categories/<category_id>/delete", methods=["POST"])
def delete_category(category_id):
    """Soft-delete / archive / reassign-and-delete a category (JSON)."""
    if not _csrf_ok():
        return _csrf_error()

    payload = request.get_json(silent=True) or {}
    action = payload.get("action") or request.form.get("action") or "delete"
    target = payload.get("target_category_id") or request.form.get("target_category_id")

    try:
        result = db.delete_category(category_id, action, target)
    except db.CategoryActionError as exc:
        db.db.session.rollback()
        return jsonify(ok=False, error=str(exc)), 409
    except db.SaveError as exc:
        db.db.session.rollback()
        return jsonify(
            ok=False,
            error=f"Nothing was changed. The category could not be updated: {exc}.",
        ), 500
    except Exception:  # noqa: BLE001 - always tell the UI, never a bare 500 page
        db.db.session.rollback()
        app.logger.exception("failed to delete category %s", category_id)
        return jsonify(
            ok=False,
            error="Nothing was changed. Please check the database connection and try again.",
        ), 500

    message = {
        "delete": "Category moved to Recently deleted. You can undo this.",
        "archive": "Category archived. Old transactions keep their name.",
        "reassign": "Transactions and budgets were moved, then the category was deleted.",
    }[result["action"]]
    response = {
        "ok": True,
        "action": result["action"],
        "message": message,
        "category": result["category"],
        "target": result.get("target"),
        "moved_transactions": result.get("moved_transactions", 0),
    }
    response.update(_category_action_urls(category_id))
    return jsonify(**response)


@app.route("/categories/<category_id>/undo", methods=["POST"])
def undo_category_delete(category_id):
    if not _csrf_ok():
        return _csrf_error()
    try:
        restored = db.undo_delete_category(category_id)
    except db.SaveError as exc:
        return jsonify(ok=False, error=f"Nothing was changed. {exc}."), 500
    except Exception:  # noqa: BLE001
        db.db.session.rollback()
        app.logger.exception("failed to undo category delete %s", category_id)
        return jsonify(ok=False, error="Nothing was changed. Please try again."), 500
    if not restored:
        db.db.session.rollback()
        return jsonify(ok=False, error="Nothing to undo for that category."), 404
    response = {
        "ok": True,
        "message": "Category restored.",
        "category": db.get_category_any(category_id),
    }
    response.update(_category_action_urls(category_id))
    return jsonify(**response)


@app.route("/categories/<category_id>/restore", methods=["POST"])
def restore_category(category_id):
    if not _csrf_ok():
        return _csrf_error()
    try:
        restored = db.restore_archived_category(category_id)
    except db.SaveError as exc:
        return jsonify(ok=False, error=f"Nothing was changed. {exc}."), 500
    except Exception:  # noqa: BLE001
        db.db.session.rollback()
        app.logger.exception("failed to restore category %s", category_id)
        return jsonify(ok=False, error="Nothing was changed. Please try again."), 500
    if not restored:
        db.db.session.rollback()
        return jsonify(ok=False, error="That category is not archived."), 404
    response = {
        "ok": True,
        "message": "Category restored.",
        "category": db.get_category(category_id),
    }
    response.update(_category_action_urls(category_id))
    return jsonify(**response)


# ---------------------------------------------------------------------------
# piggy bank
# ---------------------------------------------------------------------------

def _piggy_payload():
    return request.get_json(silent=True) or request.form


def _piggy_failure(message, month=None, status=400, code=None):
    month = month or _budget_month()
    if _is_json_request():
        payload = {"ok": False, "error": message, "month": month}
        if code:
            payload["code"] = code
        return jsonify(payload), status
    flash(message, "error")
    return redirect(url_for("piggy", month=month))


def _piggy_ok(message, month=None, **extra):
    month = month or _budget_month()
    if _is_json_request():
        payload = {"ok": True, "message": message, "month": month}
        payload.update(extra)
        return jsonify(payload)
    flash(message, "success")
    return redirect(url_for("piggy", month=month))


def _piggy_entry_action(action, label, success_message, month=None):
    """Shared JSON/redirect wrapper for piggy entry writes."""
    try:
        result = action()
    except db.DuplicatePiggyDepositError as exc:
        return _piggy_failure(str(exc), month, 409, code="duplicate_deposit")
    except db.PiggyBalanceError as exc:
        return _piggy_failure(str(exc), month, 409, code="insufficient_balance")
    except db.PiggyNotFoundError as exc:
        return _piggy_failure(str(exc), month, 404, code="not_found")
    except db.PiggyValidationError as exc:
        return _piggy_failure(str(exc), month, 400, code="invalid")
    except db.SaveError as exc:
        return _piggy_failure(
            f"Could not save the {label} - your change was NOT saved. {exc}.",
            month,
            500,
            code="not_saved",
        )
    except Exception:  # noqa: BLE001 - never a bare 500 for a save
        app.logger.exception("failed to save piggy %s", label)
        db.db.session.rollback()
        return _piggy_failure(
            f"Could not save the {label} - your change was NOT saved. "
            "Please check the database connection and try again.",
            month,
            500,
            code="not_saved",
        )
    return _piggy_ok(success_message, month, **(result or {}))


@app.route("/piggy")
def piggy():
    month = _budget_month()
    contributor = request.args.get("contributor") or "all"
    entry_type = request.args.get("type") or "all"
    summary = db.piggy_summary(month)
    entries = db.list_piggy_entries(
        month=month,
        contributor=contributor,
        entry_type=entry_type,
        newest_first=True,
    )
    return render_template(
        "piggy.html",
        summary=summary,
        entries=entries,
        deleted=db.list_deleted_piggy_entries(),
        statements=db.list_piggy_statements(limit=6),
        series=db.piggy_month_series(month),
        month=summary["month_value"],
        month_label=summary["month_label"],
        previous_month=summary["previous_month"],
        next_month=summary["next_month"],
        contributor=contributor,
        entry_type=entry_type,
        today=date.today().isoformat(),
    )


@app.route("/piggy/entries/add", methods=["POST"])
def add_piggy_entry():
    if not _csrf_ok():
        return _csrf_error()
    payload = _piggy_payload()
    month = _budget_month(payload.get("month"))
    kind = str(payload.get("entry_type") or "deposit")
    result = _piggy_entry_action(
        lambda: {
            "entry": db.add_piggy_entry(
                payload.get("contributor"),
                kind,
                payload.get("amount"),
                payload.get("entry_date"),
                payload.get("note"),
                allow_duplicate=_as_bool(payload.get("allow_duplicate")),
            )
        },
        "entry",
        "Deposit saved." if kind == "deposit" else "Withdrawal saved.",
        month,
    )
    return result


@app.route("/piggy/entries/<entry_id>/edit", methods=["POST"])
def edit_piggy_entry(entry_id):
    if not _csrf_ok():
        return _csrf_error()
    payload = _piggy_payload()
    month = _budget_month(payload.get("month"))
    return _piggy_entry_action(
        lambda: {
            "entry": db.update_piggy_entry(
                entry_id,
                contributor=payload.get("contributor"),
                entry_type=payload.get("entry_type"),
                amount=payload.get("amount"),
                entry_date=payload.get("entry_date"),
                note=payload.get("note"),
                allow_duplicate=_as_bool(payload.get("allow_duplicate")),
            )
        },
        "entry",
        "Entry updated.",
        month,
    )


@app.route("/piggy/entries/<entry_id>/delete", methods=["POST"])
def delete_piggy_entry(entry_id):
    if not _csrf_ok():
        return _csrf_error()
    month = _budget_month(_piggy_payload().get("month"))
    return _piggy_entry_action(
        lambda: {"deleted": db.delete_piggy_entry(entry_id)},
        "deletion",
        "Entry moved to Recently deleted. You can undo this.",
        month,
    )


@app.route("/piggy/entries/<entry_id>/undo", methods=["POST"])
def undo_piggy_entry(entry_id):
    if not _csrf_ok():
        return _csrf_error()
    month = _budget_month(_piggy_payload().get("month"))
    return _piggy_entry_action(
        lambda: {"restored": db.undo_delete_piggy_entry(entry_id)},
        "undo",
        "Entry restored.",
        month,
    )


@app.route("/piggy/settings", methods=["POST"])
def update_piggy_settings():
    if not _csrf_ok():
        return _csrf_error()
    payload = _piggy_payload()
    month = _budget_month(payload.get("month"))
    try:
        bank = db.update_piggy_settings(
            name=payload.get("name"),
            daily_amount=payload.get("daily_amount"),
            contributor_me=payload.get("contributor_me"),
            contributor_her=payload.get("contributor_her"),
        )
    except db.PiggyValidationError as exc:
        return _piggy_failure(str(exc), month, 400, code="invalid")
    except db.SaveError as exc:
        return _piggy_failure(
            f"Could not save the settings - your change was NOT saved. {exc}.",
            month,
            500,
            code="not_saved",
        )
    except Exception:  # noqa: BLE001
        app.logger.exception("failed to save piggy settings")
        db.db.session.rollback()
        return _piggy_failure(
            "Could not save the settings - your change was NOT saved. "
            "Please check the database connection and try again.",
            month,
            500,
            code="not_saved",
        )
    return _piggy_ok("Piggy bank settings saved.", month, bank=bank)


@app.route("/piggy/export.csv")
def export_piggy_csv():
    """Download the visible piggy entries as CSV (never touches transactions)."""
    month = request.args.get("month") or None
    contributor = request.args.get("contributor") or "all"
    entry_type = request.args.get("type") or "all"
    rows = db.list_piggy_entries(
        month=month,
        contributor=contributor,
        entry_type=entry_type,
        newest_first=False,
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["date", "contributor", "type", "amount", "note", "created_at"])
    for entry in rows:
        writer.writerow(
            [
                entry["entry_date"],
                entry["contributor_name"],
                entry["entry_type"],
                entry["amount"],
                entry["note"],
                entry["created_at"],
            ]
        )
    stamp = date.today().strftime("%Y%m%d")
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="piggy_{stamp}.csv"'
        },
    )

# ---------------------------------------------------------------------------
# piggy bank PDF statements (redesigned)
# ---------------------------------------------------------------------------


def _piggy_statement_options(args):
    """Parse statement generation options from query/form args."""
    theme = str((args.get("theme") or "color")).strip().lower()
    if theme not in ("color", "bw", "black_white", "black-and-white", "mono", "grayscale", "print"):
        theme = "color"
    detail = str((args.get("detail") or "detailed")).strip().lower()
    if detail not in ("compact", "detailed"):
        detail = "detailed"
    include_entries_raw = args.get("include_entries")
    if include_entries_raw is None:
        include_entries = detail != "compact"
    else:
        include_entries = _as_bool(include_entries_raw)
    if detail == "compact":
        include_entries = False
    preview = _as_bool(args.get("preview"))
    contributor = (args.get("contributor") or "all").strip() or "all"
    if contributor not in ("me", "her", "all"):
        contributor = "all"
    month = _budget_month(args.get("month")) if args.get("month") else None
    date_from = (args.get("from") or args.get("date_from") or "").strip() or None
    date_to = (args.get("to") or args.get("date_to") or "").strip() or None
    # if explicit range provided, prefer it; else use month
    if not date_from and not date_to and not month:
        month = _budget_month()
    include_calendar = _as_bool(args.get("include_calendar", "1"))
    # "Calendar only / Calendar + entries"
    content_mode = str((args.get("content_mode") or args.get("calendar_mode") or "both")).strip().lower()
    if content_mode in ("calendar", "calendar_only", "calendar-only"):
        include_calendar = True
        include_entries = False
    elif content_mode in ("entries", "entries_only", "entries-only"):
        include_calendar = False
    highlight_missed = _as_bool(args.get("highlight_missed", "1"))
    return {
        "theme": "bw" if theme in ("bw", "black_white", "black-and-white", "mono", "grayscale", "print") else "color",
        "detail": detail,
        "include_entries": include_entries,
        "include_calendar": include_calendar,
        "highlight_missed": highlight_missed,
        "preview": preview,
        "contributor": contributor,
        "month": month,
        "date_from": date_from,
        "date_to": date_to,
    }


def _resolve_statement_period(opts):
    from datetime import datetime as _dt
    if opts.get("date_from") or opts.get("date_to"):
        start = opts.get("date_from") or opts.get("date_to")
        end = opts.get("date_to") or opts.get("date_from")
        ps = _dt.strptime(str(start)[:10], "%Y-%m-%d").date()
        pe = _dt.strptime(str(end)[:10], "%Y-%m-%d").date()
        if pe < ps:
            ps, pe = pe, ps
        label = f"{ps:%d %b %Y} – {pe:%d %b %Y}"
        return ps, pe, label
    month = opts.get("month") or _budget_month()
    first = date.fromisoformat(str(month)[:7] + "-01")
    if first.month == 12:
        next_first = date(first.year + 1, 1, 1)
    else:
        next_first = date(first.year, first.month + 1, 1)
    last = next_first - timedelta(days=1)
    return first, last, first.strftime("%B %Y")


def _collect_statement_data(opts):
    """Collect entries/totals for statement period & filters. Hash is over returned entries."""
    bank = db.ensure_piggy_bank()
    ps, pe, label = _resolve_statement_period(opts)
    contributor = opts.get("contributor") or "all"
    # entries in period (all contributors for totals context?) - respect contributor filter for statement view/totals
    entries = db.list_piggy_entries(
        date_from=ps.isoformat(),
        date_to=pe.isoformat(),
        contributor=contributor,
        newest_first=False,
    )
    # opening/closing for filtered scope: compute from all entries up to boundaries for same contributor scope
    all_rows = db.list_piggy_entries(contributor=contributor, newest_first=False)
    opening = Decimal("0.00")
    closing = Decimal("0.00")
    tdep = Decimal("0.00")
    twd = Decimal("0.00")
    for e in all_rows:
        d = date.fromisoformat(str(e["entry_date"])[:10])
        amt = Decimal(str(e["amount"]))
        signed = amt if e["entry_type"] == "deposit" else -amt
        if d < ps:
            opening += signed
        if d <= pe:
            closing += signed
        if ps <= d <= pe:
            if e["entry_type"] == "deposit":
                tdep += amt
            else:
                twd += amt
    # multi-month summary if spans > 1 month
    multi = []
    if (pe.year, pe.month) != (ps.year, ps.month):
        # iterate months in span
        cur = date(ps.year, ps.month, 1)
        endm = date(pe.year, pe.month, 1)
        from datetime import timedelta as _td
        def _month_end(d):
            if d.month == 12: return date(d.year, 12, 31)
            return date(d.year, d.month + 1, 1) - _td(days=1)
        while cur <= endm:
            ms = max(ps, cur)
            me = min(pe, _month_end(cur))
            mdep = Decimal("0.00"); mwd = Decimal("0.00"); mclose = Decimal("0.00")
            for e in all_rows:
                d = date.fromisoformat(str(e["entry_date"])[:10])
                amt = Decimal(str(e["amount"]))
                signed = amt if e["entry_type"] == "deposit" else -amt
                if d <= me:
                    mclose += signed
                if ms <= d <= me:
                    if e["entry_type"] == "deposit": mdep += amt
                    else: mwd += amt
            multi.append({"label": cur.strftime("%b %Y"), "month": cur.strftime("%Y-%m"), "deposits": str(mdep), "withdrawals": str(mwd), "net": str(mdep-mwd), "closing": str(mclose)})
            if cur.month == 12: cur = date(cur.year+1,1,1)
            else: cur = date(cur.year, cur.month+1,1)
    # statement number
    statement_no = db.next_piggy_statement_number(pe.year)
    bank_data = db.get_piggy_bank() or {"name": "Piggy Bank", "contributor_me": "Me", "contributor_her": "Her"}
    return {
        "bank": bank_data,
        "period_start": ps,
        "period_end": pe,
        "period_label": label,
        "statement_no": statement_no,
        "opening_balance": f"{opening:.2f}",
        "closing_balance": f"{closing:.2f}",
        "total_deposits": f"{tdep:.2f}",
        "total_withdrawals": f"{twd:.2f}",
        "entry_count": len(entries),
        "entries": entries,
        "multi_month_summary": multi,
        "contributor": contributor,
        "daily_target": str(bank_data.get("daily_amount") or "0"),
    }


def _build_piggy_statement_pdf_new(data, opts, statement_file_hash=""):
    from piggy_statement_pdf import build_statement_pdf
    from datetime import datetime as _dt
    return build_statement_pdf(
        bank=data["bank"],
        period_label=data["period_label"],
        period_start=data["period_start"],
        period_end=data["period_end"],
        statement_no=data["statement_no"],
        generated_at=_dt.now(),
        opening_balance=data["opening_balance"],
        closing_balance=data["closing_balance"],
        total_deposits=data["total_deposits"],
        total_withdrawals=data["total_withdrawals"],
        entries=data["entries"],
        include_entries=opts.get("include_entries", True),
        include_calendar=opts.get("include_calendar", True),
        highlight_missed=opts.get("highlight_missed", True),
        daily_target=data.get("daily_target"),
        detail=opts.get("detail", "detailed"),
        theme_name=opts.get("theme", "color"),
        contributor_filter=data.get("contributor"),
        statement_file_hash=statement_file_hash or "",
    )


def _statement_path(file_path):
    """Resolve a stored statement filename inside STATEMENTS_DIR only."""
    name = Path(str(file_path or "")).name
    if not name:
        return None
    target = (STATEMENTS_DIR / name).resolve()
    try:
        if target.parent != STATEMENTS_DIR.resolve():
            return None
    except OSError:
        return None
    return target


def _pdf_failure_response(opts, message):
    """Preview gets a styled HTML page; downloads get a toast on the piggy page."""
    month = opts.get("month") or _budget_month(request.args.get("month"))
    if opts.get("preview"):
        return render_template("pdf_error.html", message=message, month=month), 500
    flash(message, "error")
    return redirect(url_for("piggy", month=month))


@app.route("/piggy/statement.pdf")
def export_piggy_pdf():
    """Generate (or preview) a piggy-bank PDF statement with filters/options."""
    opts = _piggy_statement_options(request.args)

    if not PDF_DEPENDENCIES_OK:
        return _pdf_failure_response(opts, PDF_UNAVAILABLE_MESSAGE)

    try:
        data = _collect_statement_data(opts)
    except Exception:  # noqa: BLE001
        _log_pdf_exception("collect piggy statement data")
        return _pdf_failure_response(opts, PDF_DATA_ERROR_MESSAGE)

    try:
        pdf_bytes = _build_piggy_statement_pdf_new(data, opts, statement_file_hash="")
    except Exception:  # noqa: BLE001 - never a bare 500 or raw JSON
        _log_pdf_exception("build piggy bank PDF statement")
        return _pdf_failure_response(opts, PDF_ERROR_MESSAGE)

    digest = hashlib.sha256(pdf_bytes).hexdigest()
    # Inject the file hash into the verification box by rebuilding once. If that
    # rebuild fails, keep the first valid PDF and log the traceback; its stored
    # hash still matches the bytes that are downloaded.
    try:
        pdf_bytes = _build_piggy_statement_pdf_new(data, opts, statement_file_hash=digest)
        digest = hashlib.sha256(pdf_bytes).hexdigest()
    except Exception:  # noqa: BLE001
        _log_pdf_exception("rebuild piggy bank PDF statement with file hash")

    stamp = data["period_end"].strftime("%Y%m%d")
    safe_no = data["statement_no"].replace("/", "-")
    base_name = f"{safe_no}_{stamp}"

    if opts["preview"]:
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="{base_name}_preview.pdf"',
                "Cache-Control": "no-store",
            },
        )

    file_name = f"{base_name}_{secrets.token_hex(4)}.pdf"
    STATEMENTS_DIR.mkdir(parents=True, exist_ok=True)
    target = STATEMENTS_DIR / file_name
    temp_target = target.with_name(target.name + ".tmp")
    temp_target.write_bytes(pdf_bytes)
    os.replace(temp_target, target)

    try:
        db.save_piggy_statement(
            period_start=data["period_start"],
            period_end=data["period_end"],
            opening_balance=data["opening_balance"],
            closing_balance=data["closing_balance"],
            total_deposits=data["total_deposits"],
            total_withdrawals=data["total_withdrawals"],
            entry_count=data["entry_count"],
            file_name=file_name,
            file_path=file_name,
            file_sha256=digest,
        )
        # store statement number hint by renaming? no, keep file_name; we derive number from year+id; better embed in filename prefix already done
    except Exception:  # noqa: BLE001
        _log_pdf_exception("save piggy bank PDF statement record")
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return _pdf_failure_response(opts, PDF_ERROR_MESSAGE)

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{file_name}"',
            "Cache-Control": "no-store",
        },
    )


@app.route("/piggy/statements/<statement_id>/download")
def download_piggy_statement(statement_id):
    statement = db.get_piggy_statement(statement_id)
    if statement is None:
        return Response("That statement does not exist.", status=404, mimetype="text/plain")
    path = _statement_path(statement["file_path"])
    if path is None or not path.exists():
        return Response(
            "The statement file is missing.", status=404, mimetype="text/plain"
        )
    data = path.read_bytes()
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), statement["file_sha256"]):
        return Response(
            "The statement failed its integrity check and was not downloaded.",
            status=409,
            mimetype="text/plain",
        )
    return Response(
        data,
        mimetype="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{statement["file_name"]}"',
            "Cache-Control": "no-store",
        },
    )


@app.route("/piggy/statements/<statement_id>/verify")
def verify_piggy_statement(statement_id):
    statement = db.get_piggy_statement(statement_id)
    if statement is None:
        return jsonify(ok=False, error="That statement does not exist."), 404
    path = _statement_path(statement["file_path"])
    if path is None or not path.exists():
        return (
            jsonify(
                ok=False,
                error="The statement file is missing.",
                code="missing_file",
                statement=statement,
            ),
            404,
        )
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    matches = hmac.compare_digest(actual, statement["file_sha256"])
    return jsonify(
        ok=True,
        matches=matches,
        actual_sha256=actual,
        expected_sha256=statement["file_sha256"],
        file_name=statement["file_name"],
        generated_at=statement["generated_at"],
        entry_count=statement["entry_count"],
        statement_number=statement.get("statement_number"),
    )


# ---------------------------------------------------------------------------
# exports and backups
# ---------------------------------------------------------------------------

@app.route("/export/transactions.csv")
def export_transactions_csv():
    """Download every visible transaction as CSV."""
    rows = db.list_transactions()
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["id", "date", "category", "type", "amount", "description", "created_at"]
    )
    for t in rows:
        writer.writerow(
            [
                t["id"],
                t["txn_date"],
                t["category"],
                t["type"],
                f"{t['amount']:.2f}",
                t["description"],
                t["created_at"],
            ]
        )
    stamp = date.today().strftime("%Y%m%d")
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="transactions_{stamp}.csv"'
        },
    )


@app.route("/export/transactions.json")
def export_transactions_json():
    """Download every visible transaction as JSON."""
    payload = {
        "exported_at": date.today().isoformat(),
        "database": os.getenv("DB_NAME"),
        "transactions": [
            {
                "id": t["id"],
                "txn_date": t["txn_date"],
                "category": t["category"],
                "type": t["type"],
                "amount": str(t["amount"]),
                "description": t["description"],
                "created_at": t["created_at"],
            }
            for t in db.list_transactions()
        ],
    }
    stamp = date.today().strftime("%Y%m%d")
    return Response(
        json.dumps(payload, indent=2),
        mimetype="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="transactions_{stamp}.json"'
        },
    )


@app.route("/export/backup.sql")
def export_backup_sql():
    """Download a full database dump (MySQL or PostgreSQL)."""
    import backup as backup_tool

    try:
        config = backup_tool.read_config()
        data = backup_tool.dump_to_bytes(config=config)
    except Exception as exc:  # noqa: BLE001 - report, never leak tool errors
        try:
            detail = backup_tool._mask_credentials(exc, backup_tool.read_config())
        except Exception:  # noqa: BLE001 - never let logging break the response
            detail = "unexpected error"
        app.logger.error("Backup export failed: %s", detail)
        flash("Could not create the backup. Check the server logs for details.", "error")
        return redirect(url_for("transactions"))

    stamp = date.today().strftime("%Y%m%d_%H%M%S")
    name = config["name"]
    return Response(
        data,
        mimetype="application/sql",
        headers={
            "Content-Disposition": f'attachment; filename="{name}_{stamp}.sql"'
        },
    )


@app.errorhandler(404)
def not_found(_e):
    return render_template("error.html", code=404,
                           message="That page doesn't exist."), 404


@app.errorhandler(500)
def server_error(_e):
    return render_template("error.html", code=500,
                           message="Something went wrong on our side."), 500


def run_startup_backup():
    """Take a backup on startup when enabled. Never crashes the app."""
    if db.testing_enabled():
        print("Startup backup skipped (TESTING is set).")
        return None
    if not _env_flag("RUN_STARTUP_BACKUP", default=not _is_production()):
        print("Startup backup skipped (RUN_STARTUP_BACKUP is disabled).")
        return None
    try:
        import backup as backup_tool

        target, removed = backup_tool.backup_database()
        print(f"Startup backup written: {target}")
        for old in removed:
            print(f"  removed old backup: {old.name}")
        return target
    except Exception as exc:  # noqa: BLE001 - a failed backup must not stop the app
        try:
            detail = backup_tool._mask_credentials(exc, backup_tool.read_config())
        except Exception:  # noqa: BLE001 - never let logging break startup
            detail = "unexpected error"
        print(f"WARNING: startup backup FAILED: {detail}", flush=True)
        return None


def _env_flag(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _configure_logging():
    level = (os.getenv("LOG_LEVEL") or "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def initialize_app(run_backup=None, init_db=True):
    """Startup checks used by both local dev and production WSGI imports.

    - Connects to DB / ensures schema (idempotent, no destructive resets).
    - Checks PDF deps/assets.
    - Prints a startup report.
    - Optionally runs a startup backup (disabled by default in production).
    """
    _configure_logging()
    if init_db:
        db.init_db(app)

    check_pdf_dependencies()
    if PDF_DEPENDENCIES_OK:
        check_pdf_assets()

    with app.app_context():
        name, counts, report = db.startup_report()
        print("Startup database report:")
        print(report, flush=True)

    should_backup = _env_flag("RUN_STARTUP_BACKUP", default=not _is_production()) if run_backup is None else run_backup
    if should_backup:
        run_startup_backup()
    else:
        print("Startup backup skipped (disabled for this process).")
    return app


# Connect + initialize on import so python app.py, tests, and gunicorn wsgi:app all work.
# DB connection is required; startup backup is opt-in via RUN_STARTUP_BACKUP.
try:
    initialize_app(run_backup=_env_flag("RUN_STARTUP_BACKUP", default=not _is_production()))
except db.DatabaseUnavailable as exc:
    raise SystemExit(f"\n[FATAL] {exc}\n")

if __name__ == "__main__":
    debug = _env_flag("FLASK_DEBUG", default=False) and not _is_production()
    app.run(
        host=os.getenv("FLASK_HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "5000")),
        debug=debug,
    )
