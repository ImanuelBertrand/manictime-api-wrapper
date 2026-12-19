"""Proposed tags: acceptance cases T1-T15 plus safety edge cases.

The fake upstream behaves like the ManicTime v3 Timeline API and stores Tags
activities the way the real server does for this user: local wall-clock time
labelled +00:00. With ``server_utc`` it instead behaves like a server that
reads +00:00 as UTC and returns real offsets (the unverified prerequisite).
"""

import fcntl
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import create_app, proposed_tags
from app.audit import AuditLog
from app.mt_client import ManicTimeAPIError, ManicTimeClient
from app.tags_timeline import TagActivity

TZ = ZoneInfo("Europe/Berlin")
TAGS_KEY = "tags-key"
READ = {"X-API-Key": "test-api-key"}
PROPOSE = {"X-API-Key": "test-propose-key"}
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=TZ)


def wall(text: str) -> datetime:
    return datetime.fromisoformat(text)


class FakeUpstream:
    """In-memory v3 Tags timeline with switches for misbehaviour."""

    def __init__(self) -> None:
        self.activities: dict[int, dict] = {}
        self.next_id = 100
        self.change = 1
        self.tags = ["RidersDeal, :billable", "Sarto", "Intern"]
        self.calls: list[tuple] = []
        self.on_create = None  # callable(fake, new_id) to misbehave
        self.fail_delete = False
        self.shift_create = timedelta()
        self.reject_create = False
        self.user_tag = 0
        # Server reads +00:00 as UTC and returns real Berlin offsets.
        self.server_utc = False
        # Server trims existing activities that a new one overlaps.
        self.trim_overlaps = False

    # helpers
    def add(self, name: str, start: str, end: str) -> int:
        self.next_id += 1
        s, e = wall(start), wall(end)
        self.activities[self.next_id] = {"name": name, "start": s, "end": e}
        self.change += 1
        return self.next_id

    def snapshot(self) -> dict:
        return {k: dict(v) for k, v in self.activities.items()}

    @property
    def last_change_id(self) -> str:
        return f"{self.change},123"

    def _to_wall(self, text: str) -> datetime:
        parsed = wall(text)
        if self.server_utc:
            return parsed.astimezone(TZ).replace(tzinfo=None)
        return parsed.replace(tzinfo=None)

    def _from_wall(self, value: datetime) -> str:
        if self.server_utc:
            return value.replace(tzinfo=TZ).isoformat()
        return value.isoformat() + "+00:00"

    def entity(self, activity_id: int) -> dict:
        a = self.activities[activity_id]
        return {
            "entityType": "activity",
            "entityId": activity_id,
            "values": {
                "groupListId": 1,
                "isActive": True,
                "name": a["name"],
                "timeInterval": {
                    "start": self._from_wall(a["start"]),
                    "duration": int((a["end"] - a["start"]).total_seconds()),
                },
            },
        }

    # read API
    def check_health(self) -> bool:
        return True

    def get_timelines(self, **_kw) -> dict:
        return {
            "timelines": [
                {"timelineKey": "apps", "schema": {"name": "ManicTime/Applications"}},
                {"timelineKey": TAGS_KEY, "schema": {"name": "ManicTime/Tags"}},
            ]
        }

    def get_tag_combinations(self, *, get_all: bool = False, **_kw) -> dict:
        assert get_all
        return {"tagCombinations": self.tags}

    def get_activities(self, timeline_key: str, from_time: str, to_time: str, **_kw):
        assert timeline_key == TAGS_KEY
        frm, to = self._to_wall(from_time), self._to_wall(to_time)
        entities = [
            self.entity(activity_id)
            for activity_id, a in self.activities.items()
            if a["start"] < to and frm < a["end"]
        ]
        entities.append({"entityType": "group", "entityId": 1, "values": {}})
        return {"lastChangeId": self.last_change_id, "entities": entities}

    # write API
    def create_activity(
        self,
        timeline_key,
        name,
        start,
        duration,
        *,
        expected_last_change_id=None,
        **_kw,
    ):
        self.calls.append(("create", timeline_key, name, start, duration))
        assert timeline_key == TAGS_KEY
        if self.reject_create:
            raise ManicTimeAPIError(409, "conflict")
        if expected_last_change_id not in {None, self.last_change_id}:
            raise ManicTimeAPIError(409, "lastChangeId mismatch")
        stored_start = self._to_wall(start) + self.shift_create
        stored_end = stored_start + timedelta(seconds=duration)
        if self.trim_overlaps:
            for a in self.activities.values():
                if a["start"] < stored_start < a["end"]:
                    a["end"] = stored_start
        new_id = self.add(name, stored_start.isoformat(), stored_end.isoformat())
        if self.on_create:
            self.on_create(self, new_id)
        return {
            "timelineKey": TAGS_KEY,
            "lastChangeId": self.last_change_id,
            "entities": [self.entity(new_id)],
        }

    def delete_activity(
        self, timeline_key, activity_id, *, expected_last_change_id=None, **_kw
    ):
        self.calls.append(("delete", timeline_key, activity_id))
        assert timeline_key == TAGS_KEY
        if self.fail_delete:
            raise ManicTimeAPIError(500, "boom")
        if expected_last_change_id not in {None, self.last_change_id}:
            raise ManicTimeAPIError(409, "lastChangeId mismatch")
        self.activities.pop(int(activity_id), None)
        self.change += 1
        return {"entities": []}


@pytest.fixture
def env(monkeypatch, tmp_path):
    values = {
        "WRITE_ENABLED": "true",
        "PROPOSE_API_KEY": "test-propose-key",
        "TAGS_TIMELINE_KEY": TAGS_KEY,
        "PROPOSED_CLIENTS": "RidersDeal,Sarto",
        "AUDIT_DB_PATH": str(tmp_path / "audit.sqlite"),
        # Most cases test exact edges; TestClearance covers the default band.
        "PROPOSED_CLEARANCE_MINUTES": "0",
        "PROPOSED_WRITES_PER_MINUTE": "10",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


@pytest.fixture
def fake():
    upstream = FakeUpstream()
    # KW 48 context: a billable user tag right before the 14:48 gap.
    upstream.user_tag = upstream.add(
        "RidersDeal, :billable", "2026-11-23T13:00:00", "2026-11-23T14:48:00"
    )
    return upstream


@pytest.fixture
def app(env, fake):
    application = create_app()
    application.config["TESTING"] = True
    application.extensions["mt_client"] = fake
    application.extensions["proposed_tags"].now = lambda: NOW
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def propose(http, *, key="k1", headers=PROPOSE, dry_run=False, **overrides):
    body = {
        "client": "RidersDeal",
        "start": "2026-11-23T14:48:00+01:00",
        "end": "2026-11-23T15:03:00+01:00",
        "reason": "10 messages in the M2 chat, no tag",
        "source": "timesheet-kw48",
    }
    body.update(overrides)
    body = {k: v for k, v in body.items() if v is not None}
    hdrs = dict(headers)
    if key is not None:
        hdrs["Idempotency-Key"] = key
    url = "/api/proposed-tags" + ("?dryRun=true" if dry_run else "")
    return http.post(url, json=body, headers=hdrs)


def creates(fake):
    return [c for c in fake.calls if c[0] == "create"]


class TestCreate:
    def test_t1_creates_proposal_at_wall_clock_time(self, client, fake):
        response = propose(client)
        assert response.status_code == 201, response.json
        body = response.json
        assert body["tag"] == "RidersDeal-proposed"
        assert body["start"] == "2026-11-23T14:48:00+01:00"
        assert body["end"] == "2026-11-23T15:03:00+01:00"
        assert body["auditId"] >= 1
        # Stored as Berlin wall-clock time labelled +00:00, not UTC.
        assert creates(fake) == [
            (
                "create",
                TAGS_KEY,
                "RidersDeal-proposed",
                "2026-11-23T14:48:00+00:00",
                900,
            )
        ]
        assert [a["tag"] for a in body["after"]] == [
            "RidersDeal, :billable",
            "RidersDeal-proposed",
        ]
        assert [a["tag"] for a in body["before"]] == ["RidersDeal, :billable"]

    def test_utc_input_is_converted_to_local_wall_clock(self, client, fake):
        response = propose(
            client, start="2026-11-23T13:48:00Z", end="2026-11-23T14:03:00Z"
        )
        assert response.status_code == 201
        assert creates(fake)[0][3] == "2026-11-23T14:48:00+00:00"

    def test_t2_same_idempotency_key_returns_first_result(self, client, fake):
        first = propose(client)
        second = propose(client)
        assert second.status_code == 201
        assert second.json == first.json
        assert second.headers["Idempotent-Replayed"] == "true"
        assert len(creates(fake)) == 1

    def test_reused_key_for_other_proposal_conflicts(self, client, fake):
        propose(client)
        response = propose(
            client,
            start="2026-11-23T16:00:00+01:00",
            end="2026-11-23T16:10:00+01:00",
        )
        assert response.status_code == 409
        assert response.json["error"] == "idempotency_conflict"
        assert len(creates(fake)) == 1

    @pytest.mark.parametrize(
        "client_name",
        ["RidersDeal, :billable", ":billable", "Intern", "Unknown", "ridersdeal", 5],
    )
    def test_t3_tag_not_allowed(self, client, fake, client_name):
        response = propose(client, client=client_name)
        assert response.status_code == 400
        assert response.json["error"] == "tag_not_allowed"
        assert creates(fake) == []

    def test_unknown_field_rejected(self, client, fake):
        response = propose(client, tag="RidersDeal, :billable")
        assert response.status_code == 400
        assert response.json["error"] == "invalid_request"
        assert creates(fake) == []

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            ("2026-11-23T14:47:00+01:00", "2026-11-23T15:00:00+01:00"),
            ("2026-11-23T14:00:00+01:00", "2026-11-23T14:49:00+01:00"),
        ],
    )
    def test_t4_overlap_with_user_tag(self, client, fake, start, end):
        before = fake.snapshot()
        response = propose(client, start=start, end=end)
        assert response.status_code == 409
        assert response.json["error"] == "overlap"
        assert response.json["conflicts"][0]["tag"] == "RidersDeal, :billable"
        assert fake.snapshot() == before

    def test_t4_overlap_with_other_proposal(self, client, fake):
        fake.add("Sarto-proposed", "2026-11-23T15:00:00", "2026-11-23T15:10:00")
        response = propose(client)
        assert response.status_code == 409
        assert response.json["error"] == "overlap"
        assert creates(fake) == []

    def test_t5_touching_edges_allowed(self, client):
        # The fixture's user tag ends exactly at 14:48.
        assert propose(client).status_code == 201

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            ("2026-11-23T10:00:00+01:00", "2026-11-23T13:00:00+01:00"),  # 3 h
            ("2026-11-15T10:00:00+01:00", "2026-11-15T10:15:00+01:00"),  # 15 d
            ("2026-11-30T11:50:00+01:00", "2026-11-30T12:10:00+01:00"),  # future
            ("2026-11-23T15:00:00+01:00", "2026-11-23T15:00:30+01:00"),  # < 1 min
            ("2026-11-23T15:10:00+01:00", "2026-11-23T15:00:00+01:00"),  # reversed
            ("2026-11-23T15:00:00", "2026-11-23T15:10:00"),  # no offset
            ("yesterday", "2026-11-23T15:10:00+01:00"),
        ],
    )
    def test_t8_invalid_range(self, client, fake, start, end):
        response = propose(client, start=start, end=end)
        assert response.status_code == 400
        assert response.json["error"] == "invalid_range"
        assert creates(fake) == []

    def test_t9_day_quota(self, client, fake):
        fake.add("Sarto-proposed", "2026-11-23T08:00:00", "2026-11-23T08:25:00")
        fake.add("Sarto-proposed", "2026-11-23T09:00:00", "2026-11-23T09:25:00")
        response = propose(
            client,
            start="2026-11-23T16:00:00+01:00",
            end="2026-11-23T16:25:00+01:00",
        )
        assert response.status_code == 409
        assert response.json["error"] == "day_quota"
        assert creates(fake) == []

    def test_quota_uses_04_00_day_boundary(self, client, fake):
        # 50 min proposed before 04:00 belongs to the previous local day.
        fake.add("Sarto-proposed", "2026-11-23T03:00:00", "2026-11-23T03:50:00")
        assert propose(client).status_code == 201

    @pytest.mark.parametrize("reason", [None, "", "   ", "x" * 501, 42])
    def test_reason_required(self, client, fake, reason):
        response = propose(client, reason=reason)
        assert response.status_code == 400
        assert response.json["error"] == "reason_required"

    def test_idempotency_key_required(self, client, fake):
        response = propose(client, key=None)
        assert response.status_code == 400
        assert response.json["error"] == "idempotency_key_required"
        assert creates(fake) == []

    def test_dry_run_writes_nothing(self, client, fake):
        before = fake.snapshot()
        response = propose(client, dry_run=True)
        assert response.status_code == 200
        assert "activityId" not in response.json
        assert response.json["after"][-1]["tag"] == "RidersDeal-proposed"
        assert fake.snapshot() == before
        assert creates(fake) == []

    def test_t15_dst_repeated_hour_rejected(self, app, client, fake):
        app.extensions["proposed_tags"].now = lambda: datetime(
            2026, 10, 26, 12, 0, tzinfo=TZ
        )
        response = propose(
            client,
            start="2026-10-25T02:10:00+02:00",
            end="2026-10-25T02:40:00+02:00",
        )
        assert response.status_code == 400
        assert response.json["error"] == "invalid_range"
        assert "DST" in response.json["detail"]

    def test_t15_range_across_dst_change_rejected(self, app, client):
        app.extensions["proposed_tags"].now = lambda: datetime(
            2026, 10, 26, 12, 0, tzinfo=TZ
        )
        response = propose(
            client,
            start="2026-10-25T01:30:00+02:00",
            end="2026-10-25T03:10:00+01:00",
        )
        assert response.status_code == 400
        assert response.json["error"] == "invalid_range"

    def test_sends_last_change_id(self, client, fake):
        # Timeline changes between our read and our write -> server rejects.
        original = fake.get_activities

        def racing_read(*args, **kw):
            result = original(*args, **kw)
            if not creates(fake):
                fake.change += 1  # simulate a concurrent client sync
            return result

        fake.get_activities = racing_read
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert len(fake.activities) == 1


class TestIntegrity:
    def test_wrong_stored_time_is_rolled_back(self, client, fake):
        fake.shift_create = timedelta(hours=1)  # time zone conversion bug
        before = fake.snapshot()
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_rollback"
        assert fake.snapshot() == before
        # Writes stay enabled after a clean rollback.
        fake.shift_create = timedelta()
        assert propose(client, key="k2").status_code == 201

    def test_t6_trimmed_user_tag_cannot_be_restored(self, client, fake):
        """Upstream trims a neighbour: our proposal is removed, but the user tag
        cannot be restored without writing a user tag, so writes lock."""

        def trim(upstream, _new_id):
            upstream.activities[upstream.user_tag]["end"] = wall("2026-11-23T14:40")

        fake.on_create = trim
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        assert "RidersDeal-proposed" not in {
            a["name"] for a in fake.activities.values()
        }
        # No update call exists: the user tag was never written by the wrapper.
        assert {c[0] for c in fake.calls} == {"create", "delete"}
        locked = propose(client, key="k2", start="2026-11-23T16:00:00+01:00",
                         end="2026-11-23T16:10:00+01:00")  # fmt: skip
        assert locked.status_code == 403
        assert locked.json["error"] == "writes_disabled"

    def test_t7_failed_rollback_disables_writes(self, app, client, fake, env):
        fake.shift_create = timedelta(hours=1)
        fake.fail_delete = True
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        flag = app.extensions["proposed_tags"].settings.disabled_flag_path
        assert json.loads(flag.read_text())["reason"] == "rollback failed"

        # Persists across a restart until an operator removes the flag.
        restarted = create_app()
        restarted.extensions["mt_client"] = fake
        restarted.extensions["proposed_tags"].now = lambda: NOW
        again = propose(restarted.test_client(), key="k2")
        assert again.status_code == 403
        assert again.json["error"] == "writes_disabled"
        health = restarted.test_client().get("/health?deep=true")
        assert health.json["writes"] == {"enabled": False, "reason": "operator_lock"}

    def test_upstream_rejection_changes_nothing(self, client, fake):
        fake.reject_create = True
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert len(fake.activities) == 1

    def test_unparseable_timeline_fails_closed(self, client, fake):
        fake.get_activities = lambda *_, **__: {
            "entities": [{"entityType": "activity"}]
        }
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert creates(fake) == []


class TestDelete:
    def create(self, http, key="k1", **kw) -> str:
        response = propose(http, key=key, **kw)
        assert response.status_code == 201, response.json
        return response.json["activityId"]

    def test_deletes_owned_proposal(self, client, fake):
        activity_id = self.create(client)
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 200
        assert int(activity_id) not in fake.activities
        assert fake.user_tag in fake.activities

    def test_t10_user_tag_is_not_owned(self, client, fake):
        before = fake.snapshot()
        response = client.delete(f"/api/proposed-tags/{fake.user_tag}", headers=PROPOSE)
        assert response.status_code == 409
        assert response.json["error"] == "not_owned"
        assert fake.snapshot() == before
        assert not [c for c in fake.calls if c[0] == "delete"]

    def test_unowned_proposal_is_not_owned(self, client, fake):
        other = fake.add("Sarto-proposed", "2026-11-23T16:00:00", "2026-11-23T16:10:00")
        response = client.delete(f"/api/proposed-tags/{other}", headers=PROPOSE)
        assert response.status_code == 409
        assert other in fake.activities

    def test_t11_retagged_proposal_is_not_owned(self, client, fake):
        activity_id = self.create(client)
        fake.activities[int(activity_id)]["name"] = "RidersDeal, :billable"
        before = fake.snapshot()
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 409
        assert response.json["error"] == "not_owned"
        assert fake.snapshot() == before

    def test_gone_proposal_is_not_found(self, client, fake):
        activity_id = self.create(client)
        del fake.activities[int(activity_id)]
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 404
        assert response.json["error"] == "not_found"

    def test_deleted_proposal_cannot_be_deleted_twice(self, client):
        activity_id = self.create(client)
        client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 409

    def test_t12_range_delete_only_removes_owned(self, client, fake):
        a = self.create(client)
        b = self.create(
            client,
            key="k2",
            client="Sarto",
            start="2026-11-23T16:00:00+01:00",
            end="2026-11-23T16:10:00+01:00",
        )
        foreign = fake.add(
            "Sarto-proposed", "2026-11-23T17:00:00", "2026-11-23T17:05:00"
        )
        user_after = fake.add("Intern", "2026-11-23T18:00:00", "2026-11-23T19:00:00")
        users_before = {
            k: v for k, v in fake.snapshot().items() if k in {fake.user_tag, user_after}
        }
        response = client.delete(
            "/api/proposed-tags?fromTime=2026-11-23T00:00:00%2B01:00"
            "&toTime=2026-11-24T00:00:00%2B01:00",
            headers=PROPOSE,
        )
        assert response.status_code == 200
        assert sorted(d["activityId"] for d in response.json["deleted"]) == sorted(
            [a, b]
        )
        assert foreign in fake.activities
        assert {
            k: v for k, v in fake.snapshot().items() if k in users_before
        } == users_before

    def test_delete_that_changes_others_locks_writes(self, client, fake):
        activity_id = self.create(client)
        original = fake.delete_activity

        def greedy(timeline_key, target, **kw):
            original(timeline_key, target, **kw)
            fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:00")

        fake.delete_activity = greedy
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_failed"
        assert propose(client, key="k9").json["error"] == "writes_disabled"


class TestAccess:
    def test_t13_read_key_forbidden_on_writes(self, client, fake):
        assert propose(client, headers=READ).json["error"] == "role_forbidden"
        assert propose(client, headers=READ).status_code == 403
        assert client.delete("/api/proposed-tags/1", headers=READ).status_code == 403
        assert creates(fake) == []

    def test_missing_key_unauthorized(self, client):
        assert propose(client, headers={}).status_code == 401

    def test_t13_write_enabled_false(self, env, monkeypatch, fake):
        monkeypatch.setenv("WRITE_ENABLED", "false")
        application = create_app()
        application.extensions["mt_client"] = fake
        response = propose(application.test_client())
        assert response.status_code == 403
        assert response.json["error"] == "writes_disabled"
        assert creates(fake) == []

    def test_propose_key_equal_to_read_key_disables_writes(
        self, env, monkeypatch, fake
    ):
        monkeypatch.setenv("PROPOSE_API_KEY", "test-api-key")
        application = create_app()
        application.extensions["mt_client"] = fake
        response = propose(application.test_client(), headers=READ)
        assert response.status_code == 403

    def test_client_missing_from_tags_disables_writes(self, client, fake):
        # RidersDeal is on the timeline, but a populated list is authoritative.
        fake.tags = ["Sarto"]
        response = propose(client)
        assert response.status_code == 403
        assert response.json["error"] == "writes_disabled"
        assert "RidersDeal" in response.json["detail"]
        assert "Sarto" not in response.json["detail"]
        assert creates(fake) == []

    def test_empty_tag_list_falls_back_to_recent_activities(self, client, fake):
        fake.tags = []
        fake.add("Sarto, :billable", "2026-11-20T09:00:00", "2026-11-20T10:00:00")
        assert propose(client).status_code == 201

    @pytest.mark.parametrize(
        ("name", "day"),
        [
            ("Sarto2, :billable", "2026-11-20"),
            ("sarto", "2026-11-20"),
            ("Sarto-proposed", "2026-11-20"),
            ("Sarto, :billable", "2026-08-01"),  # older than the lookback
        ],
    )
    def test_fallback_needs_exact_recent_tag(self, client, fake, name, day):
        fake.tags = []
        fake.add(name, f"{day}T09:00:00", f"{day}T10:00:00")
        response = propose(client)
        assert response.status_code == 403
        assert response.json["detail"].endswith(": Sarto")
        assert creates(fake) == []

    @pytest.mark.parametrize(
        "error", [ManicTimeAPIError(500, "boom"), httpx.ReadTimeout("slow"), KeyError()]
    )
    def test_failed_fallback_read_disables_writes(self, client, fake, error):
        def failing(*_args, **_kw):
            raise error

        fake.tags = []
        fake.get_activities = failing
        response = propose(client)
        assert response.status_code == 403
        assert "allowlist check failed" in response.json["detail"]
        health = client.get("/health?deep=true").json
        assert health["writes"]["reason"] == "upstream_check_failed"
        assert creates(fake) == []

    @pytest.mark.parametrize(
        ("start", "end", "status"),
        [
            # NOW is 2026-11-30 12:00 local time; 90 days earlier is 09-01 12:00.
            ("2026-09-01T11:00:00", "2026-09-01T12:01:00", 201),
            ("2026-09-01T11:00:00", "2026-09-01T12:00:00", 403),
        ],
    )
    def test_fallback_lookback_is_90_local_days(self, client, fake, start, end, status):
        fake.tags = []
        fake.add("Sarto, :billable", start, end)
        assert propose(client).status_code == status

    def test_fallback_read_gets_the_operation_deadline(self, client, fake):
        original = fake.get_activities
        deadlines = []

        def recording(*args, **kw):
            deadlines.append(kw.get("deadline"))
            return original(*args, **kw)

        fake.tags = []  # Sarto is nowhere, so only the fallback read happens
        fake.get_activities = recording
        assert propose(client).status_code == 403
        assert len(deadlines) == 1
        assert deadlines[0] is not None

    def test_malformed_timeline_in_fallback_disables_writes(self, client, fake):
        fake.tags = []
        fake.get_activities = lambda *_, **__: {
            "entities": [{"entityType": "mystery", "entityId": 1}]
        }
        response = propose(client)
        assert response.status_code == 403
        assert "unknown entity type" in response.json["detail"]
        assert creates(fake) == []

    @pytest.mark.parametrize(
        "payload", [{"error": "x"}, {"tagCombinations": None}, [], None]
    )
    def test_malformed_tag_list_is_not_an_empty_one(self, client, fake, payload):
        fake.add("Sarto, :billable", "2026-11-20T09:00:00", "2026-11-20T10:00:00")
        fake.get_tag_combinations = lambda **_: payload
        response = propose(client)
        assert response.status_code == 403
        assert "unexpected tag list response" in response.json["detail"]
        assert creates(fake) == []

    def test_complete_tag_list_needs_no_timeline_read(self, client, fake):
        def unexpected(*_args, **_kw):
            pytest.fail("timeline read although all clients are in the tag list")

        fake.get_activities = unexpected
        assert client.get("/health?deep=true").json["writes"]["enabled"] is True

    def test_non_tags_timeline_disables_writes(self, env, monkeypatch, fake):
        monkeypatch.setenv("TAGS_TIMELINE_KEY", "apps")
        application = create_app()
        application.extensions["mt_client"] = fake
        response = propose(application.test_client())
        assert response.status_code == 403
        assert "not a Tags timeline" in response.json["detail"]

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_t14_put_and_patch_not_allowed(self, client, method):
        for path in ("/api/proposed-tags", "/api/proposed-tags/1"):
            assert getattr(client, method)(path, headers=PROPOSE).status_code == 405

    def test_other_endpoints_stay_read_only(self, client):
        assert client.post("/api/timelines", headers=PROPOSE).status_code == 405

    def test_propose_key_can_read(self, client, fake):
        fake.get_timelines = lambda: {"timelines": []}
        assert client.get("/api/timelines", headers=PROPOSE).status_code == 200

    def test_write_rate_limit(self, client):
        statuses = [propose(client, key=None).status_code for _ in range(11)]
        assert statuses[:10] == [400] * 10
        assert statuses[10] == 429

    @pytest.mark.parametrize(("setting", "allowed"), [(None, 60), ("70", 70)])
    def test_write_rate_limit_setting(self, env, fake, monkeypatch, setting, allowed):
        if setting is None:
            monkeypatch.delenv("PROPOSED_WRITES_PER_MINUTE")
        else:
            monkeypatch.setenv("PROPOSED_WRITES_PER_MINUTE", setting)
        http = make_app(fake).test_client()
        # Reads do not use up the write budget.
        for _ in range(5):
            assert http.get("/api/timelines", headers=READ).status_code == 200
        statuses = [propose(http, key=None).status_code for _ in range(allowed + 1)]
        assert statuses == [400] * allowed + [429]

    @pytest.mark.parametrize("setting", ["0", "-5"])
    def test_write_rate_below_one_is_misconfigured(
        self, env, fake, monkeypatch, setting
    ):
        monkeypatch.setenv("PROPOSED_WRITES_PER_MINUTE", setting)
        response = propose(make_app(fake).test_client())
        assert response.status_code == 403
        assert "PROPOSED_WRITES_PER_MINUTE must be" in response.json["detail"]


class TestList:
    def test_lists_proposals_with_offsets_and_audit(self, client, fake):
        created = propose(client).json["activityId"]
        foreign = fake.add(
            "Sarto-proposed", "2026-11-23T17:00:00", "2026-11-23T17:05:00"
        )
        response = client.get(
            "/api/proposed-tags?fromTime=2026-11-23T00:00:00%2B01:00"
            "&toTime=2026-11-24T00:00:00%2B01:00",
            headers=READ,
        )
        assert response.status_code == 200
        items = {i["activityId"]: i for i in response.json["proposedTags"]}
        assert items[created]["owned"] is True
        assert items[created]["start"] == "2026-11-23T14:48:00+01:00"
        assert items[created]["audit"][0]["action"] == "create"
        assert items[str(foreign)]["owned"] is False
        assert str(fake.user_tag) not in items

    def test_reports_promoted_and_gone(self, client, fake):
        promoted = propose(client).json["activityId"]
        gone = propose(
            client,
            key="k2",
            start="2026-11-23T16:00:00+01:00",
            end="2026-11-23T16:10:00+01:00",
        ).json["activityId"]
        fake.activities[int(promoted)]["name"] = "RidersDeal, :billable"
        del fake.activities[int(gone)]
        response = client.get(
            "/api/proposed-tags?fromTime=2026-11-23T00:00:00%2B01:00"
            "&toTime=2026-11-24T00:00:00%2B01:00",
            headers=READ,
        )
        items = {i["activityId"]: i for i in response.json["proposedTags"]}
        assert items[promoted]["status"] == "promoted"
        assert items[gone]["status"] == "gone"

    def test_requires_range(self, client):
        response = client.get("/api/proposed-tags", headers=READ)
        assert response.status_code == 400


class TestAuditLog:
    def test_audit_log_is_append_only(self, app, client):
        propose(client)
        path = app.extensions["proposed_tags"].settings.audit_db_path
        conn = sqlite3.connect(path)
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit SET result = 'x'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit")
        conn.close()

    def test_rejections_are_audited(self, app, client):
        propose(client, client="Intern")
        path = app.extensions["proposed_tags"].settings.audit_db_path
        conn = sqlite3.connect(path)
        rows = conn.execute("SELECT action, result FROM audit").fetchall()
        conn.close()
        assert rows == [("create", "tag_not_allowed")]


def lock_flag(application):
    return application.extensions["proposed_tags"].settings.disabled_flag_path


def make_app(fake):
    """A fresh app (as after a restart) wired to the fake upstream."""
    application = create_app()
    application.extensions["mt_client"] = fake
    application.extensions["proposed_tags"].now = lambda: NOW
    return application


LATER = {"start": "2026-11-23T16:00:00+01:00", "end": "2026-11-23T16:10:00+01:00"}


class TestUnexpectedErrors:
    """Finding 2: any exception from a write call still gets verified."""

    def test_non_api_exception_after_damaging_create_locks(self, client, fake):
        original = fake.create_activity

        def create(*args, **kw):
            original(*args, **kw)
            fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:00")
            raise json.JSONDecodeError("x", "<html>", 0)

        fake.create_activity = create
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        assert "RidersDeal-proposed" not in {
            a["name"] for a in fake.activities.values()
        }
        fake.create_activity = original
        assert propose(client, key="k2", **LATER).json["error"] == "writes_disabled"

    def test_non_api_exception_after_clean_create_rolls_back(self, client, fake):
        original = fake.create_activity

        def create(*args, **kw):
            original(*args, **kw)
            raise ValueError("unexpected")

        fake.create_activity = create
        before = fake.snapshot()
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_rollback"
        assert fake.snapshot() == before
        fake.create_activity = original
        assert propose(client, key="k2", **LATER).status_code == 201

    def test_non_api_exception_on_delete_is_verified(self, client, fake):
        activity_id = propose(client).json["activityId"]
        original = fake.delete_activity

        def delete(*args, **kw):
            original(*args, **kw)
            raise KeyError("token")

        fake.delete_activity = delete
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 200
        assert int(activity_id) not in fake.activities

    def test_unexpected_read_back_error_locks(self, client, fake):
        original = fake.get_activities

        def flaky(*args, **kw):
            if creates(fake):
                raise TypeError("broken")
            return original(*args, **kw)

        fake.get_activities = flaky
        response = propose(client)
        assert response.json["error"] == "rollback_failed"
        fake.get_activities = original
        assert propose(client, key="k2", **LATER).json["error"] == "writes_disabled"


class TestLocks:
    """Findings 3, 4 and 11: the lock holds even when persisting it fails."""

    def test_flag_write_failure_keeps_writes_locked_in_memory(self, app, client, fake):
        flag = lock_flag(app)
        blocker = flag.with_name(flag.name + ".tmp")
        blocker.mkdir()  # writing the flag file now raises OSError
        fake.shift_create = timedelta(hours=1)
        fake.fail_delete = True
        assert propose(client).json["error"] == "rollback_failed"
        assert not flag.exists()
        fake.shift_create = timedelta()
        fake.fail_delete = False
        locked = propose(client, key="k2", **LATER)
        assert locked.status_code == 403
        assert locked.json["error"] == "writes_disabled"
        health = client.get("/health?deep=true")
        assert health.json["writes"] == {"enabled": False, "reason": "operator_lock"}
        # The intent stayed open, so a restart locks again (now persisted).
        assert app.extensions["proposed_tags"].audit.open_intents()
        blocker.rmdir()
        restarted = make_app(fake)
        again = propose(restarted.test_client(), key="k3", **LATER)
        assert again.json["error"] == "writes_disabled"
        assert "interrupted" in json.loads(flag.read_text())["reason"]
        assert len(creates(fake)) == 1

    def test_unwritable_storage_disables_writes(self, env, fake, tmp_path, monkeypatch):
        monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "missing" / "a.sqlite"))
        http = make_app(fake).test_client()
        assert propose(http).json["error"] == "writes_disabled"
        assert propose(http, dry_run=True).json["error"] == "writes_disabled"
        health = http.get("/health?deep=true")
        assert health.json["writes"]["reason"] == "storage_unavailable"
        assert creates(fake) == []

    def test_interrupted_write_locks_writes(self, app, client, fake):
        from app.audit import ACTION_INTENT, NewEntry

        service = app.extensions["proposed_tags"]
        # A worker killed between intent and outcome leaves only the intent.
        service.audit.append(
            NewEntry(
                key_role="propose",
                action=ACTION_INTENT,
                request={"op": "create"},
                result="pending",
            )
        )
        response = propose(client)
        assert response.status_code == 403
        assert response.json["error"] == "writes_disabled"
        assert creates(fake) == []
        assert "interrupted" in json.loads(lock_flag(app).read_text())["reason"]
        assert service.audit.open_intents() == []
        # The operator checks the timeline and removes the flag.
        lock_flag(app).unlink()
        assert propose(client).status_code == 201

    def test_every_write_closes_its_intent(self, app, client, fake):
        activity_id = propose(client).json["activityId"]
        client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        fake.shift_create = timedelta(hours=1)
        propose(client, key="k2")
        conn = sqlite3.connect(app.extensions["proposed_tags"].settings.audit_db_path)
        rows = conn.execute(
            "SELECT i.request, c.result FROM audit i JOIN audit c"
            " ON c.intent_id = i.id WHERE i.action = 'intent' ORDER BY i.id"
        ).fetchall()
        conn.close()
        assert [(json.loads(r)["op"], res) for r, res in rows] == [
            ("create", "success"),
            ("delete", "success"),
            ("create", "integrity_rollback"),
        ]

    def test_lock_taken_while_waiting_is_respected(self, app, client, fake):
        service = app.extensions["proposed_tags"]
        original = service._write_lock

        @contextmanager
        def racing_lock():
            with original():
                # Another request locked writes while this one waited.
                lock_flag(app).write_text("{}")
                yield

        service._write_lock = racing_lock
        response = propose(client)
        assert response.json["error"] == "writes_disabled"
        assert creates(fake) == []

    def test_no_write_without_time_to_verify(self, client, fake, monkeypatch):
        monkeypatch.setattr(proposed_tags, "OPERATION_BUDGET_SECONDS", 10.0)
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert creates(fake) == []
        monkeypatch.setattr(proposed_tags, "OPERATION_BUDGET_SECONDS", 80.0)
        assert propose(client, key="k2").status_code == 201


class TestNearWindow:
    """Finding 6: only changes near the proposal count as damage."""

    def test_far_concurrent_edit_does_not_lock(self, client, fake):
        far = fake.add("Intern", "2026-11-23T20:00:00", "2026-11-23T21:00:00")

        def sync(upstream, _new_id):
            upstream.activities[far]["end"] = wall("2026-11-23T21:30")

        fake.on_create = sync
        assert propose(client).status_code == 201
        fake.on_create = None
        assert propose(client, key="k2", **LATER).status_code == 201

    def test_near_concurrent_edit_rolls_back(self, client, fake):
        near = fake.add("Intern", "2026-11-23T15:30:00", "2026-11-23T15:45:00")

        def sync(upstream, _new_id):
            upstream.activities[near]["end"] = wall("2026-11-23T15:40")

        fake.on_create = sync
        response = propose(client)
        # The user's own edit cannot be undone by the wrapper: writes lock.
        assert response.json["error"] == "rollback_failed"

    def test_far_edit_during_delete_does_not_lock(self, client, fake):
        activity_id = propose(client).json["activityId"]
        far = fake.add("Intern", "2026-11-23T20:00:00", "2026-11-23T21:00:00")
        original = fake.delete_activity

        def delete(*args, **kw):
            original(*args, **kw)
            fake.activities[far]["end"] = wall("2026-11-23T21:30")

        fake.delete_activity = delete
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 200
        fake.delete_activity = original
        assert propose(client, key="k2", **LATER).status_code == 201


def item(key, start, end, **overrides):
    return {
        "idempotencyKey": key,
        "client": "RidersDeal",
        "start": f"2026-11-23T{start}+01:00",
        "end": f"2026-11-23T{end}+01:00",
        "reason": "batch test",
        **overrides,
    }


def send_batch(http, *items, headers=PROPOSE, dry_run=False):
    url = "/api/proposed-tags/batch" + ("?dryRun=true" if dry_run else "")
    return http.post(url, json={"proposals": list(items)}, headers=headers)


LIST_DAY = (
    "/api/proposed-tags?fromTime=2026-11-23T00:00:00%2B01:00"
    "&toTime=2026-11-24T00:00:00%2B01:00"
)


def audit_rows(http, action):
    service = http.application.extensions["proposed_tags"]
    with sqlite3.connect(service.settings.audit_db_path) as db:
        query = "SELECT idempotency_key, result FROM audit WHERE action = ? ORDER BY id"
        return db.execute(query, (action,)).fetchall()


def slow_upstream(fake, monkeypatch, seconds):
    """Every upstream call takes ``seconds`` on a simulated clock."""
    clock = [1000.0]
    monkeypatch.setattr(
        proposed_tags, "monotonic_clock", SimpleNamespace(monotonic=lambda: clock[0])
    )
    for name in ("get_activities", "create_activity", "delete_activity"):
        original = getattr(fake, name)

        def slow(*args, _original=original, **kw):
            clock[0] += seconds
            return _original(*args, **kw)

        setattr(fake, name, slow)


def statuses(response):
    return [r["status"] for r in response.json["results"]]


class TestBatch:
    A = item("a", "15:00:00", "15:10:00")
    B = item("b", "15:10:00", "15:20:00", client="Sarto")
    C = item("c", "16:00:00", "16:10:05")

    @pytest.fixture
    def overlapping(self, env, fake, monkeypatch):
        monkeypatch.setenv("PROPOSED_ALLOW_OVERLAP", "true")
        return make_app(fake).test_client()

    def test_creates_in_order_and_resend_changes_nothing(self, client, fake):
        response = send_batch(client, self.A, self.B, self.C)
        assert response.status_code == 201, response.json
        assert response.json["complete"] is True
        assert statuses(response) == ["created"] * 3
        assert [c[2:] for c in creates(fake)] == [
            ("RidersDeal-proposed", "2026-11-23T15:00:00+00:00", 600),
            ("Sarto-proposed", "2026-11-23T15:10:00+00:00", 600),
            ("RidersDeal-proposed", "2026-11-23T16:00:00+00:00", 605),
        ]
        first = response.json["results"][0]
        assert first["index"] == 0
        assert first["idempotencyKey"] == "a"
        assert first["tag"] == "RidersDeal-proposed"
        assert int(first["activityId"]) in fake.activities
        assert "before" not in first

        again = send_batch(client, self.A, self.B, self.C)
        assert again.status_code == 200
        assert statuses(again) == ["existing"] * 3
        assert again.json["results"][0]["activityId"] == first["activityId"]
        assert len(creates(fake)) == 3

    def test_keys_are_shared_with_single_creates(self, client, fake):
        single = {k: v for k, v in self.A.items() if k != "idempotencyKey"}
        created = client.post(
            "/api/proposed-tags",
            json=single,
            headers={**PROPOSE, "Idempotency-Key": "a"},
        )
        assert created.status_code == 201
        response = send_batch(client, self.A, self.B)
        assert response.status_code == 201
        assert statuses(response) == ["existing", "created"]
        assert len(creates(fake)) == 2

    def test_any_refusal_writes_nothing_and_lists_every_problem(self, client, fake):
        response = send_batch(
            client,
            self.A,
            item("x1", "14:00:00", "14:10:00"),
            item("x2", "17:00:00", "17:10:00", client="Nobody"),
            item("x3", "17:00:00", "17:10:00", reason=""),
            item("a", "17:00:00", "17:10:00"),
            item(None, "17:00:00", "17:10:00"),
            item("x4", "17:00:00", "17:10:00", extra=1),
            "nonsense",
        )
        assert response.status_code == 409
        assert response.json["error"] == "batch_refused"
        assert response.json["complete"] is False
        results = response.json["results"]
        assert statuses(response) == ["planned"] + ["refused"] * 7
        assert [r["error"] for r in results[1:]] == [
            "overlap",
            "tag_not_allowed",
            "reason_required",
            "invalid_request",
            "idempotency_key_required",
            "invalid_request",
            "idempotency_key_required",
        ]
        assert results[1]["conflicts"][0]["tag"] == "RidersDeal, :billable"
        assert fake.calls == []
        # The refused batch used up no key.
        assert send_batch(client, self.A).status_code == 201

    def test_proposals_are_checked_against_each_other(self, client, fake):
        overlap = send_batch(client, self.A, item("x", "15:09:59", "15:20:00"))
        assert statuses(overlap) == ["planned", "refused"]
        conflict = overlap.json["results"][1]["conflicts"][0]
        assert conflict["activityId"] == "(planned 0)"
        quota = send_batch(
            client,
            item("q1", "15:00:00", "15:40:00"),
            item("q2", "16:00:00", "16:21:00", client="Sarto"),
        )
        assert quota.json["results"][1]["error"] == "day_quota"
        assert fake.calls == []

    def test_clearance_applies_within_a_batch(self, env, fake, monkeypatch):
        monkeypatch.delenv("PROPOSED_CLEARANCE_MINUTES")
        http = make_app(fake).test_client()
        response = send_batch(
            http, item("a", "17:00:00", "17:10:00"), item("b", "18:00:00", "18:10:00")
        )
        assert statuses(response) == ["planned", "refused"]

    def test_dry_run_matches_the_real_run(self, overlapping, fake):
        fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:48:27")
        batch = [
            item("a", "14:40:00", "15:00:00"),
            item("b", "14:50:00", "15:10:00"),  # cut where "a" ends
            item("c", "14:00:00", "14:10:00", client="Sarto"),
        ]
        dry = send_batch(overlapping, *batch, dry_run=True)
        assert dry.status_code == 200, dry.json
        assert statuses(dry) == ["planned"] * 3
        assert fake.calls == []
        real = send_batch(overlapping, *batch)
        assert real.status_code == 201, real.json

        def times(response):
            return [(r["start"], r["end"]) for r in response.json["results"]]

        assert times(dry) == times(real)
        assert times(real)[:2] == [
            ("2026-11-23T14:48:27+01:00", "2026-11-23T15:00:00+01:00"),
            ("2026-11-23T15:00:00+01:00", "2026-11-23T15:10:00+01:00"),
        ]

    def test_distant_days_are_checked(self, client, fake):
        fake.add("Sarto", "2026-11-18T10:00:00", "2026-11-18T11:00:00")
        far = item("far", "15:00:00", "15:10:00")
        far |= {
            "start": "2026-11-18T10:30:00+01:00",
            "end": "2026-11-18T10:40:00+01:00",
        }
        response = send_batch(client, self.A, far)
        assert statuses(response) == ["planned", "refused"]
        assert response.json["results"][1]["conflicts"][0]["tag"] == "Sarto"

    def test_failure_stops_the_batch_and_resend_continues(self, client, fake):
        def misplace_second(upstream, _new_id):
            upstream.shift_create = timedelta(
                minutes=0 if len(creates(upstream)) != 1 else 30
            )

        fake.on_create = misplace_second
        response = send_batch(client, self.A, self.B, self.C)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_rollback"
        assert response.json["complete"] is False
        assert statuses(response) == ["created", "failed", "not_attempted"]
        assert response.json["results"][1]["error"] == "integrity_rollback"
        assert "results" not in response.json["results"][1]
        names = [a["name"] for a in fake.activities.values()]
        assert names == ["RidersDeal, :billable", "RidersDeal-proposed"]

        fake.on_create = None
        fake.shift_create = timedelta()
        again = send_batch(client, self.A, self.B, self.C)
        assert again.status_code == 201
        assert statuses(again) == ["existing", "created", "created"]

    def test_damage_locks_writes_and_stops_the_batch(self, client, fake):
        def trim(upstream, _new_id):
            upstream.activities[upstream.user_tag]["end"] = wall("2026-11-23T14:40")

        fake.on_create = trim
        response = send_batch(client, self.A, self.B)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        assert statuses(response) == ["failed", "not_attempted"]
        assert len(creates(fake)) == 1
        assert send_batch(client, self.B).json["error"] == "writes_disabled"

    def test_lock_set_during_the_batch_stops_it(self, app, client, fake):
        fake.on_create = lambda *_: lock_flag(app).write_text("{}")
        response = send_batch(client, self.A, self.B)
        assert response.status_code == 403
        assert statuses(response) == ["created", "failed"]
        assert len(creates(fake)) == 1

    def test_out_of_time_reports_the_rest(self, client, fake, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(
            proposed_tags,
            "monotonic_clock",
            SimpleNamespace(monotonic=lambda: clock[0]),
        )

        def slow(_upstream, _new_id):
            clock[0] += 16

        fake.on_create = slow  # 80 s budget, 50 s reserve: two writes fit
        response = send_batch(client, self.A, self.B, self.C)
        assert response.status_code == 207
        assert response.json["complete"] is False
        assert "repeat" in response.json["detail"]
        assert statuses(response) == ["created", "created", "not_attempted"]
        again = send_batch(client, self.A, self.B, self.C)
        assert again.status_code == 201
        assert statuses(again) == ["existing", "existing", "created"]

    @pytest.mark.parametrize(
        "body",
        [
            None,
            [],
            {},
            {"proposals": []},
            {"proposals": "x"},
            {"proposals": [A], "dryRun": True},
            {"proposals": [A] * 11},  # more than the rate limit of 10
        ],
    )
    def test_invalid_body(self, client, fake, body):
        response = client.post("/api/proposed-tags/batch", json=body, headers=PROPOSE)
        assert response.status_code == 400
        assert response.json["error"] == "invalid_request"
        assert fake.calls == []

    def test_full_batch_with_long_reasons(self, env, fake, monkeypatch):
        monkeypatch.delenv("PROPOSED_WRITES_PER_MINUTE")
        http = make_app(fake).test_client()
        batch = [
            item(f"k{i}", f"15:{i:02}:00", f"15:{i + 1:02}:00", reason="\u20ac" * 500)
            for i in range(21)
        ]
        assert send_batch(http, *batch).status_code == 400
        response = send_batch(http, *batch[:20])
        assert response.status_code == 201, response.json
        assert len(creates(fake)) == 20

    def test_each_proposal_counts_as_a_write(self, client, fake):
        batch = [item(f"k{i}", f"15:{i:02}:00", f"15:{i + 1:02}:00") for i in range(6)]
        assert send_batch(client, *batch, dry_run=True).status_code == 200
        # 6 of 10 used; single writes share the budget.
        assert propose(client, key=None).status_code == 400
        assert send_batch(client, *batch[:4]).status_code == 429
        assert creates(fake) == []

    def test_roles_and_kill_switch(self, env, fake, monkeypatch):
        monkeypatch.setenv("WRITE_ENABLED", "false")
        http = make_app(fake).test_client()
        assert send_batch(http, self.A, headers=READ).status_code == 403
        assert send_batch(http, self.A, headers={}).status_code == 401
        assert send_batch(http, self.A).json["error"] == "writes_disabled"
        assert send_batch(http, self.A, dry_run=True).status_code == 200
        assert fake.calls == []


class TestCleanup:
    URL = (
        "/api/proposed-tags/cleanup?fromTime=2026-11-23T00:00:00%2B01:00"
        "&toTime=2026-11-24T00:00:00%2B01:00"
    )

    def clean(self, http, *, dry_run=False, headers=PROPOSE):
        return http.post(self.URL + "&dryRun=true" * dry_run, headers=headers)

    @staticmethod
    def add_proposal(http, start, end, key="p", **overrides):
        response = send_batch(http, item(key, start, end, **overrides))
        assert response.status_code == 201, response.json
        return int(response.json["results"][0]["activityId"])

    @staticmethod
    def proposals(fake):
        return sorted(
            (a["name"], a["start"].strftime("%H:%M:%S"), a["end"].strftime("%H:%M:%S"))
            for a in fake.activities.values()
            if a["name"].endswith("-proposed")
        )

    @staticmethod
    def user_tags(fake):
        return {
            k: v
            for k, v in fake.snapshot().items()
            if not v["name"].endswith("-proposed")
        }

    @pytest.mark.parametrize(
        ("tags", "left"),
        [
            # covered exactly, covered by a longer tag, covered by two tags
            ([("15:00:00", "15:30:00")], []),
            ([("14:50:00", "15:31:07")], []),
            ([("15:00:00", "15:10:00"), ("15:10:00", "15:30:00")], []),
            # less than a minute is left
            ([("15:00:59", "15:30:00")], []),
            # partly covered: at the start, at the end, in the middle
            ([("14:50:00", "15:10:13")], [("15:10:13", "15:30:00")]),
            ([("15:20:27", "15:40:00")], [("15:00:00", "15:20:27")]),
            (
                [("15:10:05", "15:12:09")],
                [("15:00:00", "15:10:05"), ("15:12:09", "15:30:00")],
            ),
            # only touching, or zero-length: nothing to do
            ([("14:50:00", "15:00:00")], None),
            ([("15:10:00", "15:10:00")], None),
        ],
    )
    def test_removes_what_the_user_tagged(self, client, fake, tags, left):
        old = self.add_proposal(client, "15:00:00", "15:30:00")
        for start, end in tags:
            fake.add(
                "RidersDeal, :billable", f"2026-11-23T{start}", f"2026-11-23T{end}"
            )
        users, calls = self.user_tags(fake), len(fake.calls)
        dry = self.clean(client, dry_run=True)
        assert dry.status_code == 200, dry.json
        assert len(fake.calls) == calls
        response = self.clean(client)
        assert response.status_code == 200, response.json
        assert response.json["complete"] is True
        assert self.user_tags(fake) == users
        if left is None:
            assert response.json["results"] == dry.json["results"] == []
            assert old in fake.activities
            return
        assert old not in fake.activities
        assert self.proposals(fake) == [("RidersDeal-proposed", *r) for r in left]
        (planned,), (done,) = dry.json["results"], response.json["results"]
        assert (planned["status"], done["status"]) == ("planned", "done")
        assert done["action"] == ("trim" if left else "delete")
        assert done["activityId"] == str(old)
        assert len(done["coveredBy"]) == len(tags)
        for a, b in zip(planned["remaining"], done["remaining"], strict=True):
            assert (a["start"], a["end"]) == (b["start"], b["end"])
            assert a["activityId"] is None
            assert int(b["activityId"]) in fake.activities
        # Nothing is left to do, and the rest is still owned.
        assert self.clean(client).json["results"] == []
        for part in done["remaining"]:
            path = f"/api/proposed-tags/{part['activityId']}"
            assert client.delete(path, headers=PROPOSE).status_code == 200
        assert self.user_tags(fake) == users

    def test_leaves_everything_else_alone(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:10:00", key="other-client")
        fake.add("Sarto, :billable", "2026-11-23T15:00:00", "2026-11-23T15:10:00")
        promoted = self.add_proposal(client, "16:00:00", "16:10:00", key="promoted")
        fake.activities[promoted]["name"] = "RidersDeal, :billable"
        # Not created by the wrapper, although the name matches.
        fake.add("RidersDeal-proposed", "2026-11-23T14:00:00", "2026-11-23T14:10:00")
        before = fake.snapshot()
        response = self.clean(client)
        assert response.status_code == 200
        assert response.json["results"] == []
        assert fake.snapshot() == before

    def test_rest_that_may_not_be_created_keeps_the_proposal(
        self, env, fake, monkeypatch
    ):
        monkeypatch.delenv("PROPOSED_CLEARANCE_MINUTES")
        http = make_app(fake).test_client()
        self.add_proposal(http, "17:00:00", "17:30:00")
        fake.add("RidersDeal", "2026-11-23T17:00:00", "2026-11-23T17:10:00")
        before = fake.snapshot()
        response = self.clean(http)
        assert response.status_code == 200
        assert response.json["results"][0]["status"] == "skipped"
        assert response.json["results"][0]["error"] == "overlap"
        assert fake.snapshot() == before

    def test_failed_rest_is_reported(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:10:00", key="p1")
        self.add_proposal(client, "16:00:00", "16:10:00", key="p2")
        for hour in (15, 16):
            fake.add(
                "RidersDeal", f"2026-11-23T{hour}:00:00", f"2026-11-23T{hour}:05:00"
            )
        fake.reject_create = True
        response = self.clean(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert response.json["complete"] is False
        assert statuses(response) == ["failed", "not_attempted"]
        (rest,) = response.json["results"][0]["remaining"]
        assert rest == {
            "start": "2026-11-23T15:05:00+01:00",
            "end": "2026-11-23T15:10:00+01:00",
            "activityId": None,
            "error": "upstream_error",
        }
        assert len(self.proposals(fake)) == 1
        # The refusals are on record, and the next cleanup finishes the trim.
        failed = [r for r in audit_rows(client, "create") if r[1] != "success"]
        assert len(failed) == proposed_tags.TRIM_ATTEMPTS
        assert client.get(LIST_DAY, headers=READ).json["pendingTrims"] == 1
        fake.reject_create = False
        again = self.clean(client)
        assert statuses(again) == ["done", "done"]
        assert [r["action"] for r in again.json["results"]] == ["resume", "trim"]
        assert self.proposals(fake) == [
            ("RidersDeal-proposed", "15:05:00", "15:10:00"),
            ("RidersDeal-proposed", "16:05:00", "16:10:00"),
        ]
        assert client.get(LIST_DAY, headers=READ).json["pendingTrims"] == 0
        assert self.clean(client).json["results"] == []

    def test_out_of_time_continues_on_repeat(self, client, fake, monkeypatch):
        for i, hour in enumerate((15, 16, 17)):
            self.add_proposal(client, f"{hour}:00:00", f"{hour}:10:00", key=f"p{i}")
            fake.add(
                "RidersDeal", f"2026-11-23T{hour}:00:00", f"2026-11-23T{hour}:05:00"
            )
        clock = [1000.0]
        monkeypatch.setattr(
            proposed_tags,
            "monotonic_clock",
            SimpleNamespace(monotonic=lambda: clock[0]),
        )

        def slow(_upstream, _new_id):
            clock[0] += 10

        fake.on_create = slow  # a trim only starts with 65 of 80 s left
        response = self.clean(client)
        assert response.status_code == 207
        assert response.json["complete"] is False
        assert statuses(response) == ["done", "done", "not_attempted"]
        assert len(self.proposals(fake)) == 3  # no rest was lost
        assert statuses(self.clean(client)) == ["done"]

    def test_damage_stops_the_cleanup_and_locks_writes(self, client, fake):
        for i, hour in enumerate((15, 16)):
            self.add_proposal(client, f"{hour}:00:00", f"{hour}:10:00", key=f"p{i}")
            fake.add(
                "RidersDeal", f"2026-11-23T{hour}:00:00", f"2026-11-23T{hour}:10:00"
            )
        original = fake.delete_activity

        def damaging(*args, **kw):
            fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:40:00")
            return original(*args, **kw)

        fake.delete_activity = damaging
        response = self.clean(client)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_failed"
        assert statuses(response) == ["failed", "not_attempted"]
        assert self.clean(client).json["error"] == "writes_disabled"

    def covered(self, http, fake, *hours):
        """One proposal per hour, its first half tagged by the user."""
        for hour in hours:
            self.add_proposal(http, f"{hour}:00:00", f"{hour}:10:00", key=f"p{hour}")
            fake.add(
                "RidersDeal", f"2026-11-23T{hour}:00:00", f"2026-11-23T{hour}:05:00"
            )

    def finish(self, http, fake, *hours):
        """Repeat the cleanup until it is complete; no free part may be lost."""
        for _ in range(10):
            if self.clean(http).json["complete"]:
                break
        assert self.proposals(fake) == [
            ("RidersDeal-proposed", f"{h}:05:00", f"{h}:10:00") for h in hours
        ]

    @pytest.mark.parametrize("seconds", [1, 2, 4, 6, 8, 10])
    def test_slow_upstream_loses_nothing(self, client, fake, monkeypatch, seconds):
        self.covered(client, fake, 15, 16)
        users = self.user_tags(fake)
        slow_upstream(fake, monkeypatch, seconds)
        response = self.clean(client)
        assert response.status_code in {200, 207, 502}
        monkeypatch.undo()
        restarted = client  # same audit log and timeline, normal speed again
        self.finish(restarted, fake, 15, 16)
        assert self.user_tags(fake) == users

    def test_no_progress_is_an_error(self, client, fake, monkeypatch):
        self.covered(client, fake, 15)
        slow_upstream(fake, monkeypatch, 10)
        response = self.clean(client)
        assert response.status_code == 502
        assert "nothing was written" in response.json["detail"]
        assert statuses(response) == ["not_attempted"]

    def test_killed_between_delete_and_create(self, client, fake):
        self.covered(client, fake, 15)
        service = client.application.extensions["proposed_tags"]
        original = service._create_parts

        def killed(*_args, **_kw):
            raise SystemExit(1)

        service._create_parts = killed
        with pytest.raises(SystemExit):
            self.clean(client)
        service._create_parts = original
        assert self.proposals(fake) == []
        dry = self.clean(client, dry_run=True)
        assert [r["action"] for r in dry.json["results"]] == ["resume"]
        assert dry.json["results"][0]["remaining"][0]["activityId"] is None
        # Any range finishes it.
        other_day = self.URL.replace("11-23", "11-20").replace("11-24", "11-21")
        response = client.post(other_day, headers=PROPOSE)
        assert statuses(response) == ["done"]
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:05:00", "15:10:00")]

    def test_resume_respects_what_changed_since(self, client, fake):
        self.covered(client, fake, 15)
        fake.reject_create = True
        assert self.clean(client).status_code == 502
        fake.reject_create = False
        fake.add("RidersDeal", "2026-11-23T15:04:00", "2026-11-23T15:07:30")
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:07:30", "15:10:00")]

    def test_resume_without_anything_left(self, client, fake):
        self.covered(client, fake, 15)
        fake.reject_create = True
        self.clean(client)
        fake.reject_create = False
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:20:00")
        response = self.clean(client)
        assert statuses(response) == ["done"]
        assert response.json["results"][0]["remaining"] == []
        assert self.proposals(fake) == []
        assert self.clean(client).json["results"] == []

    def test_settled_part_is_not_created_again(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:20:00")
        fake.on_create = lambda up, _id: setattr(up, "reject_create", True)
        failed = self.clean(client)
        assert failed.status_code == 502
        first, second = failed.json["results"][0]["remaining"]
        assert first["activityId"] is not None
        assert second["activityId"] is None
        # The user decides that the first part belongs to another client.
        fake.activities[int(first["activityId"])]["name"] = "Sarto, :billable"
        fake.on_create, fake.reject_create = None, False
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:20:00", "15:30:00")]

    def test_failed_delete_is_planned_again(self, client, fake):
        self.covered(client, fake, 15)
        original = fake.delete_activity

        def rejected(*_args, **_kw):
            raise ManicTimeAPIError(409, "conflict")

        fake.delete_activity = rejected
        assert statuses(self.clean(client)) == ["failed"]
        assert len(self.proposals(fake)) == 1
        fake.delete_activity = original
        again = self.clean(client)
        assert [(r["action"], r["status"]) for r in again.json["results"]] == [
            ("trim", "done"),
        ]
        self.finish(client, fake, 15)

    def test_sync_during_the_create_is_retried(self, client, fake):
        self.covered(client, fake, 15)
        original = fake.create_activity
        tries = []

        def synced(*args, **kw):
            tries.append(1)
            if len(tries) == 1:
                fake.add("Intern", "2026-11-23T20:00:00", "2026-11-23T20:05:00")
            return original(*args, **kw)

        fake.create_activity = synced
        assert statuses(self.clean(client)) == ["done"]
        assert len(tries) == 2
        self.finish(client, fake, 15)

    def edit_after_plan(self, http, edit):
        """Run ``edit`` once, after the cleanup has made its plan."""
        service = http.application.extensions["proposed_tags"]
        original = service._plan_cleanup

        def plan(*args):
            items = original(*args)
            edit()
            return items

        service._plan_cleanup = plan

    def test_real_tag_removed_after_the_plan(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:10:00")
        tag = fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")

        def remove():
            del fake.activities[tag]
            fake.change += 1

        self.edit_after_plan(client, remove)
        response = self.clean(client)
        assert statuses(response) == ["skipped"]
        assert response.json["results"][0]["error"] == "changed"
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:00:00", "15:10:00")]

    @pytest.mark.parametrize("change", ["move", "retag", "delete"])
    def test_proposal_changed_after_the_plan(self, client, fake, change):
        old = self.add_proposal(client, "15:00:00", "15:10:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")

        def edit():
            if change == "move":
                fake.activities[old] |= {
                    "start": wall("2026-11-23T17:00:00"),
                    "end": wall("2026-11-23T17:10:00"),
                }
            elif change == "retag":
                fake.activities[old]["name"] = "Sarto, :billable"
            else:
                del fake.activities[old]
            fake.change += 1

        self.edit_after_plan(client, lambda: (edit(), expected.update(fake.snapshot())))
        expected = {}
        assert statuses(self.clean(client)) == ["skipped"]
        assert fake.snapshot() == expected

    def test_parts_are_checked_against_the_quota_together(self, client, fake):
        old = self.add_proposal(client, "15:00:00", "15:10:00")
        # The user made it longer: 2 x 40 min would remain, the quota is 60.
        fake.activities[old]["end"] = wall("2026-11-23T16:40:00")
        fake.add("RidersDeal", "2026-11-23T15:40:00", "2026-11-23T16:00:00")
        before = fake.snapshot()
        for dry_run in (True, False):
            response = self.clean(client, dry_run=dry_run)
            assert statuses(response) == ["skipped"]
            assert response.json["results"][0]["error"] == "day_quota"
        assert fake.snapshot() == before

    def test_quota_counts_the_whole_day(self, client, fake):
        self.covered(client, fake, 15)
        fake.add("Sarto-proposed", "2026-11-24T02:00:00", "2026-11-24T02:58:00")
        url = self.URL.replace("11-24T00", "11-23T15:10:00%2B01:00&x=")
        response = client.post(url + "&dryRun=true", headers=PROPOSE)
        assert response.json["results"][0]["error"] == "day_quota"

    def test_fractional_proposal_is_rounded_inwards(self, client, fake):
        old = self.add_proposal(client, "15:00:00", "15:10:00")
        fake.activities[old] |= {
            "start": wall("2026-11-23T15:00:00.500000"),
            "end": wall("2026-11-23T15:10:00.500000"),
        }
        original = fake.entity

        def precise(activity_id):
            entity, a = original(activity_id), fake.activities[activity_id]
            entity["values"]["timeInterval"]["duration"] = (
                a["end"] - a["start"]
            ).total_seconds()
            return entity

        fake.entity = precise
        fake.add("RidersDeal", "2026-11-23T15:04:00", "2026-11-23T15:05:00")
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == [
            ("RidersDeal-proposed", "15:00:01", "15:04:00"),
            ("RidersDeal-proposed", "15:05:00", "15:10:00"),
        ]

    def test_removed_client_is_deleted_but_not_created(self, client, fake, monkeypatch):
        self.covered(client, fake, 15)
        self.add_proposal(client, "16:00:00", "16:10:00", key="full")
        fake.add("RidersDeal", "2026-11-23T16:00:00", "2026-11-23T16:10:00")
        monkeypatch.setenv("PROPOSED_CLIENTS", "Sarto")
        response = self.clean(make_app(fake).test_client())
        assert statuses(response) == ["skipped", "done"]
        assert response.json["results"][0]["error"] == "tag_not_allowed"
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:00:00", "15:10:00")]

    def test_other_proposal_on_the_free_part(self, client, fake):
        self.covered(client, fake, 15)
        fake.add("RidersDeal-proposed", "2026-11-23T15:08:00", "2026-11-23T15:20:00")
        for dry_run in (True, False):
            response = self.clean(client, dry_run=dry_run)
            (part,) = response.json["results"][0]["remaining"]
            assert part["start"] == "2026-11-23T15:05:00+01:00"
            assert part["end"] == "2026-11-23T15:08:00+01:00"
        assert ("RidersDeal-proposed", "15:05:00", "15:08:00") in self.proposals(fake)

    def test_similar_client_names_do_not_count(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:10:00")
        for name in ("RidersDeal2", "New RidersDeal", "ridersdeal"):
            fake.add(name, "2026-11-23T15:00:00", "2026-11-23T15:10:00")
        assert self.clean(client).json["results"] == []

    def test_lock_set_during_the_cleanup_stops_it(self, app, client, fake):
        self.covered(client, fake, 15, 16)
        fake.on_create = lambda *_: lock_flag(app).write_text("{}")
        response = self.clean(client)
        assert response.status_code == 403
        assert statuses(response) == ["done", "failed"]
        assert len(self.proposals(fake)) == 2

    def test_cleanup_counts_as_one_write(self, client):
        codes = [self.clean(client, dry_run=True).status_code for _ in range(11)]
        assert codes == [200] * 10 + [429]

    def interrupted(self, http, fake, *hours):
        """Trims whose proposal is deleted, but whose free part is missing."""
        self.covered(http, fake, *hours)
        fake.reject_create = True
        for _ in hours:
            assert self.clean(http).status_code == 502
        fake.reject_create = False
        assert self.proposals(fake) == []

    @staticmethod
    def edit(fake, activity_id, change):
        if change == "move":
            fake.activities[activity_id] |= {
                "start": wall("2026-11-25T15:00:00"),
                "end": wall("2026-11-25T15:10:00"),
            }
        elif change == "retag":
            fake.activities[activity_id]["name"] = "Sarto, :billable"
        else:
            del fake.activities[activity_id]
        fake.change += 1

    @pytest.mark.parametrize("change", ["move", "retag", "delete", "api"])
    def test_refused_delete_brings_nothing_back(self, client, fake, change):
        old = self.add_proposal(client, "15:00:00", "15:10:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")
        original = fake.delete_activity

        def rejected(*_args, **_kw):
            raise ManicTimeAPIError(409, "conflict")

        fake.delete_activity = rejected
        assert statuses(self.clean(client)) == ["failed"]
        fake.delete_activity = original
        if change == "api":
            response = client.delete(f"/api/proposed-tags/{old}", headers=PROPOSE)
            assert response.status_code == 200
        else:
            self.edit(fake, old, change)
        expected = fake.snapshot()
        assert self.clean(client).status_code == 200
        assert fake.snapshot() == expected

    @pytest.mark.parametrize("change", ["move", "retag", "delete"])
    def test_proposal_changed_during_the_delete(self, client, fake, change):
        old = self.add_proposal(client, "15:00:00", "15:10:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")
        original, expected = fake.delete_activity, {}

        def collides(*args, **kw):
            self.edit(fake, old, change)
            expected.update(fake.snapshot())
            fake.delete_activity = original
            return original(*args, **kw)

        fake.delete_activity = collides
        self.clean(client)
        lock_flag(client.application).unlink(missing_ok=True)
        assert self.clean(client).json["complete"] is True
        assert fake.snapshot() == expected

    def test_killed_before_the_delete_was_sent(self, client, fake):
        old = self.add_proposal(client, "15:00:00", "15:10:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")
        service = client.application.extensions["proposed_tags"]
        original = service._delete_owned

        def killed(*_args, **_kw):
            raise SystemExit(1)

        service._delete_owned = killed
        with pytest.raises(SystemExit):
            self.clean(client)
        service._delete_owned = original
        # The agent deletes it: that is not the trim's own delete.
        url = f"/api/proposed-tags/{old}"
        assert client.delete(url, headers=PROPOSE).status_code == 200
        assert statuses(self.clean(client)) == ["skipped"]
        assert self.proposals(fake) == []

    @pytest.mark.parametrize("gone", [True, False])
    def test_killed_during_the_delete(self, app, client, fake, gone):
        self.covered(client, fake, 15)
        original = fake.delete_activity

        def killed(*args, **kw):
            if gone:
                original(*args, **kw)
            raise SystemExit(1)

        fake.delete_activity = killed
        with pytest.raises(SystemExit):
            self.clean(client)
        fake.delete_activity = original
        assert self.clean(client).status_code == 403
        lock_flag(app).unlink()
        self.finish(client, fake, 15)

    @pytest.mark.parametrize("change", ["move", "retag", "delete", "api"])
    def test_created_part_does_not_come_back(self, client, fake, change):
        self.covered(client, fake, 15)
        audit = client.application.extensions["proposed_tags"].audit
        original = audit.append

        def killed(entry):
            if entry.action == "trim_part":
                raise SystemExit(1)
            return original(entry)

        audit.append = killed
        with pytest.raises(SystemExit):
            self.clean(client)
        audit.append = original
        new = max(fake.activities)
        if change == "api":
            url = f"/api/proposed-tags/{new}"
            assert client.delete(url, headers=PROPOSE).status_code == 200
        else:
            self.edit(fake, new, change)
        expected = fake.snapshot()
        assert statuses(self.clean(client)) == ["done"]
        assert fake.snapshot() == expected

    def test_part_removed_before_its_read_back(self, app, client, fake):
        self.covered(client, fake, 15)
        original = fake.create_activity

        def removed(*args, **kw):
            created = original(*args, **kw)
            self.edit(fake, max(fake.activities), "delete")
            return created

        fake.create_activity = removed
        assert self.clean(client).json["error"] == "rollback_failed"
        fake.create_activity = original
        lock_flag(app).unlink()
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == []

    def test_part_promoted_before_its_read_back(self, client, fake):
        self.covered(client, fake, 15)
        fake.on_create = lambda _fake, new: self.edit(fake, new, "retag")
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == []
        assert "Sarto, :billable" in {a["name"] for a in fake.activities.values()}

    def test_refused_part_does_not_block_the_rest(self, client, fake, monkeypatch):
        monkeypatch.setattr(proposed_tags, "MAX_TRIM_RUNS", 3)
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:20:00")
        self.add_proposal(client, "16:00:00", "16:10:00", key="full")
        fake.add("RidersDeal", "2026-11-23T16:00:00", "2026-11-23T16:10:00")
        original = fake.create_activity

        def picky(key, name, start, *args, **kw):
            if "T15:00" in start:
                raise ManicTimeAPIError(400, "never")
            return original(key, name, start, *args, **kw)

        fake.create_activity = picky
        # The other part of the same proposal is created in the first run.
        assert statuses(self.clean(client)) == ["failed", "not_attempted"]
        left = [("RidersDeal-proposed", "15:20:00", "15:30:00")]
        assert left[0] in self.proposals(fake)
        second = self.clean(client)
        assert second.status_code == 502
        assert second.json["complete"] is False
        assert statuses(second) == ["failed", "done"]
        assert self.proposals(fake) == left
        third = self.clean(client)
        assert third.status_code == 200
        assert statuses(third) == ["failed"]
        (result,) = third.json["results"]
        assert "given up after 3 cleanups" in result["detail"]
        assert result["remaining"] == [
            {
                "start": "2026-11-23T15:00:00+01:00",
                "end": "2026-11-23T15:10:00+01:00",
                "activityId": None,
                "error": "upstream_error",
            }
        ]
        assert self.clean(client).json["results"] == []
        assert self.proposals(fake) == left

    def test_every_piece_is_reported(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")
        fake.reject_create = True
        self.clean(client)
        fake.reject_create = False
        # The free part is now in three pieces, the middle one is taken.
        fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:12:00")
        fake.add("Sarto", "2026-11-23T15:15:00", "2026-11-23T15:16:00")
        fake.add("RidersDeal", "2026-11-23T15:20:00", "2026-11-23T15:22:00")
        response = self.clean(client)
        assert response.status_code == 200
        (result,) = response.json["results"]
        assert (result["status"], result["error"]) == ("failed", "overlap")
        pieces = [
            (r["start"][11:16], r["end"][11:16], r["activityId"] is not None)
            for r in result["remaining"]
        ]
        assert pieces == [
            ("15:05", "15:10", True),
            ("15:12", "15:20", False),
            ("15:22", "15:30", True),
        ]
        # Refused by the rules: reported once, then dropped.
        assert client.get(LIST_DAY, headers=READ).json["pendingTrims"] == 0
        assert self.clean(client).json["results"] == []

    def test_partial_resume_counts_as_progress(self, client, fake, monkeypatch):
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:20:00")
        fake.reject_create = True
        self.clean(client)
        fake.reject_create = False
        slow_upstream(fake, monkeypatch, 6)
        response = self.clean(client)
        assert response.status_code == 207
        assert "repeat the request" in response.json["detail"]
        assert len(self.proposals(fake)) == 1

    def test_failed_plan_read_is_not_blamed_on_a_finished_item(self, client, fake):
        self.interrupted(client, fake, 15)
        service = client.application.extensions["proposed_tags"]

        def fails(*_args):
            raise proposed_tags.ProposalError(502, "upstream_error", "read failed")

        service._plan_cleanup = fails
        response = self.clean(client)
        assert response.status_code == 502
        assert statuses(response) == ["done"]
        assert "error" not in response.json["results"][0]

    def test_resized_tag_gives_fresh_parts(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:10:00")
        tag = fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")

        def resize():
            fake.activities[tag]["end"] = wall("2026-11-23T15:07:00")
            fake.change += 1

        self.edit_after_plan(client, resize)
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:07:00", "15:10:00")]

    def test_delete_uses_the_change_id_of_the_plan(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:10:00")
        tag = fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:10:00")
        service = client.application.extensions["proposed_tags"]
        original, plans = service._plan_item, []

        def plan(*args):
            item = original(*args)
            plans.append(item)
            if len(plans) == 2:  # right before the delete
                del fake.activities[tag]
                fake.change += 1
            return item

        service._plan_item = plan
        assert statuses(self.clean(client)) == ["failed"]
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:00:00", "15:10:00")]

    def test_refused_by_the_rules_is_reported_only_once(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:20:00")
        fake.reject_create = True
        assert self.clean(client).status_code == 502
        sarto = fake.add("Sarto", "2026-11-23T15:02:00", "2026-11-23T15:04:00")
        # The first part is refused by the rules, the second by ManicTime.
        (result,) = self.clean(client).json["results"]
        assert [r["error"] for r in result["remaining"]] == [
            "overlap",
            "upstream_error",
        ]
        fake.reject_create = False
        del fake.activities[sarto]
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == [("RidersDeal-proposed", "15:20:00", "15:30:00")]

    def test_unknown_outcome_is_not_retried(self, client, fake):
        # Two free parts: the second must not be tried either.
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:20:00")
        tries = []

        def broken(*_args, **_kw):
            tries.append(1)
            raise ManicTimeAPIError(500, "boom")

        fake.create_activity = broken
        assert self.clean(client).status_code == 502
        assert len(tries) == 1

    def test_retry_respects_what_was_tagged(self, client, fake):
        self.add_proposal(client, "15:00:00", "15:30:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")
        original = fake.create_activity

        def synced(*args, **kw):
            fake.create_activity = original
            fake.add("RidersDeal", "2026-11-23T15:10:00", "2026-11-23T15:20:00")
            return original(*args, **kw)

        fake.create_activity = synced
        assert statuses(self.clean(client)) == ["done"]
        assert self.proposals(fake) == [
            ("RidersDeal-proposed", "15:05:00", "15:10:00"),
            ("RidersDeal-proposed", "15:20:00", "15:30:00"),
        ]

    def test_resume_respects_the_allowlist(self, client, fake, monkeypatch):
        self.interrupted(client, fake, 15)
        monkeypatch.setenv("PROPOSED_CLIENTS", "Sarto")
        response = self.clean(make_app(fake).test_client())
        assert statuses(response) == ["failed"]
        assert response.json["results"][0]["error"] == "tag_not_allowed"
        assert self.proposals(fake) == []

    def test_lock_set_during_a_resume_stops_it(self, app, client, fake):
        self.interrupted(client, fake, 15, 16)
        fake.on_create = lambda *_: lock_flag(app).write_text("{}")
        response = self.clean(client)
        assert response.status_code == 403
        assert statuses(response) == ["done", "failed"]
        assert len(self.proposals(fake)) == 1

    def test_dry_run_plans_items_one_after_the_other(self, client, fake):
        first = self.add_proposal(client, "15:00:00", "15:10:00", key="p1")
        second = self.add_proposal(client, "17:00:00", "17:10:00", key="p2")
        # The user made both longer: 50 + 30 min, of which 10 + 20 remain.
        fake.activities[first]["end"] = wall("2026-11-23T15:50:00")
        fake.activities[second]["end"] = wall("2026-11-23T17:30:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:40:00")
        fake.add("RidersDeal", "2026-11-23T17:00:00", "2026-11-23T17:10:00")
        # The first is only within the quota of 60 min without the second.
        response = self.clean(client, dry_run=True)
        assert statuses(response) == ["planned", "planned"]

    def test_roles_range_and_kill_switch(self, env, fake, monkeypatch):
        monkeypatch.setenv("WRITE_ENABLED", "false")
        http = make_app(fake).test_client()
        assert self.clean(http, headers=READ).status_code == 403
        assert self.clean(http, headers={}).status_code == 401
        assert self.clean(http).json["error"] == "writes_disabled"
        assert self.clean(http, dry_run=True).status_code == 200
        missing = http.post("/api/proposed-tags/cleanup?dryRun=true", headers=PROPOSE)
        assert missing.json["error"] == "invalid_range"


class TestBatchLimits:
    @staticmethod
    def spread(count, days=1):
        first = datetime(2026, 11, 29, tzinfo=TZ)
        batch = []
        for i in range(count):
            day = (first - timedelta(days=i * days)).date().isoformat()
            batch.append(
                item(f"d{i}", "0", "0")
                | {"start": f"{day}T10:00:00+01:00", "end": f"{day}T10:05:00+01:00"}
            )
        return batch

    def test_too_many_separate_days(self, env, fake, monkeypatch):
        monkeypatch.setenv("PROPOSED_MAX_AGE_DAYS", "30")
        monkeypatch.delenv("PROPOSED_WRITES_PER_MINUTE")
        http = make_app(fake).test_client()
        response = send_batch(http, *self.spread(6, days=4))
        assert response.status_code == 400
        assert "split the batch" in response.json["detail"]
        assert fake.calls == []
        assert send_batch(http, *self.spread(5, days=4)).status_code == 201

    def test_neighbouring_days_are_one_group(self, client, fake):
        reads = []
        original = fake.get_activities
        fake.get_activities = lambda *a, **kw: (reads.append(1), original(*a, **kw))[1]
        assert send_batch(client, *self.spread(8), dry_run=True).status_code == 200
        assert len(reads) == 1

    def test_merge_windows(self):
        def w(lo, hi):
            return (datetime(2026, 11, lo), datetime(2026, 11, hi))  # noqa: DTZ001

        merged = proposed_tags._merge_windows([w(5, 7), w(1, 10), w(2, 3), w(10, 12)])
        assert merged == [w(1, 12)]
        assert proposed_tags._merge_windows([w(5, 6), w(1, 2)]) == [w(1, 2), w(5, 6)]

    def test_no_progress_is_an_error(self, client, fake, monkeypatch):
        slow_upstream(fake, monkeypatch, 31)
        response = send_batch(client, TestBatch.A)
        assert response.status_code == 502
        assert "nothing was written" in response.json["detail"]
        assert statuses(response) == ["not_attempted"]
        assert creates(fake) == []

    def test_everything_is_audited(self, client, fake):
        send_batch(client, TestBatch.A, item("bad", "14:00:00", "14:10:00"))
        assert audit_rows(client, "create") == [("bad", "overlap")]
        send_batch(client, TestBatch.A, TestBatch.B, dry_run=True)
        assert audit_rows(client, "dry_run") == [("a", "success"), ("b", "success")]
        fake.reject_create = True
        send_batch(client, TestBatch.A)
        assert audit_rows(client, "create")[1:] == [("a", "upstream_error")]

    def test_budget_is_not_used_without_the_propose_key(self, client):
        for headers in (READ, {}):
            for _ in range(12):
                assert send_batch(client, TestBatch.A, headers=headers).status_code in {
                    401,
                    403,
                }
        assert send_batch(client, TestBatch.A).status_code == 201

    @pytest.mark.parametrize("path", ["", "/batch"])
    def test_deeply_nested_json_is_refused(self, client, path):
        response = client.post(
            f"/api/proposed-tags{path}",
            data="[" * 15000,
            headers={**PROPOSE, "Idempotency-Key": "k"},
            content_type="application/json",
        )
        assert response.status_code == 400


class TestBusy:
    def test_waits_only_briefly_for_the_lock(self, app, client, fake, monkeypatch):
        monkeypatch.setattr(proposed_tags, "LOCK_WAIT_SECONDS", 0.05)
        service = app.extensions["proposed_tags"]
        with service._thread_lock:
            response = propose(client)
        assert response.status_code == 503
        assert response.json["error"] == "busy"
        assert response.headers["Retry-After"] == "5"
        assert creates(fake) == []
        assert propose(client).status_code == 201

    def test_only_one_request_waits(self, app, client):
        service = app.extensions["proposed_tags"]
        for _ in range(proposed_tags.WRITE_SLOTS):
            assert service._write_slots.acquire(blocking=False)
        assert send_batch(client, TestBatch.A).json["error"] == "busy"
        assert client.get("/health?deep=true").json["writes"]["enabled"] is True
        for _ in range(proposed_tags.WRITE_SLOTS):
            service._write_slots.release()
        assert send_batch(client, TestBatch.A).status_code == 201

    def test_lock_held_by_another_container(self, app, client, monkeypatch):
        monkeypatch.setattr(proposed_tags, "LOCK_WAIT_SECONDS", 0.05)
        path = app.extensions["proposed_tags"].settings.audit_db_path
        with path.with_name(path.name + ".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            assert propose(client).json["error"] == "busy"
        assert propose(client).status_code == 201

    def test_waiting_does_not_use_up_the_deadline(self, app, client, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(
            proposed_tags,
            "monotonic_clock",
            SimpleNamespace(monotonic=lambda: clock[0]),
        )
        service = app.extensions["proposed_tags"]
        original = service._lock_file

        def waited(*args):
            clock[0] += 40
            original(*args)

        service._lock_file = waited
        assert propose(client).status_code == 201


class TestFreeRanges:
    @pytest.mark.parametrize(
        ("taken", "expected"),
        [
            ([], [("14:00:00", "15:00:00")]),
            # unsorted
            (
                [("14:40:00", "14:50:00"), ("14:10:00", "14:20:00")],
                [
                    ("14:00:00", "14:10:00"),
                    ("14:20:00", "14:40:00"),
                    ("14:50:00", "15:00:00"),
                ],
            ),
            # nested: the inner tag ends first
            (
                [("13:50:00", "14:40:00"), ("14:10:00", "14:20:00")],
                [("14:40:00", "15:00:00")],
            ),
            # fractions are rounded away from the tag
            (
                [("14:10:10.500", "14:20:20.500")],
                [("14:00:00", "14:10:10"), ("14:20:21", "15:00:00")],
            ),
            # 59 s is dropped, 60 s is kept
            ([("14:00:59", "14:59:00")], [("14:59:00", "15:00:00")]),
            ([("14:00:00", "15:00:00")], []),
        ],
    )
    def test_free_ranges(self, taken, expected):
        def at(text):
            return wall(f"2026-11-23T{text}")

        tags = [
            TagActivity(str(i), "RidersDeal", at(lo), at(hi))
            for i, (lo, hi) in enumerate(taken)
        ]
        free = proposed_tags.free_ranges(at("14:00:00"), at("15:00:00"), tags)
        assert free == [(at(lo), at(hi)) for lo, hi in expected]


class TestAllowOverlap:
    """PROPOSED_ALLOW_OVERLAP=true, with the default clearance band."""

    # Inside the RidersDeal user tag (13:00-14:48).
    INSIDE = {  # noqa: RUF012
        "start": "2026-11-23T14:00:00+01:00",
        "end": "2026-11-23T14:15:00+01:00",
    }

    @pytest.fixture
    def overlapping(self, env, fake, monkeypatch):
        monkeypatch.setenv("PROPOSED_ALLOW_OVERLAP", "true")
        monkeypatch.setenv("PROPOSED_MAX_AGE_DAYS", "3650")
        monkeypatch.delenv("PROPOSED_CLEARANCE_MINUTES")
        return make_app(fake).test_client()

    def test_explicit_false_keeps_overlap_off(self, env, fake, monkeypatch):
        monkeypatch.setenv("PROPOSED_ALLOW_OVERLAP", "false")
        http = make_app(fake).test_client()
        assert propose(http, client="Sarto", **self.INSIDE).status_code == 409
        assert creates(fake) == []

    def test_overlap_with_other_client_leaves_it_unchanged(self, overlapping, fake):
        before = fake.snapshot()
        created = propose(overlapping, client="Sarto", **self.INSIDE)
        assert created.status_code == 201, created.json
        assert created.json["start"] == self.INSIDE["start"]
        assert created.json["end"] == self.INSIDE["end"]
        new_id = int(created.json["activityId"])
        assert {k: v for k, v in fake.snapshot().items() if k != new_id} == before
        deleted = overlapping.delete(f"/api/proposed-tags/{new_id}", headers=PROPOSE)
        assert deleted.status_code == 200
        assert fake.snapshot() == before

    def test_clearance_band_does_not_apply(self, overlapping):
        assert propose(overlapping).status_code == 201

    def test_cut_to_the_second_between_same_client_tags(self, overlapping, fake):
        fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:48:27")
        fake.add("RidersDeal", "2026-11-23T15:10:13", "2026-11-23T15:30:00")
        # Only inside the read window of the uncut range: no change to report.
        fake.add("Intern", "2026-11-23T02:35:00", "2026-11-23T02:45:00")
        before = fake.snapshot()
        wanted = {
            "start": "2026-11-23T14:40:00+01:00",
            "end": "2026-11-23T15:20:00+01:00",
        }
        dry = propose(overlapping, key="dry", dry_run=True, **wanted)
        assert dry.status_code == 200
        assert creates(fake) == []
        response = propose(overlapping, **wanted)
        assert response.status_code == 201, response.json
        for body in (dry.json, response.json):
            assert body["start"] == "2026-11-23T14:48:27+01:00"
            assert body["end"] == "2026-11-23T15:10:13+01:00"
        assert creates(fake)[0][3:] == ("2026-11-23T14:48:27+00:00", 21 * 60 + 46)
        new_id = int(response.json["activityId"])
        assert {k: v for k, v in fake.snapshot().items() if k != new_id} == before
        path = overlapping.application.extensions[
            "proposed_tags"
        ].settings.audit_db_path
        with sqlite3.connect(path) as db:
            query = "SELECT COUNT(*) FROM audit WHERE action = 'far_change'"
            assert db.execute(query).fetchone() == (0,)

        replay = propose(overlapping, **wanted)
        assert replay.status_code == 201
        assert replay.headers["Idempotent-Replayed"] == "true"
        assert replay.json["activityId"] == response.json["activityId"]
        other = propose(overlapping, **{**wanted, "end": "2026-11-23T15:21:00+01:00"})
        assert other.json["error"] == "idempotency_conflict"
        assert len(creates(fake)) == 1

    @pytest.mark.parametrize("end", ["14:15:00", "14:48:00", "14:49:00"])
    def test_no_free_minute_is_refused(self, overlapping, fake, end):
        fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:48:01")
        response = propose(
            overlapping,
            start="2026-11-23T14:00:00+01:00",
            end=f"2026-11-23T{end}+01:00",
        )
        assert response.status_code == 409
        assert response.json["error"] == "overlap"
        assert response.json["free"] == []
        assert response.json["conflicts"][0]["tag"] == "RidersDeal, :billable"
        assert creates(fake) == []

    def test_quota_counts_only_the_cut_range(self, overlapping):
        # 110 minutes requested, 32 left after the user tag; the quota is 60.
        response = propose(
            overlapping,
            start="2026-11-23T13:30:00+01:00",
            end="2026-11-23T15:20:00+01:00",
        )
        assert response.status_code == 201, response.json
        assert response.json["start"] == "2026-11-23T14:48:00+01:00"

    def test_split_range_lists_free_parts(self, overlapping, fake):
        fake.add("RidersDeal", "2026-11-23T15:05:10", "2026-11-23T15:05:20")
        response = propose(
            overlapping,
            start="2026-11-23T14:48:00+01:00",
            end="2026-11-23T15:20:00+01:00",
        )
        assert response.status_code == 409
        assert response.json["free"] == [
            {
                "start": "2026-11-23T14:48:00+01:00",
                "end": "2026-11-23T15:05:10+01:00",
            },
            {
                "start": "2026-11-23T15:05:20+01:00",
                "end": "2026-11-23T15:20:00+01:00",
            },
        ]
        assert creates(fake) == []
        # A request reaching into the short tag is cut at its edges.
        first = propose(
            overlapping,
            key="k2",
            start="2026-11-23T14:48:00+01:00",
            end="2026-11-23T15:06:00+01:00",
        )
        assert first.json["end"] == "2026-11-23T15:05:10+01:00"
        second = propose(
            overlapping,
            key="k3",
            start="2026-11-23T15:05:00+01:00",
            end="2026-11-23T15:20:00+01:00",
        )
        assert second.json["start"] == "2026-11-23T15:05:20+01:00"

    @pytest.mark.parametrize(
        ("name", "status"),
        [
            ("RidersDeal-proposed", 409),
            ("RidersDeal, :billable", 409),  # promoted
            ("RidersDeal-proposed, :billable", 409),
            ("RidersDeal2, :billable", 201),
            ("Sarto-proposed", 201),
        ],
    )
    def test_same_time_is_not_proposed_twice(self, overlapping, fake, name, status):
        first = propose(overlapping)
        assert first.status_code == 201
        fake.activities[int(first.json["activityId"])]["name"] = name
        for dry_run in (True, False):
            again = propose(overlapping, key=f"k2{dry_run}", dry_run=dry_run)
            assert again.status_code == (200 if dry_run and status == 201 else status)

    @pytest.mark.parametrize("kind", ["trim", "split", "cover", "identical"])
    def test_changed_user_tag_locks_writes(self, overlapping, fake, kind):
        times = ("2026-11-23T14:05:03", "2026-11-23T14:06:04")
        if kind == "identical":
            times = ("2026-11-23T14:00:00", "2026-11-23T14:15:00")
        inner = fake.add("Intern", *times)
        outer = fake.activities[fake.user_tag]

        def misbehave(upstream, _new_id):
            if kind in {"cover", "identical"}:
                del upstream.activities[inner]
                return
            if kind == "split":
                upstream.add(
                    outer["name"], "2026-11-23T14:15:00", outer["end"].isoformat()
                )
            outer["end"] = wall("2026-11-23T14:00:00")

        fake.on_create = misbehave
        response = propose(overlapping, client="Sarto", **self.INSIDE)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        health = overlapping.get("/health?deep=true").json
        assert health["writes"] == {"enabled": False, "reason": "operator_lock"}

    def test_misplaced_summer_write_locks_after_first_damage(self, overlapping, fake):
        """A server reading +00:00 as UTC stores 2 h later in summer, outside
        the integrity window around the requested range."""
        fake.server_utc = True
        fake.trim_overlaps = True
        tags = [
            fake.add("Intern", f"2026-07-0{d}T11:45:07", f"2026-07-0{d}T13:00:09")
            for d in (6, 7)
        ]
        before = fake.snapshot()
        results = [
            propose(
                overlapping,
                key=f"k{d}",
                start=f"2026-07-0{d}T10:00:00+02:00",
                end=f"2026-07-0{d}T10:15:00+02:00",
            ).json["error"]
            for d in (6, 7)
        ]
        assert results == ["rollback_failed", "writes_disabled"]
        assert fake.snapshot()[tags[0]] != before[tags[0]]
        assert fake.snapshot()[tags[1]] == before[tags[1]]


class TestClearance:
    """Findings 5 and 12: the clearance band (default 120 min)."""

    @pytest.fixture
    def banded(self, env, fake, monkeypatch):
        monkeypatch.delenv("PROPOSED_CLEARANCE_MINUTES")
        return make_app(fake).test_client()

    def test_default_band_refuses_neighbour_within_two_hours(self, banded, fake):
        response = propose(banded)  # starts where the user tag ends
        assert response.status_code == 409
        assert response.json["error"] == "overlap"
        assert "120-minute clearance band" in response.json["detail"]
        assert creates(fake) == []

    def test_touching_band_edge_is_allowed(self, banded):
        response = propose(
            banded,
            start="2026-11-23T16:48:00+01:00",
            end="2026-11-23T17:00:00+01:00",
        )
        assert response.status_code == 201

    def test_band_contains_a_utc_server_misplacement(self, banded, fake):
        """A server reading +00:00 as UTC stores 1 h later and trims overlaps;
        the band keeps the misplaced write away from user tags."""
        fake.server_utc = True
        fake.trim_overlaps = True
        users = fake.snapshot()
        response = propose(
            banded,
            start="2026-11-23T17:00:00+01:00",
            end="2026-11-23T17:15:00+01:00",
        )
        assert response.status_code == 502
        assert response.json["error"] == "integrity_rollback"
        assert fake.snapshot() == users
        assert propose(banded, key="k2", **LATER).json["error"] == "overlap"

    def test_without_band_a_utc_server_damages_user_tags(self, client, fake):
        fake.server_utc = True
        fake.trim_overlaps = True
        response = propose(
            client,
            start="2026-11-23T12:30:00+01:00",
            end="2026-11-23T12:45:00+01:00",
        )
        assert response.json["error"] == "rollback_failed"

    @pytest.mark.parametrize(("minutes", "status"), [("120", 400), ("0", 201)])
    def test_band_across_dst_change_is_refused(
        self, env, fake, monkeypatch, minutes, status
    ):
        monkeypatch.setenv("PROPOSED_CLEARANCE_MINUTES", minutes)
        application = make_app(fake)
        application.extensions["proposed_tags"].now = lambda: datetime(
            2026, 10, 26, 12, 0, tzinfo=TZ
        )
        response = propose(
            application.test_client(),
            start="2026-10-25T03:30:00+01:00",
            end="2026-10-25T03:45:00+01:00",
        )
        assert response.status_code == status
        if status == 400:
            assert response.json["error"] == "invalid_range"
            assert "DST" in response.json["detail"]


class TestFindings:
    def test_replay_after_delete_conflicts(self, client, fake):
        activity_id = propose(client).json["activityId"]
        assert (
            client.delete(
                f"/api/proposed-tags/{activity_id}", headers=PROPOSE
            ).status_code
            == 200
        )
        response = propose(client)
        assert response.status_code == 409
        assert response.json["error"] == "idempotency_conflict"
        assert "deleted" in response.json["detail"]
        assert len(creates(fake)) == 1
        assert propose(client, key="k-new").status_code == 201

    def test_write_limit_is_shared(self, client):
        posts = [propose(client, key=None).status_code for _ in range(5)]
        deletes = [
            client.delete("/api/proposed-tags/999", headers=PROPOSE).status_code
            for _ in range(5)
        ]
        assert 429 not in posts + deletes
        assert client.delete("/api/proposed-tags/999", headers=PROPOSE).status_code == (
            429
        )
        assert propose(client).status_code == 429

    def test_dry_run_allowed_with_kill_switch_off(self, env, fake, monkeypatch):
        monkeypatch.setenv("WRITE_ENABLED", "false")
        http = make_app(fake).test_client()
        response = propose(http, dry_run=True)
        assert response.status_code == 200, response.json
        assert propose(http).json["error"] == "writes_disabled"
        assert creates(fake) == []

    @pytest.mark.parametrize(
        "variant", ["operator_lock", "misconfigured", "upstream", "read_key"]
    )
    def test_dry_run_blocked_by_anything_else(self, env, fake, monkeypatch, variant):
        monkeypatch.setenv("WRITE_ENABLED", "false")
        headers = PROPOSE
        if variant == "misconfigured":
            monkeypatch.setenv("PROPOSED_CLIENTS", "")
        if variant == "upstream":
            fake.tags = ["Sarto"]
        if variant == "read_key":
            headers = READ
        application = make_app(fake)
        if variant == "operator_lock":
            lock_flag(application).write_text("{}")
        response = propose(application.test_client(), headers=headers, dry_run=True)
        assert response.status_code == 403
        expected = "role_forbidden" if variant == "read_key" else "writes_disabled"
        assert response.json["error"] == expected

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            ("2026-11-23T14:48:00.500+01:00", "2026-11-23T15:03:00+01:00"),
            ("2026-11-23T14:48:00+01:00:00.500000", "2026-11-23T15:03:00+01:00"),
            ("2026-11-23T14:48:00+01:00", "2026-11-23T15:03:00.000001+01:00"),
        ],
    )
    def test_fractions_of_a_second_are_refused(self, client, fake, start, end):
        response = propose(client, start=start, end=end)
        assert response.status_code == 400
        assert response.json["error"] == "invalid_range"
        assert "whole seconds" in response.json["detail"]
        assert creates(fake) == []

    @pytest.mark.parametrize(
        "name",
        ["PROPOSED_MAX_MINUTES", "PROPOSED_CLEARANCE_MINUTES", "DAY_BOUNDARY_HOUR"],
    )
    def test_bad_numeric_env_var_disables_writes_only(
        self, env, fake, monkeypatch, name
    ):
        monkeypatch.setenv(name, "abc")
        application = make_app(fake)  # must not crash: the read API stays up
        http = application.test_client()
        response = propose(http)
        assert response.status_code == 403
        assert f"{name} must be an integer" in response.json["detail"]
        assert http.get("/health?deep=true").json["writes"]["reason"] == (
            "misconfigured"
        )
        fake.get_timelines = lambda **_: {"timelines": []}
        assert http.get("/api/timelines", headers=READ).status_code == 200

    def test_failed_upstream_check_is_cached(self, app, client, fake, monkeypatch):
        calls = []
        original = fake.get_timelines

        def counting(**kw):
            calls.append(1)
            return original(**kw)

        fake.get_timelines = counting
        fake.tags = ["Sarto"]
        for _ in range(3):
            client.get("/health?deep=true")
        assert len(calls) == 1
        monkeypatch.setattr(proposed_tags, "UPSTREAM_RETRY_SECONDS", 0.0)
        fake.tags = ["RidersDeal", "Sarto"]
        assert client.get("/health?deep=true").json["writes"]["enabled"] is True
        assert len(calls) == 2

    def test_seconds_are_accepted(self, client, fake):
        fake.activities[fake.user_tag]["end"] = wall("2026-11-23T14:48:27")
        refused = propose(client, start="2026-11-23T14:48:26+01:00")
        assert refused.json["error"] == "overlap"
        response = propose(
            client,
            key="k2",
            start="2026-11-23T14:48:27+01:00",
            end="2026-11-23T15:03:09+01:00",
        )
        assert response.status_code == 201, response.json
        assert response.json["start"] == "2026-11-23T14:48:27+01:00"
        assert response.json["end"] == "2026-11-23T15:03:09+01:00"
        assert creates(fake)[0][3:] == ("2026-11-23T14:48:27+00:00", 14 * 60 + 42)

    @pytest.mark.parametrize(
        ("end", "status"), [("14:48:59", 400), ("14:49:00", 201), ("15:48:01", 409)]
    )
    def test_limits_apply_to_the_second(self, client, end, status):
        response = propose(client, end=f"2026-11-23T{end}+01:00")
        assert response.status_code == status
        if status == 409:
            assert response.json["error"] == "day_quota"

    def test_empty_source_is_treated_as_absent(self, client):
        assert propose(client, source="").status_code == 201

    def test_list_without_audit_directory_is_503(
        self, env, fake, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "missing" / "a.sqlite"))
        response = (
            make_app(fake)
            .test_client()
            .get(
                "/api/proposed-tags?fromTime=2026-11-23T00:00:00%2B01:00"
                "&toTime=2026-11-24T00:00:00%2B01:00",
                headers=READ,
            )
        )
        assert response.status_code == 503
        assert response.json["error"] == "audit_unavailable"

    def test_old_audit_schema_is_migrated(self, app, client):
        path = app.extensions["proposed_tags"].settings.audit_db_path
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT"
            " NULL, key_role TEXT NOT NULL, idempotency_key TEXT, action TEXT NOT"
            " NULL, request TEXT NOT NULL, activity_id TEXT, name TEXT, start_wall"
            " TEXT, end_wall TEXT, result TEXT NOT NULL, upstream_status INTEGER,"
            " response TEXT)"
        )
        conn.commit()
        conn.close()
        assert propose(client).status_code == 201


class FakeServer:
    """httpx transport in front of FakeUpstream, so the real ManicTimeClient
    (_request, auth, JSON handling) runs on the write path."""

    BASE = "http://mt.test"

    def __init__(self, upstream: FakeUpstream) -> None:
        self.upstream = upstream
        self.requests: list[tuple[str, str, dict | None]] = []
        self.valid_token = "tok-1"
        self.token_bodies: list[object] = []  # queued token responses
        self.create_body: bytes | None = None  # override the create response
        self.expire_at_post = False  # the token expires right before a POST

    def handle(self, request: httpx.Request) -> httpx.Response:
        is_json = "json" in request.headers.get("Content-Type", "")
        body = json.loads(request.content) if request.content and is_json else None
        self.requests.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/api":
            return httpx.Response(
                200,
                json={"links": [{"rel": "manictime/token", "href": f"{self.BASE}/t"}]},
            )
        if path == "/t":
            return self.token()
        if self.expire_at_post and request.method == "POST":
            self.expire_at_post = False
            self.valid_token = "tok-2"
        if request.headers.get("Authorization") != f"Bearer {self.valid_token}":
            return httpx.Response(401)
        try:
            return self.route(request, path, body)
        except ManicTimeAPIError as e:
            return httpx.Response(e.status_code, text=e.detail)

    def token(self) -> httpx.Response:
        if self.token_bodies:
            return httpx.Response(200, json=self.token_bodies.pop(0))
        return httpx.Response(200, json={"token": self.valid_token})

    def route(self, request: httpx.Request, path: str, body) -> httpx.Response:
        if request.method == "GET":
            return self.read(request, path)
        return self.write(request, path, body)

    def read(self, request: httpx.Request, path: str) -> httpx.Response:
        up = self.upstream
        if path == "/api/timelines":
            return httpx.Response(200, json=up.get_timelines())
        if path == "/api/tagcombinationlist":
            return httpx.Response(200, json=up.get_tag_combinations(get_all=True))
        if path == f"/api/timelines/{TAGS_KEY}/activities":
            params = request.url.params
            return httpx.Response(
                200,
                json=up.get_activities(TAGS_KEY, params["fromTime"], params["toTime"]),
            )
        return httpx.Response(404)

    def write(self, request: httpx.Request, path: str, body) -> httpx.Response:
        up = self.upstream
        activities = f"/api/timelines/{TAGS_KEY}/activities"
        if request.content:
            content_type = request.headers["Content-Type"]
            assert content_type == "application/vnd.manictime.v3+json"
        if request.method == "POST" and path == activities:
            values = body["values"]
            result = up.create_activity(
                TAGS_KEY,
                values["name"],
                values["timeInterval"]["start"],
                values["timeInterval"]["duration"],
                expected_last_change_id=body.get("expectedLastChangeId"),
            )
            if self.create_body is not None:
                return httpx.Response(200, content=self.create_body)
            return httpx.Response(200, json=result)
        if request.method == "DELETE" and path.startswith(activities + "/"):
            up.delete_activity(
                TAGS_KEY,
                path.rsplit("/", 1)[1],
                # Rollback deletes are sent without a body.
                expected_last_change_id=(body or {}).get("expectedLastChangeId"),
            )
            return httpx.Response(200, json={"lastChangeId": up.last_change_id})
        return httpx.Response(404)


class TestRealClient:
    """End-to-end through ManicTimeClient._request with an httpx transport."""

    @pytest.fixture
    def server(self, fake):
        return FakeServer(fake)

    @pytest.fixture
    def real(self, app, server):
        mt = ManicTimeClient(FakeServer.BASE, "user", "pass")
        mt._http = httpx.Client(transport=httpx.MockTransport(server.handle))
        app.extensions["mt_client"] = mt
        return app.test_client()

    def test_create_and_delete(self, real, server, fake):
        response = propose(real)
        assert response.status_code == 201, response.json
        activity_id = response.json["activityId"]
        deleted = real.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert deleted.status_code == 200, deleted.json
        _, path, body = next(r for r in server.requests if r[0] == "DELETE")
        assert path.endswith(f"/activities/{activity_id}")
        # The body carries the lastChangeId of the pre-read (one change ago).
        assert body == {"expectedLastChangeId": f"{fake.change - 1},123"}
        assert int(activity_id) not in fake.activities

    def test_non_json_create_response_is_rolled_back(self, real, server, fake):
        server.create_body = b"<html>OK</html>"
        before = fake.snapshot()
        response = propose(real)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_rollback"
        assert fake.snapshot() == before
        server.create_body = None
        assert propose(real, key="k2").status_code == 201

    def test_401_on_post_reauthenticates_once(self, real, server, fake):
        server.expire_at_post = True
        response = propose(real)
        assert response.status_code == 201, response.json
        posts = [r for r in server.requests if r[0] == "POST" and r[1] != "/t"]
        assert len(posts) == 2  # rejected with 401, then accepted
        assert len(creates(fake)) == 1

    def test_bad_token_response_on_reauth_writes_nothing(self, real, server, fake):
        server.expire_at_post = True
        # Initial login works; the re-login after the POST's 401 is malformed.
        server.token_bodies = [{"token": "tok-1"}, {"access_token": "nope"}]
        response = propose(real)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert creates(fake) == []
        assert propose(real, key="k2").status_code == 201


class TestUnknownOutcome:
    """Review round 2: an unknown write outcome must lock writes."""

    def test_worker_abort_during_read_back_leaves_intent_open(self, app, client, fake):
        # gunicorn aborts a timed-out worker with sys.exit() wherever it is.
        original = fake.get_activities
        reads = {"n": 0}

        def aborting_read(*args, **kwargs):
            reads["n"] += 1
            if reads["n"] >= 2:  # 1 = pre-read, 2 = read-back after the write
                raise SystemExit(1)
            return original(*args, **kwargs)

        fake.get_activities = aborting_read
        with pytest.raises(SystemExit):
            propose(client)
        service = app.extensions["proposed_tags"]
        assert service.audit.open_intents()

        fake.get_activities = original
        response = propose(
            client,
            key="k2",
            start="2026-11-24T14:48:00+01:00",
            end="2026-11-24T15:03:00+01:00",
        )
        assert response.status_code == 403
        assert response.json["error"] == "writes_disabled"

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ReadTimeout("slow"),
            httpx.RemoteProtocolError("dropped"),
            ManicTimeAPIError(500, "server error"),
            ManicTimeAPIError(502, "not JSON"),
        ],
    )
    def test_unknown_create_outcome_locks_writes(self, app, client, fake, error):
        original = fake.create_activity
        pending = {}

        def slow_create(*args, **kwargs):
            pending["call"] = (args, kwargs)
            raise error

        fake.create_activity = slow_create
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert "unknown outcome" in response.json["detail"]
        assert app.extensions["proposed_tags"].write_status()[0] is False

        # The server commits late; no further write gets through.
        fake.create_activity = original
        args, kwargs = pending["call"]
        original(*args, **kwargs)
        response = propose(
            client,
            key="k2",
            start="2026-11-24T14:48:00+01:00",
            end="2026-11-24T15:03:00+01:00",
        )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectError("refused"),
            httpx.ConnectTimeout("no route"),
            ManicTimeAPIError(409, "lastChangeId mismatch"),
        ],
    )
    def test_definite_rejection_keeps_writes_enabled(self, app, client, fake, error):
        def rejecting_create(*_args, **_kwargs):
            raise error

        fake.create_activity = rejecting_create
        response = propose(client)
        assert response.status_code == 502
        assert "nothing was changed" in response.json["detail"]
        assert app.extensions["proposed_tags"].write_status()[0] is True


class TestReviewRound2:
    @pytest.fixture
    def no_change_id(self, fake):
        original = fake.get_activities

        def without_change_id(*args, **kw):
            payload = original(*args, **kw)
            payload.pop("lastChangeId")
            return payload

        fake.get_activities = without_change_id

    def test_create_refused_without_last_change_id(self, client, fake, no_change_id):
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert "lastChangeId" in response.json["detail"]
        assert creates(fake) == []

    def test_dry_run_reports_missing_last_change_id(self, client, fake, no_change_id):
        response = propose(client, dry_run=True)
        assert response.status_code == 502
        assert "lastChangeId" in response.json["detail"]

    def test_delete_refused_without_last_change_id(self, client, fake):
        activity_id = propose(client).json["activityId"]
        original = fake.get_activities

        def without_change_id(*args, **kw):
            payload = original(*args, **kw)
            payload.pop("lastChangeId")
            return payload

        fake.get_activities = without_change_id
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 502
        assert "lastChangeId" in response.json["detail"]
        assert int(activity_id) in fake.activities
        assert [c for c in fake.calls if c[0] == "delete"] == []

    def test_activity_id_with_trailing_newline_rejected(self, client, fake):
        activity_id = propose(client).json["activityId"]
        response = client.delete(
            f"/api/proposed-tags/{activity_id}%0A", headers=PROPOSE
        )
        assert response.status_code == 400
        assert response.json["error"] == "invalid_request"
        assert int(activity_id) in fake.activities

    def test_list_without_tags_timeline_is_503(self, env, monkeypatch, fake):
        monkeypatch.delenv("TAGS_TIMELINE_KEY")
        application = create_app()
        application.extensions["mt_client"] = fake
        response = application.test_client().get(
            "/api/proposed-tags",
            query_string={
                "fromTime": "2026-11-23T00:00:00+01:00",
                "toTime": "2026-11-24T00:00:00+01:00",
            },
            headers=READ,
        )
        assert response.status_code == 503
        assert response.json["error"] == "not_configured"


class TestUnverifiedCreate:
    """ManicTime accepts a create, but the read-back does not show it as ours."""

    def test_hidden_new_activity_locks_writes(self, app, client, fake):
        # The new activity exists but is not yet visible to reads.
        hidden: set[int] = set()
        original = fake.get_activities

        def lagging_read(*args, **kw):
            payload = original(*args, **kw)
            payload["entities"] = [
                e for e in payload["entities"] if e["entityId"] not in hidden
            ]
            return payload

        fake.get_activities = lagging_read
        fake.on_create = lambda _upstream, new_id: hidden.add(new_id)
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        assert app.extensions["proposed_tags"].write_status()[1] == "operator_lock"
        # A retry with a new key cannot add a second unverified proposal.
        retry = propose(client, key="k2")
        assert retry.status_code == 403
        assert retry.json["error"] == "writes_disabled"
        assert len(creates(fake)) == 1

    def test_renamed_new_activity_is_rolled_back_by_id(self, app, client, fake):
        def rename(upstream, new_id):
            upstream.activities[new_id]["name"] = "RidersDeal-Proposed"

        fake.on_create = rename
        before = fake.snapshot()
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "integrity_rollback"
        assert fake.snapshot() == before
        assert app.extensions["proposed_tags"].write_status()[0] is True

    def test_renamed_activity_that_survives_rollback_locks(self, app, client, fake):
        def rename(upstream, new_id):
            upstream.activities[new_id]["name"] = "RidersDeal-Proposed"

        fake.on_create = rename
        fake.fail_delete = True
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        assert app.extensions["proposed_tags"].write_status()[1] == "operator_lock"


class TestPromotedBeforeReadBack:
    """The user turns a new proposal into a real tag before it is verified."""

    @staticmethod
    def promote(fake, new_id):
        fake.activities[new_id]["name"] = "RidersDeal, :billable"
        fake.change += 1

    def test_counts_as_created(self, app, client, fake):
        fake.on_create = self.promote
        response = propose(client)
        assert response.status_code == 201
        tag = fake.activities[int(response.json["activityId"])]
        assert tag["name"] == "RidersDeal, :billable"
        assert app.extensions["proposed_tags"].write_status()[0] is True
        # It is a user tag now.
        url = f"/api/proposed-tags/{response.json['activityId']}"
        assert client.delete(url, headers=PROPOSE).status_code == 409

    def test_is_never_rolled_back(self, app, client, fake):
        def promote_and_move(upstream, new_id):
            self.promote(upstream, new_id)
            upstream.activities[new_id]["end"] += timedelta(minutes=5)

        fake.on_create = promote_and_move
        response = propose(client)
        assert response.status_code == 502
        assert response.json["error"] == "rollback_failed"
        assert "RidersDeal, :billable" in {a["name"] for a in fake.activities.values()}
        assert not [c for c in fake.calls if c[0] == "delete"]
        assert app.extensions["proposed_tags"].write_status()[1] == "operator_lock"

    def test_promoted_right_before_the_rollback_delete(self, client, fake):
        fake.shift_create = timedelta(hours=1)  # misplaced, so it is rolled back
        original = fake.delete_activity

        def collides(key, activity_id, **kw):
            fake.delete_activity = original
            self.promote(fake, int(activity_id))
            return original(key, activity_id, **kw)

        fake.delete_activity = collides
        assert propose(client).json["error"] == "rollback_failed"
        assert "RidersDeal, :billable" in {a["name"] for a in fake.activities.values()}

    def test_rollback_survives_a_sync(self, app, client, fake):
        fake.shift_create = timedelta(hours=1)
        original = fake.delete_activity

        def synced(*args, **kw):
            fake.delete_activity = original
            fake.add("Intern", "2026-11-23T20:00:00", "2026-11-23T20:05:00")
            return original(*args, **kw)

        fake.delete_activity = synced
        assert propose(client).json["error"] == "integrity_rollback"
        assert "RidersDeal-proposed" not in {
            a["name"] for a in fake.activities.values()
        }
        assert app.extensions["proposed_tags"].write_status()[0] is True


class TestUserEditsNearby:
    """The user promotes a neighbour while ManicTime handles our write."""

    @staticmethod
    def promote_during(fake, method, neighbour, error=None, gone=None):
        """Change the neighbour right before the next call of ``method``."""
        original = getattr(fake, method)

        def collides(*args, **kw):
            setattr(fake, method, original)
            fake.activities[neighbour]["name"] = "RidersDeal, :billable"
            fake.change += 1
            if error:
                fake.activities.pop(gone, None)
                raise error
            return original(*args, **kw)

        setattr(fake, method, collides)

    @staticmethod
    def neighbour(http):
        return TestCleanup.add_proposal(http, "15:30:00", "15:40:00", key="n")

    @staticmethod
    def locked(http):
        return http.application.extensions["proposed_tags"].write_status()[1] == (
            "operator_lock"
        )

    def test_refused_create_does_not_lock(self, client, fake):
        self.promote_during(fake, "create_activity", self.neighbour(client))
        proposal = item("a", "15:00:00", "15:10:00")
        response = send_batch(client, proposal)
        assert response.json["error"] == "upstream_error"
        assert not self.locked(client)
        assert len(audit_rows(client, "foreign_change")) == 1
        # The same request simply works the next time.
        assert send_batch(client, proposal).status_code == 201

    def test_refused_delete_does_not_lock(self, client, fake):
        old = TestCleanup.add_proposal(client, "15:00:00", "15:10:00")
        self.promote_during(fake, "delete_activity", self.neighbour(client))
        url = f"/api/proposed-tags/{old}"
        response = client.delete(url, headers=PROPOSE)
        assert response.json["error"] == "upstream_error"
        assert old in fake.activities
        assert not self.locked(client)
        assert client.delete(url, headers=PROPOSE).status_code == 200

    @pytest.mark.parametrize("method", ["create_activity", "delete_activity"])
    def test_cleanup_copes(self, client, fake, method):
        TestCleanup.add_proposal(client, "15:00:00", "15:10:00")
        fake.add("RidersDeal", "2026-11-23T15:00:00", "2026-11-23T15:05:00")
        self.promote_during(fake, method, self.neighbour(client))
        first = client.post(TestCleanup.URL, headers=PROPOSE)
        # A refused create is retried at once, a refused delete next time.
        assert first.status_code == (200 if method == "create_activity" else 502)
        assert not self.locked(client)
        again = client.post(TestCleanup.URL, headers=PROPOSE)
        assert again.json["complete"] is True
        assert TestCleanup.proposals(fake) == [
            ("RidersDeal-proposed", "15:05:00", "15:10:00")
        ]

    @pytest.mark.parametrize("method", ["create_activity", "delete_activity"])
    def test_unknown_outcome_still_locks(self, client, fake, method):
        old = TestCleanup.add_proposal(client, "15:00:00", "15:10:00")
        neighbour = self.neighbour(client)
        # The delete did go through, only its answer was lost.
        gone = old if method == "delete_activity" else None
        error = httpx.ReadTimeout("slow")
        self.promote_during(fake, method, neighbour, error, gone)
        if method == "create_activity":
            response = send_batch(client, item("a", "15:10:00", "15:20:00"))
        else:
            response = client.delete(f"/api/proposed-tags/{old}", headers=PROPOSE)
        assert response.status_code == 502
        assert self.locked(client)


def test_new_audit_log_survives_parallel_requests(tmp_path):
    for n in range(20):
        audit = AuditLog(tmp_path / f"{n}.sqlite")
        with ThreadPoolExecutor(8) as pool:
            assert (
                list(pool.map(lambda _, a=audit: a.open_trims(), range(8))) == [[]] * 8
            )


class TestReviewRound3:
    """Pre-production review: unknown entity types and unknown delete outcomes."""

    @pytest.mark.parametrize("entity_type", ["Activity", "tag", None])
    def test_unknown_entity_type_fails_closed(self, client, fake, entity_type):
        original = fake.get_activities

        def read(*args, **kwargs):
            payload = original(*args, **kwargs)
            entity = fake.entity(fake.user_tag)
            if entity_type is None:
                del entity["entityType"]
            else:
                entity["entityType"] = entity_type
            payload["entities"] = [
                e for e in payload["entities"] if e.get("entityId") != fake.user_tag
            ] + [entity]
            return payload

        fake.get_activities = read
        response = propose(client, start="2026-11-23T14:00:00+01:00")
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert creates(fake) == []

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ReadTimeout("slow"),
            httpx.RemoteProtocolError("dropped"),
            ManicTimeAPIError(500, "server error"),
        ],
    )
    def test_unknown_delete_outcome_locks_writes(self, app, client, fake, error):
        activity_id = propose(client).json["activityId"]
        original = fake.delete_activity
        pending = {}

        def slow_delete(*args, **kwargs):
            pending["call"] = (args, kwargs)
            raise error

        fake.delete_activity = slow_delete
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 502
        assert response.json["error"] == "upstream_error"
        assert "unknown outcome" in response.json["detail"]
        service = app.extensions["proposed_tags"]
        assert service.write_status()[1] == "operator_lock"
        assert not service.audit.open_intents()

        # The server commits late; no further write gets through.
        fake.delete_activity = original
        args, kwargs = pending["call"]
        original(*args, **kwargs)
        assert int(activity_id) not in fake.activities
        retry = propose(client, key="k2", **LATER)
        assert retry.status_code == 403
        assert retry.json["error"] == "writes_disabled"

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectError("refused"),
            ManicTimeAPIError(409, "lastChangeId mismatch"),
        ],
    )
    def test_definite_delete_rejection_keeps_writes_enabled(
        self, app, client, fake, error
    ):
        activity_id = propose(client).json["activityId"]

        def rejecting_delete(*_args, **_kwargs):
            raise error

        fake.delete_activity = rejecting_delete
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 502
        assert response.json["detail"] == "ManicTime did not delete the proposal"
        assert app.extensions["proposed_tags"].write_status()[0] is True
        assert int(activity_id) in fake.activities


class TestReviewRound4:
    """Production-readiness review: findings 4-8 and the compose gap."""

    @pytest.mark.parametrize(
        ("end", "ok"),
        [("2026-11-30T10:00:00+01:00", True), ("2026-11-30T10:01:00+01:00", False)],
    )
    def test_proposal_must_end_min_age_ago(self, client, fake, end, ok):
        # NOW is 12:00; the default minimum age is 120 minutes.
        response = propose(client, start="2026-11-30T09:50:00+01:00", end=end)
        if ok:
            assert response.status_code == 201, response.json
        else:
            assert response.status_code == 400
            assert response.json["error"] == "invalid_range"
            assert "120 minutes" in response.json["detail"]
            assert creates(fake) == []

    def test_min_age_is_configurable(self, env, fake, monkeypatch):
        monkeypatch.setenv("PROPOSED_MIN_AGE_MINUTES", "0")
        http = make_app(fake).test_client()
        response = propose(
            http, start="2026-11-30T11:50:00+01:00", end="2026-11-30T12:00:00+01:00"
        )
        assert response.status_code == 201, response.json

    @pytest.mark.parametrize("value", ["-1", "1441"])
    def test_min_age_out_of_range_disables_writes(self, env, fake, monkeypatch, value):
        monkeypatch.setenv("PROPOSED_MIN_AGE_MINUTES", value)
        http = make_app(fake).test_client()
        assert propose(http).json["error"] == "writes_disabled"
        health = http.get("/health?deep=true")
        assert health.json["writes"]["reason"] == "misconfigured"

    def test_accepted_delete_that_did_not_happen_locks(self, app, client, fake):
        activity_id = propose(client).json["activityId"]

        def ignored_delete(*_args, **_kwargs):
            return {"entities": []}  # 2xx, but nothing was deleted (yet)

        fake.delete_activity = ignored_delete
        response = client.delete(f"/api/proposed-tags/{activity_id}", headers=PROPOSE)
        assert response.status_code == 502
        assert "accepted the delete" in response.json["detail"]
        service = app.extensions["proposed_tags"]
        assert service.write_status()[1] == "operator_lock"
        assert "accepted" in json.loads(lock_flag(app).read_text())["reason"]

    def test_far_change_is_audited(self, app, client, fake, caplog):
        far = fake.add("Intern", "2026-11-23T20:00:00", "2026-11-23T21:00:00")

        def sync(upstream, _new_id):
            upstream.activities[far]["end"] = wall("2026-11-23T21:30")

        fake.on_create = sync
        assert propose(client).status_code == 201
        conn = sqlite3.connect(app.extensions["proposed_tags"].settings.audit_db_path)
        rows = conn.execute(
            "SELECT key_role, request FROM audit WHERE action = 'far_change'"
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0][0] == "system"
        assert json.loads(rows[0][1])["changed"][0]["activityId"] == str(far)
        assert any(
            r.levelname == "WARNING" and "outside the integrity window" in r.message
            for r in caplog.records
        )

    def test_health_reports_interrupted_write(self, app, client, fake):
        from app.audit import ACTION_INTENT, NewEntry

        service = app.extensions["proposed_tags"]
        assert client.get("/health?deep=true").json["writes"]["enabled"] is True
        service.audit.append(
            NewEntry(
                key_role="propose",
                action=ACTION_INTENT,
                request={"op": "create"},
                result="pending",
            )
        )
        health = client.get("/health?deep=true")
        assert health.json["writes"] == {"enabled": False, "reason": "operator_lock"}
        # Health only reports; the next write attempt persists the lock.
        assert not lock_flag(app).exists()
        assert propose(client).json["error"] == "writes_disabled"
        assert "interrupted" in json.loads(lock_flag(app).read_text())["reason"]
        assert creates(fake) == []

    def test_open_intent_of_running_write_is_not_reported(self, app, fake):
        from app.audit import ACTION_INTENT, NewEntry

        service = app.extensions["proposed_tags"]
        service.audit.append(
            NewEntry(
                key_role="propose",
                action=ACTION_INTENT,
                request={"op": "create"},
                result="pending",
            )
        )
        with app.app_context(), service._thread_lock:
            # A write holds the lock: its intent is legitimately open.
            assert service.write_status() == (True, None, None)

    @pytest.mark.parametrize("headers", [{}, READ, {"X-API-Key": "wrong"}])
    def test_rejected_keys_do_not_use_write_budget(self, client, fake, headers):
        for _ in range(15):
            assert propose(client, headers=headers).status_code in {401, 403}
        assert propose(client).status_code == 201

    def test_empty_flag_setting_uses_default(self, env, fake, monkeypatch, tmp_path):
        monkeypatch.setenv("WRITES_DISABLED_FLAG", "")
        application = make_app(fake)
        assert lock_flag(application) == tmp_path / "writes-disabled.json"
        assert propose(application.test_client()).status_code == 201
