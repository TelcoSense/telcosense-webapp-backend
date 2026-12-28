"""Loopback development server for the live VPN data sources."""

from argparse import ArgumentParser
from pathlib import Path

from flask import Flask, jsonify
from sqlalchemy import select, text
from waitress import serve

from backend import create_app, db
from backend.app_config import load_settings, radar_origin, read_config
from backend.chmi_img import proxy_file, proxy_list
from backend.db_models import User

CONFIG = Path(__file__).with_name("config.dev.ini")


def radar_preview(path):
    """Serve only public imagery when database credentials are unavailable."""
    app = Flask(__name__)
    app.config["CHMI_IMG_API"] = radar_origin(read_config(path), development=True)
    app.add_url_rule("/api/<datatype>/list", view_func=proxy_list)
    app.add_url_rule("/api/<datatype>/<filename>", view_func=proxy_file)

    @app.get("/api/weather-stations")
    def no_stations():
        return jsonify([])

    @app.post("/api/login")
    def no_login():
        return jsonify(message="Sign-in is disabled in radar-only preview mode."), 503

    return app


def check_sources(app):
    """Check permissions without printing credentials, account names or observations."""
    with app.app_context():
        for key, engine in db.engines.items():
            tables = (
                [User.__table__] if key is None else db.metadatas[key].sorted_tables
            )
            print(f"Checking MariaDB {key or 'users'}")
            with engine.connect() as conn:
                if conn.scalar(text("SELECT @@session.tx_read_only")) != 1:
                    raise RuntimeError("Read-only transaction mode is required")
                for table in tables:
                    conn.execute(select(table).limit(0))
            print(f"MariaDB {key or 'users'} readable in read-only mode")
        for source, bucket, measurement in (
            ("public", "chmi_data", "T"),
            ("internal", "realtime_cbl", "summit"),
            ("internal", "telcorain_output", "telcorain"),
        ):
            print(f"Checking InfluxDB {bucket} with {measurement}")
            api = app.extensions[f"influx_{source}"].query_api()
            # Sample one measurement to avoid scanning every telemetry series.
            tables = api.query(
                'from(bucket: bucketName) |> range(start: -15m) '
                '|> filter(fn: (r) => r._measurement == sample) |> limit(n: 1) '
                '|> keep(columns: ["_time"]) |> group() |> limit(n: 1)',
                params={"bucketName": bucket, "sample": measurement},
            )
            print(
                f"InfluxDB {bucket} readable",
                "with recent data" if tables else "with no sample in the last 15 minutes",
            )
    client = app.test_client()
    for product in ("maxz", "tempchmi"):
        print(f"Checking radar service {product}")
        result = client.get(f"/api/{product}/list?day=latest")
        if result.status_code != 200:
            raise RuntimeError(f"{product} list failed")
        print(f"Radar service {product} returned {len(result.json)} frames")


def main():
    parser = ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check read access and exit")
    mode.add_argument(
        "--radar-only",
        action="store_true",
        help="Preview live images without database credentials",
    )
    args = parser.parse_args()
    if not CONFIG.exists():
        parser.error("Create config.dev.ini following README.md")
    if args.radar_only:
        app = radar_preview(CONFIG)
        print("Radar only. Sign-in and database features are disabled.", flush=True)
    else:
        config = read_config(CONFIG)
        missing = [
            key
            for section, keys in (
                ("mariadb", ("USER", "PASSWORD", "DB_NAME", "URL")),
                (
                    "influxdb",
                    (
                        "URL_PUBLIC",
                        "URL_INTERNAL",
                        "TOKEN_PUBLIC_READ",
                        "TOKEN_INTERNAL_READ",
                        "ORG",
                    ),
                ),
                ("auth", ("JWT_SECRET_KEY",)),
            )
            for key in keys
            if not config.get(section, key, fallback="")
        ]
        if missing:
            parser.error("Complete config.dev.ini fields " + ", ".join(missing))
        app = create_app(load_settings(CONFIG, development=True))
        if args.check:
            try:
                check_sources(app)
            except Exception as error:
                # Database exceptions may include connection details and response bodies.
                code = (
                    getattr(error, "status", None)
                    or getattr(getattr(error, "orig", None), "args", [None])[0]
                )
                message = f"Read check failed ({type(error).__name__})"
                if isinstance(code, int):
                    message += f" with code {code}"
                raise SystemExit(message) from None
            finally:
                for source in ("public", "internal", "activity"):
                    app.extensions[f"influx_{source}"].close()
            return
    print("Serving development API on http://127.0.0.1:5001", flush=True)
    serve(app, host="127.0.0.1", port=5001, threads=8, max_request_body_size=512 * 1024)


if __name__ == "__main__":
    main()
