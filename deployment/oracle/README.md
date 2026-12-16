# MoneyWise - Oracle Cloud (OCI) Deployment Guide

This guide deploys the **existing Flask MoneyWise app** (Flask + MySQL + Jinja2 + static JS/CSS) on Oracle Cloud Infrastructure using Always Free-eligible services where available.

## Target architecture

- **OCI Compute**: Ubuntu 22.04/24.04 ARM VM (Ampere A1 Flex, Always Free-eligible shape where available)
- **Web**: Nginx (HTTPS reverse proxy) -> Gunicorn (WSGI) -> Flask app (`wsgi:app`)
- **DB**: Oracle MySQL HeatWave (MySQL 8, Always Free-eligible configuration where available) on private networking
- **Backups**: MySQL backups + scheduled `mysqldump` to persistent VM storage (outside app temp dirs)

The legacy `src/` Node/Express prototype is **not deployed**.

## What was prepared in this repo

- `wsgi.py` - production WSGI entry point for Gunicorn.
- `deployment/oracle/gunicorn.conf.py` - Gunicorn config (binds localhost only).
- `deployment/oracle/moneywise.service` - systemd service.
- `deployment/oracle/nginx-moneywise.conf` - Nginx reverse proxy + static files + HTTPS template.
- `.env.example` - production-safe env var template (no secrets).
- `requirements.txt` - includes Gunicorn; PyMuPDF pinned to an ARM64-compatible version.
- App supports `DATABASE_URL` (recommended) or existing `DB_*` vars.
- Production safety: no Flask debug server, secure cookie settings in production, ProxyFix, basic security headers, no localhost redirect in production, health endpoints.

## 0) Local actions (before OCI)

1. Confirm repo state:
   ```powershell
   git status
   git branch --show-current
   ```
2. Do **not** commit `.env` or secrets.
3. Run local tests (requires a local MySQL test DB; see README/tests notes):
   ```powershell
   $env:TESTING='1'
   $env:DB_HOST='localhost'; $env:DB_PORT='3306'; $env:DB_USER='root'; $env:DB_PASSWORD='<local-db-password>'
   # DB_NAME defaults to money_tracker_test under TESTING
   .\.venv\Scripts\python.exe -m pytest tests -v
   ```
4. Quick sanity check:
   ```powershell
   .\.venv\Scripts\python.exe -m py_compile app.py db.py wsgi.py
   ```

## 1) Oracle Cloud Console actions (manual)

> Verify current Always Free eligibility/limits in the OCI Console for your tenancy/region before creating resources. Do not enable paid upgrades.

### 1.1 Networking (VCN)
1. Create a VCN with public subnet (for VM) and private subnet (for MySQL HeatWave) if using managed MySQL.
2. Security List / NSG for VM:
   - Ingress TCP 22 from **your admin IP only** (SSH).
   - Ingress TCP 80 from 0.0.0.0/0 (HTTP, for Let's Encrypt redirect).
   - Ingress TCP 443 from 0.0.0.0/0 (HTTPS).
   - Egress: allow required outbound (package updates, OS repos, OCSP/Let's Encrypt). For stricter setups, limit to needed destinations.
3. Security List / NSG for MySQL private endpoint:
   - Ingress TCP 3306 **only from VM subnet/NSG**.
   - No public ingress to MySQL.

### 1.2 Create MySQL HeatWave DB System (preferred)
1. OCI Console -> Databases -> MySQL HeatWave -> Create DB system.
2. Choose **MySQL HeatWave** configuration that is marked Always Free eligible in your console/region (availability varies).
3. Select MySQL 8.x.
4. Place in **private subnet**.
5. Set admin username/password (store securely; do not commit).
6. Disable/avoid paid HeatWave cluster nodes unless explicitly needed and paid (not needed for this app).
7. Configure automatic backups as available; note retention/limits.
8. After creation, note the **private IP/endpoint** and port (3306).

### 1.3 Create Compute VM
1. Compute -> Instances -> Create instance.
2. Image: Ubuntu 22.04 or 24.04 (ARM compatible).
3. Shape: **VM.Standard.A1.Flex** (Ampere ARM). Choose smallest viable OCPU/RAM (e.g. 1 OCPU / 6 GB if available) within Always Free limits/capacity.
4. Add your SSH public key.
5. Attach to public subnet; assign public IP.
6. Create boot volume with default/free-eligible size.

### 1.4 DNS (for HTTPS/custom domain)
1. Create an `A` record for `your-domain.example` to VM public IP.
2. Wait for DNS propagation before certbot.

## 2) VM setup (SSH into Ubuntu VM)

```bash
# SSH from your local machine
ssh ubuntu@<VM_PUBLIC_IP>
```

### 2.1 OS packages
```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip nginx git \
  build-essential pkg-config libffi-dev libssl-dev \
  libjpeg-dev zlib1g-dev libfreetype6-dev \
  mysql-client
# PyMuPDF/Pillow/reportlab wheels usually work on ARM64; system libs above help if a wheel is unavailable.
```

### 2.2 App user and directories
```bash
sudo adduser --system --group --home /opt/moneywise moneywise
sudo mkdir -p /opt/moneywise /etc/moneywise /var/lib/moneywise/backups /var/lib/moneywise/statements
sudo chown -R moneywise:www-data /opt/moneywise /var/lib/moneywise
sudo chmod 750 /etc/moneywise /var/lib/moneywise /var/lib/moneywise/backups
```

### 2.3 Deploy code
```bash
sudo -u moneywise git clone https://github.com/SarveshPatil4548/Money-tracker.git /opt/moneywise/app
# or copy a reviewed release; do not copy .env secrets into git
cd /opt/moneywise/app
sudo -u moneywise python3 -m venv /opt/moneywise/.venv
sudo -u moneywise /opt/moneywise/.venv/bin/pip install --upgrade pip
sudo -u moneywise /opt/moneywise/.venv/bin/pip install -r requirements.txt
```

### 2.4 Production environment file (manual, secret)
Create `/etc/moneywise/moneywise.env` (root-owned, readable by service user):

```bash
sudo nano /etc/moneywise/moneywise.env
sudo chown root:moneywise /etc/moneywise/moneywise.env
sudo chmod 640 /etc/moneywise/moneywise.env
```

Example contents (replace placeholders; no real secrets in repo):
```env
APP_ENV=production
FLASK_SECRET_KEY=<generate-a-long-random-secret>
DATABASE_URL=mysql+pymysql://moneywise_user:<PASSWORD>@<MYSQL_PRIVATE_IP>:3306/money_tracker?charset=utf8mb4
# Optional TLS CA cert path (if provided by OCI/MySQL)
# DB_SSL_CA=/etc/moneywise/mysql-ca.pem
DB_POOL_RECYCLE=280
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=5
DB_CONNECT_TIMEOUT=5
RUN_STARTUP_BACKUP=false
BACKUP_DIR=/var/lib/moneywise/backups
STATEMENTS_DIR=/var/lib/moneywise/statements
LOG_LEVEL=INFO
GUNICORN_BIND=127.0.0.1:8000
```

Generate a secret (local or VM):
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

## 3) Database setup (MySQL HeatWave)

Connect from the VM (private network) using mysql client:
```bash
mysql -h <MYSQL_PRIVATE_IP> -u <ADMIN_USER> -p
```

Create app DB/user (least privilege):
```sql
CREATE DATABASE IF NOT EXISTS money_tracker CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER IF NOT EXISTS 'moneywise_user'@'%' IDENTIFIED BY '<STRONG_PASSWORD>';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES
  ON money_tracker.* TO 'moneywise_user'@'%';
FLUSH PRIVILEGES;
```

Notes:
- Restrict MySQL user host to the VM private IP/CIDR if possible instead of `%`.
- The app creates missing tables/indexes on startup and seeds default categories only when the categories table is empty. It does **not** drop/truncate/reset data.
- Run one manual backup before first production start if migrating existing data.

## 4) Gunicorn + systemd

```bash
sudo cp /opt/moneywise/app/deployment/oracle/moneywise.service /etc/systemd/system/moneywise.service
# Edit paths/User if you used different locations
sudo systemctl daemon-reload
sudo systemctl enable --now moneywise
sudo systemctl status moneywise
sudo journalctl -u moneywise -f
```

Local VM check:
```bash
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/readyz
```

## 5) Nginx + HTTPS

```bash
sudo cp /opt/moneywise/app/deployment/oracle/nginx-moneywise.conf /etc/nginx/sites-available/moneywise
sudo ln -s /etc/nginx/sites-available/moneywise /etc/nginx/sites-enabled/moneywise
sudo nginx -t
sudo systemctl reload nginx
```

Install certbot (Ubuntu):
```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.example -d www.your-domain.example
```

Certbot updates Nginx SSL paths. Ensure port 80 is reachable for challenge/renewal.

## 6) OCI OS firewall (Ubuntu image)

```bash
sudo iptables -L -n
# If ufw is used:
# sudo ufw allow OpenSSH
# sudo ufw allow 'Nginx Full'
# sudo ufw enable
```
Also configure OCI Security List/NSG (cloud firewall) - both must allow 80/443.

## 7) Backups (manual + scheduled)

### Manual DB backup
```bash
sudo -u moneywise bash -lc 'cd /opt/moneywise/app && set -a && source /etc/moneywise/moneywise.env && set +a && /opt/moneywise/.venv/bin/python scripts/backup.py --keep 14 --dir /var/lib/moneywise/backups'
```

### Restore (safe process)
1. Restore into a **non-production** DB first:
   ```bash
   /opt/moneywise/.venv/bin/python scripts/restore.py /var/lib/moneywise/backups/<dump>.sql --target money_tracker_restore_test --dry-run
   /opt/moneywise/.venv/bin/python scripts/restore.py /var/lib/moneywise/backups/<dump>.sql --target money_tracker_restore_test
   ```
2. Verify row counts and app behavior.
3. Only if intentional, restore over production with `--force` (dangerous; replaces tables in dump).

### Automated cron (example)
```bash
sudo crontab -e -u moneywise
```
Add:
```cron
15 2 * * * cd /opt/moneywise/app && set -a && . /etc/moneywise/moneywise.env && set +a && /opt/moneywise/.venv/bin/python scripts/backup.py --keep 14 --dir /var/lib/moneywise/backups >> /var/lib/moneywise/backups/backup.log 2>&1
```

Also keep OCI MySQL HeatWave automatic backups enabled.

## 8) Updates / redeploy

```bash
cd /opt/moneywise/app
sudo -u moneywise git pull --ff-only
sudo -u moneywise /opt/moneywise/.venv/bin/pip install -r requirements.txt
sudo systemctl restart moneywise
sudo systemctl status moneywise
```

## 9) Health checks
- Liveness: `GET /healthz` -> 200 when process is up.
- Readiness: `GET /readyz` -> 200 when DB reachable, 503 otherwise.
- Legacy: `GET /health` -> minimal JSON status.

Use `/healthz` for process/liveness checks and `/readyz` for readiness/load balancer checks.

## 10) Troubleshooting
- App logs: `sudo journalctl -u moneywise -n 200 --no-pager`
- Nginx logs: `/var/log/nginx/error.log`
- DB connectivity: verify security rules/NSG, private IP, user grants, and `DATABASE_URL`.
- PDF deps: startup logs print missing PDF libs; install `requirements.txt` and system libs.
- Never run with `FLASK_DEBUG=1` in production.