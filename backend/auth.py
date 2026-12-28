import secrets
from datetime import datetime, timezone

from flask import Blueprint, current_app, g, jsonify, request
from flask_jwt_extended import (
    current_user,
    get_jwt,
    jwt_required,
    set_access_cookies,
    unset_jwt_cookies,
    verify_jwt_in_request,
)
from flask_jwt_extended.exceptions import CSRFError, JWTExtendedException
from jwt.exceptions import InvalidTokenError
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from backend import bcrypt, db, jwt
from backend.auth_utils import (
    SESSION_EXP_CLAIM,
    SESSION_ID_CLAIM,
    create_session_access_token,
    credential_stamp,
    get_session_expires_at,
    is_session_expired,
    utc_now,
)
from backend.db_models import AuthBlocklist, Calculation, LinkAccessType, User
from backend.security import (
    limited,
    locally_revoked,
    revoke_local,
)

auth = Blueprint("auth", __name__)


def prune_expired_blocklist() -> int:
    return (
        db.session.query(AuthBlocklist)
        .filter(AuthBlocklist.expires_at < utc_now())
        .delete(synchronize_session=False)
    )


def serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "org": user.org,
        "link_access": user.link_access,
        "link_access_type": user.link_access_type.value,
        "calculation_access": user.calculation_access,
        "is_admin": user.is_admin,
    }


def admin_forbidden_response():
    return jsonify({"message": "Admin access required", "code": "admin_required"}), 403


def ensure_admin():
    g.actor = current_user.id
    if not current_user.is_admin:
        return admin_forbidden_response()
    if request.method not in {"GET", "HEAD"}:
        if current_app.config["READ_ONLY_DEV"]:
            return jsonify(
                message="Account changes are disabled in development", code="read_only"
            ), 403
        data = request.get_json(silent=True)
        password = data.get("admin_password") if isinstance(data, dict) else None
        blocked = limited("confirmation", current_user.id, 15)
        if blocked:
            return blocked
        if not password_matches(current_user, password):
            return jsonify(
                message="Confirm your administrator password",
                code="confirmation_required",
            ), 403
    return None


def valid_text(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def password_matches(user, password):
    if not valid_text(password) or not 1 <= len(password.encode()) <= 72:
        return False
    return bcrypt.check_password_hash(
        user.password if user else current_app.extensions["dummy_password_hash"],
        password,
    )


def parse_link_access_type(value: object) -> LinkAccessType:
    if not isinstance(value, str):
        raise ValueError("Invalid link_access_type")

    normalized = value.lower()
    try:
        return LinkAccessType(normalized)
    except ValueError as exc:
        raise ValueError("Invalid link_access_type") from exc


def require_bool(data: dict, field: str, default: bool | None = None) -> bool:
    if field not in data:
        if default is None:
            raise ValueError(f"Missing {field}")
        return default

    value = data[field]
    if not isinstance(value, bool):
        raise ValueError(f"Invalid {field}")
    return value


def valid_password(password) -> bool:
    return valid_text(password) and len(password) >= 12 and len(password.encode()) <= 72


def hash_password(password: str) -> str:
    return bcrypt.generate_password_hash(password).decode("utf-8")


def generate_password() -> str:
    return secrets.token_urlsafe(18)


def revoke_token(*, jwt_data: dict, reason: str, revoke_session: bool = False) -> None:
    expires_at = get_session_expires_at(jwt_data) or utc_now()
    if not revoke_session:
        expires_at = min(
            expires_at, datetime.fromtimestamp(jwt_data["exp"], timezone.utc)
        )
    if current_app.config["READ_ONLY_DEV"]:
        # Local JWTs have a separate signing key. Never write them to the shared DB.
        revoke_local(
            jwt_data[SESSION_ID_CLAIM if revoke_session else "jti"], expires_at
        )
        return
    prune_expired_blocklist()
    user_id = jwt_data.get("sub")
    block_entry = AuthBlocklist(
        jti=None if revoke_session else jwt_data["jti"],
        session_id=jwt_data.get(SESSION_ID_CLAIM),
        user_id=int(user_id) if user_id is not None else None,
        token_type=jwt_data.get("type", "access"),
        revoked_reason=reason,
        expires_at=expires_at,
    )
    if not revoke_session:
        block_entry.session_id = None

    existing = None
    if revoke_session:
        existing = AuthBlocklist.query.filter_by(
            session_id=jwt_data.get(SESSION_ID_CLAIM), jti=None
        ).one_or_none()
    elif jwt_data.get("jti"):
        existing = AuthBlocklist.query.filter_by(jti=jwt_data["jti"]).one_or_none()

    if existing is None:
        db.session.add(block_entry)
    try:
        db.session.commit()
    except IntegrityError:
        # Concurrent requests can rotate the same token.
        db.session.rollback()
        if (
            revoke_session
            or not AuthBlocklist.query.filter_by(jti=jwt_data["jti"]).first()
        ):
            raise


@jwt.user_identity_loader
def user_identity_lookup(user):
    if user is None:
        return None
    if isinstance(user, (str, int)):
        return str(user)
    return str(user.id)


@jwt.user_lookup_loader
def user_lookup_callback(_jwt_header, jwt_data):
    identity = jwt_data["sub"]
    user = User.query.filter_by(id=identity).one_or_none()
    if user and secrets.compare_digest(
        jwt_data.get("credential", ""), credential_stamp(user)
    ):
        return user
    return None


@jwt.token_in_blocklist_loader
def token_in_blocklist_callback(_jwt_header, jwt_data):
    if is_session_expired(jwt_data):
        return True

    jti = jwt_data.get("jti")
    session_id = jwt_data.get(SESSION_ID_CLAIM)

    if not jti or not session_id:
        return True
    if current_app.config["READ_ONLY_DEV"]:
        return locally_revoked(jti, session_id)

    blocked = AuthBlocklist.query.filter(
        AuthBlocklist.expires_at >= utc_now(),
        or_(
            AuthBlocklist.jti == jti,
            AuthBlocklist.session_id == session_id,
        ),
    ).first()

    return blocked is not None


@jwt.revoked_token_loader
def revoked_token_callback(_jwt_header, jwt_payload):
    if is_session_expired(jwt_payload):
        return jsonify({"message": "Session expired", "code": "session_expired"}), 401
    return jsonify({"message": "Token revoked", "code": "token_revoked"}), 401


@jwt.expired_token_loader
def expired_token_callback(_jwt_header, _jwt_payload):
    return jsonify({"message": "Token expired", "code": "token_expired"}), 401


@jwt.invalid_token_loader
def invalid_token_callback(reason):
    return jsonify(
        {"message": "Invalid token", "code": "invalid_token", "detail": reason}
    ), 422


@jwt.unauthorized_loader
def unauthorized_callback(reason):
    return jsonify(
        {
            "message": "Authentication required",
            "code": "auth_required",
            "detail": reason,
        }
    ), 401


@jwt.user_lookup_error_loader
def user_lookup_error_callback(_jwt_header, _jwt_payload):
    return jsonify({"message": "User not found", "code": "user_not_found"}), 401


@jwt.needs_fresh_token_loader
def needs_fresh_token_callback(_jwt_header, _jwt_payload):
    return jsonify(
        {"message": "Fresh authentication required", "code": "fresh_token_required"}
    ), 401


@auth.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(message="Expected a JSON object"), 400
    username = data.get("username")
    password = data.get("password")
    if (
        not valid_text(username)
        or not 1 <= len(username) <= 255
        or not valid_text(password)
        or not 1 <= len(password.encode()) <= 72
    ):
        return jsonify({"message": "Missing credentials"}), 400
    user = User.query.filter_by(username=username).one_or_none()
    blocked = limited(
        "account", user.id if user else "unknown:" + username.strip().casefold(), 10
    )
    if blocked:
        return blocked
    if not password_matches(user, password) or not user:
        return jsonify({"message": "Invalid credentials"}), 401
    access_token, access_exp, session_exp, _session_id = create_session_access_token(
        identity=user,
        fresh=True,
    )
    response = jsonify(
        {
            "message": "Login successful",
            "exp": access_exp,
            "session_exp": session_exp,
        }
    )
    set_access_cookies(response, access_token)
    return response


@auth.route("/api/login-check", methods=["GET"])
@jwt_required()
def login_check():
    jwt_data = get_jwt()
    return jsonify(
        {
            "valid": True,
            "user_id": current_user.id,
            "username": current_user.username,
            "org": current_user.org,
            "link_access": current_user.link_access,
            "link_access_type": current_user.link_access_type.value
            if current_user.link_access
            else None,
            "calculation_access": False,
            "is_admin": current_user.is_admin,
            "exp": jwt_data["exp"],
            "session_exp": jwt_data.get(SESSION_EXP_CLAIM),
        }
    )


@auth.route("/api/token-info", methods=["GET"])
@jwt_required()
def token_info():
    jwt_data = get_jwt()
    return jsonify(
        {"exp": jwt_data["exp"], "session_exp": jwt_data.get(SESSION_EXP_CLAIM)}
    )


@auth.route("/api/logout", methods=["POST"])
def logout():
    try:
        verify_jwt_in_request(optional=True)
        jwt_data = get_jwt()
        if jwt_data:
            revoke_token(jwt_data=jwt_data, reason="logout", revoke_session=True)
    except CSRFError:
        raise
    except (JWTExtendedException, InvalidTokenError):
        pass

    response = jsonify({"message": "Logout successful"})
    unset_jwt_cookies(response)
    return response


@auth.route("/api/admin/users", methods=["GET"])
@jwt_required()
def list_users():
    forbidden = ensure_admin()
    if forbidden is not None:
        return forbidden

    users = User.query.order_by(User.username.asc()).all()
    return jsonify({"users": [serialize_user(user) for user in users]})


@auth.route("/api/admin/users", methods=["POST"])
@jwt_required()
def create_user():
    forbidden = ensure_admin()
    if forbidden is not None:
        return forbidden

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(message="Expected a JSON object"), 400
    if not valid_text(data.get("username")) or not valid_text(data.get("org", "BUT")):
        return jsonify(message="Invalid username or org"), 400
    username = data["username"].strip()
    requested_password = data.get("password")
    org = data.get("org", "BUT").strip()
    should_generate_password = data.get("generate_password") is True

    if not 1 <= len(username) <= 255:
        return jsonify({"message": "Invalid username length"}), 400
    if not 1 <= len(org) <= 10:
        return jsonify({"message": "Organization must be 1 to 10 characters"}), 400
    if User.query.filter_by(username=username).one_or_none() is not None:
        return jsonify({"message": "Username already exists"}), 409

    if requested_password is not None and not isinstance(requested_password, str):
        return jsonify({"message": "Invalid password"}), 400

    generated_password = generate_password() if should_generate_password else None
    password = generated_password or requested_password or ""
    if not valid_password(password):
        return jsonify(
            message="Password must have at least 12 characters and at most 72 bytes"
        ), 400

    try:
        link_access = require_bool(data, "link_access", default=False)
        calculation_access = require_bool(data, "calculation_access", default=False)
        is_admin = require_bool(data, "is_admin", default=False)
        link_access_type = parse_link_access_type(
            data.get("link_access_type", LinkAccessType.FULL.value)
        )
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    user = User(
        username=username,
        password=hash_password(password),
        org=org,
        link_access=link_access,
        link_access_type=link_access_type,
        calculation_access=calculation_access,
        is_admin=is_admin,
    )
    db.session.add(user)
    db.session.commit()

    g.created_id = user.id
    response = {"message": "User created", "user": serialize_user(user)}
    if generated_password is not None:
        response["generated_password"] = generated_password
    return jsonify(response), 201


@auth.route("/api/admin/users/<int:user_id>", methods=["PATCH"])
@jwt_required()
def update_user(user_id: int):
    forbidden = ensure_admin()
    if forbidden is not None:
        return forbidden

    user = User.query.filter_by(id=user_id).one_or_none()
    if user is None:
        return jsonify({"message": "User not found"}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(message="Expected a JSON object"), 400

    username = data.get("username")
    if username is not None:
        if not valid_text(username):
            return jsonify(message="Invalid username"), 400
        username = username.strip()
        if not 1 <= len(username) <= 255:
            return jsonify({"message": "Username must be 1 to 255 characters"}), 400
        existing = User.query.filter_by(username=username).one_or_none()
        if existing is not None and existing.id != user.id:
            return jsonify({"message": "Username already exists"}), 409
        user.username = username

    org = data.get("org")
    if org is not None:
        if not valid_text(org):
            return jsonify(message="Invalid org"), 400
        org = org.strip()
        if not 1 <= len(org) <= 10:
            return jsonify({"message": "Organization must be 1 to 10 characters"}), 400
        user.org = org

    if "link_access" in data:
        try:
            user.link_access = require_bool(data, "link_access")
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400

    if "calculation_access" in data:
        try:
            user.calculation_access = require_bool(data, "calculation_access")
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400

    if "is_admin" in data:
        try:
            new_is_admin = require_bool(data, "is_admin")
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400

        if user.id == current_user.id and not new_is_admin:
            return jsonify({"message": "You cannot remove your own admin access"}), 400
        user.is_admin = new_is_admin

    if "link_access_type" in data:
        try:
            user.link_access_type = parse_link_access_type(data["link_access_type"])
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400

    password = data.get("password")
    if password is not None:
        if not valid_password(password):
            return jsonify(
                message="Password must have at least 12 characters and at most 72 bytes"
            ), 400
        user.password = hash_password(password)

    db.session.commit()
    return jsonify({"message": "User updated", "user": serialize_user(user)})


@auth.route("/api/admin/users/<int:user_id>/reset-password", methods=["POST"])
@jwt_required()
def reset_user_password(user_id: int):
    forbidden = ensure_admin()
    if forbidden is not None:
        return forbidden

    user = User.query.filter_by(id=user_id).one_or_none()
    if user is None:
        return jsonify({"message": "User not found"}), 404

    generated_password = generate_password()
    user.password = hash_password(generated_password)
    db.session.commit()

    return jsonify(
        {
            "message": "Password reset",
            "generated_password": generated_password,
            "user": serialize_user(user),
        }
    )


@auth.route("/api/admin/users/<int:user_id>", methods=["DELETE"])
@jwt_required()
def delete_user(user_id: int):
    forbidden = ensure_admin()
    if forbidden is not None:
        return forbidden

    user = User.query.filter_by(id=user_id).one_or_none()
    if user is None:
        return jsonify({"message": "User not found"}), 404
    if user.id == current_user.id:
        return jsonify({"message": "You cannot delete your own account"}), 400

    if Calculation.query.filter_by(user_id=user.id).first() is not None:
        return jsonify(message="Account has archived calculations"), 409

    db.session.delete(user)
    db.session.commit()
    return jsonify({"message": "User deleted"})
