"""Tests for the alert CSV export and bulk dismiss behavior (EXPERIMENT-56).

Focus: ``GET /api/alerts/export.csv`` reuses the ``list_alerts`` filter parsing
(``type``, ``watch_id``, ``since``, ``until``, ``include_dismissed``), returns a
CSV attachment with a fixed header and one row per matching alert in ascending
``created_at`` order, and answers ``400 {"errors": [...]}`` for bad filters.
"""

from __future__ import annotations
