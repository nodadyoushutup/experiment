"""Deterministic tests for the DESIGN.md v1 webhook alert-delivery contract.

Every network call is faked: a recording transport replaces the production HTTP
client, so the suite stays offline (see ``tests/conftest.py``).

Covered contract:

- no outbound request at all when ``BIDWATCH_ALERT_WEBHOOK_URL`` is unset;
- the POSTed JSON body has exactly the five watch-alert keys
  (``watch_id``, ``title``, ``current_price``, ``threshold``, ``timestamp``)
  with numeric prices and an ISO-8601 UTC timestamp, sent with the configured
  timeout;
- a ``5xx`` response is retried exactly once (two attempts max);
- a non-``5xx`` failure and a network error each make one attempt, never raise,
  and still record the alert in the local outbox;
- ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` that is empty/unset/unparseable falls back
  to ``5`` without raising.
"""

from __future__ import annotations

import json

import pytest

from app.alerts import (
    DEFAULT_WEBHOOK_TIMEOUT,
    MAX_WEBHOOK_ATTEMPTS,
    AlertDeliverer,
    RecordingTransport,
    make_transport,
)

