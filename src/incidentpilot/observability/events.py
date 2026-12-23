"""Structured run events (tool decisions, results, board updates, stop reasons) with redaction.

Events are the audit trail shown in the UI and stored with each run. They hold externally meaningful summaries —
never hidden model reasoning — and every payload passes through ``redact`` before it is stored or logged.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|authorization|x-api-key|password|secret|token)\b(\s*[:=]\s*)(\S+)"),
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
)


def redact_text(text: str) -> str:
    text = _SECRET_PATTERNS[0].sub("[REDACTED_KEY]", text)
    text = _SECRET_PATTERNS[1].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    return _SECRET_PATTERNS[2].sub("[REDACTED_EMAIL]", text)


def redact(value: Any) -> Any:
    """Recursively redact credentials and e-mail addresses in strings inside dicts/lists."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if re.search(r"(?i)api[_-]?key|secret|password|token", str(k)) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value


EventSink = Callable[[str, dict[str, Any]], None]


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
