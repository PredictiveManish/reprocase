"""Identifier generation.

Identifiers are prefixed and short enough to read in a log line or a URL, and
carry no ordering guarantee. Ordering is expressed by ``seq`` (observation
order) and by ``parent_span_id`` (causal order), never by the id.
"""

from __future__ import annotations

import uuid

RUN_PREFIX = "run_"
SPAN_PREFIX = "sp_"
EVENT_PREFIX = "ev_"
ARTIFACT_PREFIX = "art_"


def _hex(n: int = 12) -> str:
    return uuid.uuid4().hex[:n]


def new_run_id() -> str:
    return RUN_PREFIX + _hex(16)


def new_span_id() -> str:
    return SPAN_PREFIX + _hex(12)


def new_event_id() -> str:
    return EVENT_PREFIX + _hex(12)


def new_artifact_id() -> str:
    return ARTIFACT_PREFIX + _hex(12)
