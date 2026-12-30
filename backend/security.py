"""Small amounts of persistent, local state for a single VM deployment."""

import hashlib
import hmac
import sqlite3
import time
from contextlib import closing, contextmanager
from ipaddress import ip_address
from pathlib import Path

from flask import current_app, g, jsonify, request

QUERY_ENDPOINTS = {
    "influxdb.ws_data",
    "influxdb.cml_data",
    "influxdb.cml_activity",
    "mariadb.links",
    "mariadb.get_weather_stations",
    "chmi_img.proxy_list",
    "chmi_img.proxy_availability",
    "chmi_img.proxy_drywet",
}


@contextmanager
def state():
    with closing(sqlite3.connect(current_app.config["SECURITY_DB"])) as conn, conn:
        yield conn


def revoke_local(identifier, expires_at):
    with state() as conn:
        conn.execute(
            "DELETE FROM dev_revocations WHERE expires <= ?", (int(time.time()),)
        )
        conn.execute(
            "INSERT OR IGNORE INTO dev_revocations VALUES (?, ?)",
            (identifier, int(expires_at.timestamp())),
        )


def locally_revoked(jti, session_id):
    with state() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM dev_revocations WHERE identifier IN (?, ?) AND expires > ?",
                (jti, session_id, int(time.time())),
            ).fetchone()
            is not None
        )


def limited(scope, identity, maximum, seconds=60):
    # Bound keys and avoid retaining usernames and client addresses in the counters.
    digest = hmac.new(
        current_app.config["JWT_SECRET_KEY"].encode(),
        f"{scope}:{identity}".encode(),
        hashlib.sha256,
    ).hexdigest()
    now = int(time.time())
    with state() as conn:
        conn.execute("DELETE FROM limits WHERE expires <= ?", (now,))
        conn.execute(
            """INSERT INTO limits VALUES (?, 1, ?)
            ON CONFLICT(key) DO UPDATE SET attempts = attempts + 1""",
            (digest, now + seconds),
        )
        attempts, expires = conn.execute(
            "SELECT attempts, expires FROM limits WHERE key = ?", (digest,)
        ).fetchone()
    if attempts > maximum:
        return (
            jsonify(
                message="Too many attempts. Try again shortly.", code="rate_limited"
            ),
            429,
            {"Retry-After": str(expires - now)},
        )
    return None


def client_address():
    peer = request.remote_addr
    if current_app.config["TRUST_LOCAL_PROXY"] and peer in {"127.0.0.1", "::1"}:
        try:
            return str(ip_address(request.headers.get("X-Real-IP", "")))
        except ValueError:
            pass
    return peer


def init_security(app):
    path = Path(
        app.config["SECURITY_DB"] or Path(app.instance_path) / "security.sqlite"
    )
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    app.config["SECURITY_DB"] = path
    with app.app_context(), state() as conn:
        if app.config["READ_ONLY_DEV"]:
            conn.execute("""CREATE TABLE IF NOT EXISTS dev_revocations (
                identifier TEXT PRIMARY KEY, expires INTEGER NOT NULL)""")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS limits (
                key TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS limits_expiry ON limits(expires);
            CREATE TABLE IF NOT EXISTS admin_events (
                id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                actor INTEGER, action TEXT NOT NULL, target INTEGER, status INTEGER NOT NULL);
        """)

    @app.before_request
    def limit_requests():
        if request.method == "OPTIONS":
            return None
        if request.endpoint == "auth.login":
            return limited("login", client_address(), 30)
        if request.endpoint in QUERY_ENDPOINTS or request.path.startswith(
            "/api/admin/"
        ):
            return limited("queries", client_address(), 180)
        return None

    @app.after_request
    def audit(response):
        if request.endpoint == "auth.login" and response.status_code >= 400:
            app.logger.warning("Login denied status=%s", response.status_code)
        if g.get("actor") is not None:
            actor = g.get("actor")
            target = g.get("created_id", (request.view_args or {}).get("user_id"))
            with state() as conn:
                conn.execute(
                    """INSERT INTO admin_events(actor, action, target, status)
                    VALUES (?, ?, ?, ?)""",
                    (actor, request.endpoint, target, response.status_code),
                )
        return response
