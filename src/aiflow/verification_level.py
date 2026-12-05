"""Route-independent, conservative verification-level selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from aiflow.policy import (
    NODE_V2_POLICY_VERSION,
    PolicyBundle,
    is_node_policy,
    is_node_policy_candidate,
)
from aiflow.verification import V0_CHECK_IDS

V0, V1, V2 = "V0", "V1", "V2"
_V2_REQS = (
    ("acceptance_required", "VERIFICATION-V2-ACCEPTANCE-REQUIRED", "Acceptance requires V2."),
    ("integration_required", "VERIFICATION-V2-INTEGRATION-REQUIRED", "Integration requires V2."),
    (
        "targeted_mutation_required",
        "VERIFICATION-V2-TARGETED-MUTATION-REQUIRED",
        "Targeted mutation requires V2.",
    ),
    (
        "independent_verifier_required",
        "VERIFICATION-V2-INDEPENDENT-VERIFIER-REQUIRED",
        "Independent verifier requires V2.",
    ),
)
_V1_RULES: tuple[tuple[str, object, str, str], ...] = (
    ("behavior_changed", True, "VERIFICATION-BEHAVIOR-CHANGED", "Behavior changes require V1."),
    ("code_modified", True, "VERIFICATION-CODE-MODIFIED", "Code changes require V1."),
    ("interaction_scope", "cross_file", "VERIFICATION-CROSS-FILE", "Cross-file scope requires V1."),
    (
        "interaction_scope",
        "cross_module",
        "VERIFICATION-CROSS-MODULE",
        "Cross-module scope requires V1.",
    ),
    ("regression_risk", True, "VERIFICATION-REGRESSION-RISK", "Regression risk requires V1."),
    (
        "error_detectability",
        "low",
        "VERIFICATION-LOW-DETECTABILITY",
        "Low detectability requires V1.",
    ),
    ("mechanical", False, "VERIFICATION-NON-MECHANICAL", "Non-mechanical work requires V1."),
)
_CHARS = frozenset(
    (
        "mechanical",
        "behavior_changed",
        "code_modified",
        "interaction_scope",
        "regression_risk",
        "error_detectability",
    )
)


@dataclass(frozen=True)
class VerificationDecision:
    """A stable, auditable verification decision for exactly one unit."""

    decision_unit_id: str
    level: str
    rule_ids: tuple[str, ...]
    explanations: tuple[str, ...]
    blocking_reasons: tuple[str, ...] = ()

    @property
    def verification_level(self) -> str:
        return self.level

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_unit_id": self.decision_unit_id,
            "verification_level": self.level,
            "rule_ids": list(self.rule_ids),
            "explanations": list(self.explanations),
            "blocking_reasons": list(self.blocking_reasons),
        }


@dataclass(frozen=True)
class TaskVerificationDecision:
    """Aggregate decision that retains each unit's individual evidence."""

    level: str
    unit_decisions: tuple[VerificationDecision, ...]
    blocking_reasons: tuple[str, ...] = ()

    @property
    def verification_level(self) -> str:
        return self.level

    def to_dict(self) -> dict[str, object]:
        return {
            "verification_level": self.level,
            "unit_decisions": [d.to_dict() for d in self.unit_decisions],
            "blocking_reasons": list(self.blocking_reasons),
        }


def _policy_levels(bundle: PolicyBundle) -> list[Mapping[str, object]] | None:
    doc = bundle.documents.get("verification-levels.yaml")
    lvls = doc.get("levels") if isinstance(doc, Mapping) else None
    if isinstance(lvls, list) and all(isinstance(x, Mapping) for x in lvls):
        return [x for x in lvls if isinstance(x, Mapping)]
    return None


def _policy_v0_complete(bundle: PolicyBundle) -> bool:
    if is_node_policy_candidate(bundle.documents):
        return is_node_policy(bundle)
    v0s = [x for x in (_policy_levels(bundle) or ()) if x.get("id") == V0]
    chks = v0s[0].get("checks") if len(v0s) == 1 else None
    if not isinstance(chks, list):
        return False
    return {
        c.get("id") for c in chks if isinstance(c, Mapping) and c.get("required") is True
    }.issuperset(V0_CHECK_IDS)


def _policy_v2_complete(bundle: PolicyBundle) -> bool:
    if is_node_policy_candidate(bundle.documents):
        return bundle.policy_version == NODE_V2_POLICY_VERSION and is_node_policy(bundle)
    lvls = _policy_levels(bundle)
    if lvls is None or len(lvls) != 3 or [x.get("id") for x in lvls] != [V0, V1, V2]:
        return False
    c1, c2 = lvls[1].get("checks"), lvls[2].get("checks")
    if not isinstance(c1, list) or not isinstance(c2, list):
        return False
    ext = c2[len(c1) :]
    exp = [r[0].removesuffix("_required") for r in _V2_REQS]
    got = [x.get("id") for x in ext if isinstance(x, Mapping)]
    return (
        c2[: len(c1)] == c1
        and got == exp
        and len(ext) == len(_V2_REQS)
        and all(isinstance(x, Mapping) and x.get("required") is True for x in ext)
    )


def _v2_reasons(unit: Mapping[str, object]) -> tuple[tuple[str, str], ...] | None:
    reqs = unit.get("verification_requirements")
    if reqs is None:
        return ()
    if not isinstance(reqs, Mapping) or (set(reqs) - {r[0] for r in _V2_REQS}):
        return None
    if not all(isinstance(v, bool) for v in reqs.values()):
        return None
    return tuple((rid, exp) for k, rid, exp in _V2_REQS if reqs.get(k) is True)


def _characteristics(unit: Mapping[str, object]) -> tuple[Mapping[str, object] | None, str | None]:
    f = unit.get("change_characteristics")
    if not isinstance(f, Mapping) or not _CHARS.issubset(f):
        return None, "VERIFICATION-FACTS-INCOMPLETE"
    ok_b = all(
        isinstance(f.get(k), bool)
        for k in ("mechanical", "behavior_changed", "code_modified", "regression_risk")
    )
    ok_s = f.get("interaction_scope") in {"local", "cross_file", "cross_module"}
    ok_d = f.get("error_detectability") in {"high", "low"}
    return (f, None) if ok_b and ok_s and ok_d else (None, "VERIFICATION-FACTS-INVALID")


def _is_completed(unit: Mapping[str, object]) -> bool:
    st = str(unit.get("status", unit.get("state", ""))).upper()
    return unit.get("completed") is True or st == "COMPLETED"


def determine_verification_level(
    unit: Mapping[str, object], bundle: PolicyBundle
) -> VerificationDecision:
    """Select V0/V1 strictly from unit facts; routing is intentionally absent."""
    ident = unit.get("decision_unit_id")
    uid = ident if isinstance(ident, str) and ident else "unknown"
    v2 = _v2_reasons(unit)
    if v2 is None:
        return VerificationDecision(
            uid, V1, ("VERIFICATION-V2-FACTS-INVALID",), ("V2 requirements invalid.",)
        )
    if v2:
        v2_ok = _policy_v2_complete(bundle)
        if not v2_ok and not is_node_policy_candidate(bundle.documents):
            code = "VERIFICATION-V2-POLICY-INCOMPLETE"
            return VerificationDecision(uid, V1, (code,), ("V2 Policy is incomplete.",), (code,))
        blk = ("installed_engine_evidence_unavailable",) if not v2_ok else ()
        return VerificationDecision(uid, V2, tuple(r[0] for r in v2), tuple(r[1] for r in v2), blk)
    facts, ferr = _characteristics(unit)
    if ferr is not None:
        return VerificationDecision(
            uid, V1, (ferr,), ("Low-risk facts unavailable; V1 is required.",)
        )
    assert facts is not None
    v1 = [(rid, exp) for fld, tgt, rid, exp in _V1_RULES if facts[fld] is tgt or facts[fld] == tgt]
    v0_ok = _policy_v0_complete(bundle)
    if v1:
        lvl, rids, exps = V1, tuple(r[0] for r in v1), tuple(r[1] for r in v1)
    elif not v0_ok:
        lvl, rids, exps = (
            V1,
            ("VERIFICATION-V1-POLICY-INCOMPLETE",),
            ("V0 checks incomplete; V1 is required.",),
        )
    else:
        lvl, rids, exps = V0, ("VERIFICATION-V0-LOW-RISK",), ("Low-risk facts permit V0.",)
    verif = unit.get("verification")
    miss_t = isinstance(verif, Mapping) and verif.get("tools_missing") is True
    blks = [
        *(("VERIFICATION-V0-POLICY-INCOMPLETE",) if not v0_ok else ()),
        *(("VERIFICATION-TOOLS-MISSING",) if miss_t else ()),
    ]
    return VerificationDecision(uid, lvl, rids, exps, tuple(blks))


def summarize_task_verification(
    units: Sequence[Mapping[str, object]], bundle: PolicyBundle
) -> TaskVerificationDecision:
    """Aggregate unfinished units while preserving completed-unit evidence."""
    decs = tuple(determine_verification_level(u, bundle) for u in units)
    unf = [d for u, d in zip(units, decs, strict=True) if not _is_completed(u)]
    if not unf:
        return TaskVerificationDecision("completed", decs)
    lvls = {d.level for d in unf}
    lvl = V2 if V2 in lvls else (V1 if V1 in lvls else V0)
    return TaskVerificationDecision(
        lvl, decs, tuple(dict.fromkeys(r for d in unf for r in d.blocking_reasons))
    )


def verification_for_task(
    task: Mapping[str, object], bundle: PolicyBundle
) -> TaskVerificationDecision:
    """Determine verification for a task's decision units without route input."""
    units = task.get("decision_units")
    if not isinstance(units, list) or not all(isinstance(u, Mapping) for u in units):
        code = "VERIFICATION-DECISION-UNITS-INVALID"
        dec = VerificationDecision(
            "unknown", V1, (code,), ("Decision units unavailable.",), (code,)
        )
        return TaskVerificationDecision(V1, (dec,), (code,))
    return summarize_task_verification(cast(Sequence[Mapping[str, object]], units), bundle)


evaluate_verification_level = determine_verification_level
aggregate_verification_levels = summarize_task_verification
