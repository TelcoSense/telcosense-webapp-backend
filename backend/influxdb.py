import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import current_user, jwt_required
from influxdb_client import InfluxDBClient
from sqlalchemy import select
from werkzeug.exceptions import BadRequest

from backend import db
from backend.db_models import LinkAccessType
from backend.db_models_cml import Link, Technology

influxdb = Blueprint("influxdb", __name__)

SIGNAL_FIELDS = {
    "summit": ("PrijimanaUroven", None),
    "summit_bt": ("PrijimanaUroven", None),
    "ceragon_ip_10": ("PrijimanaUroven", "VysilaciVykon"),
    "ceragon_ip_20": ("Signal", "Vysilany_Vykon"),
    "ceragon_ip_50": ("Signal", "Vysilany_Vykon"),
    "1s10": ("PrijimanaUroven", "Tx_Power_Act"),
}


def init_clients(app):
    config = app.config["INFLUXDB"]
    for name in ("public", "internal", "activity"):
        source = "public" if name == "public" else "internal"
        app.extensions[f"influx_{name}"] = InfluxDBClient(
            url=config[f"url_{source}"],
            token=config[f"token_{source}_read"],
            org=config["org"],
            timeout=30000 if name == "activity" else 10000,
        )


class QueryFailed(Exception):
    pass


def _records(client, query, **params):
    try:
        api = current_app.extensions[f"influx_{client}"].query_api()
        tables = api.query(query, params=params)
    except Exception as exc:
        current_app.logger.warning("Influx query failed (%s)", type(exc).__name__)
        raise QueryFailed from exc
    for table in tables:
        yield from table.records


@influxdb.errorhandler(QueryFailed)
def query_failed(_error):
    return jsonify(error="Time series unavailable"), 502


@influxdb.errorhandler(BadRequest)
def invalid_request(error):
    return jsonify(error=error.description), 400


def _body():
    if request.method == "GET":
        return request.args
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequest("Expected a JSON object")
    return data


def _timestamp(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise BadRequest("Invalid timestamp")


def _window(data, end_key="stop"):
    start, stop = _timestamp(data.get("start")), _timestamp(data.get(end_key))
    if not timedelta(0) < stop - start <= timedelta(days=31):
        raise BadRequest("Expected an increasing interval of at most 31 days")
    return {"startTime": start, "stopTime": stop}


def _link_id(value):
    if type(value) not in (int, str) or not re.fullmatch(
        r"[1-9][0-9]{0,9}", str(value)
    ):
        raise BadRequest("Invalid link ID")
    return int(value)


def _round(value):
    return round(value, 1) if value is not None and math.isfinite(value) else None


@influxdb.post("/api/wsdata")
def ws_data():
    data = _body()
    station = data.get("ghId")
    if not isinstance(station, str) or not 1 <= len(station) <= 255:
        raise BadRequest("Invalid ghId")
    records = _records(
        "public",
        """
        from(bucket: "chmi_data")
        |> range(start: startTime, stop: stopTime)
        |> filter(fn: (r) => (r._measurement == "T" or r._measurement == "SRA10M")
            and r._field == stationId)
    """,
        stationId=station,
        **_window(data),
    )
    result = {"T": [], "SRA10M": []}
    for record in records:
        result[record.get_measurement()].append(
            {"time": record.get_time().isoformat(), "value": record.get_value()}
        )
    return jsonify(result)


def _predictions(link_id, window):
    records = _records(
        "internal",
        """
        from(bucket: "telcorain_output")
        |> range(start: startTime, stop: stopTime)
        |> filter(fn: (r) => r.cml_id == linkId)
        |> filter(fn: (r) => (r._measurement == "telcorain" and r._field == "rain_intensity")
            or (r._measurement == "telcotemp" and r._field == "temperature"
                and (r.side == "A" or r.side == "B")))
    """,
        linkId=str(link_id),
        **window,
    )
    rain = {}
    temperatures = defaultdict(dict)
    for record in records:
        time = record.get_time().isoformat()
        if record.get_measurement() == "telcorain":
            rain[time] = _round(record.get_value())
        else:
            temperatures[time][record.values["side"]] = _round(record.get_value())
    times = sorted(temperatures)
    return {
        "rain_intensity_time": sorted(rain),
        "rain_intensity": [rain[t] for t in sorted(rain)],
        "temp_pred_time": times,
        "temp_pred_a": [temperatures[t].get("A") for t in times],
        "temp_pred_b": [temperatures[t].get("B") for t in times],
    }


def _telemetry(link, measurement, window):
    if (
        measurement not in SIGNAL_FIELDS
        or not link.ip_address_A
        or not link.ip_address_B
    ):
        raise BadRequest("Unsupported link configuration")
    rsl, tsl = SIGNAL_FIELDS[measurement]
    records = _records(
        "internal",
        """
        from(bucket: "realtime_cbl")
        |> range(start: startTime, stop: stopTime)
        |> filter(fn: (r) => r._measurement == technology)
        |> filter(fn: (r) => r._field == "Teplota" or r._field == rx or r._field == tx)
        |> filter(fn: (r) => r.agent_host == hostA or r.agent_host == hostB)
        |> aggregateWindow(every: 10m, fn: mean)
    """,
        technology=measurement,
        hostA=link.ip_address_A,
        hostB=link.ip_address_B,
        rx=rsl,
        tx=tsl or rsl,
        **window,
    )

    # Align both ends by timestamp. Missing samples must not shift later points.
    samples = defaultdict(dict)
    channels = ["a", "b"]
    for record in records:
        time = record.get_time().isoformat()
        side = "a" if record.values["agent_host"] == link.ip_address_A else "b"
        field = record.get_field()
        if (
            measurement.startswith("ceragon")
            and field != "Teplota"
            and "Port 2" in (record.values.get("interface-name") or "")
        ):
            side += "2"
            channels = ["a", "b", "a2", "b2"]
        samples[time][side, field] = record.get_value()

    def signal(row, channel):
        received = row.get((channel, rsl))
        if not tsl:
            return _round(received)
        sent = row.get((channel, tsl))
        return (
            _round(sent - received)
            if sent is not None and received is not None
            else None
        )

    times = sorted(samples)
    series = {"time": times}
    for side in ("a", "b"):
        series[f"temp_{side}"] = [
            _round(samples[t].get((side, "Teplota"))) for t in times
        ]
    for channel in channels:
        series[f"trsl_{channel}"] = [signal(samples[t], channel) for t in times]
    return series


@influxdb.post("/api/cmldata")
@influxdb.post("/api/cmldatapublic")
@jwt_required()
def cml_data():
    full = request.path == "/api/cmldata"
    required = LinkAccessType.FULL if full else LinkAccessType.BASIC
    if not current_user.link_access or current_user.link_access_type != required:
        return jsonify(error="Link access required"), 403
    data = _body()
    window = _window(data)
    link = db.session.get(Link, _link_id(data.get("cmlId")))
    if not link or not link.technology.influx_mapping:
        return jsonify(error="Link not found"), 404

    result = (
        _telemetry(link, link.technology.influx_mapping.measurement, window)
        if full
        else {}
    )
    result.update(_predictions(link.id, window))
    return jsonify(result)


@influxdb.route("/api/cml-activity", methods=["GET", "POST"])
@jwt_required()
def cml_activity():
    if not current_user.link_access:
        return jsonify(error="Link access required"), 403
    data = _body()
    window = _window(data, "end")
    kind = data.get("activityType", "rain")
    if kind not in ("rain", "temp"):
        raise BadRequest("Invalid activityType")
    minutes, measurement, field = (
        (30, "telcorain", "rain_intensity")
        if kind == "rain"
        else (120, "telcotemp", "temperature")
    )
    window["startTime"] = window["stopTime"] - min(
        timedelta(minutes=minutes), window["stopTime"] - window["startTime"]
    )
    query = (
        select(Link.id)
        .join(Link.technology)
        .where(Technology.influx_mapping_id.is_not(None))
    )
    if "linkIds" in data:
        ids = data.getlist("linkIds") if request.method == "GET" else data["linkIds"]
        if not isinstance(ids, list) or len(ids) > 50000:
            raise BadRequest("Invalid linkIds")
        query = query.where(Link.id.in_([_link_id(value) for value in ids]))
    activity = {str(value): False for value in db.session.scalars(query)}
    if activity:
        records = _records(
            "activity",
            """
            from(bucket: "telcorain_output")
            |> range(start: startTime, stop: stopTime)
            |> filter(fn: (r) => r._measurement == product and r._field == metric)
            |> last()
            |> keep(columns: ["cml_id"])
        """,
            product=measurement,
            metric=field,
            **window,
        )
        for record in records:
            key = record.values.get("cml_id")
            if key in activity:
                activity[key] = True
    active = sum(activity.values())
    return jsonify(
        activity=activity,
        summary={
            "total": len(activity),
            "active": active,
            "inactive": len(activity) - active,
            "groups": int(bool(activity)),
            "activity_type": kind,
            "probe_start": window["startTime"].isoformat().replace("+00:00", "Z"),
            "probe_stop": window["stopTime"].isoformat().replace("+00:00", "Z"),
        },
    )
