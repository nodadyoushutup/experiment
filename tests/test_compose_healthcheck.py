"""``compose.yaml``'s healthcheck must probe the real ``/api/health`` route.

Jira EXPERIMENT-120. EXPERIMENT-63 added a dedicated liveness route,
``GET /api/health`` (``app/__init__.py``, runs ``SELECT 1``; ``200`` /
``503``), but the compose healthcheck kept probing the dashboard at ``/`` and
its comment claimed no health route existed. A container with a broken or
unwritable ``/data`` volume still renders ``/``, so that probe reported healthy
while the database was unusable.

The compose file is parsed with a small regex, not pyyaml: pyyaml is not a
pinned dependency (``requirements.txt``) and the probe lives inside a
``CMD-SHELL`` string. The guard fails if the probe target drifts away from
``/api/health`` and, via the ``app`` fixture, proves the target is a route the
application actually registers.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "compose.yaml"

#: The ``urlopen('...')`` call the healthcheck command hands to urllib.
_URLOPEN = re.compile(r"urlopen\(\s*['\"](?P<url>[^'\"]+)['\"]")
#: ``http://127.0.0.1:<port>`` prefix, the port being either a literal or the
#: compose-escaped ``$${BIDWATCH_PORT:-8080}`` shell expansion. No other host
#: form is accepted, so a malformed probe fails loudly instead of yielding "/".
_HOST = re.compile(
    r"^http://127\.0\.0\.1:(?:\d+|\$\$\{BIDWATCH_PORT:-\d+\})(?P<path>/.*)$"
)


def healthcheck_probe_path(text: str) -> str:
    """Path the compose healthcheck probes, read out of the raw YAML text.

    ``text`` is the whole ``compose.yaml`` (or a bare ``CMD-SHELL`` command
    string, as in the drift test): the probe URL is located inside the
    ``urllib.request`` ``urlopen('...')`` call, and the
    ``http://127.0.0.1:<port>`` host prefix — literal port or
    ``$${BIDWATCH_PORT:-8080}`` — is stripped, leaving the requested path.
    """
    match = _URLOPEN.search(text)
    assert match, "compose.yaml healthcheck has no urlopen('...') probe URL"
    url = match.group("url")
    host = _HOST.match(url)
    assert host, f"compose.yaml healthcheck probes an unexpected URL: {url!r}"
    return host.group("path")


def test_compose_probe_targets_api_health():
    """The probe hits the SELECT-1 health route, not the dashboard."""
    text = COMPOSE.read_text(encoding="utf-8")
    assert healthcheck_probe_path(text) == "/api/health"
    # The port expansion must stay escaped for the container shell (compose's
    # own .env interpolation must not consume it).
    assert "$${BIDWATCH_PORT:-8080}/api/health" in text


def test_compose_probe_target_is_a_registered_route(app, client):
    """The probe target is a route the real app registers and answers 200 on."""
    path = healthcheck_probe_path(COMPOSE.read_text(encoding="utf-8"))
    registered = {rule.rule for rule in app.url_map.iter_rules()}
    assert path in registered, f"{path} is not registered in app.url_map: {sorted(registered)}"
    assert client.get(path).status_code == 200


def test_detects_dashboard_probe_drift():
    """The regression is pinned: a "/" probe (the pre-EXPERIMENT-120 target)
    must read back as "/" through the same extractor, not be silently ignored."""
    stale_command = (
        "python -c \"import urllib.request as u; "
        "u.urlopen('http://127.0.0.1:$${BIDWATCH_PORT:-8080}/', timeout=5)\""
    )
    assert healthcheck_probe_path(stale_command) == "/"
