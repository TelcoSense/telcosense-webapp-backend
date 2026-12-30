"""Public map layers and authenticated dry-wet data from the local radar API."""

import re
from datetime import date

import requests
from flask import Blueprint, Response, abort, current_app, jsonify, request
from flask_jwt_extended import current_user, jwt_required

chmi_img = Blueprint("chmi_img", __name__)

PRODUCTS = {
    "maxz": "maxz",
    "pseudocappi2km": "pseudocappi2km",
    "merge1h": "merge1h",
    "temperature": "temperature",
    "tempchmi": "temperature",
    "raincz": "raincz",
    "rainsum": "rainsum",
    "tempcz": "tempcz",
    "tempref": "tempref",
}
PNG = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,250}\.png", re.ASCII)


def _get(path, params=None, stream=False):
    with requests.Session() as session:
        session.trust_env = False
        return session.get(
            f"{current_app.config['CHMI_IMG_API']}/api/{path}",
            params=params,
            timeout=(2, 10),
            allow_redirects=False,
            stream=stream,
        )


def _error(status):
    if status not in {400, 404, 429, 503}:
        status = 502
    return jsonify(error="Radar data unavailable"), status


def _list(datatype):
    product = PRODUCTS.get(datatype, datatype)
    path = "drywet" if datatype == "drywet" else f"{product}/list"
    params = {
        key: request.args[key] for key in ("start", "end", "day") if key in request.args
    }
    try:
        with _get(path, params=params) as upstream:
            if upstream.status_code == 404 and product == "drywet":
                return jsonify([])
            if upstream.status_code != 200:
                return _error(upstream.status_code)
            frames = upstream.json()
            if not isinstance(frames, list):
                return _error(502)
            if datatype != "drywet":
                for frame in frames:
                    if not isinstance(frame, dict) or not isinstance(
                        frame.get("url"), str
                    ):
                        return _error(502)
                    filename = frame["url"].removeprefix(f"/{product}/")
                    if not PNG.fullmatch(filename):
                        return _error(502)
                    frame["url"] = f"/{datatype}/{filename}"
                    frame.pop("path", None)
            return jsonify(frames)
    except (requests.RequestException, ValueError):
        return _error(502)


@chmi_img.get("/api/<datatype>/list")
def proxy_list(datatype):
    if datatype not in PRODUCTS:
        abort(404)
    return _list(datatype)


@chmi_img.get("/api/<datatype>/availability")
def proxy_availability(datatype):
    if datatype not in PRODUCTS:
        abort(404)
    try:
        with _get(f"{PRODUCTS[datatype]}/availability") as upstream:
            if upstream.status_code != 200:
                return _error(upstream.status_code)
            data = upstream.json()
            if not isinstance(data, dict):
                return _error(502)
            expected, days = data.get("expected"), data.get("days")
            if type(expected) is not int or not 1 <= expected <= 1440:
                return _error(502)
            if not isinstance(days, dict) or any(
                date.fromisoformat(day).isoformat() != day
                or type(count) is not int
                or not 0 <= count <= expected
                for day, count in days.items()
            ):
                return _error(502)
            return jsonify(expected=expected, days=days)
    except (requests.RequestException, ValueError):
        return _error(502)


@chmi_img.get("/api/<datatype>/<filename>")
def proxy_file(datatype, filename):
    if datatype not in PRODUCTS or (
        filename != "latest" and not PNG.fullmatch(filename)
    ):
        abort(404)
    try:
        upstream = _get(f"{PRODUCTS[datatype]}/{filename}", stream=True)
    except requests.RequestException:
        return _error(502)
    if (
        upstream.status_code != 200
        or upstream.headers.get("Content-Type", "").split(";")[0] != "image/png"
    ):
        upstream.close()
        return _error(upstream.status_code)
    response = Response(upstream.iter_content(chunk_size=65536), mimetype="image/png")
    response.call_on_close(upstream.close)
    return response


@chmi_img.get("/api/drywet")
@jwt_required()
def proxy_drywet():
    if not current_user.link_access:
        return jsonify(error="Link access required"), 403
    return _list("drywet")
