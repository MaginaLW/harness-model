"""Strictly read-only task status summaries."""

from __future__ import annotations

import json
import stat
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiflow import (
    decision_units,
    errors,
    freshness,
    gate,
    git_context,
    policy,
    routing,
    scope,
    specification,
    state,
    storage,
)
from aiflow.gate import classification_matches_policy
from aiflow.git_context import collect_git_context
from aiflow.storage import canonical_sha256
from aiflow.task_service import TaskRecord, read_task_record_strict

MISSING_BY_STATE: dict[str, tuple[str, ...]] = {
    "NEW": ("classification",),
    "CLASSIFIED": ("route_resolution",),
    "WAITING_FOR_ASK": ("ask_answer", "spec_frozen"),
    "WAITING_FOR_SPEC_REVIEW": ("spec_approval",),
    "READY_TO_IMPLEMENT": ("begin",),
    "BLOCKED": ("block_resolution",),
    "IMPLEMENTING": ("implementation_result",),
    "VERIFYING": ("verification_result",),
    "VERIFIED": ("final_route",),
    "FAILED": ("retry_reason_or_escalation",),
    "ESCALATED": ("escalation_resolution",),
    "WAITING_FOR_FINAL_REVIEW": ("code_approval",),
    "APPROVED_FOR_MERGE": ("external_merge",),
    "MERGED": (),
}


@dataclass(frozen=True)
class StatusSummary:
    task_id: str
    goal: str
    repository_id: str
    current_state: str
    merge_readiness: str
    route: str
    verification_level: str
    next_events: tuple[str, ...]
    missing_conditions: tuple[str, ...]
    base_commit: str
    subject_commit: str | None
    observed_head: str
    worktree_dirty: bool
    dirty_paths: tuple[str, ...]
    classification: str
    approvals: str
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "next_events": list(self.next_events),
            "missing_conditions": list(self.missing_conditions),
            "dirty_paths": list(self.dirty_paths),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=True, sort_keys=True)

    def to_text(self) -> str:
        return "\n".join(
            (
                f"Task: {self.task_id}",
                f"Goal: {self.goal}",
                f"State: {self.current_state}",
                f"Merge readiness: {self.merge_readiness}",
                f"Route / verification: {self.route} / {self.verification_level}",
                f"Next events: {', '.join(self.next_events) or 'none'}",
                f"Missing: {', '.join(self.missing_conditions) or 'none'}",
                f"Subject / observed HEAD: {self.subject_commit} / {self.observed_head}",
                f"Worktree dirty: {str(self.worktree_dirty).lower()}",
                f"Classification / approvals / evidence: "
                f"{self.classification} / {self.approvals} / {self.evidence}",
            )
        )


def _read_optional_dict(
    root: Path, tid: str, filename: str, contract: str
) -> tuple[dict[str, Any] | None, bool]:
    if not storage.resolve_task_path(root, tid, filename).is_file():
        return None, False
    try:
        val = storage.read_task_json(root, tid, filename, contract_name=contract)
    except errors.AiflowError:
        return None, True
    return (val, False) if isinstance(val, dict) else (None, True)


def _current_facts(
    repository_root: Path,
    task_id: str,
    task: dict[str, Any],
    *,
    observed_head: str,
    classification: dict[str, Any] | None,
    events: tuple[dict[str, Any], ...],
    context: git_context.GitContext | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, object]:
    """Collect the current public bindings once for every freshness consumer."""
    root, tid, cls = repository_root, task_id, classification
    facts: dict[str, object] = {
        "task_id": tid,
        "repository_id": task.get("repository_id"),
        "branch": task.get("branch"),
        "base_commit": task.get("base_commit"),
        "subject_commit": task.get("subject_commit"),
        "attestation_head": observed_head,
        "now": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "used_action_sha256s": (),
        "node_policy": True,
    }
    try:
        bundle = policy.load_policy_bundle(root)
        facts["policy_sha256"] = bundle.sha256
        cand = policy.is_node_policy_candidate(bundle.documents)
        facts["node_policy"] = cand
        if cand and not policy.is_node_policy(bundle):
            facts["policy_sha256"] = "unavailable"
        else:
            if cls is not None:
                try:
                    facts["classification_policy_current"] = classification_matches_policy(
                        task, cls, bundle
                    )
                except errors.AiflowError:
                    facts["classification_policy_current"] = False
            if not cand and cls is not None and cls.get("effective_verification_level") == "V2":
                facts.update(dict.fromkeys(freshness.V2_CODE_APPROVAL_FACTS, False))
                if evidence is not None:
                    dus = sorted(
                        str(u["decision_unit_id"])
                        for u in task.get("decision_units", [])
                        if isinstance(u, dict) and "decision_unit_id" in u
                    )
                    facts.update(
                        gate.v2_gate_facts(
                            root,
                            tid,
                            evidence,
                            events=events,
                            policy_checks=gate.policy_v2_checks(bundle),
                            decision_unit_ids=dus,
                        )
                    )
    except errors.AiflowError:
        facts["policy_sha256"] = "unavailable"
    try:
        facts["spec_sha256"] = specification.specification_digest(
            storage.resolve_task_path(root, tid, "spec.md").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError):
        facts["spec_sha256"] = "unavailable"
    try:
        units = decision_units.parse_decision_units(task)
        if cls is None:
            raise errors.ContractError("Classification is unavailable")
        facts["classification_input_sha256"], facts["subject_synchronized"] = (
            freshness.current_classification_input_digest(task, units, cls, events)
        )
    except errors.AiflowError:
        facts["classification_input_sha256"] = "unavailable"
    if cls is not None:
        facts["verification_level"] = cls.get("effective_verification_level")
    subj, base = task.get("subject_commit"), task.get("base_commit")
    gov_only, merge_scope = False, False
    if isinstance(subj, str) and isinstance(base, str):
        try:
            paths = scope.collect_verification_changed_paths(
                root,
                base_commit=base,
                subject_commit=subj,
                head_commit=observed_head,
                worktree_paths=getattr(context, "worktree_scope_paths", None),
            )
            gov_only = scope.assess_governance_only_scope(
                (*paths.attestation, *paths.worktree), task_id=tid, repository_root=root
            ).passed
            allowed = task.get("allowed_scope")
            comm_ok = (
                isinstance(allowed, list)
                and all(isinstance(i, str) for i in allowed)
                and scope.assess_scope(
                    paths.committed,
                    tuple(allowed),
                    task_id=tid,
                    repository_root=root,
                    cache_patterns=(),
                ).passed
            )
            merge_scope = comm_ok and gov_only
        except errors.AiflowError:
            gov_only, merge_scope = False, False
    if (
        context is not None
        and getattr(context, "repository_id", None) is not None
        and getattr(context, "branch", None) is not None
    ):
        if isinstance(subj, str) and isinstance(base, str):
            try:
                facts["merge_repository_current"] = (
                    context.repository_id == task.get("repository_id")
                    and context.branch == task.get("branch")
                    and git_context.commits_are_ancestral(
                        root, base_commit=base, subject_commit=subj, head_commit=observed_head
                    )
                )
            except errors.AiflowError:
                facts["merge_repository_current"] = False
        else:
            facts["merge_repository_current"] = False
    facts.update(
        governance_only=gov_only,
        attestation_governance_only=gov_only,
        merge_scope_current=merge_scope,
    )
    return facts


def _evidence_status(value: dict[str, Any] | None, current: dict[str, object]) -> str:
    if value is None:
        return "not_available"
    if freshness.evaluate_freshness("evidence", value, current).status != "fresh":
        return "stale"
    if (
        value.get("schema_version") in {"2.0", "3.2"}
        and value.get("verification_level") == "V2"
        and value.get("phase") == "pre_implementation_review"
    ):
        return "awaiting_implementation_review_or_finalization"
    if current.get("verification_level") == "V2" and any(
        current.get(k) is False for k in freshness.V2_CODE_APPROVAL_FACTS
    ):
        return "stale"
    return "passed"


def _approval_status(
    root: Path,
    tid: str,
    current: dict[str, object],
    evidence: dict[str, Any] | None,
    *,
    classification: dict[str, Any] | None,
    state: str,
) -> str:
    if not storage.resolve_task_path(root, tid, "approvals.json").is_file():
        return "not_available"
    try:
        value = storage.read_task_approvals(root, tid)
    except errors.AiflowError:
        return "stale"
    if not value:
        return "not_available"
    app_facts = dict(current)
    app_facts.update(
        {
            "evidence_sha256": canonical_sha256(evidence),
            "evidence_current": _evidence_status(evidence, current) == "passed",
        }
        if evidence is not None
        else {"evidence_current": False}
    )
    relevant = [i for i in value if i.get("approval_type") != "action"]
    if not relevant:
        return "not_applicable"
    if classification is None:
        return "stale"
    review_ids = {
        e["decision_unit_id"] for e in classification["classifications"] if e["route"] == "REVIEW"
    }
    if not review_ids:
        return "not_applicable"
    req_types = {"spec"} | (
        {"code"} if state in {"WAITING_FOR_FINAL_REVIEW", "APPROVED_FOR_MERGE", "MERGED"} else set()
    )
    covered: dict[str, set[str]] = {k: set() for k in req_types}
    for item in relevant:
        kind = item["approval_type"]
        if (
            kind in req_types
            and freshness.evaluate_freshness(
                "spec_approval" if kind == "spec" else "code_approval", item, app_facts
            ).status
            == "fresh"
        ):
            covered[kind].add(item["decision_unit_id"])
    return "current" if all(review_ids.issubset(c) for c in covered.values()) else "stale"


_artifact_digest = canonical_sha256


def _merge_readiness(
    *,
    state: str,
    route: str,
    classification: str,
    approvals: str,
    evidence: str,
    policy_ready: bool = True,
    repository_ready: bool = True,
    scope_ready: bool = True,
) -> str:
    if state != "APPROVED_FOR_MERGE":
        return "not_applicable"
    if evidence == "awaiting_implementation_review_or_finalization":
        return "not_ready"
    cur = (
        classification == "fresh"
        and evidence == "passed"
        and policy_ready
        and repository_ready
        and scope_ready
        and (route != "REVIEW" or approvals == "current")
    )
    return "gate_required" if cur else "reverification_required"


def summarize_task(repository_root: Path, task_id: str) -> StatusSummary:
    """Build a status summary without changing task files or events."""
    root, tid = repository_root, task_id
    record: TaskRecord = read_task_record_strict(root, tid)
    task, ctx = record.task, collect_git_context(root)
    st_val = str(task["current_state"])
    cls_val, cls_inv = _read_optional_dict(root, tid, "classification.json", "classification")
    if cls_val is None:
        route, ver_lvl, cls_inv = (
            ("stale", "stale", True) if cls_inv else ("not_available", "not_available", False)
        )
    else:
        r, v = cls_val.get("effective_route"), cls_val.get("effective_verification_level")
        route, ver_lvl, cls_inv = (
            ("stale", "stale", True)
            if r not in routing.ROUTE_ORDER or v not in {"V0", "V1", "V2"}
            else (str(r), str(v), cls_inv)
        )
    ev_val, ev_inv = _read_optional_dict(root, tid, "evidence.json", "evidence")
    current = _current_facts(
        root,
        tid,
        task,
        observed_head=ctx.head,
        classification=cls_val,
        events=record.events,
        context=ctx,
        evidence=ev_val,
    )
    cls_status = freshness.evaluate_freshness(
        "classification", cls_val, current, invalid=cls_inv
    ).status
    is_v2 = ver_lvl == "V2"
    node_v2 = current.get("node_policy") is True and is_v2
    if node_v2:
        current.update(dict.fromkeys(freshness.V2_CODE_APPROVAL_FACTS, False))
    elif is_v2:
        for k in freshness.V2_CODE_APPROVAL_FACTS:
            current.setdefault(k, False)
    if current.get("node_policy") is True and ev_val is not None:
        from aiflow.node_execution import recheck_node_evidence

        nfacts = recheck_node_evidence(root, tid, ev_val)
        current.update(
            node_evidence_current=nfacts.current,
            node_evidence_passed=nfacts.passed,
            node_evidence_sha256=nfacts.evidence_sha256,
            node_materials_sha256=nfacts.materials_sha256,
        )
        if node_v2 and nfacts.current and nfacts.passed:
            try:
                bundle = policy.load_policy_bundle(root)
                if policy.is_node_policy(bundle) and bundle.policy_version == "3.2.0":
                    dus = sorted(str(u["decision_unit_id"]) for u in task["decision_units"])
                    current.update(
                        gate.v2_gate_facts(
                            root,
                            tid,
                            ev_val,
                            events=record.events,
                            policy_checks=gate.policy_v2_checks(bundle),
                            decision_unit_ids=dus,
                            node_facts=nfacts,
                        )
                    )
            except errors.AiflowError:
                pass
    ev_status = "stale" if ev_inv else _evidence_status(ev_val, current)
    app_status = _approval_status(root, tid, current, ev_val, classification=cls_val, state=st_val)
    readiness = _merge_readiness(
        state=st_val,
        route=route,
        classification=cls_status,
        approvals=app_status,
        evidence=ev_status,
        policy_ready=current.get("classification_policy_current") is not False,
        repository_ready=current.get("merge_repository_current") is not False,
        scope_ready=current.get("merge_scope_current") is not False,
    )
    next_events = tuple(
        sorted(
            rule.event_type
            for (src, _), rule in state.TRANSITIONS.items()
            if src == st_val
            and (
                rule.event_type != "code_approved"
                or not is_v2
                or all(current.get(k) is True for k in freshness.V2_CODE_APPROVAL_FACTS)
            )
        )
    )
    missing = MISSING_BY_STATE[st_val]
    if ev_status == "awaiting_implementation_review_or_finalization" and ev_val is not None:
        from aiflow.review_service import latest_review_assessment

        missing = ("implementation_review", "finalization")
        try:
            dus = sorted(str(u["decision_unit_id"]) for u in task["decision_units"])
            latest_review_assessment(
                root,
                tid,
                "implementation",
                decision_unit_ids=dus,
                verification_snapshot_sha256=ev_val["verification_snapshot_sha256"],
            )
        except errors.ContractError:
            pass
        else:
            missing = ("finalization",)
    elif readiness == "reverification_required":
        missing = ("reverification",)
    return StatusSummary(
        tid,
        str(task["goal"]),
        str(task["repository_id"]),
        st_val,
        readiness,
        route,
        ver_lvl,
        next_events,
        missing,
        str(task["base_commit"]),
        str(task["subject_commit"]) if task.get("subject_commit") else None,
        ctx.head,
        ctx.worktree_dirty,
        ctx.dirty_paths,
        cls_status,
        app_status,
        ev_status,
    )


@dataclass(frozen=True)
class TaskListEntry:
    """Summary of one materialized AI Flow task in ``aiflow list``."""

    task_id: str
    current_state: str
    goal: str
    branch: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TaskListReport:
    """Strictly read-only listing of local AI Flow tasks and directory anomalies."""

    repository_id: str
    include_merged: bool
    states: tuple[str, ...]
    counts_by_state: dict[str, int]
    tasks: tuple[TaskListEntry, ...]
    incomplete_tasks: tuple[str, ...]
    logs_only_tasks: tuple[str, ...]
    schema_version: str = "1.0"
    kind: str = "aiflow-task-list"

    def to_dict(self) -> dict[str, Any]:
        counts = dict(sorted(self.counts_by_state.items()))
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "repository_id": self.repository_id,
            "include_merged": self.include_merged,
            "states": list(self.states),
            "total_tasks": sum(counts.values()),
            "matched_tasks": len(self.tasks),
            "counts_by_state": counts,
            "tasks": [e.to_dict() for e in self.tasks],
            "incomplete_tasks": list(self.incomplete_tasks),
            "logs_only_tasks": list(self.logs_only_tasks),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=True, sort_keys=True)

    def to_text(self) -> str:
        counts = dict(sorted(self.counts_by_state.items()))
        ctext = ", ".join(f"{s}={c}" for s, c in counts.items()) or "none"
        lines = [
            f"Repository: {self.repository_id}",
            f"Tasks: {len(self.tasks)} shown ({sum(counts.values())} total)",
            f"Counts by state: {ctext}",
        ]
        lines.extend(
            [f"- {e.task_id} [{e.current_state}] ({e.branch}) {e.goal}" for e in self.tasks]
            or ["No matching tasks."]
        )
        if self.incomplete_tasks:
            lines.append(f"Incomplete tasks: {', '.join(self.incomplete_tasks)}")
        if self.logs_only_tasks:
            lines.append(f"Logs-only tasks: {', '.join(self.logs_only_tasks)}")
        return "\n".join(lines)


def _require_plain_entry(path: Path, message: str, *, is_dir: bool = True) -> None:
    try:
        info = path.lstat()
    except OSError as error:
        raise errors.StorageError(message, code="STORAGE_READ_FAILED") from error
    ok_kind = stat.S_ISDIR(info.st_mode) if is_dir else stat.S_ISREG(info.st_mode)
    if storage.is_reparse_or_symlink(info) or not ok_kind:
        raise errors.StorageError(message, code="STORAGE_READ_FAILED")


def list_tasks(
    repository_root: Path, *, states: Sequence[str] | None = None, include_merged: bool = False
) -> TaskListReport:
    """Scan ``.ai/tasks/`` strictly read-only and summarize governed tasks."""
    root = repository_root
    if isinstance(states, str):
        raise errors.ContractError("State filter must be sequence", code="TASK_LIST_FILTER_INVALID")
    norm_states = tuple(dict.fromkeys(states or ()))
    if [s for s in norm_states if s not in state.ALL_STATES]:
        raise errors.ContractError("Unknown state filter", code="TASK_LIST_FILTER_INVALID")
    if include_merged and norm_states:
        raise errors.ContractError("Conflicting filters", code="TASK_LIST_FILTER_INVALID")
    repo_id, lex_root = collect_git_context(root).repository_id, root / ".ai" / "tasks"
    try:
        root_info = lex_root.lstat()
    except FileNotFoundError:
        storage.task_root(root)
        return TaskListReport(repo_id, include_merged, norm_states, {}, (), (), ())
    except OSError as error:
        raise errors.StorageError("Cannot inspect task root", code="STORAGE_READ_FAILED") from error
    if storage.is_reparse_or_symlink(root_info) or not stat.S_ISDIR(root_info.st_mode):
        raise errors.StorageError("Task root must be plain dir", code="STORAGE_READ_FAILED")
    try:
        entries = sorted(storage.task_root(root).iterdir(), key=lambda i: i.name)
    except OSError as error:
        raise errors.StorageError("Cannot list task root", code="STORAGE_READ_FAILED") from error
    counts: dict[str, int] = {}
    matched: list[TaskListEntry] = []
    incomplete, logs_only, state_filter = [], [], set(norm_states)
    for entry in entries:
        if storage.TASK_ID_PATTERN.fullmatch(entry.name) is None:
            continue
        tid = entry.name
        _require_plain_entry(entry, "Task entry must be plain dir")
        try:
            children = sorted(entry.iterdir(), key=lambda i: i.name)
        except OSError as error:
            raise errors.StorageError("Cannot read task dir", code="STORAGE_READ_FAILED") from error
        names = {c.name: c for c in children}
        if any(n in names for n in ("task.yaml", "events.jsonl", "task.yaml.next")):
            t = read_task_record_strict(root, tid).task
            st = str(t["current_state"])
            counts[st] = counts.get(st, 0) + 1
            if (st in state_filter) if state_filter else (include_merged or st != "MERGED"):
                matched.append(
                    TaskListEntry(
                        tid,
                        st,
                        str(t["goal"]),
                        str(t["branch"]),
                        str(t["created_at"]),
                        str(t["updated_at"]),
                    )
                )
        elif "creation_failed.json" in names:
            _require_plain_entry(
                names["creation_failed.json"], "Marker must be plain file", is_dir=False
            )
            if not isinstance(storage.read_task_json(root, tid, "creation_failed.json"), dict):
                raise errors.StorageError("Invalid marker", code="STORAGE_PARSE_FAILED")
            incomplete.append(tid)
        elif not children or (len(children) == 1 and children[0].name == "logs"):
            if children:
                _require_plain_entry(children[0], "Logs entry must be plain dir")
            logs_only.append(tid)
        else:
            raise errors.StorageError("Unexpected task dir entries", code="STORAGE_READ_FAILED")
    return TaskListReport(
        repo_id,
        include_merged,
        norm_states,
        dict(sorted(counts.items())),
        tuple(matched),
        tuple(incomplete),
        tuple(logs_only),
    )
