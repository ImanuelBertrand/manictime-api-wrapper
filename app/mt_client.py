import json
import logging
import re
import time
from http import HTTPStatus

import httpx

MT_ACCEPT_HEADER = "application/vnd.manictime.v3+json"
# Per-exchange timeout cap for calls made under an operation deadline (the
# proposed-tags write path). Each exchange's timeout is additionally capped at
# the time left until the deadline, so a whole operation never outlives it.
DEADLINE_CALL_TIMEOUT = 10.0
# Timeline keys and activity ids become URL path segments of write calls.
_PATH_SEGMENT = re.compile(r"[\w-]{1,128}")
_ENCODED_BODY_HEADERS = frozenset(
    {"content-encoding", "content-length", "transfer-encoding"}
)

_logger = logging.getLogger(__name__)


class ManicTimeAPIError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        # True when the request this error belongs to was certainly not applied
        # by ManicTime (it failed before sending, or only after a 401).
        self.not_applied = False
        super().__init__(f"ManicTime API error {status_code}: {detail}")


class ManicTimeClient:
    def __init__(self, server_url: str, username: str, password: str) -> None:
        self._server_url = server_url.rstrip("/")
        self._username = username
        self._password = password
        self._token: str | None = None
        self._token_endpoint: str | None = None
        self._http = httpx.Client(timeout=30.0)

    def check_health(self) -> bool:
        try:
            self._request("/api/timelines")
        except (ManicTimeAPIError, httpx.HTTPError) as e:
            _logger.warning("ManicTime health check failed: %s", e)
            return False
        return True

    def get_timelines(self, *, deadline: float | None = None) -> dict:
        return self._request("/api/timelines", deadline=deadline)

    def get_activities(
        self,
        timeline_key: str,
        from_time: str,
        to_time: str,
        *,
        deadline: float | None = None,
    ) -> dict:
        return self._request(
            f"/api/timelines/{timeline_key}/activities",
            params={"fromTime": from_time, "toTime": to_time},
            deadline=deadline,
        )

    def get_tag_combinations(
        self, *, get_all: bool = False, deadline: float | None = None
    ) -> dict:
        params = {"getAll": "true"} if get_all else None
        return self._request(
            "/api/tagcombinationlist", params=params, deadline=deadline
        )

    def get_screenshots(self) -> dict:
        return self._request("/api/screenshots")

    # Write calls (Timeline API, "Create activity" / "Delete activity"). Only
    # app.proposed_tags uses these, and only against the configured Tags
    # timeline. The ManicTime account needs the "Content editor" permission.
    # expected_last_change_id makes ManicTime reject the write if the timeline
    # changed since it was read (optimistic concurrency). deadline is a
    # time.monotonic() value; see DEADLINE_CALL_TIMEOUT.

    def create_activity(  # noqa: PLR0913
        self,
        timeline_key: str,
        name: str,
        start: str,
        duration_seconds: int,
        *,
        expected_last_change_id: str | None = None,
        deadline: float | None = None,
    ) -> dict:
        _check_path_segments(timeline_key)
        body: dict = {
            "values": {
                "name": name,
                "timeInterval": {"start": start, "duration": duration_seconds},
            }
        }
        if expected_last_change_id is not None:
            body["expectedLastChangeId"] = expected_last_change_id
        return self._request(
            f"/api/timelines/{timeline_key}/activities",
            method="POST",
            json_body=body,
            deadline=deadline,
        )

    def delete_activity(
        self,
        timeline_key: str,
        activity_id: str,
        *,
        expected_last_change_id: str | None = None,
        deadline: float | None = None,
    ) -> dict:
        _check_path_segments(timeline_key, activity_id)
        body = (
            {"expectedLastChangeId": expected_last_change_id}
            if expected_last_change_id is not None
            else None
        )
        return self._request(
            f"/api/timelines/{timeline_key}/activities/{activity_id}",
            method="DELETE",
            json_body=body,
            deadline=deadline,
        )

    def _request(
        self,
        path: str,
        *,
        params: dict | None = None,
        method: str = "GET",
        json_body: dict | None = None,
        deadline: float | None = None,
    ) -> dict:
        if self._token is None:
            self._authenticate_unsent(deadline)

        response = self._send(
            path, params=params, method=method, json_body=json_body, deadline=deadline
        )

        if response.status_code == HTTPStatus.UNAUTHORIZED:
            # A 401 means the request was not applied; so far nothing was.
            self._authenticate_unsent(deadline)
            response = self._send(
                path,
                params=params,
                method=method,
                json_body=json_body,
                deadline=deadline,
            )

        if not response.is_success:
            raise ManicTimeAPIError(response.status_code, response.text)

        if method != "GET" and not response.content:
            return {}
        try:
            return response.json()
        except ValueError as e:  # includes json.JSONDecodeError
            msg = "ManicTime returned a response that is not JSON"
            raise ManicTimeAPIError(HTTPStatus.BAD_GATEWAY, msg) from e

    def _authenticate_unsent(self, deadline: float | None) -> None:
        """Authenticate while the current request has not been applied."""
        try:
            self._authenticate(deadline)
        except ManicTimeAPIError as e:
            e.not_applied = True
            raise

    @staticmethod
    def _timeout_kwargs(deadline: float | None) -> dict:
        """No override without a deadline; else the cap or the time left."""
        if deadline is None:
            return {}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            msg = "operation deadline exceeded before the request was sent"
            raise httpx.TimeoutException(msg)
        return {"timeout": httpx.Timeout(min(DEADLINE_CALL_TIMEOUT, remaining))}

    def _send(
        self,
        path: str,
        *,
        params: dict | None = None,
        method: str = "GET",
        json_body: dict | None = None,
        deadline: float | None = None,
    ) -> httpx.Response:
        _logger.info("Sending %s request to %s%s", method, self._server_url, path)
        headers = {
            "Accept": MT_ACCEPT_HEADER,
            "Authorization": f"Bearer {self._token}",
        }
        timeout = self._timeout_kwargs(deadline)
        if json_body is not None:
            headers["Content-Type"] = MT_ACCEPT_HEADER
        content = json.dumps(json_body) if json_body is not None else None
        url = f"{self._server_url}{path}"
        if deadline is not None:
            request = self._http.build_request(
                method, url, params=params, headers=headers, content=content, **timeout
            )
            return self._send_with_deadline(request, deadline)
        if method == "GET":
            return self._http.get(url, params=params, headers=headers)
        return self._http.request(
            method, url, params=params, headers=headers, content=content
        )

    def _send_with_deadline(
        self, request: httpx.Request, deadline: float
    ) -> httpx.Response:
        """Send, and stop reading the body once the deadline has passed.

        httpx timeouts apply per phase and per read, so a server that keeps
        sending a byte at a time would never time out. The body is streamed and
        the deadline checked after every chunk; a request then overruns the
        deadline by at most one read timeout (DEADLINE_CALL_TIMEOUT).
        """
        response = self._http.send(request, stream=True)
        try:
            chunks = []
            for chunk in response.iter_bytes():
                chunks.append(chunk)
                if time.monotonic() > deadline:
                    msg = "operation deadline exceeded while reading the response"
                    raise httpx.ReadTimeout(msg, request=request)
        finally:
            response.close()
        # The chunks are already decoded: drop the headers describing the
        # encoded body.
        headers = [
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower() not in _ENCODED_BODY_HEADERS
        ]
        return httpx.Response(
            response.status_code,
            headers=headers,
            content=b"".join(chunks),
            request=request,
        )

    def _authenticate(self, deadline: float | None = None) -> None:
        if self._token_endpoint is None:
            self._discover_token_endpoint(deadline)

        token_endpoint = self._token_endpoint
        if token_endpoint is None:
            msg = "Token endpoint not discovered"
            raise ManicTimeAPIError(0, msg)

        _logger.info("Authenticating with %s", token_endpoint)
        response = self._http.post(
            token_endpoint,
            data={
                "grant_type": "password",
                "username": self._username,
                "password": self._password,
            },
            headers={
                "Accept": MT_ACCEPT_HEADER,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            **self._timeout_kwargs(deadline),
        )

        if not response.is_success:
            raise ManicTimeAPIError(response.status_code, "Authentication failed")

        try:
            token = response.json()["token"]
        except (ValueError, KeyError, TypeError) as e:
            msg = "Unexpected authentication response"
            raise ManicTimeAPIError(HTTPStatus.BAD_GATEWAY, msg) from e
        if not isinstance(token, str) or not token:
            msg = "Unexpected authentication response"
            raise ManicTimeAPIError(HTTPStatus.BAD_GATEWAY, msg)
        self._token = token

    def _discover_token_endpoint(self, deadline: float | None = None) -> None:
        url = f"{self._server_url}/api"
        _logger.info("Discovering token endpoint from %s", url)
        response = self._http.get(
            url, headers={"Accept": MT_ACCEPT_HEADER}, **self._timeout_kwargs(deadline)
        )

        if response.status_code not in (HTTPStatus.OK, HTTPStatus.UNAUTHORIZED):
            _logger.error(
                "Failed to discover API endpoints (status %d): %s",
                response.status_code,
                response.text,
            )
            raise ManicTimeAPIError(502, "Failed to discover API endpoints")

        try:
            body = response.json()
        except Exception as e:
            _logger.exception(
                "Failed to parse discovery response (status %d): %s",
                response.status_code,
                response.text,
            )
            raise ManicTimeAPIError(502, "Failed to discover API endpoints") from e

        links = body.get("links") if isinstance(body, dict) else None
        for link in links if isinstance(links, list) else []:
            if not isinstance(link, dict):
                continue
            href = link.get("href")
            if link.get("rel") == "manictime/token" and isinstance(href, str):
                self._token_endpoint = href
                _logger.info("Discovered token endpoint: %s", self._token_endpoint)
                return

        _logger.error(
            "Token endpoint not found in discovery response (status %d): %s",
            response.status_code,
            response.text,
        )
        raise ManicTimeAPIError(502, "Token endpoint not found in API response")


def _check_path_segments(*segments: str) -> None:
    """Refuse a write whose URL would not address exactly one known resource."""
    for segment in segments:
        if not isinstance(segment, str) or not _PATH_SEGMENT.fullmatch(segment):
            error = ManicTimeAPIError(
                HTTPStatus.BAD_REQUEST, f"invalid path segment {segment!r}"
            )
            error.not_applied = True
            raise error
