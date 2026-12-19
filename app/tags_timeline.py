"""Tags timeline model and time-zone handling.

The ManicTime Tags timeline stores local wall-clock time labelled ``+00:00``.
Inside the proposed-tags feature every comparison is therefore done on naive
wall-clock datetimes (the timeline's own domain); callers only ever see
correctly offset datetimes.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo


class TimelineShapeError(Exception):
    """The upstream activity payload could not be parsed unambiguously."""


@dataclass(frozen=True)
class TagActivity:
    activity_id: str
    name: str
    start: datetime  # naive local wall-clock time
    end: datetime  # naive local wall-clock time

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.start < end and start < self.end

    def to_json(self, tz: ZoneInfo) -> dict:
        return {
            "activityId": self.activity_id,
            "tag": self.name,
            "start": from_wall(self.start, tz).isoformat(),
            "end": from_wall(self.end, tz).isoformat(),
        }


def to_wall(value: datetime, tz: ZoneInfo) -> datetime:
    """Convert an aware datetime to naive wall-clock time in ``tz``."""
    return value.astimezone(tz).replace(tzinfo=None)


def from_wall(value: datetime, tz: ZoneInfo) -> datetime:
    """Attach the correct ``tz`` offset to a naive wall-clock time."""
    return value.replace(tzinfo=tz)


def wall_to_upstream(value: datetime) -> str:
    """Format wall-clock time the way the Tags timeline stores it (+00:00)."""
    return value.replace(tzinfo=UTC).isoformat()


def _upstream_to_wall(raw: object) -> datetime:
    if not isinstance(raw, str):
        msg = "activity time is not a string"
        raise TimelineShapeError(msg)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as e:
        msg = "activity time is not ISO 8601"
        raise TimelineShapeError(msg) from e
    # The label is wall-clock time; whatever offset is attached is dropped.
    return parsed.replace(tzinfo=None)


def is_ambiguous(value: datetime, tz: ZoneInfo) -> bool:
    """True if the instant falls into a repeated (autumn DST) wall-clock hour."""
    wall = to_wall(value, tz)
    first = wall.replace(tzinfo=tz, fold=0).utcoffset()
    second = wall.replace(tzinfo=tz, fold=1).utcoffset()
    return first != second


def crosses_offset_change(start: datetime, end: datetime, tz: ZoneInfo) -> bool:
    return start.astimezone(tz).utcoffset() != end.astimezone(tz).utcoffset()


def _activity_from_entity(entity: dict) -> TagActivity:
    values = entity.get("values")
    if not isinstance(values, dict):
        msg = "activity entity has no values"
        raise TimelineShapeError(msg)
    interval = values.get("timeInterval")
    if not isinstance(interval, dict):
        msg = "activity entity has no timeInterval"
        raise TimelineShapeError(msg)
    start = _upstream_to_wall(interval.get("start"))
    duration = interval.get("duration")
    if not isinstance(duration, int | float) or isinstance(duration, bool):
        msg = "activity entity has no numeric duration"
        raise TimelineShapeError(msg)
    end = start + timedelta(seconds=duration)
    return _checked(entity.get("entityId"), values.get("name"), start, end)


def _checked(
    activity_id: object, name: object, start: datetime, end: datetime
) -> TagActivity:
    if isinstance(activity_id, int) and not isinstance(activity_id, bool):
        activity_id = str(activity_id)
    if not isinstance(activity_id, str) or not activity_id:
        msg = "activity has no id"
        raise TimelineShapeError(msg)
    if not isinstance(name, str):
        msg = "activity has no name"
        raise TimelineShapeError(msg)
    if end < start:
        msg = "activity ends before it starts"
        raise TimelineShapeError(msg)
    return TagActivity(activity_id, name, start, end)


@dataclass(frozen=True)
class TimelineSnapshot:
    activities: list[TagActivity]
    last_change_id: str | None


_KNOWN_ENTITY_TYPES = frozenset({"activity", "group", "groupList"})


def _entities(payload: object) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("entities"), list):
        msg = "response has no entities list"
        raise TimelineShapeError(msg)
    entities = payload["entities"]
    if not all(isinstance(e, dict) for e in entities):
        msg = "entity is not an object"
        raise TimelineShapeError(msg)
    unknown = {
        e.get("entityType")
        for e in entities
        if e.get("entityType") not in _KNOWN_ENTITY_TYPES
    }
    if unknown:
        # An activity under another label would be invisible to the overlap
        # and integrity checks, so refuse instead of skipping it.
        msg = f"unknown entity type(s): {sorted(map(repr, unknown))}"
        raise TimelineShapeError(msg)
    return [e for e in entities if e.get("entityType") == "activity"]


def parse_timeline(payload: object) -> TimelineSnapshot:
    """Parse a v3 activities response, failing closed on unknown shapes.

    Any activity that cannot be read completely raises
    :class:`TimelineShapeError`, so a write is never verified against a
    partially understood timeline. Group and groupList entities are ignored.
    """
    activities = [_activity_from_entity(e) for e in _entities(payload)]
    last_change_id = payload.get("lastChangeId") if isinstance(payload, dict) else None
    return TimelineSnapshot(
        activities, last_change_id if isinstance(last_change_id, str) else None
    )


def extract_created_id(payload: object) -> str | None:
    """Id of the activity a create call returned (None if not exactly one)."""
    try:
        activities = _entities(payload)
    except TimelineShapeError:
        return None
    if len(activities) != 1:
        return None
    value = activities[0].get("entityId")
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and value else None
