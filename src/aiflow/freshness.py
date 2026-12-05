"""Single deterministic freshness matrix for governed artifacts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from aiflow.decision_units import classification_input_digest
from aiflow.storage import canonical_sha256

FreshnessStatus = Literal["fresh", "stale", "missing", "not_applicable"]
V2_CODE_APPROVAL_FACTS = (
    "v2_final_evidence v2_snapshot_current v2_verifier_independent v2_context_current "
    "v2_reviews_current v2_checks_current v2_mutation_killed"
).split()
_ORDER = (
    "FRESHNESS_ARTIFACT_INVALID FRESHNESS_SUBJECT_CHANGED FRESHNESS_ATTESTATION_CHANGED "
    "FRESHNESS_GOVERNANCE_CHANGED FRESHNESS_SPEC_CHANGED FRESHNESS_POLICY_CHANGED "
    "FRESHNESS_CLASSIFICATION_CHANGED FRESHNESS_VERIFICATION_CHANGED FRESHNESS_EVIDENCE_CHANGED "
    "FRESHNESS_EVIDENCE_NOT_PASSED FRESHNESS_SCOPE_CHANGED FRESHNESS_ACTION_CHANGED "
    "FRESHNESS_ACTION_EXPIRED FRESHNESS_ACTION_USED"
).split()
_FIELD_REASON = {
    "repository_id": "FRESHNESS_SCOPE_CHANGED",
    "branch": "FRESHNESS_SCOPE_CHANGED",
    "base_commit": "FRESHNESS_SCOPE_CHANGED",
    "policy_sha256": "FRESHNESS_POLICY_CHANGED",
    "subject_commit": "FRESHNESS_SUBJECT_CHANGED",
    "spec_sha256": "FRESHNESS_SPEC_CHANGED",
    "classification_input_sha256": "FRESHNESS_CLASSIFICATION_CHANGED",
}


@dataclass(frozen=True)
class ArtifactFreshness:
    status: FreshnessStatus
    reason_codes: tuple[str, ...]
    reproduce_argv: tuple[str, ...]


def current_classification_input_digest(
    task: Mapping[str, object],
    units: Sequence[Mapping[str, object]],
    classification: Mapping[str, object],
    events: Sequence[Mapping[str, object]],
) -> tuple[str, bool]:
    """Preserve classification facts across an ordered audited subject synchronization chain."""
    cur_subj, cls_subj = task.get("subject_commit"), classification.get("subject_commit")
    cursor = cls_subj
    for ev in events:
        pl = ev.get("payload")
        if (
            ev.get("event_type") == "subject_commit_synchronized"
            and isinstance(pl, Mapping)
            and pl.get("old_subject_commit") == cursor
            and isinstance(pl.get("new_subject_commit"), str)
        ):
            cursor = pl["new_subject_commit"]
    synced = cur_subj != cls_subj and cursor == cur_subj
    return classification_input_digest(
        {**task, "subject_commit": cls_subj} if synced else dict(task), units
    ), synced


def evaluate_freshness(
    artifact_type: Literal[
        "classification", "evidence", "spec_approval", "code_approval", "action_approval"
    ],
    artifact: Mapping[str, object] | None,
    current: Mapping[str, object],
    *,
    invalid: bool = False,
) -> ArtifactFreshness:
    """Compare public binding facts without reading or modifying artifact contents."""
    tid = str(current.get("task_id", "TASK-0000"))
    cmd = {
        "classification": ("aiflow", "classify", tid),
        "evidence": ("aiflow", "verify", tid),
        "spec_approval": ("aiflow", "approve", tid, "--type", "spec"),
        "code_approval": ("aiflow", "approve", tid, "--type", "code"),
        "action_approval": ("aiflow", "approve", tid, "--type", "action"),
    }[artifact_type]
    if artifact is None:
        return (
            ArtifactFreshness("not_applicable", (), ())
            if current.get("applicable") is False
            else ArtifactFreshness("missing", ("FRESHNESS_ARTIFACT_MISSING",), cmd)
        )
    reasons: list[str] = ["FRESHNESS_ARTIFACT_INVALID"] if invalid else []
    cls_fields = ("base_commit", "policy_sha256", "classification_input_sha256") + (
        () if current.get("subject_synchronized") is True else ("subject_commit",)
    )
    fields = {
        "classification": cls_fields,
        "evidence": (
            "repository_id",
            "branch",
            "base_commit",
            "subject_commit",
            "policy_sha256",
            "spec_sha256",
            "classification_input_sha256",
        ),
        "spec_approval": ("base_commit", "policy_sha256", "spec_sha256"),
        "code_approval": ("base_commit", "subject_commit", "policy_sha256", "spec_sha256"),
        "action_approval": ("base_commit", "subject_commit", "policy_sha256", "spec_sha256"),
    }[artifact_type]
    reasons.extend(
        _FIELD_REASON[f]
        for f in fields
        if current.get(f) is not None and artifact.get(f) != current.get(f)
    )
    if (
        artifact_type == "evidence"
        and artifact.get("mode") == "ci"
        and current.get("attestation_head") is not None
        and artifact.get("attestation_head") != current.get("attestation_head")
    ):
        reasons.append("FRESHNESS_ATTESTATION_CHANGED")
    if artifact_type in {"evidence", "code_approval"} and current.get("node_policy") is True:
        if (
            artifact_type == "code_approval"
            and current.get("verification_level") == "V2"
            and not all(current.get(k) is True for k in V2_CODE_APPROVAL_FACTS)
        ):
            reasons.append("FRESHNESS_EVIDENCE_NOT_PASSED")
        if (
            current.get("node_evidence_current") is not True
            or current.get("node_evidence_passed") is not True
            or not isinstance(current.get("node_materials_sha256"), str)
            or not isinstance(current.get("node_evidence_sha256"), str)
        ):
            reasons.append("FRESHNESS_EVIDENCE_NOT_PASSED")
        if artifact_type == "code_approval" and artifact.get("evidence_sha256") != current.get(
            "node_evidence_sha256"
        ):
            reasons.append("FRESHNESS_EVIDENCE_CHANGED")
        if artifact_type == "evidence":
            try:
                digest: str | None = canonical_sha256(dict(artifact), allow_nan=False)
            except (TypeError, ValueError):
                digest = None
            binding = artifact.get("node_binding")
            if (
                digest != current.get("node_evidence_sha256")
                or not isinstance(binding, Mapping)
                or binding.get("materials_sha256") != current.get("node_materials_sha256")
            ):
                reasons.append("FRESHNESS_EVIDENCE_CHANGED")
    if artifact_type in {"evidence", "code_approval"}:
        if current.get("governance_only") is False:
            reasons.append("FRESHNESS_GOVERNANCE_CHANGED")
        if artifact_type == "evidence":
            if artifact.get("mode") == "ci" and current.get("attestation_governance_only") is False:
                reasons.append("FRESHNESS_GOVERNANCE_CHANGED")
            if artifact.get("conclusion") != "passed":
                reasons.append("FRESHNESS_EVIDENCE_NOT_PASSED")
            if current.get("verification_level") is not None and artifact.get(
                "verification_level"
            ) != current.get("verification_level"):
                reasons.append("FRESHNESS_VERIFICATION_CHANGED")
        else:
            if current.get("evidence_sha256") is not None and artifact.get(
                "evidence_sha256"
            ) != current.get("evidence_sha256"):
                reasons.append("FRESHNESS_EVIDENCE_CHANGED")
            if current.get("evidence_current") is False:
                reasons.append("FRESHNESS_EVIDENCE_NOT_PASSED")
    if artifact_type == "action_approval":
        action_sha = current.get("action_sha256")
        if action_sha is None or artifact.get("action_sha256") != action_sha:
            reasons.append("FRESHNESS_ACTION_CHANGED")
        exp, now = artifact.get("expires_at"), current.get("now")
        if isinstance(exp, str) and isinstance(now, str):
            try:
                expiry, observed = (
                    datetime.fromisoformat(exp.replace("Z", "+00:00")),
                    datetime.fromisoformat(now.replace("Z", "+00:00")),
                )
                if expiry.tzinfo is None or observed.tzinfo is None:
                    raise ValueError
            except ValueError:
                reasons.append("FRESHNESS_ARTIFACT_INVALID")
            else:
                if expiry.astimezone(timezone.utc) <= observed.astimezone(timezone.utc):
                    reasons.append("FRESHNESS_ACTION_EXPIRED")
        elif current.get("action_expired") is True:
            reasons.append("FRESHNESS_ACTION_EXPIRED")
        used = current.get("used_action_sha256s")
        if (
            isinstance(action_sha, str)
            and isinstance(used, (list, tuple, set, frozenset))
            and action_sha in used
        ) or current.get("action_used") is True:
            reasons.append("FRESHNESS_ACTION_USED")
    ordered = tuple(c for c in _ORDER if c in reasons)
    return ArtifactFreshness("stale" if ordered else "fresh", ordered, cmd)
