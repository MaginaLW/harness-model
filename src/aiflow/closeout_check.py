"""Verify a post-merge task closeout against the exact PR Git snapshots."""

from __future__ import annotations

import argparse
import decimal
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, NoReturn, cast

import yaml
from jsonschema import exceptions as jsonschema_exceptions  # type: ignore[import-untyped]
from referencing import exceptions as referencing_exceptions
from referencing.jsonschema import UnknownDialect

from aiflow.contracts import (
    SCHEMA_RELATIVE_DIRECTORY,
    require_valid_contract,
    schema_directory_context,
)
from aiflow.decision_units import apply_risk_facts, parse_decision_units
from aiflow.errors import AiflowError
from aiflow.policy import load_policy_bundle
from aiflow.routing import route_task
from aiflow.scope import assess_governance_only_scope, assess_scope
from aiflow.state import replay_events
from aiflow.storage import read_task_json
from aiflow.task_service import COMMIT_PATTERN, is_subject_sync_staged_patch, require_merge_commit
from aiflow.verification import VerificationContext, parse_verification_plan
from aiflow.verification_level import verification_for_task

_STRICT_ERRORS = (
    yaml.YAMLError,
    json.JSONDecodeError,
    AiflowError,
    OSError,
    subprocess.TimeoutExpired,
    UnicodeError,
    LookupError,
    ArithmeticError,
    decimal.DecimalException,
    RuntimeError,
    AttributeError,
    TypeError,
    re.error,
    referencing_exceptions.CannotDetermineSpecification,
    referencing_exceptions.NoInternalID,
    referencing_exceptions.Unresolvable,
    UnknownDialect,
    jsonschema_exceptions.FormatError,
    jsonschema_exceptions.SchemaError,
    jsonschema_exceptions.UndefinedTypeCheck,
    jsonschema_exceptions.UnknownType,
    jsonschema_exceptions.ValidationError,
)


class _NormalizedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def _req(ok: bool, msg: str) -> None:
    if not ok:
        raise ValueError(msg)


def _git_bytes(root: Path, *args: str) -> bytes:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    res = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=False, timeout=20, env=env
    )
    if res.returncode:
        raise ValueError(res.stderr.decode("utf-8", errors="replace").strip() or "Git check failed")
    return res.stdout


def _git_text(root: Path, *args: str, encoding: str = "utf-8") -> str:
    return _git_bytes(root, *args).decode(encoding).strip()


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=root,
        capture_output=True,
        check=False,
        timeout=20,
        env=env,
    )
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    raise ValueError(res.stderr.decode("utf-8", errors="replace").strip() or "Git check failed")


def _merge_bases(root: Path, left: str, right: str) -> list[str]:
    return [
        ln
        for ln in _git_text(root, "merge-base", "--all", left, right, encoding="ascii").splitlines()
        if ln
    ]


def _parse_nul_paths(raw: bytes, *, reject_backslashes: bool = False) -> set[str]:
    paths = set(filter(None, raw.decode("utf-8").split("\0")))
    if reject_backslashes:
        bad = sorted(p for p in paths if "\\" in p)
        _req(not bad, f"ambiguous backslash in Git path: {', '.join(bad)}")
    return paths


def _diff_paths(
    root: Path, left: str, right: str, *pathspecs: str, reject_backslashes: bool = False
) -> set[str]:
    args = (
        "diff",
        "--no-renames",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
        left,
        right,
        "--",
        *pathspecs,
    )
    return _parse_nul_paths(_git_bytes(root, *args), reject_backslashes=reject_backslashes)


def _load_task(root: Path, rev: str, d: str) -> dict[str, Any]:
    task: dict[str, Any] = yaml.safe_load(_git_bytes(root, "show", f"{rev}:{d}/task.yaml"))
    require_valid_contract("task", task)
    return task


def _parse_task_yaml_strict(raw: bytes, label: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
        task = yaml.safe_load(text)
        require_valid_contract("task", task)
    except _STRICT_ERRORS as err:
        raise ValueError(f"{label} is invalid: {err}") from err
    if not isinstance(task, dict):
        raise ValueError(f"{label} must be a mapping")
    return task


def _load_task_strict(root: Path, rev: str, d: str) -> dict[str, Any]:
    return _parse_task_yaml_strict(
        _git_bytes(root, "show", f"{rev}:{d}/task.yaml"), f"{d}/task.yaml"
    )


def _load_worktree_task_strict(root: Path, d: str) -> dict[str, Any]:
    path = root / d / "task.yaml"
    _req(
        not path.is_symlink() and path.is_file(),
        f"{d}/task.yaml is missing or not a regular file",
    )
    try:
        raw = path.read_bytes()
    except OSError as err:
        raise ValueError(f"{d}/task.yaml could not be read: {err}") from err
    return _parse_task_yaml_strict(raw, f"{d}/task.yaml")


def _task_dir(task_id: str) -> str:
    _req(bool(re.fullmatch(r"TASK-[A-Z0-9][A-Z0-9-]*", task_id)), "invalid task ID")
    return f".ai/tasks/{task_id}"


def _verify_closeout_impl(
    root: Path, base: str, head: str, task_id: str, *, reject_other_paths: bool
) -> None:
    d = _task_dir(task_id)
    expected_paths = {f"{d}/task.yaml", f"{d}/events.jsonl"}
    with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
        if reject_other_paths:
            forks = _merge_bases(root, base, head)
            _req(len(forks) == 1, f"{task_id}: ambiguous PR merge base between target and head")
            fork = forks[0]
            changed = _diff_paths(root, fork, head, d, reject_backslashes=True)
            _req(
                changed == expected_paths,
                f"{task_id}: closeout must update only task.yaml and events.jsonl",
            )
            outside = sorted(
                _diff_paths(root, fork, head, reject_backslashes=True) - expected_paths
            )
            _req(
                not outside,
                f"{task_id}: closeout PR must not modify paths outside {d}: {', '.join(outside)}",
            )
            orig, cur = _load_task_strict(root, fork, d), _load_task_strict(root, head, d)
        else:
            fork = _git_text(root, "merge-base", base, head, encoding="ascii")
            raw = _git_bytes(root, "diff", "--no-renames", "--name-only", "-z", fork, head, "--", d)
            changed = set(filter(None, raw.decode("utf-8").split("\0")))
            _req(
                changed == expected_paths,
                f"{task_id}: closeout must update only task.yaml and events.jsonl",
            )
            orig, cur = _load_task(root, fork, d), _load_task(root, head, d)
        ident = _git_text(root, "show", f"{base}:.ai/repository-id")
        ok_o = (orig["task_id"], orig["repository_id"], orig["current_state"]) == (
            task_id,
            ident,
            "APPROVED_FOR_MERGE",
        )
        _req(ok_o, f"{task_id}: base task must be approved and belong to this repository")
        prev, hist = (
            _git_bytes(root, "show", f"{fork}:{d}/events.jsonl"),
            _git_bytes(root, "show", f"{head}:{d}/events.jsonl"),
        )
        _req(
            hist.startswith(prev) and len(hist[len(prev) :].splitlines()) == 1,
            f"{task_id}: expected exactly one appended merge event",
        )
        events = [json.loads(ln) for ln in hist.splitlines()]
        _req(
            replay_events(events, task_id=task_id) == "MERGED",
            f"{task_id}: closeout history did not reach MERGED",
        )
        last = events[-1]
        ok_l = last["event_type"] == "merge_recorded" and last["from_state"] == "APPROVED_FOR_MERGE"
        ok_c = cur == {**orig, "current_state": "MERGED", "updated_at": last["occurred_at"]}
        _req(ok_l and ok_c, f"{task_id}: expected the native close transition")
        merge = last["payload"].get("merge_commit")
        _req(
            isinstance(merge, str)
            and last["payload"] == {"result": "merged", "merge_commit": merge},
            f"{task_id}: expected the native merge event payload",
        )
        require_merge_commit(
            root, merge, base_commit=orig["base_commit"], subject_commit=orig["subject_commit"]
        )
        _req(
            _git_text(root, "merge-base", merge, base, encoding="ascii") == merge,
            f"{task_id}: recorded merge is not in the target branch history",
        )


def verify_closeout(
    root: Path, base: str, head: str, task_id: str, *, reject_other_paths: bool = False
) -> None:
    """Verify a post-merge task closeout against the exact PR Git snapshots."""
    if not reject_other_paths:
        _verify_closeout_impl(root, base, head, task_id, reject_other_paths=False)
        return
    try:
        _verify_closeout_impl(root, base, head, task_id, reject_other_paths=True)
    except ValueError:
        raise
    except _STRICT_ERRORS as err:
        raise ValueError(f"{task_id}: closeout verification failed: {err}") from err


def verify_implementation_range(root: Path, base: str, head: str, task_id: str) -> None:
    """Verify an implementation PR's complete Git range against its governed task bounds."""
    try:
        _verify_implementation_range_impl(root, base, head, task_id)
    except ValueError:
        raise
    except _STRICT_ERRORS as err:
        raise ValueError(f"{task_id}: implementation range verification failed: {err}") from err


def _verify_implementation_range_impl(root: Path, base: str, head: str, task_id: str) -> None:
    with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
        d = _task_dir(task_id)
        task = _load_task_strict(root, head, d)
        ident = _git_text(root, "show", f"{base}:.ai/repository-id")
        _req(
            (task["task_id"], task["repository_id"]) == (task_id, ident),
            f"{task_id}: task must belong to this repository",
        )
        tbase, subj = task.get("base_commit"), task.get("subject_commit")
        _req(
            isinstance(tbase, str) and COMMIT_PATTERN.fullmatch(tbase) is not None,
            f"{task_id}: invalid recorded base commit",
        )
        _req(
            isinstance(subj, str) and COMMIT_PATTERN.fullmatch(subj) is not None,
            f"{task_id}: invalid recorded subject commit",
        )
        assert isinstance(tbase, str) and isinstance(subj, str)
        _req(
            _is_ancestor(root, tbase, subj) and _is_ancestor(root, subj, head),
            f"{task_id}: recorded task commits are not ancestral to PR head",
        )
        pr_forks = _merge_bases(root, base, head)
        _req(len(pr_forks) == 1, f"{task_id}: ambiguous PR merge base between target and head")
        base_forks = _merge_bases(root, base, tbase)
        _req(len(base_forks) == 1, f"{task_id}: ambiguous merge base between target and task base")
        preceding = sorted(_diff_paths(root, base_forks[0], tbase, reject_backslashes=True))
        _req(not preceding, f"{task_id}: PR changes precede task base: {', '.join(preceding)}")
        committed = _diff_paths(root, tbase, subj, reject_backslashes=True)
        attestation = _diff_paths(root, subj, head, reject_backslashes=True)
        allowed_raw = task.get("allowed_scope")
        _req(
            isinstance(allowed_raw, list)
            and bool(allowed_raw)
            and all(isinstance(p, str) for p in allowed_raw),
            f"{task_id}: invalid allowed_scope",
        )
        assert isinstance(allowed_raw, list)
        allowed = tuple(str(p) for p in allowed_raw)
        try:
            comm_sc = assess_scope(
                sorted(committed), allowed, task_id=task_id, repository_root=root, cache_patterns=()
            )
            att_sc = assess_governance_only_scope(
                sorted(attestation), task_id=task_id, repository_root=root
            )
            policy = load_policy_bundle(root)
            task_route = route_task(task, policy)
            units = parse_decision_units(task) if task_route.effective_route == "AUTO" else ()
        except _STRICT_ERRORS as err:
            raise ValueError(f"{task_id}: scope or policy check failed: {err}") from err
        _req(
            comm_sc.passed,
            f"{task_id}: committed PR paths exceed allowed scope: "
            f"{', '.join(comm_sc.out_of_scope)}",
        )
        _req(
            att_sc.passed,
            f"{task_id}: post-subject PR paths must remain governance-only: "
            f"{', '.join(att_sc.out_of_scope)}",
        )
        if task_route.effective_route == "AUTO":
            unf = [u for u in units if u.get("completed") is not True]
            r_by = {d_u.decision_unit_id: d_u.effective_route for d_u in task_route.unit_decisions}
            unit_patterns = tuple(
                str(p)
                for u in unf
                if r_by.get(str(u["decision_unit_id"])) == "AUTO"
                for p in u.get("impact_scope", [])
            )
            try:
                unit_sc = assess_scope(
                    sorted(committed),
                    unit_patterns,
                    task_id=task_id,
                    repository_root=root,
                    cache_patterns=(),
                )
            except _STRICT_ERRORS as err:
                raise ValueError(f"{task_id}: AUTO unit scope check failed: {err}") from err
            _req(
                unit_sc.passed,
                f"{task_id}: committed PR paths exceed AUTO unit scope: "
                f"{', '.join(unit_sc.out_of_scope)}",
            )
        pr_changed = _diff_paths(root, pr_forks[0], head, reject_backslashes=True)
        uncovered = sorted(pr_changed - (committed | attestation))
        _req(
            not uncovered,
            f"{task_id}: PR changes are missing from reviewed task range: {', '.join(uncovered)}",
        )


def verify_ci_evidence(root: Path, task_id: str, evidence_path: Path) -> None:
    """Verify untrusted CI evidence against the task's authoritative verification plan."""
    try:
        _verify_ci_evidence_impl(root, task_id, evidence_path)
    except ValueError:
        raise
    except _STRICT_ERRORS as err:
        raise ValueError(f"{task_id}: CI evidence verification failed: {err}") from err


def _verify_ci_evidence_impl(root: Path, task_id: str, evidence_path: Path) -> None:
    with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
        d = _task_dir(task_id)
        _req(
            not evidence_path.is_symlink() and evidence_path.is_file(),
            f"{task_id}: CI evidence must be an existing regular file",
        )
        try:
            ev = json.loads(evidence_path.read_bytes().decode("utf-8"))
            require_valid_contract("evidence", ev)
        except _STRICT_ERRORS as e:
            raise ValueError(f"{task_id}: CI evidence is invalid: {e}") from e
        _req(isinstance(ev, dict), f"{task_id}: CI evidence must be a JSON object")
        _req(ev.get("task_id") == task_id, f"{task_id}: CI evidence task_id mismatch")
        _req(ev.get("mode") == "ci", f"{task_id}: CI evidence mode must be 'ci'")
        _req(
            ev.get("conclusion") == "passed",
            f"{task_id}: CI evidence conclusion must be 'passed'",
        )
        task = _load_worktree_task_strict(root, d)
        _req(task.get("task_id") == task_id, f"{task_id}: task.yaml task_id mismatch")
        try:
            policy = load_policy_bundle(root)
            cls = read_task_json(
                root, task_id, "classification.json", contract_name="classification"
            )
            task_verif = verification_for_task(task, policy)
        except _STRICT_ERRORS as err:
            raise ValueError(f"{task_id}: policy or classification is invalid: {err}") from err
        _req(cls.get("task_id") == task_id, f"{task_id}: classification.json task_id mismatch")
        _req(
            not task_verif.blocking_reasons,
            f"{task_id}: task verification decision is blocked: "
            f"{', '.join(task_verif.blocking_reasons)}",
        )
        expected_level = cls.get("effective_verification_level")
        _req(
            expected_level in {"V0", "V1", "V2"}
            and expected_level == task_verif.verification_level
            and ev.get("verification_level") == expected_level,
            f"{task_id}: CI evidence verification level mismatch",
        )
        tbase, subj = task.get("base_commit"), task.get("subject_commit")
        _req(
            isinstance(tbase, str) and COMMIT_PATTERN.fullmatch(tbase) is not None,
            f"{task_id}: invalid recorded base commit",
        )
        _req(
            isinstance(subj, str) and COMMIT_PATTERN.fullmatch(subj) is not None,
            f"{task_id}: invalid recorded subject commit",
        )
        assert isinstance(tbase, str) and isinstance(subj, str)
        try:
            plan = parse_verification_plan(
                policy,
                VerificationContext(
                    repository_root=root,
                    task_id=task_id,
                    base_commit=tbase,
                    subject_commit=subj,
                    python=sys.executable,
                    run_id="ci-evidence-check",
                ),
                level=cast(Literal["V0", "V1", "V2"], expected_level),
                tool_available=lambda _argv: True,
            )
        except _STRICT_ERRORS as err:
            raise ValueError(f"{task_id}: verification plan is invalid: {err}") from err
        _req(plan.valid and not plan.blocking_reasons, f"{task_id}: verification plan is blocked")
        expected_checks = {chk.check_id: chk.required for chk in plan.checks}
        checks = ev.get("checks")
        _req(isinstance(checks, list), f"{task_id}: CI evidence checks must be a list")
        assert isinstance(checks, list)
        raw_ids = [
            str(c["check_id"])
            for c in checks
            if isinstance(c, dict) and isinstance(c.get("check_id"), str)
        ]
        _req(
            len(raw_ids) == len(checks) and len(raw_ids) == len(set(raw_ids)),
            f"{task_id}: CI evidence contains duplicate or invalid check_id entries",
        )
        _req(
            set(raw_ids) == set(expected_checks),
            f"{task_id}: CI evidence checks do not match planned checks",
        )
        for c in checks:
            cid = str(c["check_id"])
            exp_req = expected_checks[cid]
            _req(c.get("required") is exp_req, f"{task_id}: check {cid} required flag mismatch")
            if exp_req:
                _req(c.get("status") == "passed", f"{task_id}: required check {cid} did not pass")
            if c.get("status") == "passed":
                _req(
                    c.get("exit_code") == 0 and c.get("timed_out") is False,
                    f"{task_id}: passed check {cid} has contradictory process outcome",
                )


def verify_retained(root: Path, base: str, head: str, task_id: str) -> None:
    """Verify a retained FAILED or BLOCKED task record against the PR Git snapshots."""
    d = _task_dir(task_id)
    with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
        fork = _git_text(root, "merge-base", base, head, encoding="ascii")
        cur, ident = _load_task(root, head, d), _git_text(root, "show", f"{base}:.ai/repository-id")
        hist = _git_bytes(root, "show", f"{head}:{d}/events.jsonl")
        events = [json.loads(ln) for ln in hist.splitlines()]
        state = replay_events(events, task_id=task_id)
        ok_r = (
            state in {"FAILED", "BLOCKED"}
            and cur["current_state"] == state
            and (cur["task_id"], cur["repository_id"]) == (task_id, ident)
        )
        _req(ok_r, f"{task_id}: expected this repository's failed or blocked task")
        if not _git_bytes(root, "ls-tree", fork, "--", d):
            return
        chg = (
            _git_bytes(root, "diff", "--no-renames", "--name-status", "-z", fork, head, "--", d)
            .decode("utf-8")
            .split("\0")
        )
        statuses = dict(zip(chg[1::2], chg[::2]))
        proj = {f"{d}/{n}" for n in ("task.yaml", "approvals.json", "events.jsonl")}
        _req(
            not any(st != "A" and (st != "M" or p not in proj) for p, st in statuses.items()),
            f"{task_id}: retained originals must not be changed or deleted",
        )
        prev = _git_bytes(root, "show", f"{fork}:{d}/events.jsonl")
        _req(hist.startswith(prev), f"{task_id}: retained event history was rewritten")
        expected = _load_task(root, fork, d)
        appended = events[len(prev.splitlines()) :]
        for ev in appended:
            _req(
                expected["current_state"] == ev["from_state"],
                f"{task_id}: retained state does not match original history",
            )
            pay, kind = ev["payload"], ev["event_type"]
            if kind == "subject_commit_synchronized":
                upd = {
                    **expected,
                    "subject_commit": pay["new_subject_commit"],
                    "updated_at": ev["occurred_at"],
                }
                _req(
                    is_subject_sync_staged_patch(expected, upd, ev),
                    f"{task_id}: subject synchronization does not match the original binding",
                )
                expected = upd
            elif kind == "risk_facts_recorded":
                expected, bef, aft = apply_risk_facts(
                    expected, pay["decision_unit_id"], pay["after"]
                )
                _req(
                    bef == pay["before"] and aft == pay["after"],
                    f"{task_id}: risk facts do not match their recorded transition",
                )
            elif kind in {"spec_frozen", "ask_answered"}:
                dig = pay["spec_sha256"] if kind == "spec_frozen" else pay["specification_sha256"]
                expected = {
                    **expected,
                    "frozen_spec_sha256": dig,
                    "spec_frozen_at": ev["occurred_at"],
                }
            expected = {
                **expected,
                "current_state": ev["to_state"],
                "updated_at": ev["occurred_at"],
            }
        _req(cur == expected, f"{task_id}: retained task differs from its event projection")
        app_path = f"{d}/approvals.json"
        app_evs = {"approval_recorded", "spec_approved", "code_approved"}
        if app_path in statuses or any(ev["event_type"] in app_evs for ev in appended):
            exp_app = (
                json.loads(_git_bytes(root, "show", f"{fork}:{app_path}"))
                if _git_bytes(root, "ls-tree", fork, "--", app_path)
                else []
            )
            for ev in appended:
                if ev["event_type"] in app_evs:
                    for app in ev["payload"]["approvals"]:
                        if app not in exp_app:
                            exp_app.append(app)
            _req(
                json.loads(_git_bytes(root, "show", f"{head}:{app_path}")) == exp_app,
                f"{task_id}: approvals must preserve and append the recorded approvals",
            )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for closeout, retained, implementation-range, and CI evidence checks."""
    p = _NormalizedArgumentParser(description=__doc__)
    p.add_argument("--base", help="target branch commit SHA")
    p.add_argument("--head", help="PR head commit SHA")
    p.add_argument("--task", help="governed task ID")
    p.add_argument("--evidence", type=Path, help="CI evidence JSON path (--verify-evidence mode)")
    p.add_argument(
        "--retained", action="store_true", help="validate a retained FAILED/BLOCKED record"
    )
    p.add_argument(
        "--implementation-range",
        action="store_true",
        help="validate an implementation PR's complete Git range against its task bounds",
    )
    p.add_argument(
        "--verify-evidence",
        action="store_true",
        help="validate untrusted CI evidence against the task's authoritative verification plan",
    )
    p.add_argument(
        "--reject-other-paths",
        action="store_true",
        help="reject PR changes outside task.yaml and events.jsonl (closeout mode only)",
    )
    try:
        args = p.parse_args(argv)
        modes = [
            flag
            for flag, enabled in (
                ("--retained", args.retained),
                ("--implementation-range", args.implementation_range),
                ("--verify-evidence", args.verify_evidence),
            )
            if enabled
        ]
        if len(modes) > 1:
            raise ValueError(f"conflicting verification modes: {', '.join(modes)}")
        if not args.task:
            raise ValueError("--task is required")
        if args.verify_evidence:
            if args.reject_other_paths:
                raise ValueError("--reject-other-paths is only supported for closeout verification")
            if args.base is not None or args.head is not None:
                raise ValueError("--base and --head are not supported with --verify-evidence")
            if args.evidence is None:
                raise ValueError("--evidence is required with --verify-evidence")
            verify_ci_evidence(Path.cwd(), args.task, args.evidence)
            label = "CI evidence"
        else:
            if args.evidence is not None:
                raise ValueError("--evidence is only supported with --verify-evidence")
            if args.base is None or args.head is None:
                raise ValueError("--base and --head are required for Git snapshot verification")
            if args.reject_other_paths and (args.retained or args.implementation_range):
                raise ValueError("--reject-other-paths is only supported for closeout verification")
            if args.retained:
                verify_retained(Path.cwd(), args.base, args.head, args.task)
                label = "retained record"
            elif args.implementation_range:
                verify_implementation_range(Path.cwd(), args.base, args.head, args.task)
                label = "implementation range"
            else:
                verify_closeout(
                    Path.cwd(),
                    args.base,
                    args.head,
                    args.task,
                    reject_other_paths=args.reject_other_paths,
                )
                label = "closeout"
    except (
        ValueError,
        AiflowError,
        KeyError,
        OSError,
        subprocess.TimeoutExpired,
        yaml.YAMLError,
    ) as err:
        print(f"Ledger verification failed: {err}", file=sys.stderr)
        return 1
    print(f"Verified {label} for {args.task}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
