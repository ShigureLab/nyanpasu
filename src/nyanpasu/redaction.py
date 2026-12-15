from __future__ import annotations

import re
from typing import Any

SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b"
    r"|\b(?:AIza[A-Za-z0-9_-]{35}|ya29\.[A-Za-z0-9._~-]{20,})"
    r"|(?i:Bearer\s+)[A-Za-z0-9._~+/-]{12,}"
)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return SECRET.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    return value
