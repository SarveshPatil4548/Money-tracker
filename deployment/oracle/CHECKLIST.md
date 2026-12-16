# OCI deployment checklist

## Local (before cloud)
- [ ] `git status` reviewed; no secrets staged
- [ ] `.env` not committed
- [ ] `python -m pytest tests -v` (against `money_tracker_test`)
- [ ] `python -m py_compile app.py db.py wsgi.py scripts/backup.py scripts/restore.py deployment/oracle/gunicorn.conf.py`

## Oracle Cloud Console (manual)
- [ ] Confirm Always Free eligibility/capacity in selected region
- [ ] Create VCN/subnets/security rules (80/443 public, 22 admin-only, 3306 private-only)
- [ ] Create MySQL HeatWave DB (private endpoint)
- [ ] Create Ubuntu ARM A1 VM + SSH key
- [ ] Create DNS A record for domain

## VM (manual)
- [ ] Install OS packages + Python venv deps
- [ ] Create `/etc/moneywise/moneywise.env` with strong `FLASK_SECRET_KEY` and `DATABASE_URL`
- [ ] Configure systemd service and start Gunicorn
- [ ] Configure Nginx and Let's Encrypt
- [ ] Verify `curl http://127.0.0.1:8000/readyz`
- [ ] Verify public HTTPS URL

## Database (manual)
- [ ] Create DB/user with least privilege
- [ ] Confirm app startup created missing tables only (no data reset)
- [ ] Run backup before/after migration cutover

## Backups (manual)
- [ ] Configure OCI MySQL automatic backups
- [ ] Configure cron for `scripts/backup.py` to persistent path
- [ ] Test restore into non-production DB