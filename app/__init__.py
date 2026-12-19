import logging
import os
import time

import httpx
from flask import Flask, current_app, g, jsonify, request
from flask_caching import Cache
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from .mt_client import ManicTimeAPIError, ManicTimeClient
from .proposed_tags import build_service

cache = Cache()


def _default_limit() -> str:
    return f"{current_app.config['REQUESTS_PER_MINUTE']}/minute"


limiter = Limiter(key_func=get_remote_address, default_limits=[_default_limit])


def create_app():
    app = Flask(__name__)

    # Propagate app loggers through gunicorn's error handler so INFO-level
    # messages appear in docker logs. Falls back to stderr when not under gunicorn.
    gunicorn_logger = logging.getLogger("gunicorn.error")
    if gunicorn_logger.handlers:
        logging.root.handlers = gunicorn_logger.handlers
        logging.root.setLevel(gunicorn_logger.level)
    else:
        logging.basicConfig(level=logging.INFO)

    app.config["SECRET_KEY"] = os.environ["SECRET_KEY"]
    app.config["MT_SERVER_URL"] = os.environ["MT_SERVER_URL"]
    app.config["MT_USERNAME"] = os.environ["MT_USERNAME"]
    app.config["MT_PASSWORD"] = os.environ["MT_PASSWORD"]
    app.config["API_KEY"] = os.environ["API_KEY"]
    app.config["PROPOSE_API_KEY"] = os.environ.get("PROPOSE_API_KEY") or None
    # Only the proposed-tags endpoints accept a body; keep it small.
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

    app.config["CACHE_TYPE"] = "SimpleCache"
    app.config["CACHE_DEFAULT_TIMEOUT"] = int(
        os.environ.get("CACHE_DEFAULT_TIMEOUT", 300)
    )

    # Per endpoint and client address; proposed-tag writes have their own limit.
    app.config["REQUESTS_PER_MINUTE"] = int(os.environ.get("REQUESTS_PER_MINUTE", 60))
    if app.config["REQUESTS_PER_MINUTE"] < 1:
        msg = "REQUESTS_PER_MINUTE must be at least 1"
        raise ValueError(msg)

    app.config["RATELIMIT_STORAGE_URI"] = os.environ.get(
        "RATELIMIT_STORAGE_URI", "memory://"
    )

    cache.init_app(app)
    limiter.init_app(app)

    app.extensions["mt_client"] = ManicTimeClient(
        server_url=app.config["MT_SERVER_URL"],
        username=app.config["MT_USERNAME"],
        password=app.config["MT_PASSWORD"],
    )

    app.extensions["proposed_tags"] = build_service(
        read_api_key=app.config["API_KEY"], clear_cache=cache.clear
    )

    logger = logging.getLogger(__name__)

    @app.errorhandler(ManicTimeAPIError)
    def handle_mt_error(error):
        logger.warning("ManicTime API error %d: %s", error.status_code, error.detail)
        return jsonify({"error": "Upstream request failed"}), error.status_code

    @app.errorhandler(httpx.HTTPError)
    def handle_http_error(_error):
        logger.warning("Upstream connection error: %s", _error)
        return jsonify({"error": "Upstream connection failed"}), 502

    @app.before_request
    def start_timer():
        g.start_time = time.monotonic()

    @app.after_request
    def log_request(response):
        start = getattr(g, "start_time", None)
        if start is None:
            return response
        duration_ms = (time.monotonic() - start) * 1000
        logger.info(
            "%s %s %s %.1fms",
            request.method,
            request.path,
            response.status_code,
            duration_ms,
        )
        return response

    from .proposed_routes import bp as proposed_bp  # noqa: PLC0415
    from .routes import bp  # noqa: PLC0415

    app.register_blueprint(bp)
    app.register_blueprint(proposed_bp)

    return app
