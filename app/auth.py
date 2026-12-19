import functools
import hmac

from flask import abort, current_app, g, jsonify, request

ROLE_READ = "read"
ROLE_PROPOSE = "propose"


def resolve_role(api_key: str) -> str | None:
    """Map an API key to its role. The propose key also grants read access.

    Both keys are always compared so timing does not reveal which one matched.
    Keys are compared as UTF-8 bytes: compare_digest rejects non-ASCII str.
    """
    if not api_key:
        return None
    given = api_key.encode()
    read_key = current_app.config["API_KEY"].encode()
    propose_key = (current_app.config.get("PROPOSE_API_KEY") or "").encode()
    is_read = hmac.compare_digest(given, read_key)
    is_propose = bool(propose_key) and hmac.compare_digest(given, propose_key)
    if is_read:
        return ROLE_READ
    if is_propose:
        return ROLE_PROPOSE
    return None


def require_api_key(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        role = resolve_role(request.headers.get("X-API-Key", ""))
        if role is None:
            abort(401, description="Invalid or missing API key")
        g.api_role = role
        return f(*args, **kwargs)

    return decorated


def require_role(role: str):
    """JSON-erroring variant for the proposed-tags endpoints."""

    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            actual = resolve_role(request.headers.get("X-API-Key", ""))
            if actual is None:
                return jsonify(
                    {"error": "unauthorized", "detail": "Invalid or missing API key"}
                ), 401
            if role == ROLE_PROPOSE and actual != ROLE_PROPOSE:
                return jsonify(
                    {
                        "error": "role_forbidden",
                        "detail": "this endpoint requires the propose key",
                    }
                ), 403
            g.api_role = actual
            return f(*args, **kwargs)

        return decorated

    return decorator
