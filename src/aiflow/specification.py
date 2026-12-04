"""Deterministic task-specification validation and canonical summaries."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from aiflow.document_parsing import normalize_newlines, section_bodies, summarize_sections
from aiflow.errors import ContractError

REQUIRED_SECTIONS: Mapping[str, str] = MappingProxyType(
    {
        "goal": "目标",
        "scope": "范围",
        "acceptance": "验收条件",
        "forbidden_actions": "禁止动作",
        "error_behavior": "错误行为",
        "rollback": "回滚",
    }
)
_PLACEHOLDER_PATTERN = re.compile(r"\b(?:TODO|TBD)\b", re.IGNORECASE)
_UNEXECUTABLE_PATTERN = re.compile(r"按需处理")
_EMPTY_CHECKBOX_PATTERN = re.compile(r"^\s*[-*]\s*\[ \]\s*(?:$|\r?$)", re.MULTILINE)


@dataclass(frozen=True)
class SpecificationIssue:
    """A stable, non-sensitive diagnosis for an invalid specification."""

    code: str
    section: str | None = None


@dataclass(frozen=True)
class SpecificationAssessment:
    """The canonical form and completeness result for one specification."""

    valid: bool
    normalized: str
    sha256: str
    issues: tuple[SpecificationIssue, ...]
    summary: Mapping[str, str]


def normalize_specification(content: str) -> str:
    """Canonicalize line endings without changing meaningful specification text."""
    if not isinstance(content, str):
        raise TypeError("Specification content must be text")
    return normalize_newlines(content, trailing_newline=True)


def specification_digest(content: str) -> str:
    """Return the SHA-256 digest of canonical specification text."""
    return hashlib.sha256(normalize_specification(content).encode("utf-8")).hexdigest()


def assess_specification(content: str) -> SpecificationAssessment:
    """Check required sections and reject incomplete or non-executable text."""
    normalized = normalize_specification(content)
    bodies = section_bodies(normalized)
    issues, summary = summarize_sections(
        bodies, REQUIRED_SECTIONS, "SPEC_SECTION_MISSING", "SPEC_SECTION_EMPTY", SpecificationIssue
    )
    if _PLACEHOLDER_PATTERN.search(normalized):
        issues.append(SpecificationIssue("SPEC_PLACEHOLDER_FORBIDDEN"))
    if _UNEXECUTABLE_PATTERN.search(normalized):
        issues.append(SpecificationIssue("SPEC_UNEXECUTABLE_LANGUAGE"))
    acc = bodies.get(REQUIRED_SECTIONS["acceptance"], "")
    if (
        acc
        and _EMPTY_CHECKBOX_PATTERN.search(acc)
        and not [
            ln.strip()
            for ln in acc.splitlines()
            if ln.strip() and not _EMPTY_CHECKBOX_PATTERN.fullmatch(ln)
        ]
    ):
        issues.append(SpecificationIssue("SPEC_ACCEPTANCE_EMPTY_CHECKBOX"))
    ordered = tuple(sorted(set(issues), key=lambda i: (i.code, i.section or "")))
    return SpecificationAssessment(
        not ordered,
        normalized,
        hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
        ordered,
        summary,
    )


def validate_specification(content: str) -> SpecificationAssessment:
    """Return a valid assessment or a stable domain error without raw content."""
    assessment = assess_specification(content)
    if assessment.valid:
        return assessment
    raise ContractError(
        "Task specification is incomplete or not executable",
        code="SPECIFICATION_INVALID",
        details={"issues": [{"code": i.code, "section": i.section} for i in assessment.issues]},
    )
