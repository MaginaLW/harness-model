"""Deterministic validation of standalone REVIEW packages."""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from aiflow.document_parsing import normalize_newlines, section_bodies, summarize_sections
from aiflow.errors import ContractError

REQUIRED_REVIEW_SECTIONS: Mapping[str, str] = MappingProxyType(
    {
        "objective": "审核目标",
        "background": "背景",
        "code_map": "代码地图",
        "semantic_change": "语义变更",
        "risks": "风险",
        "evidence": "证据",
        "questions": "审核问题",
        "recommendation": "推荐结论",
    }
)
RECOMMENDATIONS = frozenset(
    {"APPROVE", "APPROVE_WITH_CONDITIONS", "REQUEST_CHANGES", "REJECT", "BLOCKED"}
)
_RECOMMENDATION_PATTERN = re.compile(
    r"\b(?:APPROVE_WITH_CONDITIONS|REQUEST_CHANGES|APPROVE|REJECT|BLOCKED)\b"
)
_QUESTION_PATTERN = re.compile(r"(?:^\s*[-*]\s+\S.+$|[?？])", re.MULTILINE)


@dataclass(frozen=True)
class ReviewIssue:
    """A stable, non-sensitive review-package diagnosis."""

    code: str
    section: str | None = None


@dataclass(frozen=True)
class ReviewAssessment:
    """Completeness result for a standalone review package."""

    valid: bool
    issues: tuple[ReviewIssue, ...]
    recommendation: str | None
    summary: Mapping[str, str]


def assess_review_package(content: str) -> ReviewAssessment:
    """Validate all required sections and REVIEW-specific evidence semantics."""
    if not isinstance(content, str):
        raise TypeError("Review package content must be text")
    bodies = section_bodies(normalize_newlines(content))
    issues, summary = summarize_sections(
        bodies,
        REQUIRED_REVIEW_SECTIONS,
        "REVIEW_SECTION_MISSING",
        "REVIEW_SECTION_EMPTY",
        ReviewIssue,
    )
    ev = bodies.get(REQUIRED_REVIEW_SECTIONS["evidence"], "")
    if ev and "已验证" not in ev:
        issues.append(ReviewIssue("REVIEW_EVIDENCE_VERIFIED_MISSING", "evidence"))
    if ev and "未验证" not in ev:
        issues.append(ReviewIssue("REVIEW_EVIDENCE_UNVERIFIED_MISSING", "evidence"))
    q = bodies.get(REQUIRED_REVIEW_SECTIONS["questions"], "")
    if q and _QUESTION_PATTERN.search(q) is None:
        issues.append(ReviewIssue("REVIEW_QUESTION_MISSING", "questions"))
    recs = set(
        _RECOMMENDATION_PATTERN.findall(bodies.get(REQUIRED_REVIEW_SECTIONS["recommendation"], ""))
    )
    rec = next(iter(recs)) if len(recs) == 1 else None
    if rec not in RECOMMENDATIONS:
        issues.append(ReviewIssue("REVIEW_RECOMMENDATION_INVALID", "recommendation"))
    ordered = tuple(sorted(set(issues), key=lambda i: (i.code, i.section or "")))
    return ReviewAssessment(not ordered, ordered, rec, summary)


def validate_review_package(content: str) -> ReviewAssessment:
    """Return a valid package assessment or a stable error without raw package text."""
    assessment = assess_review_package(content)
    if assessment.valid:
        return assessment
    raise ContractError(
        "Review package is incomplete or invalid",
        code="REVIEW_PACKAGE_INVALID",
        details={"issues": [{"code": i.code, "section": i.section} for i in assessment.issues]},
    )
