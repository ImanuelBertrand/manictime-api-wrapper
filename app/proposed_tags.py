"""Proposed tags: the wrapper's only write capability.

Every invariant from the requirements is enforced here, server-side:

I1  writes only go to the configured Tags timeline (never addressable)
I2  tag name is exactly <allowlisted client><suffix>
I3  only proposals created by this wrapper (audit log) can be deleted; no update
I4  no overlap with any existing activity (touching edges allowed)
I4  ... plus a clearance band around the proposal (PROPOSED_CLEARANCE_MINUTES)
I4  ... unless PROPOSED_ALLOW_OVERLAP is set: then other clients' tags may
    overlap, and the proposal is cut, to the second, where a tag or proposal of
    the same client starts or ends
I5  read-back after every write; any change to an existing activity near the
    proposal (+-60 min) -> rollback; changes further away are only logged
I6  duration, min-age (PROPOSED_MIN_AGE_MINUTES) and max-age limits; whole
    seconds only
I7  per-local-day quota of proposed time
I8  non-empty reason
I9  Idempotency-Key replays the first result

Writes are serialised by a process lock plus a file lock, and a failed
rollback disables writes persistently until an operator removes the flag file.
Every upstream write is bracketed by intent/closing audit rows; an intent left
open (process killed mid-write) locks writes at the next write attempt.

Time budget: each write request runs under an operation deadline
(OPERATION_BUDGET_SECONDS). Every upstream HTTP exchange is capped at the time
left (see mt_client.DEADLINE_CALL_TIMEOUT), and a create/delete is only sent
while POST_WRITE_RESERVE_SECONDS remain for its verification. A verification
cut off by the deadline fails closed (writes locked). Gunicorn runs gthread
workers (a slow request never gets the worker killed) with a graceful timeout
above the budget, so a shutdown does not interrupt a write before it is
verified (docker/entrypoint.sh).
"""

import dataclasses
import fcntl
import json
import logging
import os
import re
import threading
import time as monotonic_clock
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import IO, TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from flask import current_app

from .audit import (
    ACTION_INTENT,
    ACTION_INTENT_CLOSED,
    ACTION_TRIM,
    ACTION_TRIM_CLOSED,
    ACTION_TRIM_FAILED,
    ACTION_TRIM_PART,
    ACTION_TRIM_PIECE,
    RESULT_SUCCESS,
    AuditEntry,
    AuditLog,
    AuditUnavailableError,
    NewEntry,
)
from .mt_client import ManicTimeAPIError, ManicTimeClient
from .tags_timeline import (
    TagActivity,
    TimelineShapeError,
    TimelineSnapshot,
    crosses_offset_change,
    extract_created_id,
    from_wall,
    is_ambiguous,
    parse_timeline,
    to_wall,
    wall_to_upstream,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping

_logger = logging.getLogger(__name__)

TIMELINE_KEY_PATTERN = re.compile(r"[\w-]{1,128}")
ACTIVITY_ID_PATTERN = re.compile(r"[\w-]{1,128}")
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[\w.:-]{1,128}")
# No commas (tag separator), no colons (":billable"), no leading/trailing space.
CLIENT_PATTERN = re.compile(r"[A-Za-z0-9](?:[\w .&+-]{0,62}[\w&+])?")
SUFFIX_PATTERN = re.compile(r"-[a-z0-9][a-z0-9-]{0,31}")

MAX_REASON_LENGTH = 500
HOURS_PER_DAY = 24
MAX_SOURCE_LENGTH = 100
MIN_DURATION = timedelta(minutes=1)
MAX_LIST_RANGE = timedelta(days=31)
# Margin around every pre-read/read-back so long activities are always seen.
READ_MARGIN = timedelta(hours=12)
CONTEXT_MARGIN = timedelta(minutes=30)
# Integrity check: only changes to activities overlapping the proposal +- this
# margin count as damage. The wider read window is still read (quota, overlap).
NEAR_MARGIN = timedelta(minutes=60)
# If ManicTime's tag combination list is empty, allowlisted clients must have
# been used on the Tags timeline within this period.
CLIENT_LOOKBACK = timedelta(days=90)
# The clearance band must stay inside READ_MARGIN so the pre-read covers it.
MAX_CLEARANCE_MINUTES = 720
# A proposal must have ended this long ago, so it cannot meet activities the
# desktop client has not synced yet (or a tag still being recorded).
MAX_MIN_AGE_MINUTES = 1440
READ_BACK_ATTEMPTS = 3
# A failed upstream configuration check is cached this long (the deep health
# check is unauthenticated and must not trigger upstream calls on every hit).
UPSTREAM_RETRY_SECONDS = 60.0
# Time budget per write request; see the module docstring and entrypoint.sh.
OPERATION_BUDGET_SECONDS = 80.0
POST_WRITE_RESERVE_SECONDS = 50.0
CREATE_FIELDS = frozenset({"client", "start", "end", "reason", "source"})
# One batch runs under a single operation deadline; what does not fit is
# reported as not attempted.
MAX_BATCH_SIZE = 20
# The plan needs one read per group of days; leave enough time for writes.
MAX_BATCH_GROUPS = 5
# Extra time per free part before a cleanup deletes a proposal to trim it. If it
# still runs out, the parts are on record and the next cleanup creates them.
TRIM_EXTRA_SECONDS = 15.0
MAX_TRIM_EXTRA_SECONDS = 25.0
TRIM_ATTEMPTS = 3
# Cleanups that try to create a refused part before it is reported and dropped.
MAX_TRIM_RUNS = 5
ROLLBACK_RETRIES = 2
# One write runs and at most one waits, so reads and /health keep their threads
# (gunicorn has 4). Others are answered with 503 busy.
WRITE_SLOTS = 2
LOCK_WAIT_SECONDS = 10.0
LOCK_POLL_SECONDS = 0.05

STATUS_MULTI = 207
STATUS_BAD_REQUEST = 400
STATUS_FORBIDDEN = 403
STATUS_NOT_FOUND = 404
STATUS_CONFLICT = 409
STATUS_BAD_GATEWAY = 502
STATUS_SERVICE_UNAVAILABLE = 503
HTTP_SERVER_ERROR = 500


# ProposalError.outcome: ManicTime refused the write or it was rolled back ...
NOT_APPLIED = "not_applied"
# ... or accepted it, but the read-back could not find it.
ACCEPTED = "accepted"


class ProposalError(Exception):
    def __init__(  # noqa: PLR0913
        self,
        status: int,
        code: str,
        detail: str,
        *,
        conflicts: list[dict] | None = None,
        extra: dict | None = None,
        upstream_status: int | None = None,
        outcome: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.status = status
        self.code = code
        self.detail = detail
        self.conflicts = conflicts or []
        self.extra = extra or {}
        self.upstream_status = upstream_status
        # What became of the upstream write, if that is certain.
        self.outcome = outcome

    def to_json(self) -> dict:
        return {
            "error": self.code,
            "detail": self.detail,
            "conflicts": self.conflicts,
            **self.extra,
        }


class WriteBudgetError(ProposalError):
    """Too little time left to verify another write; nothing was sent."""


def _bool_env(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


_DEADLINE: ContextVar[float | None] = ContextVar("proposed_tags_deadline", default=None)


def _int_env(
    env: Mapping[str, str], name: str, default: int, problems: list[str]
) -> int:
    """Parse an integer setting; a bad value is a config problem, not a crash."""
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        problems.append(f"{name} must be an integer")
        return default


@dataclass(frozen=True)
class ProposalSettings:
    write_enabled: bool
    propose_api_key: str | None
    tags_timeline_key: str | None
    suffix: str
    clients: tuple[str, ...]
    max_minutes: int
    max_age_days: int
    day_quota_minutes: int
    day_boundary_hour: int
    clearance_minutes: int
    allow_overlap: bool
    writes_per_minute: int
    min_age_minutes: int
    tz_name: str
    audit_db_path: Path
    disabled_flag_path: Path
    problems: tuple[str, ...] = field(default=())

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)

    @classmethod
    def from_env(cls, env: Mapping[str, str], read_api_key: str) -> ProposalSettings:
        audit_path = Path(env.get("AUDIT_DB_PATH", "/data/audit.sqlite"))
        parse_problems: list[str] = []
        settings = cls(
            write_enabled=_bool_env(env.get("WRITE_ENABLED")),
            propose_api_key=env.get("PROPOSE_API_KEY") or None,
            tags_timeline_key=env.get("TAGS_TIMELINE_KEY") or None,
            suffix=env.get("PROPOSED_SUFFIX", "-proposed"),
            clients=tuple(
                c.strip()
                for c in env.get("PROPOSED_CLIENTS", "").split(",")
                if c.strip()
            ),
            max_minutes=_int_env(env, "PROPOSED_MAX_MINUTES", 120, parse_problems),
            max_age_days=_int_env(env, "PROPOSED_MAX_AGE_DAYS", 14, parse_problems),
            day_quota_minutes=_int_env(
                env, "PROPOSED_DAY_QUOTA_MINUTES", 60, parse_problems
            ),
            day_boundary_hour=_int_env(env, "DAY_BOUNDARY_HOUR", 4, parse_problems),
            clearance_minutes=_int_env(
                env, "PROPOSED_CLEARANCE_MINUTES", 120, parse_problems
            ),
            allow_overlap=_bool_env(env.get("PROPOSED_ALLOW_OVERLAP")),
            writes_per_minute=_int_env(
                env, "PROPOSED_WRITES_PER_MINUTE", 60, parse_problems
            ),
            min_age_minutes=_int_env(
                env, "PROPOSED_MIN_AGE_MINUTES", 120, parse_problems
            ),
            tz_name=env.get("MT_TZ", "Europe/Berlin"),
            audit_db_path=audit_path,
            disabled_flag_path=Path(
                env.get("WRITES_DISABLED_FLAG")
                or audit_path.with_name("writes-disabled.json")
            ),
        )
        return dataclasses.replace(
            settings, problems=(*parse_problems, *settings.check(read_api_key))
        )

    def check(self, read_api_key: str) -> tuple[str, ...]:
        """Static configuration problems; any problem keeps writes disabled.

        WRITE_ENABLED is not a problem here: it is the kill switch, checked
        separately because it alone still allows dry runs.
        """
        problems = []
        if not self.propose_api_key:
            problems.append("PROPOSE_API_KEY is not set")
        elif self.propose_api_key == read_api_key:
            problems.append("PROPOSE_API_KEY must differ from API_KEY")
        if not self.tags_timeline_key or not TIMELINE_KEY_PATTERN.fullmatch(
            self.tags_timeline_key
        ):
            problems.append("TAGS_TIMELINE_KEY is missing or invalid")
        if not SUFFIX_PATTERN.fullmatch(self.suffix):
            problems.append("PROPOSED_SUFFIX is invalid")
        if not self.clients:
            problems.append("PROPOSED_CLIENTS is empty")
        problems.extend(
            f"PROPOSED_CLIENTS entry {c!r} is invalid"
            for c in self.clients
            if not CLIENT_PATTERN.fullmatch(c) or c.endswith(self.suffix)
        )
        problems.extend(self._check_limits())
        return tuple(problems)

    def _check_limits(self) -> list[str]:
        problems = []
        if self.max_minutes < 1:
            problems.append("PROPOSED_MAX_MINUTES must be at least 1")
        if self.max_age_days < 1:
            problems.append("PROPOSED_MAX_AGE_DAYS must be at least 1")
        if self.day_quota_minutes < 1:
            problems.append("PROPOSED_DAY_QUOTA_MINUTES must be at least 1")
        if self.writes_per_minute < 1:
            problems.append("PROPOSED_WRITES_PER_MINUTE must be at least 1")
        if not 0 <= self.day_boundary_hour < HOURS_PER_DAY:
            problems.append("DAY_BOUNDARY_HOUR must be 0-23")
        if not 0 <= self.min_age_minutes <= MAX_MIN_AGE_MINUTES:
            problems.append(f"PROPOSED_MIN_AGE_MINUTES must be 0-{MAX_MIN_AGE_MINUTES}")
        if not 0 <= self.clearance_minutes <= MAX_CLEARANCE_MINUTES:
            problems.append(
                f"PROPOSED_CLEARANCE_MINUTES must be 0-{MAX_CLEARANCE_MINUTES}"
            )
        try:
            ZoneInfo(self.tz_name)
        except ZoneInfoNotFoundError, ValueError:
            problems.append("MT_TZ is not a known time zone")
        return problems


@dataclass(frozen=True)
class ProposalRequest:
    client: str
    name: str
    start_wall: datetime
    end_wall: datetime
    reason: str
    source: str | None
    raw: dict

    @property
    def duration(self) -> timedelta:
        return self.end_wall - self.start_wall


@dataclass(frozen=True)
class Result:
    status: int
    body: dict
    replayed: bool = False


@dataclass
class BatchItem:
    """One proposal of a batch and what became of it."""

    index: int
    body: object
    key: str | None
    request: ProposalRequest | None = None
    status: str = "not_attempted"
    body_out: dict = field(default_factory=dict)
    error: ProposalError | None = None

    def refuse(self, error: ProposalError, status: str = "refused") -> None:
        self.status, self.error = status, error

    def accept(self, status: str, response: dict) -> None:
        """Keep the result without the timeline context, to stay compact."""
        self.status = status
        self.body_out = {
            k: v for k, v in response.items() if k not in {"before", "after"}
        }

    def to_json(self) -> dict:
        return {
            "index": self.index,
            "idempotencyKey": self.key,
            "status": self.status,
            **self.body_out,
            **(self.error.to_json() if self.error else {}),
        }


@dataclass(eq=False)
class TrimPiece:
    """One proposal to create for a free part."""

    request: ProposalRequest
    body: dict | None = None
    error: ProposalError | None = None

    def to_json(self, tz: ZoneInfo) -> dict:
        if self.body:
            return {k: self.body[k] for k in ("start", "end", "activityId")}
        return {
            "start": from_wall(self.request.start_wall, tz).isoformat(),
            "end": from_wall(self.request.end_wall, tz).isoformat(),
            "activityId": None,
            **({"error": self.error.code} if self.error else {}),
        }


@dataclass
class TrimPart:
    """A free part of a trimmed proposal that is created again.

    Usually one piece; more if something was tagged inside it meanwhile.
    """

    number: int
    pieces: list[TrimPiece]
    settled: bool = False

    @property
    def error(self) -> ProposalError | None:
        return next((p.error for p in self.pieces if p.error), None)


@dataclass
class CleanupItem:
    """An owned proposal that overlaps a real tag of its client."""

    target: TagActivity
    entry: AuditEntry | None
    parts: list[TrimPart]
    covered_by: list[TagActivity] = field(default_factory=list)
    trim_id: int | None = None
    resumed: bool = False
    # Failed, but worth another cleanup request.
    unfinished: bool = False
    status: str = "not_attempted"
    error: ProposalError | None = None

    @property
    def action(self) -> str:
        if self.resumed:
            return "resume"
        return "trim" if self.parts else "delete"

    def to_json(self, tz: ZoneInfo) -> dict:
        return {
            **self.target.to_json(tz),
            "action": self.action,
            "status": self.status,
            "coveredBy": [a.to_json(tz) for a in self.covered_by],
            "remaining": [
                piece.to_json(tz) for part in self.parts for piece in part.pieces
            ],
            **(self.error.to_json() if self.error else {}),
        }


def added_activities(
    before: list[TagActivity], after: list[TagActivity]
) -> list[TagActivity]:
    before_ids = {a.activity_id for a in before}
    return [a for a in after if a.activity_id not in before_ids]


def changed_activities(
    before: list[TagActivity],
    after: list[TagActivity],
    near: tuple[datetime, datetime],
) -> tuple[list[TagActivity], list[TagActivity]]:
    """Changed or vanished activities, split into (near, elsewhere).

    An activity is near if its old or its new version overlaps ``near``, so a
    tag moved into or out of the proposal's neighbourhood counts as near.
    """
    lo, hi = near
    after_by_id = {a.activity_id: a for a in after}
    close: list[TagActivity] = []
    far: list[TagActivity] = []
    for old in before:
        new = after_by_id.get(old.activity_id)
        if new == old:
            continue
        is_near = old.overlaps(lo, hi) or (new is not None and new.overlaps(lo, hi))
        (close if is_near else far).append(old)
    return close, far


def _tag_names(combinations: Iterable[object]) -> set[str]:
    """Single tag names from comma-separated tag combinations."""
    return {
        tag.strip()
        for combination in combinations
        if isinstance(combination, str)
        for tag in combination.split(",")
    }


def free_ranges(
    start: datetime, end: datetime, taken: Iterable[TagActivity]
) -> list[tuple[datetime, datetime]]:
    """Parts of [start, end] not covered by ``taken``, in whole seconds.

    Parts shorter than MIN_DURATION are dropped: they are too short to propose.
    """
    second = timedelta(seconds=1)
    free = []
    cursor = start
    for activity in sorted(taken, key=lambda a: a.start):
        if activity.start >= end:
            break
        # Never round into a tag: down to its start, up from its end.
        free.append((cursor, activity.start.replace(microsecond=0)))
        tag_end = activity.end.replace(microsecond=0)
        if tag_end < activity.end:
            tag_end += second
        cursor = max(cursor, tag_end)
    free.append((cursor, end))
    return [(lo, hi) for lo, hi in free if hi - lo >= MIN_DURATION]


def parse_offset_datetime(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise ProposalError(
            STATUS_BAD_REQUEST, "invalid_range", f"{name} must be a string"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise ProposalError(
            STATUS_BAD_REQUEST, "invalid_range", f"{name} must be ISO 8601"
        ) from e
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ProposalError(
            STATUS_BAD_REQUEST, "invalid_range", f"{name} must include a UTC offset"
        )
    return parsed


class ProposedTagService:
    def __init__(
        self,
        settings: ProposalSettings,
        *,
        clear_cache: Callable[[], object],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.audit = AuditLog(settings.audit_db_path)
        self._clear_cache = clear_cache
        self.now = now or (lambda: datetime.now(UTC))
        self._thread_lock = threading.Lock()
        self._write_slots = threading.BoundedSemaphore(WRITE_SLOTS)
        self._upstream_ready = False
        self._upstream_failure: tuple[float, str] | None = None
        # Set when the flag file could not be written: writes stay locked in
        # this process, and the intent of the failed write is left open so the
        # first write after a restart locks again.
        self._memory_lock: str | None = None

    # ------------------------------------------------------------------ status

    @staticmethod
    def _client() -> ManicTimeClient:
        return current_app.extensions["mt_client"]

    @property
    def _timeline_key(self) -> str:
        """The configured Tags timeline; writes are disabled if it is invalid."""
        key = self.settings.tags_timeline_key
        if key is None or not TIMELINE_KEY_PATTERN.fullmatch(key):
            raise ProposalError(
                STATUS_SERVICE_UNAVAILABLE,
                "not_configured",
                "TAGS_TIMELINE_KEY is missing or invalid",
            )
        return key

    def write_status(
        self, *, dry_run: bool = False
    ) -> tuple[bool, str | None, str | None]:
        """(enabled, reason code, detail). Reason codes are safe to expose.

        A dry run only tolerates the kill switch (WRITE_ENABLED=false); every
        other reason blocks it as well.
        """
        problems = self.settings.problems
        if not self.settings.write_enabled and not dry_run:
            return False, "disabled", "; ".join(("WRITE_ENABLED is false", *problems))
        if problems:
            return False, "misconfigured", "; ".join(problems)
        local = self._local_problem()
        if local:
            return False, *local
        problem = self._check_upstream()
        if problem:
            return False, "upstream_check_failed", problem
        return True, None, None

    def require_writes(self, *, dry_run: bool = False) -> None:
        try:
            interrupted = self._interrupted_intents()
        except AuditUnavailableError:
            interrupted = []  # reported by write_status below
        if interrupted:
            # Persist the lock now, as the locked preflight would.
            with self._write_lock():
                self._reconcile_intents()
        enabled, _code, detail = self.write_status(dry_run=dry_run)
        if not enabled:
            raise ProposalError(STATUS_FORBIDDEN, "writes_disabled", detail or "")

    def _lock_detail(self) -> str | None:
        if self._memory_lock is not None:
            return (
                f"writes locked after a failure ({self._memory_lock}); the flag "
                "file could not be written"
            )
        flag = self.settings.disabled_flag_path
        if flag.exists():
            return f"writes locked after a failure ({flag})"
        return None

    def _local_problem(self) -> tuple[str, str] | None:
        """(reason code, detail) of a lock or storage problem, if any."""
        lock = self._lock_detail()
        if lock:
            return "operator_lock", lock
        storage = self._storage_problem()
        if storage:
            return "storage_unavailable", storage
        try:
            interrupted = self._interrupted_intents()
        except AuditUnavailableError:
            return "storage_unavailable", "audit log unavailable"
        if interrupted:
            ids = [e.audit_id for e in interrupted]
            return (
                "operator_lock",
                f"interrupted write with unknown outcome (intent ids {ids})",
            )
        return None

    def _interrupted_intents(self) -> list[AuditEntry]:
        """Intents left open by an interrupted write (see _reconcile_intents).

        Only checked while the write lock is free, so an open intent cannot
        belong to a write in flight in this process. Under the lock (a write
        or its preflight is running) the check is skipped: the preflight
        reconciles open intents itself.
        """
        if not self._thread_lock.acquire(blocking=False):
            return []
        try:
            return self.audit.open_intents()
        finally:
            self._thread_lock.release()

    def _storage_problem(self) -> str | None:
        """Fail closed if the audit log or the lock flag could not be written."""
        directories = dict.fromkeys(
            (
                self.settings.audit_db_path.parent,
                self.settings.disabled_flag_path.parent,
            )
        )
        for directory in directories:
            if not directory.is_dir() or not os.access(directory, os.W_OK | os.X_OK):
                return f"{directory} is not a writable directory"
        return None

    def _check_upstream(self) -> str | None:
        """Startup check, run lazily; cached once it passes, retried after 60 s."""
        if self._upstream_ready:
            return None
        failure = self._upstream_failure
        if (
            failure
            and monotonic_clock.monotonic() - failure[0] < UPSTREAM_RETRY_SECONDS
        ):
            return failure[1]
        problem = self._run_upstream_check()
        if problem:
            self._upstream_failure = (monotonic_clock.monotonic(), problem)
            return problem
        self._upstream_failure = None
        self._upstream_ready = True
        return None

    def _run_upstream_check(self) -> str | None:
        client = self._client()
        try:
            timelines = client.get_timelines(**self._deadline_kwargs())
            tags = client.get_tag_combinations(get_all=True, **self._deadline_kwargs())
        except (ManicTimeAPIError, httpx.HTTPError) as e:
            _logger.warning("Proposed tags upstream check failed: %s", e)
            return "ManicTime unreachable during configuration check"
        except Exception:
            _logger.exception("Proposed tags upstream check failed unexpectedly")
            return "configuration check failed unexpectedly"
        problem = self._check_timeline(timelines)
        if not problem:
            try:
                problem = self._check_clients(tags)
            except ProposalError as e:
                problem = f"allowlist check failed: {e.detail}"
            except Exception:
                _logger.exception("Proposed tags allowlist check failed unexpectedly")
                problem = "allowlist check failed unexpectedly"
        if problem:
            _logger.error("Proposed tags disabled: %s", problem)
        return problem

    def _check_timeline(self, payload: object) -> str | None:
        timelines = payload.get("timelines") if isinstance(payload, dict) else None
        for timeline in timelines if isinstance(timelines, list) else []:
            if not isinstance(timeline, dict):
                continue
            if self._timeline_key not in {
                timeline.get("timelineKey"),
                timeline.get("timelineId"),
            }:
                continue
            type_info = timeline.get("timelineType") or timeline.get("schema") or {}
            type_name = (
                type_info.get("typeName") or type_info.get("name")
                if isinstance(type_info, dict)
                else None
            )
            if isinstance(type_name, str) and type_name.lower().endswith("/tags"):
                return None
            return "TAGS_TIMELINE_KEY is not a Tags timeline"
        return "TAGS_TIMELINE_KEY not found in /api/timelines"

    def _check_clients(self, payload: object) -> str | None:
        combos = payload.get("tagCombinations") if isinstance(payload, dict) else None
        if not isinstance(combos, list):
            return "unexpected tag list response"
        if combos:
            # A populated list is authoritative: a renamed or retired client
            # must not be accepted because of its old activities.
            known, where = _tag_names(combos), "tags"
        else:
            # The list can be empty although the tags are in use.
            known = self._recently_used_tags()
            where = (
                f"the last {CLIENT_LOOKBACK.days} days of the Tags timeline "
                "(the tag list is empty)"
            )
        missing = [c for c in self.settings.clients if c not in known]
        if missing:
            return f"allowlisted clients not found in {where}: {', '.join(missing)}"
        return None

    def _recently_used_tags(self) -> set[str]:
        now = to_wall(self.now(), self.settings.tz)
        activities = self._read((now - CLIENT_LOOKBACK, now))
        return _tag_names(a.name for a in activities)

    def _disable_writes(self, reason: str, details: dict) -> bool:
        """Lock writes; True if the lock was persisted to the flag file.

        The in-memory lock is set first, so writes are locked even if the flag
        file cannot be written; it is dropped once the file carries the lock.
        """
        self._memory_lock = reason
        flag = self.settings.disabled_flag_path
        payload = {"reason": reason, "at": self.now().isoformat(), **details}
        tmp = flag.with_name(flag.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2))
            tmp.replace(flag)
        except OSError:
            _logger.critical(
                "Proposed-tag writes locked in memory only (%s): cannot write %s",
                reason,
                flag,
                exc_info=True,
            )
            return False
        self._memory_lock = None
        _logger.critical("Proposed-tag writes disabled: %s (%s)", reason, flag)
        return True

    @contextmanager
    def _write_lock(self) -> Generator[None]:
        """Serialise writes; answer 503 busy instead of waiting for long.

        The operation deadline is extended by the time spent waiting, so that
        it does not count against the write.
        """
        lock_path = self.settings.audit_db_path.with_name(
            self.settings.audit_db_path.name + ".lock"
        )
        waiting_since = monotonic_clock.monotonic()
        give_up = waiting_since + LOCK_WAIT_SECONDS
        if not self._write_slots.acquire(blocking=False):
            raise _busy()
        try:
            if not self._thread_lock.acquire(timeout=LOCK_WAIT_SECONDS):
                raise _busy()
            try:
                with lock_path.open("a") as handle:
                    self._lock_file(handle, give_up)
                    try:
                        deadline = _DEADLINE.get()
                        if deadline is not None:
                            waited = monotonic_clock.monotonic() - waiting_since
                            _DEADLINE.set(deadline + waited)
                        yield
                    finally:
                        fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                self._thread_lock.release()
        finally:
            self._write_slots.release()

    @staticmethod
    def _lock_file(handle: IO[str], give_up: float) -> None:
        """Only contended while two containers overlap, e.g. during a deploy."""
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if monotonic_clock.monotonic() >= give_up:
                    raise _busy() from None
                monotonic_clock.sleep(LOCK_POLL_SECONDS)
            else:
                return

    def _locked_preflight(self, *, dry_run: bool) -> None:
        """Re-check under the write lock: state may have changed while waiting."""
        self._reconcile_intents()
        self.require_writes(dry_run=dry_run)

    def _reconcile_intents(self) -> None:
        """Lock writes if an earlier write never recorded its outcome.

        Runs under the write lock, so no write can be in flight. The open
        intents are closed as "interrupted" only once the lock is persisted;
        the operator then checks the timeline and removes the flag file.
        """
        open_intents = self.audit.open_intents()
        if not open_intents:
            return
        ids = [e.audit_id for e in open_intents]
        _logger.critical("Writes with unknown outcome (intent ids %s)", ids)
        if not self._disable_writes(
            "interrupted write: the outcome of an upstream write is unknown",
            {"intentIds": ids},
        ):
            return
        for entry in open_intents:
            self.audit.append(
                NewEntry(
                    key_role=entry.key_role,
                    action=ACTION_INTENT_CLOSED,
                    request=entry.request,
                    result="interrupted",
                    intent_id=entry.audit_id,
                )
            )

    @contextmanager
    def _intent(self, intent: NewEntry) -> Generator[None]:
        """Bracket an upstream write with intent and closing audit rows."""
        intent_id = self.audit.append(intent)
        result = "error"
        close = True
        try:
            yield
            result = RESULT_SUCCESS
        except ProposalError as e:
            result = e.code
            raise
        except Exception:
            self._disable_writes(
                "unexpected error during an upstream write", {"intentId": intent_id}
            )
            raise
        except BaseException:
            # SystemExit / KeyboardInterrupt: gunicorn aborts a timed-out worker
            # with sys.exit() wherever it is. The outcome is unknown, so leave
            # the intent open; the next write attempt then locks writes.
            close = False
            raise
        finally:
            if close:
                self._close_intent(intent, intent_id, result)

    def _close_intent(self, intent: NewEntry, intent_id: int, result: str) -> None:
        if self._memory_lock is not None:
            _logger.critical(
                "Leaving intent %d open: the write lock exists only in memory",
                intent_id,
            )
            return
        try:
            self.audit.append(
                NewEntry(
                    key_role=intent.key_role,
                    action=ACTION_INTENT_CLOSED,
                    request=intent.request,
                    result=result,
                    intent_id=intent_id,
                )
            )
        except Exception:
            # The intent stays open, so the next write attempt locks writes.
            _logger.critical("Could not close intent %d", intent_id, exc_info=True)

    @contextmanager
    def _operation(self) -> Generator[None]:
        """Run one write request under the operation deadline."""
        deadline = monotonic_clock.monotonic() + OPERATION_BUDGET_SECONDS
        token = _DEADLINE.set(deadline)
        try:
            yield
        finally:
            _DEADLINE.reset(token)

    @staticmethod
    def _deadline_kwargs() -> dict:
        deadline = _DEADLINE.get()
        return {} if deadline is None else {"deadline": deadline}

    @staticmethod
    def _ensure_write_budget(extra_seconds: float = 0.0) -> None:
        """Only send a write while enough time is left to verify it."""
        deadline = _DEADLINE.get()
        remaining = None if deadline is None else deadline - monotonic_clock.monotonic()
        if (
            remaining is not None
            and remaining < POST_WRITE_RESERVE_SECONDS + extra_seconds
        ):
            raise WriteBudgetError(
                STATUS_BAD_GATEWAY,
                "upstream_error",
                "ManicTime responds too slowly to verify a write in time; "
                "nothing was written",
            )

    # -------------------------------------------------------------- validation

    def _validate_create(self, body: object) -> ProposalRequest:
        if not isinstance(body, dict):
            raise ProposalError(
                STATUS_BAD_REQUEST, "invalid_request", "body must be a JSON object"
            )
        unknown = sorted(set(body) - CREATE_FIELDS)
        if unknown:
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_request",
                f"unknown fields: {', '.join(unknown)}",
            )
        client = body.get("client")
        if not isinstance(client, str) or client not in self.settings.clients:
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "tag_not_allowed",
                "client must be exactly one allowlisted client name",
            )
        reason = body.get("reason")
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > MAX_REASON_LENGTH
        ):
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "reason_required",
                f"reason must be 1-{MAX_REASON_LENGTH} characters",
            )
        source = body.get("source")
        if isinstance(source, str) and not source.strip():
            source = None  # an empty source is treated as absent
        if source is not None and (
            not isinstance(source, str) or len(source) > MAX_SOURCE_LENGTH
        ):
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_request",
                f"source must be a string of at most {MAX_SOURCE_LENGTH} characters",
            )
        start = parse_offset_datetime(body.get("start"), "start")
        end = parse_offset_datetime(body.get("end"), "end")
        self._validate_range(start, end)
        tz = self.settings.tz
        return ProposalRequest(
            client=client,
            name=f"{client}{self.settings.suffix}",
            start_wall=to_wall(start, tz),
            end_wall=to_wall(end, tz),
            reason=reason,
            source=source,
            raw=body,
        )

    def _validate_range(self, start: datetime, end: datetime) -> None:
        now = self.now()
        tz = self.settings.tz
        max_duration = timedelta(minutes=self.settings.max_minutes)
        clearance = timedelta(minutes=self.settings.clearance_minutes)
        problem = None
        # The UTC offset may have fractions too, so check the local times as well.
        if any(
            v.microsecond for v in (start, end, to_wall(start, tz), to_wall(end, tz))
        ):
            problem = "times must be whole seconds"
        elif not start < end:
            problem = "start must be before end"
        elif not MIN_DURATION <= end - start <= max_duration:
            problem = f"duration must be 1-{self.settings.max_minutes} minutes"
        elif end > now - timedelta(minutes=self.settings.min_age_minutes):
            problem = (
                f"end must be at least {self.settings.min_age_minutes} minutes "
                "in the past"
            )
        elif start < now - timedelta(days=self.settings.max_age_days):
            problem = f"start must be at most {self.settings.max_age_days} days ago"
        elif (
            is_ambiguous(start, tz)
            or is_ambiguous(end, tz)
            or crosses_offset_change(start - clearance, end + clearance, tz)
        ):
            problem = (
                "range or its clearance band touches a DST change and cannot be "
                "stored unambiguously"
            )
        if problem:
            raise ProposalError(STATUS_BAD_REQUEST, "invalid_range", problem)

    @staticmethod
    def validate_idempotency_key(value: str | None) -> str:
        if not value:
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "idempotency_key_required",
                "Idempotency-Key header is required",
            )
        if not IDEMPOTENCY_KEY_PATTERN.fullmatch(value):
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_request",
                "Idempotency-Key must be 1-128 characters of [A-Za-z0-9_.:-]",
            )
        return value

    def validate_range_params(
        self, from_raw: str | None, to_raw: str | None
    ) -> tuple[datetime, datetime]:
        if not from_raw or not to_raw:
            raise ProposalError(
                STATUS_BAD_REQUEST, "invalid_range", "fromTime and toTime are required"
            )
        start = parse_offset_datetime(from_raw, "fromTime")
        end = parse_offset_datetime(to_raw, "toTime")
        if not start < end or end - start > MAX_LIST_RANGE:
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_range",
                "fromTime must be before toTime, at most 31 days apart",
            )
        return to_wall(start, self.settings.tz), to_wall(end, self.settings.tz)

    # ------------------------------------------------------------ timeline I/O

    def _day_start(self, wall: datetime) -> datetime:
        boundary = self.settings.day_boundary_hour
        shifted = wall - timedelta(hours=boundary)
        return datetime.combine(shifted.date(), time(boundary))

    def _window(self, start: datetime, end: datetime) -> tuple[datetime, datetime]:
        return (
            min(start - READ_MARGIN, self._day_start(start)),
            max(end + READ_MARGIN, self._day_start(end) + timedelta(days=1)),
        )

    def _read(self, window: tuple[datetime, datetime]) -> list[TagActivity]:
        return self._read_snapshot(window).activities

    def _read_snapshot(self, window: tuple[datetime, datetime]) -> TimelineSnapshot:
        frm, to = window
        try:
            payload = self._client().get_activities(
                self._timeline_key,
                wall_to_upstream(frm),
                wall_to_upstream(to),
                **self._deadline_kwargs(),
            )
        except ManicTimeAPIError as e:
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "upstream_error",
                "reading the Tags timeline failed",
                upstream_status=e.status_code,
            ) from e
        except httpx.HTTPError as e:
            raise ProposalError(
                STATUS_BAD_GATEWAY, "upstream_error", "ManicTime unreachable"
            ) from e
        try:
            snapshot = parse_timeline(payload)
        except TimelineShapeError as e:
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "upstream_error",
                f"unexpected Tags timeline response: {e}",
            ) from e
        activities = snapshot.activities
        ids = [a.activity_id for a in activities]
        if len(ids) != len(set(ids)):
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "upstream_error",
                "Tags timeline returned duplicate activity ids",
            )
        return TimelineSnapshot(
            [a for a in activities if a.overlaps(frm, to)], snapshot.last_change_id
        )

    def _read_back(self, window: tuple[datetime, datetime]) -> TimelineSnapshot:
        last_error: Exception | None = None
        for _ in range(READ_BACK_ATTEMPTS):
            try:
                return self._read_snapshot(window)
            except ProposalError as e:
                last_error = e
            except Exception as e:
                _logger.exception("Unexpected error during read-back")
                last_error = e
        if last_error is None:  # pragma: no cover - loop always runs
            msg = "read-back did not run"
            raise RuntimeError(msg)
        raise last_error

    def _json(self, activities: list[TagActivity]) -> list[dict]:
        return [a.to_json(self.settings.tz) for a in activities]

    def _context(
        self, activities: list[TagActivity], start: datetime, end: datetime
    ) -> list[dict]:
        lo, hi = start - CONTEXT_MARGIN, end + CONTEXT_MARGIN
        return self._json(
            sorted(
                (a for a in activities if a.overlaps(lo, hi) or lo <= a.start <= hi),
                key=lambda a: (a.start, a.activity_id),
            )
        )

    # ------------------------------------------------------------------ create

    def create(
        self, body: object, idempotency_key: str | None, *, role: str, dry_run: bool
    ) -> Result:
        with self._operation():
            self.require_writes(dry_run=dry_run)
            return self._create(body, idempotency_key, role=role, dry_run=dry_run)

    def _create(
        self, body: object, idempotency_key: str | None, *, role: str, dry_run: bool
    ) -> Result:
        action = "dry_run" if dry_run else "create"
        raw = body if isinstance(body, dict) else {"_invalid_body": True}
        try:
            key = self.validate_idempotency_key(idempotency_key)
            request = self._validate_create(body)
            with self._write_lock():
                self._locked_preflight(dry_run=dry_run)
                return self._create_locked(request, key, role=role, dry_run=dry_run)
        except ProposalError as e:
            self._audit_refusal(raw, idempotency_key, e, role=role, action=action)
            raise

    def _audit_refusal(
        self,
        raw: dict,
        key: str | None,
        error: ProposalError,
        *,
        role: str,
        action: str,
    ) -> None:
        self.audit.append(
            NewEntry(
                key_role=role,
                action=action,
                request=raw,
                result=error.code,
                idempotency_key=key,
                upstream_status=error.upstream_status,
            )
        )

    def _fit(
        self, request: ProposalRequest, activities: list[TagActivity]
    ) -> tuple[ProposalRequest, list[TagActivity]]:
        """Check the request against the timeline: overlap rules and quota.

        Returns the request, cut if overlaps are allowed, and the activities in
        the window its read-back will cover.
        """
        if self.settings.allow_overlap:
            request = self._cut_to_free_time(request, activities)
        else:
            self._check_overlap(request, activities)
        window = self._window(request.start_wall, request.end_wall)
        before = [a for a in activities if a.overlaps(*window)]
        self._check_quota(request, before)
        return request, before

    def _create_locked(
        self, request: ProposalRequest, key: str, *, role: str, dry_run: bool
    ) -> Result:
        if not dry_run:
            replay = self.audit.find_idempotent_create(key)
            if replay is not None:
                return self._replay(replay, request)
        window = self._window(request.start_wall, request.end_wall)
        snapshot = self._read_snapshot(window)
        last_change_id = _require_change_id(snapshot)
        request, before = self._fit(request, snapshot.activities)
        if dry_run:
            planned = TagActivity(
                "(planned)", request.name, request.start_wall, request.end_wall
            )
            audit_id = self.audit.append(
                self._entry(request, role=role, key=key, action="dry_run")
            )
            return Result(
                200,
                self._response(request, before, [*before, planned], audit_id=audit_id),
            )
        self._ensure_write_budget()
        intent = NewEntry(
            key_role=role,
            action=ACTION_INTENT,
            request={"op": "create"},
            result="pending",
            idempotency_key=key,
            name=request.name,
            start_wall=request.start_wall,
            end_wall=request.end_wall,
        )
        with self._intent(intent):
            return self._write_and_verify(
                request,
                key=key,
                role=role,
                before=before,
                last_change_id=last_change_id,
            )

    # ------------------------------------------------------------------- batch

    @property
    def max_batch_size(self) -> int:
        """A batch must also fit into the write rate limit."""
        return max(1, min(MAX_BATCH_SIZE, self.settings.writes_per_minute))

    def create_batch(self, body: object, *, role: str, dry_run: bool) -> Result:
        """Check all proposals first, then write them one at a time.

        Nothing is written if any proposal is refused. Every write takes the
        same path as a single create, including a fresh read and the read-back;
        the first failure stops the batch.
        """
        with self._operation():
            self.require_writes(dry_run=dry_run)
            items = self._batch_items(body)
            with self._write_lock():
                self._locked_preflight(dry_run=dry_run)
                self._plan_batch(items, role=role, dry_run=dry_run)
                if dry_run:
                    return Result(200, _batch_json(items, complete=True))
                return self._write_batch(items, role=role)

    def _batch_items(self, body: object) -> list[BatchItem]:
        proposals = body.get("proposals") if isinstance(body, dict) else None
        if (
            not isinstance(body, dict)
            or set(body) != {"proposals"}
            or not isinstance(proposals, list)
            or not 1 <= len(proposals) <= self.max_batch_size
        ):
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_request",
                'body must be {"proposals": [...]} with 1-'
                f"{self.max_batch_size} proposals",
            )
        items = []
        for index, proposal in enumerate(proposals):
            if not isinstance(proposal, dict):
                items.append(BatchItem(index, proposal, None))
                continue
            key = proposal.get("idempotencyKey")
            rest = {k: v for k, v in proposal.items() if k != "idempotencyKey"}
            items.append(BatchItem(index, rest, key if isinstance(key, str) else None))
        return items

    def _validate_item(self, item: BatchItem, seen: set[str]) -> None:
        key = self.validate_idempotency_key(item.key)
        if key in seen:
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_request",
                "idempotencyKey is used twice in this batch",
            )
        seen.add(key)
        item.request = self._validate_create(item.body)
        replay = self.audit.find_idempotent_create(key)
        if replay is not None:
            item.accept("existing", self._replay(replay, item.request).body)

    def _plan_batch(self, items: list[BatchItem], *, role: str, dry_run: bool) -> None:
        """Check every proposal against the timeline and the ones before it."""
        seen: set[str] = set()
        for item in items:
            try:
                self._validate_item(item, seen)
            except ProposalError as e:
                item.refuse(e)
        todo = [
            (item, item.request)
            for item in items
            if item.request is not None and item.status == "not_attempted"
        ]
        self._plan_on_timeline(todo)

        action = "dry_run" if dry_run else "create"
        refused = 0
        for item in items:
            if item.error is None:
                continue
            refused += 1
            raw = item.body if isinstance(item.body, dict) else {"_invalid_body": True}
            self._audit_refusal(raw, item.key, item.error, role=role, action=action)
        if refused:
            raise ProposalError(
                STATUS_CONFLICT,
                "batch_refused",
                f"{refused} of {len(items)} proposals were refused; "
                "nothing was written",
                extra=_batch_json(items, complete=False),
            )
        if dry_run:
            for item, request in todo:
                self.audit.append(
                    self._entry(request, role=role, key=item.key, action=action)
                )

    def _plan_on_timeline(self, todo: list[tuple[BatchItem, ProposalRequest]]) -> None:
        windows = _merge_windows(
            [self._window(r.start_wall, r.end_wall) for _, r in todo]
        )
        if len(windows) > MAX_BATCH_GROUPS:
            raise ProposalError(
                STATUS_BAD_REQUEST,
                "invalid_request",
                f"the proposals fall into {len(windows)} separate groups of days "
                f"(at most {MAX_BATCH_GROUPS}); split the batch",
            )
        activities = self._read_windows(windows)
        for item, request in todo:
            window = self._window(request.start_wall, request.end_wall)
            try:
                fitted, _ = self._fit(
                    request, [a for a in activities if a.overlaps(*window)]
                )
            except ProposalError as e:
                item.refuse(e)
                continue
            planned = TagActivity(
                f"(planned {item.index})",
                fitted.name,
                fitted.start_wall,
                fitted.end_wall,
            )
            activities.append(planned)
            times = planned.to_json(self.settings.tz)
            del times["activityId"]
            item.accept("planned", times)

    def _read_windows(
        self, windows: list[tuple[datetime, datetime]]
    ) -> list[TagActivity]:
        # An activity reaching into two windows is read twice.
        by_id = {a.activity_id: a for window in windows for a in self._read(window)}
        return list(by_id.values())

    def _write_batch(self, items: list[BatchItem], *, role: str) -> Result:
        todo = [item for item in items if item.status == "planned"]
        for item in todo:
            item.status, item.body_out = "not_attempted", {}
        for item in todo:
            if item.request is None or item.key is None:  # pragma: no cover
                msg = "planned item without request"
                raise RuntimeError(msg)
            try:
                self._ensure_write_budget()
                self._locked_preflight(dry_run=False)
                result = self._create_locked(
                    item.request, item.key, role=role, dry_run=False
                )
            except WriteBudgetError as e:
                # Nothing was sent for this one; a resend continues here.
                return _out_of_time(
                    _batch_json(items, complete=False),
                    e,
                    progress=any(i.status == "created" for i in items),
                )
            except ProposalError as e:
                item.refuse(
                    ProposalError(
                        e.status,
                        e.code,
                        e.detail,
                        conflicts=e.conflicts,
                        extra=e.extra,
                    ),
                    "failed",
                )
                self._audit_refusal(
                    item.request.raw, item.key, e, role=role, action="create"
                )
                e.extra = {**e.extra, **_batch_json(items, complete=False)}
                raise
            item.accept("created", result.body)
        return Result(201 if todo else 200, _batch_json(items, complete=True))

    def _replay(self, entry: AuditEntry, request: ProposalRequest) -> Result:
        # Compare with the range that was requested: the stored one may be cut.
        tz = self.settings.tz
        start = parse_offset_datetime(entry.request.get("start"), "start")
        end = parse_offset_datetime(entry.request.get("end"), "end")
        same = (
            entry.name == request.name
            and to_wall(start, tz) == request.start_wall
            and to_wall(end, tz) == request.end_wall
        )
        if not same or entry.response is None:
            raise ProposalError(
                STATUS_CONFLICT,
                "idempotency_conflict",
                "Idempotency-Key was already used for a different proposal",
            )
        if entry.activity_id and self.audit.was_deleted(entry.activity_id):
            raise ProposalError(
                STATUS_CONFLICT,
                "idempotency_conflict",
                "the proposal created with this Idempotency-Key was deleted; "
                "use a new Idempotency-Key to propose it again",
            )
        return Result(201, {**entry.response, "auditId": entry.audit_id}, replayed=True)

    def _cut_to_free_time(
        self, request: ProposalRequest, activities: list[TagActivity]
    ) -> ProposalRequest:
        """Cut the proposal where tags of the same client start or end.

        A promoted proposal carries the client's own tag, so the same time is
        not proposed again after the user accepted it.
        """
        start, end = request.start_wall, request.end_wall
        same_client = [
            a
            for a in activities
            if a.overlaps(start, end)
            and _tag_names([a.name]) & {request.client, request.name}
        ]
        free = free_ranges(start, end, same_client)
        if len(free) == 1:
            lo, hi = free[0]
            return dataclasses.replace(request, start_wall=lo, end_wall=hi)
        tz = self.settings.tz
        raise ProposalError(
            STATUS_CONFLICT,
            "overlap",
            "tags of the same client split the range; propose each free part separately"
            if free
            else "tags of the same client leave no free minute in the range",
            conflicts=self._json(same_client),
            extra={
                "free": [
                    {
                        "start": from_wall(lo, tz).isoformat(),
                        "end": from_wall(hi, tz).isoformat(),
                    }
                    for lo, hi in free
                ]
            },
        )

    def _check_overlap(
        self, request: ProposalRequest, activities: list[TagActivity]
    ) -> None:
        minutes = self.settings.clearance_minutes
        clearance = timedelta(minutes=minutes)
        lo, hi = request.start_wall - clearance, request.end_wall + clearance
        conflicts = [a for a in activities if a.overlaps(lo, hi)]
        if conflicts:
            detail = "proposal overlaps existing tag activities"
            if minutes:
                detail += f" or lies within their {minutes}-minute clearance band"
            raise ProposalError(
                STATUS_CONFLICT,
                "overlap",
                detail,
                conflicts=self._json(conflicts),
            )

    def _check_quota(
        self, request: ProposalRequest, activities: list[TagActivity]
    ) -> None:
        quota = timedelta(minutes=self.settings.day_quota_minutes)
        proposals = [a for a in activities if a.name.endswith(self.settings.suffix)]
        day = self._day_start(request.start_wall)
        while day < request.end_wall:
            day_end = day + timedelta(days=1)
            used = sum(
                (_overlap(a.start, a.end, day, day_end) for a in proposals),
                timedelta(),
            )
            new = _overlap(request.start_wall, request.end_wall, day, day_end)
            if used + new > quota:
                raise ProposalError(
                    STATUS_CONFLICT,
                    "day_quota",
                    f"proposed time on {day.date()} would be "
                    f"{round((used + new).total_seconds() / 60, 1):g} min "
                    f"(quota {self.settings.day_quota_minutes} min)",
                    conflicts=self._json(
                        [p for p in proposals if p.overlaps(day, day_end)]
                    ),
                )
            day = day_end

    def _write_and_verify(
        self,
        request: ProposalRequest,
        *,
        key: str,
        role: str,
        before: list[TagActivity],
        last_change_id: str,
    ) -> Result:
        write_error: Exception | None = None
        created_id = None
        try:
            created = self._client().create_activity(
                self._timeline_key,
                request.name,
                wall_to_upstream(request.start_wall),
                int(request.duration.total_seconds()),
                expected_last_change_id=last_change_id,
                **self._deadline_kwargs(),
            )
            created_id = extract_created_id(created)
        except (ManicTimeAPIError, httpx.HTTPError) as e:
            write_error = e
        except Exception as e:
            # Unknown failure: the write may still have happened, so the
            # read-back and rollback below run exactly as for an upstream error.
            _logger.exception("Unexpected error from the create call")
            write_error = e
        finally:
            self._clear_cache()

        snapshot = self._read_back_or_lock(request, "create read-back failed")
        after = snapshot.activities
        # Ours: new activities with our exact name, plus whatever ManicTime said
        # it created, whatever it is called now (e.g. a normalised name).
        ours = [
            a
            for a in added_activities(before, after)
            if a.name == request.name or a.activity_id == created_id
        ]
        damage = self._damage(before, after, *_affected_range(request, ours))
        if write_error and _definitely_not_applied(write_error) and not ours:
            if damage:
                # Not our doing: typically the user's edit that made ManicTime
                # refuse the write. Nothing to undo, no reason to lock.
                self._audit_change(
                    "foreign_change", damage, request.start_wall, request.end_wall
                )
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "upstream_error",
                "ManicTime rejected the write; nothing was changed",
                upstream_status=getattr(write_error, "status_code", None),
                outcome=NOT_APPLIED,
            )
        matching = [
            a
            for a in ours
            if a.start == request.start_wall
            and a.end == request.end_wall
            and created_id in {None, a.activity_id}
            # The user may already have promoted it: that is a success, too.
            and (a.name == request.name or not self._looks_proposed(a))
        ]
        if write_error is None and not damage and len(ours) == len(matching) == 1:
            new = matching[0]
            body = self._response(request, before, after, activity_id=new.activity_id)
            audit_id = self.audit.append(
                self._entry(
                    request,
                    role=role,
                    key=key,
                    action="create",
                    activity_id=new.activity_id,
                    response=body,
                )
            )
            return Result(201, {**body, "auditId": audit_id})

        self._rollback(
            request,
            role=role,
            before=before,
            ours=ours,
            damage=damage,
            snapshot=snapshot,
        )
        ours_ids = {a.activity_id for a in ours}
        if write_error is None and (
            not ours or (created_id is not None and created_id not in ours_ids)
        ):
            # ManicTime accepted the create, but the activity it created was
            # not seen (not yet visible, or stored differently), so it could
            # not be rolled back: it may be on the timeline, unverified and
            # unowned. Lock writes until an operator checks.
            self._disable_writes(
                "create accepted but not verified",
                {"tag": request.name, "createdId": created_id},
            )
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "rollback_failed",
                "ManicTime accepted the create, but the new activity could not be "
                "found in the read-back; writes are disabled until an operator "
                "checks the Tags timeline",
                conflicts=self._json(damage + ours),
                outcome=ACCEPTED,
            )
        if write_error is not None and not damage and not ours:
            # The request may have been sent and committed after our read-backs
            # (timeout, dropped connection, 5xx). Nothing is visible yet, but a
            # late commit would be unverified and unowned, so lock writes until
            # an operator checks.
            self._disable_writes(
                "create outcome unknown",
                {"tag": request.name, "error": repr(write_error)},
            )
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "upstream_error",
                "the create call failed with an unknown outcome; writes are "
                "disabled until an operator checks the Tags timeline",
                upstream_status=getattr(write_error, "status_code", None),
            )
        raise ProposalError(
            STATUS_BAD_GATEWAY,
            "integrity_rollback",
            "read-back did not match the request; the write was rolled back",
            conflicts=self._json(damage + ours),
            outcome=NOT_APPLIED,
        )

    def _looks_proposed(self, activity: TagActivity) -> bool:
        """False once the user has replaced the proposed tag by a real one.

        Generous about spelling, in case ManicTime normalises names.
        """
        suffix = self.settings.suffix.casefold()
        return any(
            name.casefold().endswith(suffix) for name in _tag_names([activity.name])
        )

    def _damage(
        self,
        before: list[TagActivity],
        after: list[TagActivity],
        start: datetime,
        end: datetime,
        *,
        ignore_id: str | None = None,
    ) -> list[TagActivity]:
        """Changes near [start, end] (I5). Changes further away are logged only."""
        near, far = changed_activities(
            before, after, (start - NEAR_MARGIN, end + NEAR_MARGIN)
        )
        if far:
            # Not caused by the write as far as we can tell (another client
            # editing the timeline), but worth an operator's look.
            _logger.warning(
                "Tags timeline changed outside the integrity window during a write: %s",
                [(a.activity_id, a.name) for a in far],
            )
            self._audit_change("far_change", far, start, end)
        return [a for a in near if a.activity_id != ignore_id]

    def _audit_change(
        self, action: str, changed: list[TagActivity], start: datetime, end: datetime
    ) -> None:
        """Record changes that were not caused by our write."""
        self.audit.append(
            NewEntry(
                key_role="system",
                action=action,
                request={"changed": self._json(changed)},
                result="logged",
                start_wall=start,
                end_wall=end,
            )
        )

    def _read_back_or_lock(
        self, request: ProposalRequest, reason: str
    ) -> TimelineSnapshot:
        window = self._window(request.start_wall, request.end_wall)
        try:
            return self._read_back(window)
        except Exception as e:
            self._disable_writes(reason, {"tag": request.name})
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "rollback_failed",
                f"{reason}; the Tags timeline state is unknown and writes are "
                "disabled until an operator re-enables them",
            ) from e

    def _rollback(  # noqa: PLR0913
        self,
        request: ProposalRequest,
        *,
        role: str,
        before: list[TagActivity],
        ours: list[TagActivity],
        damage: list[TagActivity],
        snapshot: TimelineSnapshot,
    ) -> None:
        """Delete what the create added, unless it is a user tag by now.

        Each delete is based on a read that still shows the proposal, and sent
        with that read's change id. Whatever is left over locks writes.
        """
        removed_ids = {a.activity_id for a in ours}
        for _ in range(len(ours) + ROLLBACK_RETRIES):
            target = next(
                (
                    a
                    for a in snapshot.activities
                    if a.activity_id in removed_ids and self._looks_proposed(a)
                ),
                None,
            )
            if target is None or snapshot.last_change_id is None:
                break
            try:
                self._client().delete_activity(
                    self._timeline_key,
                    target.activity_id,
                    expected_last_change_id=snapshot.last_change_id,
                    **self._deadline_kwargs(),
                )
            except Exception:
                _logger.warning("Rollback delete failed", exc_info=True)
            self._clear_cache()
            snapshot = self._read_back_or_lock(request, "rollback read-back failed")
        after = snapshot.activities
        remaining = self._damage(before, after, *_affected_range(request, ours))
        leftover = [
            a
            for a in added_activities(before, after)
            if a.name == request.name or a.activity_id in removed_ids
        ]
        clean = not remaining and not leftover
        self.audit.append(
            NewEntry(
                key_role=role,
                action="rollback",
                request={
                    "removed": [a.activity_id for a in ours],
                    "changedBeforeRollback": self._json(damage),
                },
                result=RESULT_SUCCESS if clean else "rollback_failed",
                name=request.name,
                start_wall=request.start_wall,
                end_wall=request.end_wall,
            )
        )
        if not clean:
            conflicts = self._json(remaining + leftover)
            self._disable_writes("rollback failed", {"conflicts": conflicts})
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "rollback_failed",
                "rollback could not restore the Tags timeline; writes are disabled "
                "until an operator re-enables them",
                conflicts=conflicts,
            )

    def _entry(  # noqa: PLR0913
        self,
        request: ProposalRequest,
        *,
        role: str,
        key: str | None,
        action: str,
        activity_id: str | None = None,
        response: dict | None = None,
    ) -> NewEntry:
        return NewEntry(
            key_role=role,
            action=action,
            request=request.raw,
            result=RESULT_SUCCESS,
            idempotency_key=key,
            activity_id=activity_id,
            name=request.name,
            start_wall=request.start_wall,
            end_wall=request.end_wall,
            response=response,
        )

    def _response(
        self,
        request: ProposalRequest,
        before: list[TagActivity],
        after: list[TagActivity],
        *,
        activity_id: str | None = None,
        audit_id: int | None = None,
    ) -> dict:
        tz = self.settings.tz
        body = {
            "tag": request.name,
            "start": from_wall(request.start_wall, tz).isoformat(),
            "end": from_wall(request.end_wall, tz).isoformat(),
            "before": self._context(before, request.start_wall, request.end_wall),
            "after": self._context(after, request.start_wall, request.end_wall),
        }
        if activity_id is not None:
            body["activityId"] = activity_id
        if audit_id is not None:
            body["auditId"] = audit_id
        return body

    # ------------------------------------------------------------------ delete

    def delete_one(self, activity_id: str, *, role: str) -> dict:
        with self._operation():
            self.require_writes()
            if not ACTIVITY_ID_PATTERN.fullmatch(activity_id):
                raise ProposalError(
                    STATUS_BAD_REQUEST, "invalid_request", "invalid activity id"
                )
            with self._write_lock():
                self._locked_preflight(dry_run=False)
                return self._delete_owned(activity_id, role=role)

    def delete_range(
        self, from_raw: str | None, to_raw: str | None, *, role: str
    ) -> dict:
        with self._operation():
            self.require_writes()
            return self._delete_range(from_raw, to_raw, role=role)

    def _delete_range(
        self, from_raw: str | None, to_raw: str | None, *, role: str
    ) -> dict:
        start, end = self.validate_range_params(from_raw, to_raw)
        deleted: list[dict] = []
        skipped: list[dict] = []
        with self._write_lock():
            self._locked_preflight(dry_run=False)
            for entry in self.audit.owned_creates_in_range(start, end):
                activity_id = entry.activity_id or ""
                try:
                    deleted.append(self._delete_owned(activity_id, role=role))
                except ProposalError as e:
                    if e.code in {"not_found", "not_owned"}:
                        skipped.append({"activityId": activity_id, "reason": e.code})
                        continue
                    e.extra = {**e.extra, "deleted": deleted, "skipped": skipped}
                    raise
        return {"deleted": deleted, "skipped": skipped}

    def _delete_owned(
        self,
        activity_id: str,
        *,
        role: str,
        read: tuple[tuple[datetime, datetime], TimelineSnapshot] | None = None,
        trim_id: int | None = None,
    ) -> dict:
        """Delete an owned proposal, based on ``read`` (window, snapshot) if given.

        With ``trim_id``, it only counts if it was this call that deleted it.
        """
        entry = self.audit.owned_create(activity_id)
        if entry is None or entry.start_wall is None or entry.end_wall is None:
            raise self._delete_error(
                role=role,
                activity_id=activity_id,
                entry=None,
                status=STATUS_CONFLICT,
                code="not_owned",
                detail="activity was not created by this wrapper",
            )
        if read is None:
            window = self._window(entry.start_wall, entry.end_wall)
            snapshot = self._read_snapshot(window)
        else:
            window, snapshot = read
        last_change_id = _require_change_id(snapshot)
        before = snapshot.activities
        target = next((a for a in before if a.activity_id == activity_id), None)
        if target is None:
            raise self._delete_error(
                role=role,
                activity_id=activity_id,
                entry=entry,
                status=STATUS_NOT_FOUND,
                code="not_found",
                detail="proposal no longer exists in ManicTime",
            )
        if target.name != entry.name:
            raise self._delete_error(
                role=role,
                activity_id=activity_id,
                entry=entry,
                status=STATUS_CONFLICT,
                code="not_owned",
                detail="proposal was retagged by the user and is no longer a proposal",
            )
        self._ensure_write_budget()
        intent = NewEntry(
            key_role=role,
            action=ACTION_INTENT,
            request={"op": "delete", "trim": trim_id},
            result="pending",
            activity_id=target.activity_id,
            name=target.name,
            start_wall=target.start,
            end_wall=target.end,
        )
        with self._intent(intent):
            return self._delete_and_verify(
                target,
                entry,
                role=role,
                window=window,
                before=before,
                last_change_id=last_change_id,
                trim=trim_id is not None,
            )

    def _delete_and_verify(  # noqa: PLR0913
        self,
        target: TagActivity,
        entry: AuditEntry,
        *,
        role: str,
        window: tuple[datetime, datetime],
        before: list[TagActivity],
        last_change_id: str,
        trim: bool,
    ) -> dict:
        upstream_status = None
        write_error: Exception | None = None
        try:
            self._client().delete_activity(
                self._timeline_key,
                target.activity_id,
                expected_last_change_id=last_change_id,
                **self._deadline_kwargs(),
            )
        except ManicTimeAPIError as e:
            write_error = e
            upstream_status = e.status_code
        except httpx.HTTPError as e:
            write_error = e
            upstream_status = 0
        except Exception as e:
            # Unknown failure: verify exactly as for an upstream error.
            _logger.exception("Unexpected error from the delete call")
            write_error = e
            upstream_status = 0
        finally:
            self._clear_cache()
        try:
            after = self._read_back(window).activities
        except Exception as e:
            self._disable_writes(
                "delete read-back failed", {"activityId": target.activity_id}
            )
            raise ProposalError(
                STATUS_BAD_GATEWAY,
                "rollback_failed",
                "delete read-back failed; writes are disabled until an operator "
                "re-enables them",
            ) from e
        others = self._damage(
            before, after, target.start, target.end, ignore_id=target.activity_id
        )
        if others and write_error and _definitely_not_applied(write_error):
            # Not our doing, see _write_and_verify.
            self._audit_change("foreign_change", others, target.start, target.end)
            others = []
        if others:
            self._disable_writes(
                "delete changed other activities", {"conflicts": self._json(others)}
            )
            raise self._delete_error(
                role=role,
                activity_id=target.activity_id,
                entry=entry,
                status=STATUS_BAD_GATEWAY,
                code="integrity_failed",
                detail="delete changed other activities; writes are disabled "
                "until an operator re-enables them",
                conflicts=self._json(others),
            )
        if any(a.activity_id == target.activity_id for a in after):
            if write_error is None or not _definitely_not_applied(write_error):
                # Accepted but not visible yet, or sent with an unknown outcome
                # (timeout, dropped connection, 5xx): ManicTime may still apply
                # it after our read-back. A late delete would remove the
                # proposal without an audit row (and, if expectedLastChangeId
                # is not enforced, possibly a tag the user promoted meanwhile),
                # so lock writes until an operator checks.
                accepted = write_error is None
                self._disable_writes(
                    "delete accepted but not verified"
                    if accepted
                    else "delete outcome unknown",
                    {"activityId": target.activity_id, "error": repr(write_error)},
                )
                raise self._delete_error(
                    role=role,
                    activity_id=target.activity_id,
                    entry=entry,
                    status=STATUS_BAD_GATEWAY,
                    code="upstream_error",
                    detail=(
                        "ManicTime accepted the delete, but the proposal is still there"
                        if accepted
                        else "the delete call failed with an unknown outcome"
                    )
                    + "; writes are disabled until an operator checks the Tags "
                    "timeline",
                    upstream_status=upstream_status,
                )
            raise self._delete_error(
                role=role,
                activity_id=target.activity_id,
                entry=entry,
                status=STATUS_BAD_GATEWAY,
                code="upstream_error",
                detail="ManicTime did not delete the proposal",
                upstream_status=upstream_status,
                outcome=NOT_APPLIED,
            )
        if trim and write_error and _definitely_not_applied(write_error):
            raise self._delete_error(
                role=role,
                activity_id=target.activity_id,
                entry=entry,
                status=STATUS_CONFLICT,
                code="changed",
                detail="the proposal was removed or moved during the cleanup",
                upstream_status=upstream_status,
                outcome=NOT_APPLIED,
            )
        audit_id = self.audit.append(
            NewEntry(
                key_role=role,
                action="delete",
                request={"activityId": target.activity_id},
                result=RESULT_SUCCESS,
                activity_id=target.activity_id,
                name=target.name,
                start_wall=target.start,
                end_wall=target.end,
                upstream_status=upstream_status,
            )
        )
        return {**target.to_json(self.settings.tz), "auditId": audit_id}

    def _delete_error(  # noqa: PLR0913
        self,
        *,
        role: str,
        activity_id: str,
        entry: AuditEntry | None,
        status: int,
        code: str,
        detail: str,
        conflicts: list[dict] | None = None,
        upstream_status: int | None = None,
        outcome: str | None = None,
    ) -> ProposalError:
        self.audit.append(
            NewEntry(
                key_role=role,
                action="delete",
                request={"activityId": activity_id},
                result=code,
                activity_id=activity_id,
                name=entry.name if entry else None,
                start_wall=entry.start_wall if entry else None,
                end_wall=entry.end_wall if entry else None,
                upstream_status=upstream_status,
            )
        )
        return ProposalError(
            status,
            code,
            detail,
            conflicts=conflicts,
            upstream_status=upstream_status,
            outcome=outcome,
        )

    # ----------------------------------------------------------------- cleanup

    def cleanup(
        self, from_raw: str | None, to_raw: str | None, *, role: str, dry_run: bool
    ) -> Result:
        """Remove the parts of owned proposals that the user has tagged.

        A proposal covered by real tags of its client is deleted. A partly
        covered one is deleted and its free parts are created again, because
        there is no update operation. The parts are recorded before the delete:
        if the trim is interrupted, the next cleanup (of any range) finishes it.
        """
        with self._operation():
            self.require_writes(dry_run=dry_run)
            start, end = self.validate_range_params(from_raw, to_raw)
            with self._write_lock():
                self._locked_preflight(dry_run=dry_run)
                items = [self._open_trim(row) for row in self.audit.open_trims()]
                if dry_run:
                    items += self._plan_cleanup(start, end)
                    for item in items:
                        if item.error is None:
                            item.status = "planned"
                    return Result(200, self._cleanup_json(items, complete=True))
                return self._run_cleanup(items, start, end, role=role)

    def _cleanup_json(self, items: list[CleanupItem], *, complete: bool) -> dict:
        tz = self.settings.tz
        return {"complete": complete, "results": [i.to_json(tz) for i in items]}

    def _plan_cleanup(self, start: datetime, end: datetime) -> list[CleanupItem]:
        entries = self.audit.owned_creates_in_range(start, end)
        windows = [
            self._window(e.start_wall, e.end_wall)
            for e in entries
            if e.start_wall and e.end_wall
        ]
        if not windows:
            return []
        activities = self._read(
            (min(lo for lo, _ in windows), max(hi for _, hi in windows))
        )
        items = []
        for entry in entries:
            item = self._plan_item(entry, activities)
            if item is None:
                continue
            items.append(item)
            if item.error is None:
                # Later items are planned as if this one was done.
                activities = [
                    *(a for a in activities if a is not item.target),
                    *_planned_parts(item),
                ]
        return items

    def _plan_item(
        self, entry: AuditEntry, activities: list[TagActivity]
    ) -> CleanupItem | None:
        """What to do with one proposal, or None if nothing covers it."""
        target = next(
            (a for a in activities if a.activity_id == entry.activity_id), None
        )
        if target is None or target.name != entry.name:
            return None  # gone, or retagged by the user: no longer a proposal
        client = entry.request.get("client")
        others = [a for a in activities if a is not target]
        near = [
            a
            for a in others
            if a.start < a.end and a.overlaps(target.start, target.end)
        ]
        covered_by = [a for a in near if client in _tag_names([a.name])]
        if not covered_by:
            return None
        taken = covered_by + [a for a in near if a.name == target.name]
        item = CleanupItem(target, entry, [], covered_by)
        lo, hi = _whole_seconds_inside(target.start, target.end)
        for number, (part_lo, part_hi) in enumerate(free_ranges(lo, hi, taken)):
            request = self._part_request(
                {**entry.request, "trimmedFrom": entry.activity_id},
                target.name,
                part_lo,
                part_hi,
            )
            item.parts.append(TrimPart(number, [TrimPiece(request)]))
        try:
            # Never delete what could not be created again.
            for part in item.parts:
                for piece in part.pieces:
                    self._check_part_allowed(piece.request)
                    self._fit(piece.request, others)
                    others.append(_planned_piece(piece))
        except ProposalError as e:
            item.status, item.error = "skipped", e
        return item

    def _part_request(
        self, raw: dict, name: str, start: datetime, end: datetime
    ) -> ProposalRequest:
        tz = self.settings.tz
        raw = {
            **raw,
            "start": from_wall(start, tz).isoformat(),
            "end": from_wall(end, tz).isoformat(),
        }
        return ProposalRequest(
            client=raw["client"],
            name=name,
            start_wall=start,
            end_wall=end,
            reason=raw["reason"],
            source=raw.get("source"),
            raw=raw,
        )

    def _check_part_allowed(self, request: ProposalRequest) -> None:
        """The allowlist or the suffix may have changed since the proposal."""
        if (
            request.client not in self.settings.clients
            or request.name != f"{request.client}{self.settings.suffix}"
        ):
            raise ProposalError(
                STATUS_CONFLICT,
                "tag_not_allowed",
                "the proposal no longer matches the allowlist or the suffix, so "
                "its free part cannot be created",
            )

    def _open_trim(self, row: AuditEntry) -> CleanupItem:
        """An interrupted trim: what has not been created yet.

        Going by the audit log, not the timeline: the user may have removed or
        moved a part since it was created.
        """
        if row.start_wall is None or row.end_wall is None:  # pragma: no cover
            msg = "trim row without a range"
            raise RuntimeError(msg)
        tz = self.settings.tz
        rows = self.audit.rows_for_intent(row.audit_id)
        settled = {e.request.get("part") for e in rows if e.action == ACTION_TRIM_PART}
        created = [
            TagActivity("", e.name or "", e.start_wall, e.end_wall)
            for e in [
                *self.audit.creates_with_key_prefix(f"cleanup/{row.audit_id}/"),
                *(e for e in rows if e.action == ACTION_TRIM_PIECE),
            ]
            if e.start_wall and e.end_wall
        ]
        parts = []
        for number, raw in enumerate(row.request["parts"]):
            if number in settled:
                continue
            lo = to_wall(parse_offset_datetime(raw["start"], "start"), tz)
            hi = to_wall(parse_offset_datetime(raw["end"], "end"), tz)
            pieces = [
                TrimPiece(self._part_request(raw, row.name or "", a, b))
                for a, b in free_ranges(
                    lo, hi, [c for c in created if c.overlaps(lo, hi)]
                )
            ]
            parts.append(TrimPart(number, pieces))
        target = TagActivity(
            row.activity_id or "", row.name or "", row.start_wall, row.end_wall
        )
        return CleanupItem(target, None, parts, trim_id=row.audit_id, resumed=True)

    def _run_cleanup(
        self, items: list[CleanupItem], start: datetime, end: datetime, *, role: str
    ) -> Result:
        index: int | None = None
        try:
            for index in range(len(items)):
                self._locked_preflight(dry_run=False)
                self._resume_trim(items[index], role=role)
            index = None
            first = len(items)
            items += self._plan_cleanup(start, end)
            for index in range(first, len(items)):
                if items[index].error is None:
                    self._locked_preflight(dry_run=False)
                    self._clean_item(items, index, role=role)
        except WriteBudgetError as e:
            return _out_of_time(
                self._cleanup_json(items, complete=False),
                e,
                progress=any(
                    i.status == "done"
                    or (i.status == "pending" and not i.resumed)
                    or any(p.settled or any(x.body for x in p.pieces) for p in i.parts)
                    for i in items
                ),
            )
        except ProposalError as e:
            if index is not None:
                items[index].status, items[index].error = "failed", e
            raise self._cleanup_error(e, items) from e
        unfinished = next((i.error for i in items if i.unfinished and i.error), None)
        if unfinished:
            raise self._cleanup_error(unfinished, items)
        return Result(200, self._cleanup_json(items, complete=True))

    def _cleanup_error(
        self, error: ProposalError, items: list[CleanupItem]
    ) -> ProposalError:
        return ProposalError(
            error.status,
            error.code,
            error.detail,
            conflicts=error.conflicts,
            extra=self._cleanup_json(items, complete=False),
            upstream_status=error.upstream_status,
        )

    def _clean_item(self, items: list[CleanupItem], index: int, *, role: str) -> None:
        """Plan again from the read whose change id goes with the delete.

        The user may have moved the proposal or the real tag since the plan.
        """
        planned = items[index]
        window = self._window(planned.target.start, planned.target.end)
        snapshot = self._read_snapshot(window)
        item = (
            self._plan_item(planned.entry, snapshot.activities)
            if planned.entry
            else None
        )
        if item is None:
            planned.status = "skipped"
            planned.error = ProposalError(
                STATUS_CONFLICT, "changed", "the timeline changed; nothing was done"
            )
            return
        items[index] = item
        if item.error:
            return
        self._ensure_write_budget(
            min(TRIM_EXTRA_SECONDS * len(item.parts), MAX_TRIM_EXTRA_SECONDS)
        )
        target = item.target
        if item.parts:
            item.trim_id = self.audit.append(
                NewEntry(
                    key_role=role,
                    action=ACTION_TRIM,
                    request={
                        "parts": [x.request.raw for p in item.parts for x in p.pieces]
                    },
                    result="pending",
                    activity_id=target.activity_id,
                    name=target.name,
                    start_wall=target.start,
                    end_wall=target.end,
                )
            )
        try:
            self._delete_owned(
                target.activity_id,
                role=role,
                read=(window, snapshot),
                trim_id=item.trim_id,
            )
        except ProposalError as e:
            not_sent = isinstance(e, WriteBudgetError)
            if not_sent or e.outcome == NOT_APPLIED:
                if item.trim_id is not None:
                    self._close_trim(item, role=role, result="not_deleted")
                if not not_sent:
                    # Nothing was changed, so the other proposals can go on.
                    item.status, item.error = "failed", e
                    if e.code == "changed":
                        item.status = "skipped"
                    item.unfinished = item.status == "failed"
                    return
            raise  # an open trim is checked by the next cleanup
        item.status = "pending"
        if item.parts:
            self._create_parts(item, role=role)
        else:
            item.status = "done"

    def _resume_trim(self, item: CleanupItem, *, role: str) -> None:
        item.status = "pending"
        try:
            if self._trim_deleted(item):
                self._create_parts(item, role=role)
            else:
                # Plan it again like any other proposal.
                item.status, item.parts = "skipped", []
                self._close_trim(item, role=role, result="not_deleted")
        except WriteBudgetError:
            raise
        except ProposalError as e:
            if self._lock_detail():
                raise
            # One trim that cannot be finished must not block everything else.
            item.status, item.error, item.unfinished = "failed", e, True

    def _trim_deleted(self, item: CleanupItem) -> bool:
        """Whether it was the trim that deleted the proposal.

        If the user or the agent removed it, its free parts must not come back.
        """
        target = item.target
        sent = False
        for row in self.audit.entries_for([target.activity_id])[target.activity_id]:
            if row.action == ACTION_INTENT:
                if sent:
                    break  # a later delete
                sent = row.request.get("trim") == item.trim_id
            elif sent and row.action == "delete":
                if row.result == RESULT_SUCCESS:
                    return True
                status = row.upstream_status or 0
                if STATUS_BAD_REQUEST <= status < HTTP_SERVER_ERROR:
                    return False
        if not sent:
            return False
        # Interrupted, or the outcome was unknown.
        activities = self._read(self._window(target.start, target.end))
        return all(a.activity_id != target.activity_id for a in activities)

    def _create_parts(self, item: CleanupItem, *, role: str) -> None:
        """Create the free parts; raises if the trim has to stay open."""
        failure: ProposalError | None = None
        for part in item.parts:
            if item.resumed:
                part.pieces = [
                    TrimPiece(request)
                    for piece in part.pieces
                    for request in self._still_free(piece.request)
                ]
            for piece in list(part.pieces):
                self._create_piece(item, part, piece, role=role)
            refused = [p.error for p in part.pieces if p.error]
            # Refused by the rules: trying again would not help, so report it.
            # Refused by ManicTime: the next cleanup tries again.
            retry = next((e for e in refused if e.status != STATUS_CONFLICT), None)
            failure = failure or retry
            item.error = item.error or part.error
            if retry is None:
                part.settled = True
                self._audit_trim(
                    item,
                    ACTION_TRIM_PART,
                    part.error.code if part.error else RESULT_SUCCESS,
                    role=role,
                    request={"part": part.number},
                )
        if failure:
            self._audit_trim(item, ACTION_TRIM_FAILED, failure.code, role=role)
            rows = self.audit.rows_for_intent(item.trim_id or 0)
            runs = sum(row.action == ACTION_TRIM_FAILED for row in rows)
            if runs < MAX_TRIM_RUNS:
                raise failure
            item.error = ProposalError(
                failure.status,
                failure.code,
                f"{failure.detail}; given up after {runs} cleanups",
                conflicts=failure.conflicts,
                upstream_status=failure.upstream_status,
            )
        self._close_trim(
            item, role=role, result="given_up" if failure else RESULT_SUCCESS
        )
        item.status = "failed" if item.error else "done"

    def _create_piece(
        self,
        item: CleanupItem,
        part: TrimPart,
        piece: TrimPiece,
        *,
        role: str,
        attempt: int = 1,
    ) -> None:
        """Create a piece, again if ManicTime refused it with a 4xx.

        That happens if the timeline changed since it was read, for example
        because the desktop client synced. Other refusals are left in
        ``piece.error``; anything uncertain is raised.
        """
        try:
            self._check_part_allowed(piece.request)
            piece.body = self._create_again(item, part, piece.request, role=role)
        except WriteBudgetError:
            raise
        except ProposalError as e:
            piece.error = e
            if e.status != STATUS_CONFLICT and e.outcome != NOT_APPLIED:
                raise
            status = e.upstream_status or 0
            rejected = STATUS_BAD_REQUEST <= status < HTTP_SERVER_ERROR
            if not rejected or attempt == TRIM_ATTEMPTS:
                return
            retries = [TrimPiece(r) for r in self._still_free(piece.request)]
            at = part.pieces.index(piece)
            part.pieces[at : at + 1] = retries
            for retry in retries:
                self._create_piece(item, part, retry, role=role, attempt=attempt + 1)

    def _create_again(
        self, item: CleanupItem, part: TrimPart, request: ProposalRequest, *, role: str
    ) -> dict:
        # "/" cannot occur in a client's Idempotency-Key.
        key = f"cleanup/{item.trim_id}/{part.number}/{uuid.uuid4().hex}"
        try:
            return self._create_locked(request, key, role=role, dry_run=False).body
        except ProposalError as e:
            self._audit_refusal(request.raw, key, e, role=role, action="create")
            if e.outcome == ACCEPTED:
                # It was created, so it must not be created again, even if the
                # user has removed it. The operator checks the timeline.
                self._audit_trim(
                    item, ACTION_TRIM_PIECE, "unverified", role=role, piece=request
                )
            raise

    def _still_free(self, request: ProposalRequest) -> list[ProposalRequest]:
        """The piece without what has been tagged or proposed in the meantime."""
        start, end = request.start_wall, request.end_wall
        taken = [
            a
            for a in self._read(self._window(start, end))
            if a.start < a.end
            and a.overlaps(start, end)
            and _tag_names([a.name]) & {request.client, request.name}
        ]
        return [
            self._part_request(request.raw, request.name, lo, hi)
            for lo, hi in free_ranges(start, end, taken)
        ]

    def _close_trim(self, item: CleanupItem, *, role: str, result: str) -> None:
        self._audit_trim(item, ACTION_TRIM_CLOSED, result, role=role)

    def _audit_trim(  # noqa: PLR0913
        self,
        item: CleanupItem,
        action: str,
        result: str,
        *,
        role: str,
        request: dict | None = None,
        piece: ProposalRequest | None = None,
    ) -> None:
        self.audit.append(
            NewEntry(
                key_role=role,
                action=action,
                request=request or {"activityId": item.target.activity_id},
                result=result,
                start_wall=piece.start_wall if piece else None,
                end_wall=piece.end_wall if piece else None,
                intent_id=item.trim_id,
            )
        )

    # -------------------------------------------------------------------- list

    def list_proposals(self, from_raw: str | None, to_raw: str | None) -> dict:
        start, end = self.validate_range_params(from_raw, to_raw)
        activities = self._read((start - READ_MARGIN, end + READ_MARGIN))
        by_id = {a.activity_id: a for a in activities}
        proposals = {
            a.activity_id: a
            for a in activities
            if a.name.endswith(self.settings.suffix) and a.overlaps(start, end)
        }
        owned = {
            e.activity_id: e
            for e in self.audit.owned_creates_in_range(start, end)
            if e.activity_id
        }
        audit = self.audit.entries_for(sorted(set(proposals) | set(owned)))
        tz = self.settings.tz
        items = [
            {
                **activity.to_json(tz),
                "owned": activity_id in owned,
                "status": "active",
                "audit": [e.to_json() for e in audit.get(activity_id, [])],
            }
            for activity_id, activity in proposals.items()
        ]
        for activity_id, entry in owned.items():
            if activity_id in proposals or not entry.start_wall or not entry.end_wall:
                continue
            current = by_id.get(activity_id)
            items.append(
                {
                    "activityId": activity_id,
                    "tag": entry.name,
                    "start": from_wall(entry.start_wall, tz).isoformat(),
                    "end": from_wall(entry.end_wall, tz).isoformat(),
                    "owned": True,
                    "status": "promoted" if current else "gone",
                    "currentTag": current.name if current else None,
                    "audit": [e.to_json() for e in audit.get(activity_id, [])],
                }
            )
        items.sort(key=lambda item: (item["start"], item["activityId"]))
        return {
            "proposedTags": items,
            # Interrupted trims; any cleanup request finishes them.
            "pendingTrims": len(self.audit.open_trims()),
        }


def _busy() -> ProposalError:
    return ProposalError(
        STATUS_SERVICE_UNAVAILABLE,
        "busy",
        "another write is in progress; nothing was done, try again shortly",
    )


def _whole_seconds_inside(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """Round a range to whole seconds without extending it."""
    lo = start.replace(microsecond=0)
    if lo < start:
        lo += timedelta(seconds=1)
    return lo, end.replace(microsecond=0)


def _planned_piece(piece: TrimPiece) -> TagActivity:
    request = piece.request
    return TagActivity("(planned)", request.name, request.start_wall, request.end_wall)


def _planned_parts(item: CleanupItem) -> list[TagActivity]:
    return [_planned_piece(piece) for part in item.parts for piece in part.pieces]


def _merge_windows(
    windows: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for lo, hi in sorted(windows):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _out_of_time(body: dict, error: ProposalError, *, progress: bool) -> Result:
    """207 if repeating the request gets further, otherwise an error."""
    if not progress:
        raise ProposalError(
            error.status,
            error.code,
            "ManicTime responds too slowly: nothing was written before the time "
            "ran out; use a smaller request",
            extra=body,
        ) from error
    detail = "out of time before everything was done; repeat the request to continue"
    return Result(STATUS_MULTI, {**body, "detail": detail})


def _batch_json(items: list[BatchItem], *, complete: bool) -> dict:
    return {"complete": complete, "results": [item.to_json() for item in items]}


def _affected_range(
    request: ProposalRequest, ours: list[TagActivity]
) -> tuple[datetime, datetime]:
    """The requested range plus wherever ManicTime actually stored it.

    A misplaced write can damage tags at its actual position, which may be
    outside the integrity window around the requested one.
    """
    return (
        min([request.start_wall, *(a.start for a in ours)]),
        max([request.end_wall, *(a.end for a in ours)]),
    )


def _require_change_id(snapshot: TimelineSnapshot) -> str:
    """Never write without optimistic concurrency (expectedLastChangeId)."""
    if snapshot.last_change_id is None:
        raise ProposalError(
            STATUS_BAD_GATEWAY,
            "upstream_error",
            "ManicTime did not return a lastChangeId for the Tags timeline; "
            "nothing was written",
        )
    return snapshot.last_change_id


def _definitely_not_applied(error: Exception) -> bool:
    """True only if the upstream write certainly did not take effect.

    A 4xx answer (including the expectedLastChangeId conflict and a failed
    re-login after a 401) or a connection that was never established. Timeouts,
    dropped connections, 5xx answers and unparseable 2xx bodies are unknown.
    """
    if isinstance(error, ManicTimeAPIError):
        return error.not_applied or 0 <= int(error.status_code) < HTTP_SERVER_ERROR
    return isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)


def _overlap(start: datetime, end: datetime, lo: datetime, hi: datetime) -> timedelta:
    return max(timedelta(), min(end, hi) - max(start, lo))


def build_service(
    env: Mapping[str, str] | None = None,
    *,
    read_api_key: str,
    clear_cache: Callable[[], object],
) -> ProposedTagService:
    settings = ProposalSettings.from_env(env or os.environ, read_api_key)
    if settings.problems:
        _logger.info("Proposed-tag writes disabled: %s", "; ".join(settings.problems))
    return ProposedTagService(settings, clear_cache=clear_cache)
