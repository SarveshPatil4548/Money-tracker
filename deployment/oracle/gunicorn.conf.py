# Gunicorn config for MoneyWise (Oracle VM / Ubuntu)
# Bind to localhost; Nginx terminates HTTPS and proxies to this port.
import multiprocessing
import os

bind = os.getenv("GUNICORN_BIND", "127.0.0.1:8000")
workers = int(os.getenv("GUNICORN_WORKERS", str(min(4, (multiprocessing.cpu_count() * 2) + 1))))
worker_class = "sync"
threads = int(os.getenv("GUNICORN_THREADS", "2"))
timeout = int(os.getenv("GUNICORN_TIMEOUT", "60"))
graceful_timeout = 30
keepalive = 5
accesslog = "-"
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "info").lower()
capture_output = True

# IMPORTANT: preload_app=False keeps DB connections per worker process.
preload_app = False