"""Small deterministic redaction boundary for verification logs and summaries."""

from __future__ import annotations

import re
from collections.abc import Sequence

REDACTED = "[REDACTED]"
_DEFAULT_PATTERNS = (
    re.compile(r"(?i)\b(password|secret|token|api[_-]?key)\s*([=:])\s*[^\s,;]+"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
)


def redact_text(
    text: str, *, sensitive_values: Sequence[str] = (), extra_patterns: Sequence[str] = ()
) -> str:
    """Redact known secret forms before text reaches any persistent log."""
    res = text
    for val in sorted({v for v in sensitive_values if v}, key=len, reverse=True):
        res = res.replace(val, REDACTED)
    for pat in _DEFAULT_PATTERNS:
        if pat.pattern.startswith("(?i)\\b(password"):
            res = pat.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", res)
        else:
            res = pat.sub(REDACTED, res)
    for raw in extra_patterns:
        try:
            res = re.sub(raw, REDACTED, res)
        except re.error:
            continue
    return res


def redact_command_summary(
    argv: Sequence[str], *, sensitive_values: Sequence[str] = (), extra_patterns: Sequence[str] = ()
) -> str:
    """Keep a command's program and benign argv while removing obvious sensitive values."""
    markers = ("token", "secret", "password", "api_key", "apikey")
    return " ".join(
        REDACTED
        if any(v and v in arg for v in sensitive_values)
        or any(m in arg.casefold() for m in markers)
        else redact_text(arg, sensitive_values=sensitive_values, extra_patterns=extra_patterns)
        for arg in argv
    )
