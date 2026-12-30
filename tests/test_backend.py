import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from influxdb_client.client.flux_table import FluxRecord

from backend import create_app, db
from backend.app_config import load_settings
from backend.auth import hash_password
from backend.db_models import AuthBlocklist, Calculation, LinkAccessType, User
from backend.db_models_cml import Link, Site, TechnologiesInfluxMapping, Technology
from backend.security import state
from backend.version import RELEASE, version
from db_check import check_schema, indicators

WINDOW = {"start": "2026-01-01T00:00:00Z", "stop": "2026-01-02T00:00:00Z"}
PASSWORD = "a temporary test password"


def settings():
    return dict(
        TESTING=True,
        BCRYPT_LOG_ROUNDS=4,
        JWT_SECRET_KEY="test" * 10,
        SQLALCHEMY_DATABASE_URI="sqlite://",
        SQLALCHEMY_BINDS={"ws": "sqlite://", "cml": "sqlite://"},
        INFLUXDB=dict(
            url_public="http://localhost",
            url_internal="http://localhost",
            token_public_read="x",
            token_internal_read="x",
            org="test",
        ),
    )


def record(name, field, value, **tags):
    return FluxRecord(
        0,
        {
            "_time": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "_measurement": name,
            "_field": field,
            "_value": value,
            **tags,
        },
    )


class BackendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = create_app(
            dict(settings(), SECURITY_DB=Path(folder.name) / "test.db")
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            for name in ("admin", "full", "basic", "none"):
                db.session.add(
                    User(
                        username=name,
                        password=hash_password(PASSWORD),
                        is_admin=name == "admin",
                        calculation_access=True,
                        link_access=name in ("basic", "full"),
                        link_access_type=LinkAccessType.BASIC
                        if name == "basic"
                        else LinkAccessType.FULL,
                    )
                )
            db.session.add(
                Link(
                    id=7,
                    ip_address_A="192.0.2.1",
                    ip_address_B="192.0.2.2",
                    site_A=Site(x_coordinate=11, y_coordinate=50),
                    site_B=Site(x_coordinate=13, y_coordinate=49),
                    import_time=datetime.now(timezone.utc),
                    technology=Technology(
                        influx_mapping=TechnologiesInfluxMapping(
                            measurement="ceragon_ip_10", ip_tag="agent_host"
                        )
                    ),
                )
            )
            db.session.commit()
        self.api = Mock()
        self.app.extensions["influx_internal"].query_api = Mock(return_value=self.api)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            for engine in db.engines.values():
                engine.dispose()

    def test_public_version(self):
        response = self.client.get("/api/version")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        revision = self.client.get("/healthz").text
        self.assertEqual(response.json, {"version": version(revision)})
        self.assertEqual(version("0123456789" * 4), f"v{RELEASE}+0123456")
        self.assertEqual(version("dev"), f"v{RELEASE}-dev")

    def login(self, name, client=None):
        client = client or self.client
        response = client.post(
            "/api/login", json=dict(username=name, password=PASSWORD)
        )
        self.assertEqual(response.status_code, 200)
        return {"X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value}

    def test_admin_password_login(self):
        rejected = self.client.post(
            "/api/login", json=dict(username="admin", password="incorrect")
        )
        self.assertEqual(rejected.status_code, 401)
        self.assertIsNone(self.client.get_cookie("access_token_cookie", path="/api/"))
        self.login("admin")
        self.assertTrue(self.client.get("/api/login-check").json["is_admin"])
        self.assertEqual(self.client.get("/api/admin/users").status_code, 200)

    def test_admin_confirmation_and_audit(self):
        headers = self.login("admin")
        url = "/api/admin/users/2"
        for value, expected in [(None, 403), ("wrong", 403), (PASSWORD, 200)]:
            response = self.client.patch(
                url, headers=headers, json=dict(org="Test", admin_password=value)
            )
            self.assertEqual(response.status_code, expected)
            with self.app.app_context():
                self.assertEqual(
                    db.session.get(User, 2).org, "Test" if expected == 200 else "BUT"
                )
        with self.app.app_context(), state() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT actor, action, target, status FROM admin_events ORDER BY id"
                ).fetchall(),
                [(1, "auth.update_user", 2, status) for status in (403, 403, 200)],
            )
            self.assertNotIn(PASSWORD, str(list(conn.iterdump())))

    def test_throttle(self):
        body = dict(username="admin", password="incorrect")
        with (
            patch("time.time", return_value=1800000000),
            patch.object(self.app.logger, "warning"),
        ):
            for n in range(10):
                self.assertEqual(
                    self.client.post(
                        "/api/login",
                        json=body,
                        environ_base={"REMOTE_ADDR": f"192.0.2.{n}"},
                    ).status_code,
                    401,
                )
            response = self.client.post("/api/login", json=body)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers["Retry-After"], "60")
        with patch("time.time", return_value=1800000061):
            self.login("admin")

    def test_proxy_address(self):
        from backend.security import client_address

        for trusted, peer, expected in [
            (False, "127.0.0.1", "127.0.0.1"),
            (True, "127.0.0.1", "192.0.2.1"),
            (True, "192.0.2.2", "192.0.2.2"),
        ]:
            self.app.config["TRUST_LOCAL_PROXY"] = trusted
            with self.app.test_request_context(
                headers={"X-Real-IP": "192.0.2.1"}, environ_base={"REMOTE_ADDR": peer}
            ):
                self.assertEqual(client_address(), expected)

    def test_db_report(self):
        with self.app.app_context(), patch("builtins.print"):
            check_schema()
            values = list(dict(indicators()).values())
            self.assertEqual(values, [2, 0, 0, 0, 0, 0, 0, 0])

    def test_history_preserved_on_account_removal(self):
        with self.app.app_context():
            start = datetime.now(timezone.utc)
            db.session.add(
                Calculation(
                    user_id=2,
                    name="archive",
                    start=start,
                    end=start + timedelta(hours=1),
                )
            )
            db.session.commit()
        headers = self.login("admin")
        result = self.client.delete(
            "/api/admin/users/2", headers=headers, json={"admin_password": PASSWORD}
        )
        self.assertEqual(result.status_code, 409)
        with self.app.app_context():
            self.assertEqual(Calculation.query.count(), 1)

    def test_auth_permissions(self):
        self.assertEqual(self.client.get("/api/links").json, [])
        self.assertEqual(self.client.post("/api/cmldata").status_code, 401)
        headers = self.login("none")
        self.assertIsNone(self.client.get("/api/login-check").json["link_access_type"])
        self.assertEqual(self.client.get("/api/links").json, [])
        for path in ("cmldata", "cmldatapublic", "cml-activity"):
            self.assertEqual(
                self.client.post("/api/" + path, headers=headers).status_code, 403
            )
        for path in ("admin/users", "drywet", "cml-activity"):
            self.assertEqual(self.client.get("/api/" + path).status_code, 403)
        self.api.query.assert_not_called()

    def test_csrf_logout_and_revocation(self):
        headers = self.login("admin")
        self.assertEqual(self.client.post("/api/logout").status_code, 401)
        self.assertEqual(self.client.get("/api/admin/users").status_code, 200)
        self.assertEqual(
            self.client.post("/api/logout", headers=headers).status_code, 200
        )
        self.assertEqual(self.client.get("/api/login-check").status_code, 401)
        with self.app.app_context():
            self.assertIsNotNone(AuthBlocklist.query.one().session_id)

    def test_read_only_development_login_and_logout(self):
        # The local signing key and state are separate from production.
        dev = create_app(
            dict(
                settings(),
                READ_ONLY_DEV=True,
                SECURITY_DB=self.app.config["SECURITY_DB"],
            )
        )
        with dev.app_context():
            # Deliberately omit the MariaDB blocklist and all other application tables.
            User.__table__.create(db.engine)
            db.session.add(
                User(username="admin", password=hash_password(PASSWORD), is_admin=True)
            )
            db.session.commit()
            client = dev.test_client()
            headers = self.login("admin", client)
            self.assertEqual(client.get("/api/admin/users").status_code, 200)
            result = client.post(
                "/api/admin/users",
                json={
                    "username": "other",
                    "admin_password": PASSWORD,
                    "generate_password": True,
                },
                headers=headers,
            )
            self.assertEqual(result.status_code, 403)
            self.assertEqual(result.json["code"], "read_only")
            self.assertEqual(User.query.count(), 1)
            token = client.get_cookie("access_token_cookie", path="/api/").value
            dev.config["JWT_SESSION_REFRESH_THRESHOLD"] = timedelta(hours=2)
            self.assertEqual(client.get("/api/links").status_code, 200)
            rotated = client.get_cookie("access_token_cookie", path="/api/").value
            self.assertNotEqual(token, rotated)
            stale = dev.test_client()
            stale.set_cookie("access_token_cookie", token, path="/api/")
            self.assertEqual(stale.get("/api/login-check").status_code, 401)
            headers = {"X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value}
            self.assertEqual(
                client.post("/api/logout", headers=headers).status_code, 200
            )
            stale.set_cookie("access_token_cookie", rotated, path="/api/")
            self.assertEqual(stale.get("/api/login-check").status_code, 401)
            db.session.remove()
            db.engine.dispose()

    def test_password_reset_ends_existing_sessions(self):
        other = self.app.test_client()
        self.login("full", other)
        headers = self.login("admin")
        response = self.client.post(
            "/api/admin/users/2/reset-password",
            headers=headers,
            json={"admin_password": PASSWORD},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(other.get("/api/login-check").status_code, 401)

    def test_rotation(self):
        self.app.config["JWT_SESSION_REFRESH_THRESHOLD"] = timedelta(hours=2)
        self.login("basic")
        before = self.client.get_cookie("access_token_cookie", path="/api/").value
        self.assertEqual(self.client.get("/api/links").status_code, 200)
        self.assertNotEqual(
            before, self.client.get_cookie("access_token_cookie", path="/api/").value
        )
        self.assertEqual(self.client.get("/api/login-check").status_code, 200)
        with self.app.app_context():
            entry = AuthBlocklist.query.one()
            self.assertLess(entry.expires_at - entry.created_at, timedelta(hours=2))

    def test_disabled_historic(self):
        headers = self.login("full")
        self.assertFalse(self.client.get("/api/login-check").json["calculation_access"])
        self.assertEqual(self.client.get("/api/rain-calculations").json, [])
        self.assertEqual(
            self.client.post(
                "/api/start-rain-calculation", headers=headers
            ).status_code,
            503,
        )
        self.assertEqual(
            self.client.delete("/api/rain-calculations/1", headers=headers).status_code,
            503,
        )
        self.assertEqual(self.client.get("/api/intensities/x/list").status_code, 404)
        self.assertEqual(self.client.get("/api/sum/1/x/image.png").status_code, 404)
        with self.app.app_context():
            self.assertEqual(Calculation.query.count(), 0)

    def test_basic_predictions(self):
        headers = self.login("basic")
        self.assertEqual(
            self.client.get("/api/links").json,
            [{"id": 7, "center_x": 12, "center_y": 49.5}],
        )
        self.assertEqual(
            self.client.post("/api/cmldata", headers=headers).status_code, 403
        )
        self.api.query.return_value = [
            SimpleNamespace(
                records=[
                    record("telcorain", "rain_intensity", 3.2),
                    record("telcotemp", "temperature", -5.3, side="B"),
                ]
            )
        ]
        response = self.client.post(
            "/api/cmldatapublic", headers=headers, json=dict(WINDOW, cmlId="7")
        )
        self.assertEqual(response.json["rain_intensity"], [3.2])
        self.assertEqual(response.json["temp_pred_a"], [None])
        self.assertEqual(response.json["temp_pred_b"], [-5.3])
        self.assertNotIn("trsl_a", response.json)
        self.assertEqual(self.api.query.call_args.kwargs["params"]["linkId"], "7")

    def test_full_metadata_and_series(self):
        headers = self.login("full")
        address = self.client.get("/api/links").json[0]["ip_address_A"]
        self.api.query.side_effect = [
            [
                SimpleNamespace(
                    records=[
                        record("ceragon_ip_10", "Teplota", 8.3, agent_host=address),
                        record(
                            "ceragon_ip_10", "PrijimanaUroven", -60, agent_host=address
                        ),
                        record(
                            "ceragon_ip_10", "VysilaciVykon", 10, agent_host=address
                        ),
                    ]
                )
            ],
            [],
        ]
        response = self.client.post(
            "/api/cmldata",
            headers=headers,
            json=dict(WINDOW, cmlId=7, ipA="unused", tech="unused"),
        )
        self.assertEqual(response.json["trsl_a"], [70])
        self.assertEqual(response.json["trsl_b"], [None])
        self.assertEqual(response.json["temp_a"], [8.3])
        params = self.api.query.call_args_list[0].kwargs["params"]
        self.assertEqual(params["technology"], "ceragon_ip_10")
        self.assertEqual(params["hostA"], address)

    def test_activity(self):
        headers = self.login("basic")
        api = Mock()
        self.app.extensions["influx_activity"].query_api = Mock(return_value=api)
        api.query.return_value = [
            SimpleNamespace(
                records=[record("telcorain", "rain_intensity", 1, cml_id="7")]
            )
        ]
        response = self.client.post(
            "/api/cml-activity",
            headers=headers,
            json=dict(start=WINDOW["start"], end=WINDOW["stop"], linkIds=[7]),
        )
        self.assertEqual(response.json["activity"], {"7": True})
        self.assertEqual(
            response.json["summary"]["probe_start"], "2026-01-01T23:30:00Z"
        )

    def test_invalid_requests(self):
        for body in (
            [],
            {"username": 1, "password": True},
            {"username": "basic", "password": "x" * 73},
        ):
            self.assertEqual(self.client.post("/api/login", json=body).status_code, 400)
        headers = self.login("full")
        for payload in (
            [],
            dict(WINDOW, cmlId=True),
            dict(WINDOW, cmlId="abc"),
            dict(WINDOW, cmlId=7, stop="2027-01-01"),
            dict(WINDOW, cmlId=7, start=[]),
        ):
            self.assertEqual(
                self.client.post(
                    "/api/cmldata", headers=headers, json=payload
                ).status_code,
                400,
            )
        self.api.query.assert_not_called()

    def test_station_parameters_and_errors(self):
        api = Mock()
        self.app.extensions["influx_public"].query_api = Mock(return_value=api)
        api.query.return_value = [SimpleNamespace(records=[record("T", "CHEB", 2)])]
        result = self.client.post("/api/wsdata", json=dict(WINDOW, ghId="CHEB"))
        self.assertEqual(result.json["T"][0]["value"], 2)
        self.assertNotIn("CHEB", api.query.call_args.args[0])
        self.assertEqual(api.query.call_args.kwargs["params"]["stationId"], "CHEB")
        api.query.side_effect = RuntimeError("private error")
        result = self.client.post("/api/wsdata", json=dict(WINDOW, ghId="CHEB"))
        self.assertEqual(result.status_code, 502)
        self.assertNotIn(b"private", result.data)


class ImageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.client = create_app(
            dict(settings(), SECURITY_DB=Path(folder.name) / "test.db")
        ).test_client()
        patcher = patch("requests.Session.get")
        self.get = patcher.start()
        self.addCleanup(patcher.stop)
        self.response = requests.Response()
        self.response.status_code = 200
        self.response._content = b"[]"
        self.response._content_consumed = True
        self.get.return_value = self.response

    def test_list_alias_and_privacy(self):
        self.response._content = b'[{"url":"/temperature/frame.png","median_temperature_c":4,"path":"local"}]'
        result = self.client.get("/api/tempchmi/list?day=latest&include_path=1")
        self.assertEqual(
            result.json, [{"url": "/tempchmi/frame.png", "median_temperature_c": 4}]
        )
        self.assertEqual(
            self.get.call_args.args[0], "http://127.0.0.1:5000/api/temperature/list"
        )
        self.assertEqual(self.get.call_args.kwargs["params"], {"day": "latest"})
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_files(self):
        self.response._content = b"frame"
        self.response.headers["Content-Type"] = "image/png"
        for layer in (
            "maxz",
            "pseudocappi2km",
            "merge1h",
            "temperature",
            "raincz",
            "tempcz",
            "tempref",
            "rainsum",
        ):
            with self.client.get(f"/api/{layer}/latest") as result:
                self.assertEqual(result.data, b"frame")
                self.assertEqual(
                    self.get.call_args.args[0],
                    f"http://127.0.0.1:5000/api/{layer}/latest",
                )
        with self.client.get("/api/tempchmi/frame.png") as result:
            self.assertEqual(result.status_code, 200)
            self.assertTrue(
                self.get.call_args.args[0].endswith("/temperature/frame.png")
            )

    def test_output_urls_preserve_duplicate_times_and_hide_server_paths(self):
        self.response._content = (
            b'[{"url":"/rainsum/2026-12-29_1820_0.000.png","rain_score":0,"path":"local"},'
            b'{"url":"/rainsum/2026-12-29_1820_0.001.png","rain_score":0.001}]'
        )
        result = self.client.get("/api/rainsum/list?day=latest&include_path=1")
        self.assertEqual([frame["rain_score"] for frame in result.json], [0, 0.001])
        self.assertNotEqual(result.json[0]["url"], result.json[1]["url"])
        self.assertNotIn("path", result.json[0])
        self.assertEqual(self.get.call_args.kwargs["params"], {"day": "latest"})

    def test_daily_availability(self):
        self.response._content = (
            b'{"expected":24,"days":{"2025-01-03":12},"path":"local"}'
        )
        for layer in (
            "tempcz",
            "tempref",
            "tempchmi",
            "raincz",
            "rainsum",
            "merge1h",
            "maxz",
            "pseudocappi2km",
        ):
            result = self.client.get(f"/api/{layer}/availability?include_path=1")
            self.assertEqual(result.json, {"expected": 24, "days": {"2025-01-03": 12}})
            product = "temperature" if layer == "tempchmi" else layer
            self.assertEqual(
                self.get.call_args.args[0],
                f"http://127.0.0.1:5000/api/{product}/availability",
            )
            self.assertIsNone(self.get.call_args.kwargs["params"])
        self.get.reset_mock()
        for layer in ("unknown", "drywet"):
            self.assertEqual(
                self.client.get(f"/api/{layer}/availability").status_code, 404
            )
        self.get.assert_not_called()

    def test_availability_errors_and_empty_archive(self):
        url = "/api/tempref/availability"
        self.response._content = b'{"expected":24,"days":{}}'
        self.assertEqual(self.client.get(url).json, {"expected": 24, "days": {}})
        for body in (
            b"[]",
            b"{}",
            b'{"expected":24,"days":{"2026-02-29":1}}',
            b'{"expected":24,"days":{"2026-02-28":25}}',
            b"private details",
        ):
            self.response._content = body
            self.assertEqual(self.client.get(url).status_code, 502)
        self.response.status_code = 503
        self.assertEqual(self.client.get(url).status_code, 503)
        self.get.side_effect = requests.Timeout("private error")
        self.assertEqual(self.client.get(url).status_code, 502)

    def test_unavailable_layers_and_errors(self):
        self.response.status_code = 404
        self.assertEqual(self.client.get("/api/maxz/list").status_code, 404)
        self.assertEqual(self.client.get("/api/raincz/list").status_code, 404)
        self.response.status_code = 302
        self.assertEqual(self.client.get("/api/maxz/latest").status_code, 502)
        self.response.status_code = 200
        self.response.headers["Content-Type"] = "text/html"
        self.assertEqual(self.client.get("/api/maxz/latest").status_code, 502)
        self.get.side_effect = requests.Timeout("private error")
        result = self.client.get("/api/maxz/list")
        self.assertEqual(result.status_code, 502)
        self.assertNotIn(b"private", result.data)

    def test_reject_unknown_files(self):
        for path in (
            "unknown/list",
            "maxz/other/file.png",
            "maxz/file.txt",
            "maxz/.hidden.png",
        ):
            self.assertEqual(self.client.get("/api/" + path).status_code, 404)
        self.get.assert_not_called()


class ConfigTests(unittest.TestCase):
    def test_config_and_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            config = Path("config.ini.dist").read_text()
            for key in ("USER", "TOKEN_PUBLIC_READ", "TOKEN_INTERNAL_READ", "ORG"):
                config = config.replace(f"{key}=", f"{key}=test")
            config = config.replace("URL_INTERNAL=", "URL_INTERNAL=http://localhost")
            config = config.replace("URL_PUBLIC=", "URL_PUBLIC=http://localhost")
            config = config.replace("PASSWORD=", "PASSWORD=weird%@#")
            with patch.dict(
                os.environ,
                TELCOSENSE_CONFIG=str(path),
                TELCOSENSE_SECURITY_DB=str(path.with_suffix(".db")),
            ):
                path.write_text(config)
                with self.assertRaises(ValueError):
                    load_settings()
                config = config.replace("JWT_SECRET_KEY=", "JWT_SECRET_KEY=" + "a" * 40)
                path.write_text(config)
                app = create_app()
                self.assertEqual(
                    app.config["SQLALCHEMY_DATABASE_URI"].password, "weird%@#"
                )
                self.assertEqual(app.test_client().get("/healthz").status_code, 200)
                path.write_text(config.replace("127.0.0.1:3306", "10.10.2.15:3307"))
                private = load_settings()
                urls = [private["SQLALCHEMY_DATABASE_URI"]]
                urls.extend(
                    bind["url"] for bind in private["SQLALCHEMY_BINDS"].values()
                )
                self.assertEqual(
                    {url.database for url in urls},
                    {"telcosense_webapp", "chmi_metadata", "cml_metadata"},
                )
                for url in urls:
                    self.assertEqual((url.host, url.port), ("10.10.2.15", 3307))
                    self.assertEqual(url.query, {"charset": "utf8mb4"})
                self.assertEqual(private["CHMI_IMG_API"], "http://127.0.0.1:5000")
                self.assertFalse(private["READ_ONLY_DEV"])
                self.assertNotIn("connect_args", private["SQLALCHEMY_ENGINE_OPTIONS"])
                path.write_text(config.replace("127.0.0.1:5000", "10.10.2.15:5000"))
                with self.assertRaises(ValueError):
                    load_settings()
                dev = load_settings(path, development=True)
                self.assertTrue(dev["READ_ONLY_DEV"])
                self.assertEqual(dev["CHMI_IMG_API"], "http://10.10.2.15:5000")
                for engine in (
                    dev["SQLALCHEMY_ENGINE_OPTIONS"],
                    *dev["SQLALCHEMY_BINDS"].values(),
                ):
                    self.assertEqual(
                        engine["connect_args"]["init_command"],
                        "SET SESSION TRANSACTION READ ONLY",
                    )
                for origin in (
                    "192.0.2.1:5000",
                    "169.254.169.254:5000",
                    "10.10.2.15:5001",
                    "10.10.2.15:5000/api",
                    "example.org:5000",
                ):
                    path.write_text(config.replace("127.0.0.1:5000", origin))
                    with self.assertRaises(ValueError):
                        load_settings(path, development=True)
                path.write_text(config.replace("127.0.0.1:5000", "example.org:5000"))
                with self.assertRaises(ValueError):
                    load_settings()
