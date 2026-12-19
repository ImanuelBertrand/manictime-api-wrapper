import json
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.mt_client import DEADLINE_CALL_TIMEOUT, ManicTimeAPIError, ManicTimeClient

HOME_RESPONSE = {
    "links": [
        {"rel": "self", "href": "http://mt.example/api/"},
        {"rel": "manictime/token", "href": "http://mt.example/api/token"},
        {"rel": "manictime/timelines", "href": "http://mt.example/api/timelines"},
    ]
}

TOKEN_RESPONSE = {"token": "test-access-token"}


def make_response(status_code=200, json_data=None, text=""):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.is_success = 200 <= status_code < 300
    resp.json.return_value = json_data or {}
    resp.text = text
    return resp


@pytest.fixture
def client():
    with patch.object(httpx.Client, "__init__", return_value=None):
        c = ManicTimeClient("http://mt.example", "user", "pass")
        c._http = MagicMock(spec=httpx.Client)
    return c


def setup_auth(client):
    """Configure mock to handle discovery + token flow."""
    client._http.get.return_value = make_response(json_data=HOME_RESPONSE)
    client._http.post.return_value = make_response(json_data=TOKEN_RESPONSE)


class TestDiscoverTokenEndpoint:
    def test_parses_token_url_from_links(self, client):
        client._http.get.return_value = make_response(json_data=HOME_RESPONSE)
        client._discover_token_endpoint()
        assert client._token_endpoint == "http://mt.example/api/token"

    def test_raises_when_token_link_missing(self, client):
        client._http.get.return_value = make_response(
            json_data={"links": [{"rel": "self", "href": "/api"}]}
        )
        with pytest.raises(ManicTimeAPIError, match="Token endpoint not found"):
            client._discover_token_endpoint()

    def test_raises_on_non_success(self, client):
        client._http.get.return_value = make_response(status_code=500, text="error")
        with pytest.raises(ManicTimeAPIError, match="Failed to discover"):
            client._discover_token_endpoint()


class TestAuthenticate:
    def test_posts_credentials_and_stores_token(self, client):
        client._token_endpoint = "http://mt.example/api/token"
        client._http.post.return_value = make_response(json_data=TOKEN_RESPONSE)

        client._authenticate()

        assert client._token == "test-access-token"
        client._http.post.assert_called_once_with(
            "http://mt.example/api/token",
            data={
                "grant_type": "password",
                "username": "user",
                "password": "pass",
            },
            headers={
                "Accept": "application/vnd.manictime.v3+json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )

    def test_discovers_endpoint_if_not_set(self, client):
        client._http.get.return_value = make_response(json_data=HOME_RESPONSE)
        client._http.post.return_value = make_response(json_data=TOKEN_RESPONSE)

        client._authenticate()

        assert client._token_endpoint == "http://mt.example/api/token"
        assert client._token == "test-access-token"

    def test_raises_on_auth_failure(self, client):
        client._token_endpoint = "http://mt.example/api/token"
        client._http.post.return_value = make_response(status_code=401, text="bad")

        with pytest.raises(ManicTimeAPIError, match="Authentication failed"):
            client._authenticate()


class TestRequest:
    def test_get_timelines(self, client):
        setup_auth(client)
        timelines_data = {"timelines": [{"key": "t1"}]}

        # First call: discovery GET, then auth POST, then actual GET
        client._http.get.side_effect = [
            make_response(json_data=HOME_RESPONSE),  # discovery
            make_response(json_data=timelines_data),  # actual request
        ]
        client._http.post.return_value = make_response(json_data=TOKEN_RESPONSE)

        result = client.get_timelines()
        assert result == timelines_data

    def test_get_activities_passes_params(self, client):
        client._token = "existing-token"
        activities_data = {"entities": []}
        client._http.get.return_value = make_response(json_data=activities_data)

        result = client.get_activities("key1", "2026-03-01", "2026-03-31")

        assert result == activities_data
        call_kwargs = client._http.get.call_args
        assert call_kwargs.kwargs["params"] == {
            "fromTime": "2026-03-01",
            "toTime": "2026-03-31",
        }

    def test_retries_on_401(self, client):
        client._token = "expired-token"
        client._token_endpoint = "http://mt.example/api/token"

        client._http.get.side_effect = [
            make_response(status_code=401),  # first attempt
            make_response(json_data={"ok": True}),  # retry after re-auth
        ]
        client._http.post.return_value = make_response(json_data=TOKEN_RESPONSE)

        result = client._request("/api/test")
        assert result == {"ok": True}
        assert client._token == "test-access-token"

    def test_raises_on_non_success(self, client):
        client._token = "valid-token"
        client._http.get.return_value = make_response(status_code=404, text="Not Found")

        with pytest.raises(ManicTimeAPIError) as exc_info:
            client._request("/api/missing")
        assert exc_info.value.status_code == 404

    def test_get_tag_combinations_with_get_all(self, client):
        client._token = "valid-token"
        client._http.get.return_value = make_response(json_data={"tagCombinations": []})

        client.get_tag_combinations(get_all=True)

        call_kwargs = client._http.get.call_args
        assert call_kwargs.kwargs["params"] == {"getAll": "true"}

    def test_get_tag_combinations_default(self, client):
        client._token = "valid-token"
        client._http.get.return_value = make_response(json_data={"tagCombinations": []})

        client.get_tag_combinations()

        call_kwargs = client._http.get.call_args
        assert call_kwargs.kwargs["params"] is None


class TestWrites:
    def test_create_activity_posts_v3_body(self, client):
        client._token = "valid-token"
        client._http.request.return_value = make_response(
            json_data={"entities": [{"entityType": "activity", "entityId": 49}]}
        )
        client._http.request.return_value.content = b"{}"

        result = client.create_activity(
            "tl1",
            "RidersDeal-proposed",
            "2026-11-23T14:48:00+00:00",
            900,
            expected_last_change_id="53,1",
        )

        assert result["entities"][0]["entityId"] == 49
        args, kwargs = client._http.request.call_args
        assert args == ("POST", "http://mt.example/api/timelines/tl1/activities")
        assert kwargs["headers"]["Content-Type"] == "application/vnd.manictime.v3+json"
        assert json.loads(kwargs["content"]) == {
            "expectedLastChangeId": "53,1",
            "values": {
                "name": "RidersDeal-proposed",
                "timeInterval": {"start": "2026-11-23T14:48:00+00:00", "duration": 900},
            },
        }

    def test_delete_activity(self, client):
        client._token = "valid-token"
        client._http.request.return_value = make_response(json_data={})
        client._http.request.return_value.content = b""

        client.delete_activity("tl1", "49", expected_last_change_id="54,2")

        args, kwargs = client._http.request.call_args
        assert args == ("DELETE", "http://mt.example/api/timelines/tl1/activities/49")
        assert json.loads(kwargs["content"]) == {"expectedLastChangeId": "54,2"}

    @pytest.mark.parametrize(
        ("timeline_key", "activity_id"),
        [
            ("tl1", ".."),
            ("tl1", "49/../50"),
            ("tl1", "49\n"),
            ("../x", "49"),
            ("tl1", ""),
        ],
    )
    def test_delete_refuses_unsafe_path_segments(
        self, client, timeline_key, activity_id
    ):
        client._token = "valid-token"
        with pytest.raises(ManicTimeAPIError) as excinfo:
            client.delete_activity(timeline_key, activity_id)
        assert excinfo.value.not_applied
        client._http.request.assert_not_called()

    def test_create_refuses_unsafe_timeline_key(self, client):
        client._token = "valid-token"
        with pytest.raises(ManicTimeAPIError) as excinfo:
            client.create_activity("tl1/../x", "A-proposed", "2026-11-23T14:48:00", 60)
        assert excinfo.value.not_applied
        client._http.request.assert_not_called()

    def test_write_error_raises(self, client):
        client._token = "valid-token"
        client._http.request.return_value = make_response(status_code=409, text="x")
        with pytest.raises(ManicTimeAPIError):
            client.delete_activity("tl1", "49")


class TestRobustness:
    def test_non_json_success_body_raises_api_error(self, client):
        client._token = "valid-token"
        resp = make_response(text="<html>OK</html>")
        resp.content = b"<html>OK</html>"
        resp.json.side_effect = json.JSONDecodeError("x", "<html>", 0)
        client._http.request.return_value = resp
        with pytest.raises(ManicTimeAPIError) as exc:
            client.create_activity("tl1", "X-proposed", "2026-11-23T14:48:00", 60)
        assert exc.value.status_code == 502

    @pytest.mark.parametrize("body", [{"access_token": "x"}, {"token": ""}, ["x"]])
    def test_unexpected_token_response_raises_api_error(self, client, body):
        client._token_endpoint = "http://mt.example/api/token"
        client._http.post.return_value = make_response(json_data=body)
        if isinstance(body, list):
            client._http.post.return_value.json.return_value = body
        with pytest.raises(ManicTimeAPIError, match="Unexpected authentication"):
            client._authenticate()

    def test_malformed_discovery_links_raise_api_error(self, client):
        client._http.get.return_value = make_response(
            json_data={"links": ["x", {"rel": "manictime/token"}]}
        )
        with pytest.raises(ManicTimeAPIError, match="Token endpoint not found"):
            client._discover_token_endpoint()


class TestDeadline:
    def test_no_deadline_keeps_client_default(self):
        assert ManicTimeClient._timeout_kwargs(None) == {}

    def test_timeout_capped_by_time_left(self):
        kwargs = ManicTimeClient._timeout_kwargs(time.monotonic() + 2)
        assert 0 < kwargs["timeout"].read <= 2

    def test_timeout_capped_per_exchange(self):
        kwargs = ManicTimeClient._timeout_kwargs(time.monotonic() + 600)
        assert kwargs["timeout"].read == DEADLINE_CALL_TIMEOUT

    def test_expired_deadline_sends_nothing(self, client):
        client._token = "valid-token"
        with pytest.raises(httpx.TimeoutException):
            client.get_timelines(deadline=time.monotonic() - 1)
        client._http.get.assert_not_called()

    def test_deadline_passed_to_every_exchange(self):
        seen = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request.extensions["timeout"])
            return httpx.Response(200)

        mt = ManicTimeClient("http://mt.test", "user", "pass")
        mt._token = "valid-token"
        mt._http = httpx.Client(transport=httpx.MockTransport(handle))
        assert mt.delete_activity("tl1", "49", deadline=time.monotonic() + 30) == {}
        assert seen == [dict.fromkeys(("connect", "read", "write", "pool"), 10.0)]
        assert DEADLINE_CALL_TIMEOUT == 10.0

    def test_trickling_response_stops_at_deadline(self):
        class Trickle(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(100):
                    time.sleep(0.05)
                    yield b" "

        def handle(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=Trickle())

        mt = ManicTimeClient("http://mt.test", "user", "pass")
        mt._token = "valid-token"
        mt._http = httpx.Client(transport=httpx.MockTransport(handle))
        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            mt.get_timelines(deadline=started + 0.3)
        assert time.monotonic() - started < 1.0

    def test_deadline_response_is_decoded(self):
        def handle(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"timelines": [{"key": "t1"}]})

        mt = ManicTimeClient("http://mt.test", "user", "pass")
        mt._token = "valid-token"
        mt._http = httpx.Client(transport=httpx.MockTransport(handle))
        result = mt.get_timelines(deadline=time.monotonic() + 30)
        assert result == {"timelines": [{"key": "t1"}]}
