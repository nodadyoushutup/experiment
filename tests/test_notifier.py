"""Tests for app.notifier.send_alert_webhook.

Covers payload shape, skip-when-unset/blank, and swallowed transport failures.
"""

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

from app.notifier import send_alert_webhook


@pytest.fixture(autouse=True)
def _propagate_app_logs(monkeypatch):
    """Let ``app.*`` records reach the root logger so ``caplog`` sees them.

    ``create_app`` sets ``propagate = False`` on the ``app`` logger each time a
    test builds an application, so this must be re-applied per test (not once
    at import time) and is undone afterwards via ``monkeypatch``.
    """
    monkeypatch.setattr(logging.getLogger("app"), "propagate", True)
    monkeypatch.setattr(logging.getLogger("app.notifier"), "disabled", False)


class _FakeAlert:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _patch_urlopen(monkeypatch, response=None, error=None):
    """Replace urllib.request.urlopen, capturing the Request it receives."""
    captured = {}

    def fake_urlopen(request, *args, **kwargs):
        captured["request"] = request
        captured["args"] = args
        captured["kwargs"] = kwargs
        if error is not None:
            raise error
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return captured


def _explode(*args, **kwargs):
    raise AssertionError("urlopen must not be called when no URL is configured")


def _http_error(status=500):
    return urllib.error.HTTPError(
        "https://hooks.example.test/bidwatch", status, "boom", {}, None
    )


# ---------------------------------------------------------------------------
# Payload shape and return value
# ---------------------------------------------------------------------------


def test_payload_shape_and_post_request(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/bidwatch")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))
    alert = _FakeAlert(
        id=42,
        watch_id=7,
        type="price_below",
        price=123.45,
        created="2024-01-02T03:04:05+00:00",
    )

    assert send_alert_webhook(alert) is True

    request = captured["request"]
    assert request.method == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert request.full_url == "https://hooks.example.test/bidwatch"
    assert json.loads(request.data.decode("utf-8")) == {
        "id": 42,
        "watch_id": 7,
        "type": "price_below",
        "price": 123.45,
        "created": "2024-01-02T03:04:05+00:00",
    }


def test_payload_falls_back_to_current_price(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/bidwatch")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    assert send_alert_webhook(_FakeAlert(id=1, current_price=9.99)) is True

    body = json.loads(captured["request"].data.decode("utf-8"))
    assert body == {
        "id": 1,
        "watch_id": None,
        "type": None,
        "price": 9.99,
        "created": None,
    }


@pytest.mark.parametrize("status", [200, 201, 204])
def test_2xx_status_returns_true(monkeypatch, status):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/bidwatch")
    _patch_urlopen(monkeypatch, response=_FakeResponse(status=status))

    assert send_alert_webhook(_FakeAlert(id=1)) is True


@pytest.mark.parametrize("status", [301, 400, 500])
def test_non_2xx_status_returns_false(monkeypatch, status):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/bidwatch")
    _patch_urlopen(monkeypatch, response=_FakeResponse(status=status))

    assert send_alert_webhook(_FakeAlert(id=1)) is False


# ---------------------------------------------------------------------------
# Skip when no URL is configured
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "   "])
def test_skip_when_url_unset(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    else:
        monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", value)
    monkeypatch.setattr(urllib.request, "urlopen", _explode)

    assert send_alert_webhook(_FakeAlert(id=1)) is False


def test_explicit_url_takes_precedence_over_env(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://env.example.test/hook")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    assert (
        send_alert_webhook(_FakeAlert(id=1), url="https://explicit.example.test/hook")
        is True
    )
    assert captured["request"].full_url == "https://explicit.example.test/hook"


def test_explicit_url_used_when_env_unset(monkeypatch):
    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    assert (
        send_alert_webhook(_FakeAlert(id=1), url="https://explicit.example.test/hook")
        is True
    )
    assert captured["request"].full_url == "https://explicit.example.test/hook"


# ---------------------------------------------------------------------------
# Documented name vs. legacy alias
# ---------------------------------------------------------------------------


def test_documented_env_name_delivers(monkeypatch):
    """``BIDWATCH_ALERT_WEBHOOK_URL`` alone is enough to deliver."""
    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    monkeypatch.setenv(
        "BIDWATCH_ALERT_WEBHOOK_URL", "https://hooks.example.test/documented"
    )
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    assert send_alert_webhook(_FakeAlert(id=1)) is True

    assert (
        captured["request"].full_url == "https://hooks.example.test/documented"
    )


def test_documented_env_name_wins_over_legacy(monkeypatch):
    monkeypatch.setenv(
        "BIDWATCH_ALERT_WEBHOOK_URL", "https://hooks.example.test/documented"
    )
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/legacy")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    assert send_alert_webhook(_FakeAlert(id=1)) is True

    assert (
        captured["request"].full_url == "https://hooks.example.test/documented"
    )


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_documented_env_name_falls_back_to_legacy(monkeypatch, value):
    monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_URL", value)
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/legacy")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    assert send_alert_webhook(_FakeAlert(id=1)) is True

    assert captured["request"].full_url == "https://hooks.example.test/legacy"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_skip_when_documented_and_legacy_unset_or_blank(monkeypatch, value):
    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    if value is None:
        monkeypatch.delenv("BIDWATCH_ALERT_WEBHOOK_URL", raising=False)
    else:
        monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_URL", value)
    monkeypatch.setattr(urllib.request, "urlopen", _explode)

    assert send_alert_webhook(_FakeAlert(id=1)) is False


# ---------------------------------------------------------------------------
# Swallowed failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        _http_error(500),
        urllib.error.URLError("connection refused"),
        TimeoutError("timed out"),
    ],
    ids=["http-error", "url-error", "timeout"],
)
def test_transport_failures_are_swallowed(monkeypatch, error):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/bidwatch")
    _patch_urlopen(monkeypatch, error=error)

    assert send_alert_webhook(_FakeAlert(id=1)) is False


def test_non_2xx_logs_warning(monkeypatch, caplog):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.example.test/bidwatch")
    _patch_urlopen(monkeypatch, response=_FakeResponse(status=503))

    with caplog.at_level(logging.WARNING, logger="app.notifier"):
        assert send_alert_webhook(_FakeAlert(id=1)) is False

    assert any(record.levelno == logging.WARNING for record in caplog.records)
    assert "503" in caplog.text


# ---- payload shape -------------------------------------------------


def test_payload_shape(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse(200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")

    alert = _FakeAlert(
        id=7,
        watch_id=3,
        type="price_drop",
        price=19.99,
        created_at="2024-01-02T03:04:05+00:00",
    )
    assert send_alert_webhook(alert) is True

    request = captured["request"]
    assert request.get_method() == "POST"
    assert request.full_url == "https://example.test/hook"
    assert request.get_header("Content-type") == "application/json"
    assert captured["timeout"] == 5.0

    body = json.loads(request.data.decode("utf-8"))
    assert body == {
        "id": 7,
        "watch_id": 3,
        "type": "price_drop",
        "price": 19.99,
        "created": "2024-01-02T03:04:05+00:00",
    }


def test_current_price_fallback_and_null_fields(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse(200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    alert = _FakeAlert(current_price=5, created="2024-05-06T00:00:00Z")
    assert send_alert_webhook(alert, url="https://example.test/hook") is True
    assert captured["body"]["price"] == 5
    assert captured["body"]["id"] is None
    assert captured["body"]["watch_id"] is None
    assert captured["body"]["type"] is None


# ---- skip when unset -----------------------------------------------


def test_skip_when_unset(monkeypatch):
    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append(args)
        raise AssertionError("no request expected")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    alert = _FakeAlert(id=1, watch_id=1, type="price_drop", price=1)

    assert send_alert_webhook(alert) is False
    assert calls == []

    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "   ")
    assert send_alert_webhook(alert) is False
    assert calls == []


# ---- swallowed failures --------------------------------------------


def test_non_2xx_returns_false(monkeypatch, caplog):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _FakeResponse(500)
    )
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    with caplog.at_level("WARNING"):
        assert send_alert_webhook(_FakeAlert(id=1, watch_id=1)) is False
    assert any("500" in r.getMessage() for r in caplog.records)


def test_connection_error_is_swallowed(monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    with caplog.at_level("WARNING"):
        assert send_alert_webhook(_FakeAlert(id=1, watch_id=1)) is False
    assert caplog.records


def test_timeout_is_swallowed(monkeypatch):
    def boom(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    assert send_alert_webhook(_FakeAlert(id=1, watch_id=1)) is False


def test_unserializable_alert_is_swallowed(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _FakeResponse(200)
    )
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")

    class _Weird:
        def __getattr__(self, name):
            raise RuntimeError("boom")

    assert send_alert_webhook(_Weird()) is False


def _make_alert(**overrides):
    fields = dict(
        id=1,
        watch_id=2,
        type="price",
        price=9.99,
        created_at=datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )
    fields.update(overrides)
    return _FakeAlert(**fields)


def test_send_alert_webhook_posts_json_payload(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")

    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    created = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    alert = _FakeAlert(id=1, watch_id=2, type="price", price=9.99, created_at=created)

    result = send_alert_webhook(alert)

    assert result is True

    request = captured["request"]
    assert request.get_method() == "POST"

    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers.get("content-type") == "application/json"

    assert json.loads(request.data) == {
        "id": 1,
        "watch_id": 2,
        "type": "price",
        "price": 9.99,
        "created": created.isoformat(),
    }


@pytest.mark.parametrize("value", [None, "", "   "])
def test_send_alert_webhook_skips_when_url_unset(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    else:
        monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", value)

    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("urlopen must not be called when no URL is configured")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = send_alert_webhook(_make_alert())

    assert result is False
    assert calls == []


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("connection refused"),
        urllib.error.HTTPError(
            "https://example.test/hook", 500, "Server Error", {}, None
        ),
    ],
)
def test_send_alert_webhook_swallows_failures(monkeypatch, error):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")

    def fake_urlopen(request, timeout=None):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = send_alert_webhook(_make_alert())

    assert not result


def _install_urlopen(monkeypatch, *, response=None, error=None):
    """Patch urllib.request.urlopen and record each call."""
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request, timeout))
        if error is not None:
            raise error
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


def test_payload_shape(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    calls = _install_urlopen(monkeypatch, response=_FakeResponse(200))
    alert = _FakeAlert(
        id=7,
        watch_id=3,
        type="price_above",
        price=123.45,
        created_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
    )

    assert send_alert_webhook(alert) is True

    assert len(calls) == 1
    request, timeout = calls[0]
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert request.full_url == "https://example.test/hook"
    assert timeout == 5.0
    payload = json.loads(request.data.decode("utf-8"))
    assert payload == {
        "id": 7,
        "watch_id": 3,
        "type": "price_above",
        "price": 123.45,
        "created": "2024-01-01T12:00:00+00:00",
    }


def test_price_falls_back_to_current_price(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    calls = _install_urlopen(monkeypatch, response=_FakeResponse(200))
    alert = _FakeAlert(id=1, watch_id=2, type="price_below", current_price=9.5)

    assert send_alert_webhook(alert) is True

    payload = json.loads(calls[0][0].data.decode("utf-8"))
    assert payload["price"] == 9.5


def test_explicit_url_takes_precedence(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://env.test/hook")
    calls = _install_urlopen(monkeypatch, response=_FakeResponse(200))

    assert send_alert_webhook(_FakeAlert(id=1), url="https://arg.test/hook") is True

    assert calls[0][0].full_url == "https://arg.test/hook"


def test_skip_when_unset(monkeypatch):
    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    calls = _install_urlopen(monkeypatch, response=_FakeResponse(200))

    assert send_alert_webhook(_FakeAlert(id=1)) is False
    assert calls == []


def test_skip_when_blank(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "   ")
    calls = _install_urlopen(monkeypatch, response=_FakeResponse(200))

    assert send_alert_webhook(_FakeAlert(id=1)) is False
    assert calls == []


def test_swallowed_connection_failure(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    _install_urlopen(monkeypatch, error=urllib.error.URLError("connection refused"))

    assert send_alert_webhook(_FakeAlert(id=1)) is False


def test_swallowed_http_error(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    error = urllib.error.HTTPError(
        "https://example.test/hook", 503, "Service Unavailable", {}, None
    )
    _install_urlopen(monkeypatch, error=error)

    assert send_alert_webhook(_FakeAlert(id=1)) is False


def test_non_2xx_returns_false(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    _install_urlopen(monkeypatch, response=_FakeResponse(500))

    assert send_alert_webhook(_FakeAlert(id=1)) is False


@pytest.fixture
def alert():
    return _FakeAlert(id=7, watch_id=3, type="price_below", price=12.5,
                      created="2024-01-02T03:04:05Z")


def test_payload_shape(monkeypatch, alert):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "http://example.test/hook")
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse(200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert send_alert_webhook(alert) is True
    req = captured["request"]
    assert req.get_method() == "POST"
    assert req.full_url == "http://example.test/hook"
    assert req.headers.get("Content-type") == "application/json"
    payload = json.loads(req.data.decode("utf-8"))
    assert set(payload) == {"id", "watch_id", "type", "price", "created"}
    assert payload["id"] == 7
    assert payload["watch_id"] == 3
    assert payload["type"] == "price_below"
    assert payload["price"] == 12.5
    assert payload["created"] == "2024-01-02T03:04:05Z"


def test_price_falls_back_to_current_price(monkeypatch):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "http://example.test/hook")
    seen = {}
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: (seen.update(payload=json.loads(req.data)), _FakeResponse(200))[1])
    assert send_alert_webhook(_FakeAlert(id=1, watch_id=2, type="t", current_price=9.99)) is True
    assert seen["payload"]["price"] == 9.99


@pytest.mark.parametrize("value", [None, "", "   "])
def test_skips_when_unset_or_blank(monkeypatch, alert, value):
    if value is None:
        monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    else:
        monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", value)

    def boom(*args, **kwargs):
        raise AssertionError("urlopen must not be called")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert send_alert_webhook(alert) is False


def test_explicit_url_takes_precedence(monkeypatch, alert):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "http://env.test/hook")
    seen = {}
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: (seen.update(url=req.full_url), _FakeResponse(200))[1])
    assert send_alert_webhook(alert, url="http://arg.test/hook") is True
    assert seen["url"] == "http://arg.test/hook"


@pytest.mark.parametrize("exc", [
    urllib.error.HTTPError("http://x", 500, "boom", {}, None),
    urllib.error.URLError("no route"),
    TimeoutError("timed out"),
])
def test_failures_are_swallowed(monkeypatch, alert, exc):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "http://example.test/hook")

    def boom(*args, **kwargs):
        raise exc

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert send_alert_webhook(alert) is False


def test_non_2xx_returns_false(monkeypatch, alert):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "http://example.test/hook")
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _FakeResponse(503))
    assert send_alert_webhook(alert) is False


def test_env_url_is_read_at_call_time(monkeypatch):
    """The env var is consulted per call, not cached at import time."""
    calls = _install_urlopen(monkeypatch, response=_FakeResponse(200))
    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)

    assert send_alert_webhook(_FakeAlert(id=1)) is False
    assert calls == []

    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://late.example.test/hook")
    assert send_alert_webhook(_FakeAlert(id=1)) is True
    assert calls[0][0].full_url == "https://late.example.test/hook"


# ---- BIDWATCH_ALERT_WEBHOOK_TIMEOUT ---------------------------------


def test_timeout_env_is_used(monkeypatch):
    """A positive documented timeout is passed through to urlopen."""
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_TIMEOUT", "1.5")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(200))

    assert send_alert_webhook(_FakeAlert(id=1)) is True
    assert captured["kwargs"]["timeout"] == 1.5


@pytest.mark.parametrize("value", ["", "   ", "abc", "0", "-3"])
def test_invalid_timeout_env_falls_back_to_default(monkeypatch, value):
    """Unset/blank/unparseable/non-positive timeouts use the default 5.0."""
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_TIMEOUT", value)
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(200))

    assert send_alert_webhook(_FakeAlert(id=1)) is True
    assert captured["kwargs"]["timeout"] == 5.0


def test_unparseable_timeout_logs_one_warning(monkeypatch, caplog):
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_TIMEOUT", "abc")
    _patch_urlopen(monkeypatch, response=_FakeResponse(200))

    with caplog.at_level(logging.WARNING, logger="app.notifier"):
        assert send_alert_webhook(_FakeAlert(id=1)) is True

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "BIDWATCH_ALERT_WEBHOOK_TIMEOUT" in caplog.text
