"""Bounded YAML decoding and shared Markdown section helpers."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Mapping
from copy import deepcopy
from threading import Lock
from types import MappingProxyType
from typing import Any, TypeVar

import yaml

HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_MAX_ENTRIES = 64
_MAX_TEXT_CHARACTERS = 16384
_CACHE: OrderedDict[str, Any] = OrderedDict()
_LOCK = Lock()
_T = TypeVar("_T")


def normalize_newlines(content: str, *, trailing_newline: bool = False) -> str:
    """Normalize CRLF/CR line endings, optionally enforcing a trailing newline."""
    norm = content.replace("\r\n", "\n").replace("\r", "\n")
    return norm if not trailing_newline or norm.endswith("\n") else norm + "\n"


def load_yaml_text(text: str) -> Any:
    """Decode YAML with ``yaml.safe_load``, reusing bounded deep-copied results."""
    if len(text) > _MAX_TEXT_CHARACTERS:
        return yaml.safe_load(text)
    with _LOCK:
        cached = text in _CACHE
        if cached:
            _CACHE.move_to_end(text)
            value = _CACHE[text]
    if not cached:
        value = yaml.safe_load(text)
        with _LOCK:
            _CACHE[text] = value
            _CACHE.move_to_end(text)
            while len(_CACHE) > _MAX_ENTRIES:
                _CACHE.popitem(last=False)
    return deepcopy(value)


def section_bodies(content: str) -> dict[str, str]:
    """Collect trimmed top-level ``## Heading`` section bodies."""
    bodies: dict[str, list[str]] = {}
    current: str | None = None
    for line in content.splitlines():
        if m := HEADING_RE.match(line):
            current = m.group(1)
            bodies.setdefault(current, [])
        elif current is not None:
            bodies[current].append(line)
    return {k: "\n".join(v).strip() for k, v in bodies.items()}


def summarize_sections(
    bodies: Mapping[str, str],
    required: Mapping[str, str],
    missing_code: str,
    empty_code: str,
    issue_cls: Callable[[str, str | None], _T],
) -> tuple[list[_T], Mapping[str, str]]:
    """Collect missing/empty section issues and a present/missing summary map."""
    issues: list[_T] = []
    summary: dict[str, str] = {}
    for key, title in required.items():
        body = bodies.get(title)
        if body is None:
            issues.append(issue_cls(missing_code, key))
        elif not body:
            issues.append(issue_cls(empty_code, key))
        summary[key] = "present" if (body or "").strip() else "missing"
    return issues, MappingProxyType(summary)
