# Linux VM deployment

A systemd timer checks the public frontend and backend `main` branches
over HTTPS every minute. A change to either builds a paired release.
The private design submodule uses a read-only SSH deploy key and the
exact revision recorded in the frontend.
The web API runs under Waitress on `127.0.0.1:5001`. The radar API keeps
`127.0.0.1:5000`. No inbound webhook or GitHub token is needed.
Protect `main` and review updates before merging. Anyone who can change the
deployed application can use the runtime account's database privileges.

## First installation

Use Debian or Ubuntu with systemd and Python 3.10 through 3.13. Install [Bun](https://bun.sh/) for Linux first. The build was tested with
Bun 1.3.12 and needs no separate Node installation. The VM needs outbound
HTTPS, SSH to GitHub and an existing nginx HTTPS site. The updater always
fetches GitHub, even when installed from another checkout.

```sh
sudo apt update
sudo apt install python3 python3-venv git curl ca-certificates sudo tar openssh-client nginx
# Skip this copy if Bun is already installed here.
sudo install -m 0755 "$(command -v bun)" /usr/local/bin/bun
git clone https://github.com/TelcoSense/telcosense-webapp-backend.git
cd telcosense-webapp-backend
sudo bash deploy/install.sh
sudoedit /etc/telcosense-webapp/config.ini
```

Add the printed public key to the [design repository deploy keys](https://github.com/TelcoSense/telcosense-design/settings/keys)
with write access disabled. Keep the private key on this VM.
The installer preserves the key on subsequent runs.

The installer creates separate runtime and updater users, installs a
root-owned updater script and grants its user permission to restart only
the web API. It preserves an existing config. Keep the config owned by
`root:telcosense-webapp` with mode `0640`. The updater tests use synthetic
settings. Never put credentials in the checkout, unit files or GitHub.

* Generate a fresh JWT secret with `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`.
  Keep secure cookies enabled and leave CORS origins blank for same-origin HTTPS.
* Keep `URL=127.0.0.1:3306` in `[mariadb]` for production on the same VM.
  The application and both metadata schemas use this server. Keep port
  3306 closed to the public internet. If VPN developers need access,
  restrict the private listener to the VPN and use separate read-only accounts.
  Grant the runtime account read and write access to `users` and `auth_blocklist`,
  read access to `calculations`, and read access to the mapped tables in
  `chmi_metadata` and `cml_metadata`. Use a separate account for schema changes.
* Use the same InfluxDB organization and URLs in development and production.
  Use HTTPS when available and keep private HTTP traffic on trusted networks.
  Restrict the public read token to `chmi_data` and the internal read token
  to `realtime_cbl` and `telcorain_output`.
* Keep `CHMI_IMG_API=http://127.0.0.1:5000` for the standard radar installation.
  Allow loopback and authorized VPN clients in the radar service. No image archive permissions
  are needed by the web API.
* Stop old webapp Celery workers and disable their supervisor entries before
  switching traffic. The new service cannot stop processes from an old
  installation. Preserve queued work and output directories for review.

## Database preparation

An existing installation needs no new columns for this release. Back up
the application database. Run `python db_check.py` from a configured
checkout and reconcile any schema differences first. The updater never
runs migrations.

For a new installation, provision an empty database with the DBA account.
From a trusted checkout with the dependencies installed, point
`TELCOSENSE_CONFIG` at a separate temporary config with schema creation
privileges. Run these commands **only for a new application database**.

```sh
python db_create.py
python - <<'PY'
from backend import create_app, db
with create_app().app_context():
    db.create_all(bind_key=None)
PY
python register_user.py --admin initial-admin
```

The metadata databases and InfluxDB buckets are provisioned by their owners.
Keep the DBA config outside the runtime installation.

## Administrator access

Administrators sign in with their username and password. Changes to an
account require confirmation with the administrator's password. Password
or administrator status changes invalidate existing sessions.

The service stores rate counters and authenticated administrator events
in `/var/lib/telcosense-webapp/security.sqlite` across releases. Keep the
directory private. Monitor disk usage, failed logins and HTTP 429 responses.
Choose an audit retention period and export records to protected storage.
With the SQLite command line tools installed, inspect recent events with

```sh
sudo sqlite3 -readonly /var/lib/telcosense-webapp/security.sqlite 'SELECT created_at, actor, action, target, status FROM admin_events ORDER BY id DESC LIMIT 50'
```

## Activate and verify

```sh
sudo systemctl start telcosense-webapp-deploy.service
sudo systemctl status telcosense-webapp.service
curl -fsS http://127.0.0.1:5001/healthz
curl -fsS http://127.0.0.1:5001/api/version
curl -fsS 'http://127.0.0.1:5001/api/maxz/list?day=latest'
curl -fsS 'http://127.0.0.1:5001/api/tempchmi/list?day=latest'
cd /opt/telcosense-webapp/current
sudo -u telcosense-webapp env TELCOSENSE_CONFIG=/etc/telcosense-webapp/config.ini TELCOSENSE_SECURITY_DB=/var/lib/telcosense-webapp/security.sqlite .venv/bin/python db_check.py
```

The health response identifies the running Git commit. It checks startup
independently of database connectivity and radar availability. The database
check issues read-only queries and prints aggregate counts. Run it off peak
on large tables. Configure [nginx](#https-frontend) and check login, station and link charts through the HTTPS
frontend before enabling the timer.

```sh
sudo systemctl enable --now telcosense-webapp-deploy.timer
sudo systemctl list-timers telcosense-webapp-deploy.timer
sudo journalctl -u telcosense-webapp-deploy.service -u telcosense-webapp.service -n 100
```

## HTTPS frontend

Route only `/api/` to the web API on port 5001, preserving the prefix.
Keep radar and the health endpoint local. Configure request throttling at
the trusted edge. Example nginx directives for an existing TLS site follow.
Tune limits for shared client addresses and map playback. When a load balancer
precedes nginx, configure trusted client IP handling there first.

The installed snippets serve only `/opt/telcosense-webapp/current/public`
and proxy API requests to the local backend. Replace existing conflicting
root and location directives. Keep the TLS settings in the existing site.
Set `TRUST_LOCAL_PROXY=true` only when the local proxy overwrites
`X-Real-IP` on every API request as shown. Otherwise all requests through
that proxy share one address. The app allows 30 login submissions per
address, 10 per account, 15 password confirmations per administrator
and 180 combined query and admin requests per address in 60 second windows.

```nginx
# In the http block, once
include /etc/telcosense-webapp/nginx-http.conf;

# In the HTTPS server block for this site
include /etc/telcosense-webapp/nginx-site.conf;
```

Validate and reload with `sudo nginx -t && sudo systemctl reload nginx`.
Check `/`, `/rain` and `/temp` over HTTPS. Compare both displayed build IDs
with the first seven characters of each revision in
`readlink /opt/telcosense-webapp/current`.

## Updates and recovery

When changing `requirements.txt`, run `python deploy/lock.py` from a
trusted checkout. Review and include the matching Linux wheel checksums
in `deploy/requirements.lock`. The updater uses pip hash verification.

Each revision pair gets a virtual environment, a dependency check and the
backend tests. Bun exports the design package, installs the frozen lockfile,
type-checks and builds the frontend. The public directory contains only built
assets. Both versions use Git commit IDs. Bump `backend/version.py` and the
frontend `package.json` independently for new releases. A failed build leaves the running release in place.
A symlink switch and service restart activate a passing build. Failed
startup or a mismatched revision restores the previous release, or leaves
the service inactive on a first install. A pending switch is recovered
before the next fetch. The updater keeps the previous successful release.

* To pause updates run `sudo systemctl disable --now telcosense-webapp-deploy.timer`.
  Wait for any running deploy service to finish.
* For a functional regression that passed startup, revert the affected change
  on `main` and run `sudo systemctl start telcosense-webapp-deploy.service`.
* A failed activation is skipped until `main` changes. After correcting the
  cause, retry the same commit with
  `sudo rm -f /opt/telcosense-webapp/failed` and start the deploy service.
  If recovery failed, inspect the journal and preserve `pending` for retry.
* Restart `telcosense-webapp.service` after changing config. Re-run the installer
  from a reviewed checkout for changes to units, sudoers or the updater itself.

To exercise the release switch offline run `bash deploy/test-deploy.sh`.
It uses temporary Git repositories and simulated builds, systemd and HTTP checks.
