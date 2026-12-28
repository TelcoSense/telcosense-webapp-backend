import os
from configparser import ConfigParser
from datetime import timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import URL


class Config:
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True, "hide_parameters": True}
    MAX_CONTENT_LENGTH = 512 * 1024
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(hours=1)
    JWT_SESSION_REFRESH_THRESHOLD = timedelta(minutes=15)
    JWT_SESSION_ABSOLUTE_EXPIRES = timedelta(days=14)
    JWT_COOKIE_CSRF_PROTECT = True
    JWT_TOKEN_LOCATION = "cookies"
    JWT_COOKIE_SECURE = True
    JWT_COOKIE_SAMESITE = "Lax"
    JWT_ACCESS_COOKIE_PATH = "/api/"
    CHMI_IMG_API = "http://127.0.0.1:5000"
    CORS_ORIGINS = ()
    TRUST_LOCAL_PROXY = False
    SECURITY_DB = None
    READ_ONLY_DEV = False


def read_config(path=None):
    config = ConfigParser(interpolation=None)
    path = Path(path or os.environ.get("TELCOSENSE_CONFIG", "config.ini"))
    with path.open(encoding="utf-8") as file:
        config.read_file(file)
    return config


def database_url(config):
    settings = config["mariadb"]
    address = urlsplit("//" + settings["url"])
    if (
        not address.hostname
        or address.username
        or address.path
        or address.query
        or address.fragment
    ):
        raise ValueError("Expected a MariaDB hostname with an optional port")
    if not settings["user"] or not settings["db_name"]:
        raise ValueError("Missing MariaDB user or database")
    return URL.create(
        "mysql+pymysql",
        username=settings["user"],
        password=settings["password"],
        host=address.hostname,
        port=address.port,
        database=settings["db_name"],
        query={"charset": "utf8mb4"},
    )


def radar_origin(config, *, development=False):
    api = (
        config.get("api", "chmi_img_api", fallback="").rstrip("/")
        or Config.CHMI_IMG_API
    )
    origin = urlsplit(api)
    allowed = origin.hostname in {"127.0.0.1", "localhost", "::1"}
    if development and not allowed and origin.port == 5000:
        address = ip_address(origin.hostname or "")
        allowed = any(
            address in ip_network(net)
            for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        )
    if (
        origin.scheme != "http"
        or not allowed
        or origin.username is not None
        or origin.path
        or origin.query
        or origin.fragment
        or not origin.port
    ):
        raise ValueError(
            "Invalid radar origin. Use loopback or a private IPv4 address on port 5000 in development."
        )
    if origin.port == 5001:
        raise ValueError("Radar and the web API must use separate ports")
    return api


def load_settings(path=None, *, development=False):
    config = read_config(path)
    url = database_url(config)
    auth = config["auth"]
    secret = auth["jwt_secret_key"]
    if len(secret.encode()) < 32:
        raise ValueError("Configure a random JWT secret with at least 32 bytes")
    api = radar_origin(config, development=development)
    origins = config.get("api", "cors_origins", fallback="").split()
    for value in origins:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or "*" in value
        ):
            raise ValueError("Expected explicit frontend origins")
    influx = config["influxdb"]
    if not all(
        influx[key]
        for key in (
            "url_public",
            "url_internal",
            "token_public_read",
            "token_internal_read",
            "org",
        )
    ):
        raise ValueError("Missing InfluxDB settings")
    options = dict(Config.SQLALCHEMY_ENGINE_OPTIONS)
    if development:
        options["connect_args"] = {
            "init_command": "SET SESSION TRANSACTION READ ONLY",
            "connect_timeout": 5,
            "read_timeout": 30,
        }
    return {
        "READ_ONLY_DEV": development,
        "SQLALCHEMY_ENGINE_OPTIONS": options,
        "SQLALCHEMY_DATABASE_URI": url,
        "SQLALCHEMY_BINDS": {
            key: {**options, "url": url.set(database=name)}
            for key, name in (("ws", "chmi_metadata"), ("cml", "cml_metadata"))
        },
        "JWT_SECRET_KEY": secret,
        "TRUST_LOCAL_PROXY": config.getboolean(
            "api", "trust_local_proxy", fallback=False
        ),
        "SECURITY_DB": (
            Path(__file__).resolve().parents[1] / "instance" / "dev-security.sqlite"
            if development
            else os.environ.get("TELCOSENSE_SECURITY_DB")
        ),
        "JWT_COOKIE_SECURE": auth.getboolean("jwt_cookie_secure", fallback=True),
        "JWT_COOKIE_SAMESITE": auth.get("jwt_cookie_samesite", "Lax"),
        "CORS_ORIGINS": origins,
        "CHMI_IMG_API": api,
        "INFLUXDB": dict(influx),
    }
