from flask import Blueprint, jsonify
from flask_jwt_extended import jwt_required

historic_disabled = Blueprint("historic_disabled", __name__)


@historic_disabled.get("/api/rain-calculations")
@jwt_required()
def calculations():
    return jsonify([])


@historic_disabled.post("/api/start-rain-calculation")
@historic_disabled.delete("/api/rain-calculations/<int:calc_id>")
@jwt_required()
def disabled(calc_id=None):
    return jsonify(
        message="Historic rain calculations are disabled", code="historic_rain_disabled"
    ), 503
