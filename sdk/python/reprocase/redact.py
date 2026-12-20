"""Redaction and truncation.

Two separate concerns, deliberately kept apart:

* **Redaction** removes secrets. It is on by default, keyed on field names and
  on a small set of well-known credential shapes (provider API keys, bearer
  headers, JWTs). It is not a general-purpose DLP engine and does not pretend
  to be one.
* **Truncation** bounds record size so that a large tool response cannot blow
  up a trace file. Truncated values are marked, never silently shortened.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

REDACTED = "[REDACTED]"

#: Field names (matched case-insensitively, ignoring ``-``/``_``) whose values
#: are always redacted. Deliberately does not include ``session`` or ``id``:
#: correlation identifiers are needed for debugging.
DEFAULT_SENSITIVE_KEYS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "authorization",
    "auth_header",
    "bearer",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "secret",
    "client_secret",
    "password",
    "passwd",
    "pwd",
    "cookie",
    "private_key",
    "card_number",
    "pan_number",
    "cvv",
    "cvc",
    "ssn",
    "aadhaar",
    "credential",
    "credentials",
    "x_api_key",
)

#: Value-level patterns. Applied to every string that survives key redaction.
DEFAULT_VALUE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{12,}", "[REDACTED:api_key]"),
    (r"\bAKIA[0-9A-Z]{16}\b", "[REDACTED:aws_access_key]"),
    (r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", "[REDACTED:github_token]"),
    (r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}", "[REDACTED:bearer]"),
    (r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}", "[REDACTED:jwt]"),
)

_MAX_STR = 4096
_MAX_ITEMS = 50
_MAX_DEPTH = 6


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


class Redactor:
    """Redacts secrets and bounds the size of recorded values."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        sensitive_keys: Iterable[str] = (),
        value_patterns: Iterable[tuple[str, str]] | None = None,
        max_str_len: int = _MAX_STR,
        max_items: int = _MAX_ITEMS,
        max_depth: int = _MAX_DEPTH,
    ) -> None:
        self.enabled = enabled
        self.max_str_len = max_str_len
        self.max_items = max_items
        self.max_depth = max_depth
        self._sensitive = {_normalize_key(k) for k in DEFAULT_SENSITIVE_KEYS}
        self._sensitive.update(_normalize_key(k) for k in sensitive_keys)
        patterns = DEFAULT_VALUE_PATTERNS if value_patterns is None else tuple(value_patterns)
        self._patterns = [(re.compile(p), repl) for p, repl in patterns]

    # -- public API ---
    def is_sensitive_key(self, key: str) -> bool:
        return _normalize_key(key) in self._sensitive

    def redact(self, value: Any) -> Any:
        """Return a JSON-safe, redacted, size-bounded copy of ``value``."""
        return self._walk(value, 0, None)

    def redact_string(self, value: str) -> str:
        return self._scrub(value)

    # -- internals ----
    def _scrub(self, text: str) -> str:
        if not self.enabled:
            return text
        for pattern, repl in self._patterns:
            text = pattern.sub(repl, text)
        return text

    def _truncate(self, text: str) -> str:
        if len(text) <= self.max_str_len:
            return text
        omitted = len(text) - self.max_str_len
        return f"{text[: self.max_str_len]}…[truncated {omitted} chars]"

    def _walk(self, value: Any, depth: int, key: str | None) -> Any:
        if key is not None and self.enabled and self.is_sensitive_key(key):
            return REDACTED
        if depth > self.max_depth:
            return "[max-depth-exceeded]"

        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            return self._truncate(self._scrub(value))
        if isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
            return {
                "__bytes__": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest()[:16],
                "preview_hex": raw[:32].hex(),
            }
        if isinstance(value, BaseException):
            return {
                "type": type(value).__name__,
                "message": self._truncate(self._scrub(str(value))),
            }
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for i, (k, v) in enumerate(value.items()):
                if i >= self.max_items:
                    out["__truncated_keys__"] = len(value) - self.max_items
                    break
                sk = str(k)
                out[sk] = self._walk(v, depth + 1, sk)
            return out
        if isinstance(value, (list, tuple, set, frozenset)):
            items: Sequence[Any] = list(value)
            walked = [self._walk(v, depth + 1, None) for v in items[: self.max_items]]
            if len(items) > self.max_items:
                walked.append(f"[truncated {len(items) - self.max_items} items]")
            return walked
        if hasattr(value, "model_dump"):
            try:
                return self._walk(value.model_dump(mode="json"), depth + 1, key)
            except Exception:  # pragma: no cover - defensive
                pass
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            try:
                return self._walk(dataclasses.asdict(value), depth + 1, key)
            except Exception:  # pragma: no cover - defensive
                pass
        return self._truncate(self._scrub(repr(value)))


def hash_value(value: Any) -> dict[str, Any]:
    """Placeholder used when ``capture_io=False``: shape and digest, not content."""
    try:
        encoded = json.dumps(value, default=repr, sort_keys=True).encode()
    except Exception:  # pragma: no cover - defensive
        encoded = repr(value).encode()
    return {
        "__withheld__": True,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded),
        "type": type(value).__name__,
    }


DEFAULT_REDACTOR = Redactor()
