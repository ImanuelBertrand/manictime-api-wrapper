import pytest

from app import create_app

API_HEADERS = {"X-API-Key": "test-api-key"}


def test_rate_limit_returns_429(app, mock_mt_client):
    mock_mt_client.get_timelines.return_value = {"timelines": []}
    test_client = app.test_client()

    for _ in range(60):
        response = test_client.get("/api/timelines", headers=API_HEADERS)
        assert response.status_code == 200

    response = test_client.get("/api/timelines", headers=API_HEADERS)
    assert response.status_code == 429


def test_rate_limit_setting(monkeypatch, mock_mt_client):
    monkeypatch.setenv("REQUESTS_PER_MINUTE", "70")
    application = create_app()
    application.extensions["mt_client"] = mock_mt_client
    mock_mt_client.get_timelines.return_value = {"timelines": []}
    mock_mt_client.get_screenshots.return_value = {}
    test_client = application.test_client()

    statuses = [
        test_client.get("/api/timelines", headers=API_HEADERS).status_code
        for _ in range(71)
    ]
    assert statuses == [200] * 70 + [429]
    # Every endpoint has its own budget.
    response = test_client.get("/api/screenshots", headers=API_HEADERS)
    assert response.status_code == 200


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_invalid_rate_limit_stops_startup(monkeypatch, value):
    monkeypatch.setenv("REQUESTS_PER_MINUTE", value)
    with pytest.raises(ValueError, match=r"REQUESTS_PER_MINUTE|invalid literal"):
        create_app()
