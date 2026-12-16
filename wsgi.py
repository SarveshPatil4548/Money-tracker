"""WSGI entry point for production servers (Gunicorn).

Usage:
    gunicorn --config deployment/oracle/gunicorn.conf.py wsgi:app

This imports the existing Flask app without using Flask's development server.
"""
from app import app  # noqa: F401

# Gunicorn looks for "application" by convention in some setups; expose both.
application = app