"""Endpoints for proposed tags (the only non-GET endpoints of the wrapper)."""

from flask import Blueprint, current_app, g, jsonify, request

from . import limiter
from .audit import AuditUnavailableError
from .auth import ROLE_PROPOSE, ROLE_READ, require_role
from .proposed_tags import ProposalError, ProposedTagService

bp = Blueprint("proposed_tags", __name__)


def _write_limit() -> str:
    # At least 1: an invalid setting is reported as misconfigured, not a crash.
    return f"{max(1, _service().settings.writes_per_minute)}/minute"


# One budget shared by POST and both DELETEs (not one per route). Applied
# inside the role check, so only requests with the propose key count: behind a
# shared ingress every client has the same address.
write_limit = limiter.shared_limit(_write_limit, scope="proposed-writes")


def _service() -> ProposedTagService:
    return current_app.extensions["proposed_tags"]


@bp.errorhandler(ProposalError)
def handle_proposal_error(error: ProposalError):
    return jsonify(error.to_json()), error.status


@bp.errorhandler(AuditUnavailableError)
def handle_audit_unavailable(error: AuditUnavailableError):
    current_app.logger.error("Audit log unavailable: %s", error)
    return jsonify(
        {
            "error": "audit_unavailable",
            "detail": "the audit log cannot be opened; check AUDIT_DB_PATH",
            "conflicts": [],
        }
    ), 503


@bp.get("/api/proposed-tags")
@require_role(ROLE_READ)
def list_proposed_tags():
    service = _service()
    return jsonify(
        service.list_proposals(request.args.get("fromTime"), request.args.get("toTime"))
    )


# Every write method checks the kill switch and the write state itself, both
# before validation and again under the write lock.


@bp.post("/api/proposed-tags")
@require_role(ROLE_PROPOSE)
@write_limit
def create_proposed_tag():
    service = _service()
    result = service.create(
        request.get_json(silent=True),
        request.headers.get("Idempotency-Key"),
        role=g.api_role,
        dry_run=request.args.get("dryRun", "").lower() == "true",
    )
    response = jsonify(result.body)
    response.status_code = result.status
    if result.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return response


@bp.delete("/api/proposed-tags/<activity_id>")
@require_role(ROLE_PROPOSE)
@write_limit
def delete_proposed_tag(activity_id: str):
    service = _service()
    return jsonify(service.delete_one(activity_id, role=g.api_role))


@bp.delete("/api/proposed-tags")
@require_role(ROLE_PROPOSE)
@write_limit
def delete_proposed_tags_in_range():
    service = _service()
    return jsonify(
        service.delete_range(
            request.args.get("fromTime"), request.args.get("toTime"), role=g.api_role
        )
    )
