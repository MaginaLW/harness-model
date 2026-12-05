"""Verify a post-merge task closeout against the exact PR Git snapshots."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from aiflow.contracts import (
    SCHEMA_RELATIVE_DIRECTORY,
    require_valid_contract,
    schema_directory_context,
)
from aiflow.decision_units import apply_risk_facts
from aiflow.errors import AiflowError
from aiflow.state import replay_events
from aiflow.task_service import is_subject_sync_staged_patch, require_merge_commit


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


def _load_task(root: Path, rev: str, d: str) -> dict[str, Any]:
    task: dict[str, Any] = yaml.safe_load(_git_bytes(root, "show", f"{rev}:{d}/task.yaml"))
    require_valid_contract("task", task)
    return task


def _task_dir(task_id: str) -> str:
    _req(bool(re.fullmatch(r"TASK-[A-Z0-9][A-Z0-9-]*", task_id)), "invalid task ID")
    return f".ai/tasks/{task_id}"


def verify_closeout(root: Path, base: str, head: str, task_id: str) -> None:
    """Verify a post-merge task closeout against the exact PR Git snapshots."""
    d = _task_dir(task_id)
    with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
        fork = _git_text(root, "merge-base", base, head, encoding="ascii")
        raw = _git_bytes(root, "diff", "--no-renames", "--name-only", "-z", fork, head, "--", d)
        changed = set(filter(None, raw.decode("utf-8").split("\0")))
        _req(
            changed == {f"{d}/task.yaml", f"{d}/events.jsonl"},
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
    """CLI entry point for closeout and retained task ledger verification."""
    p = argparse.ArgumentParser(description=__doc__)
    for opt in ("--base", "--head", "--task"):
        p.add_argument(opt, required=True)
    p.add_argument(
        "--retained", action="store_true", help="validate a retained FAILED/BLOCKED record"
    )
    args = p.parse_args(argv)
    try:
        (verify_retained if args.retained else verify_closeout)(
            Path.cwd(), args.base, args.head, args.task
        )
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
    print(f"Verified {'retained record' if args.retained else 'closeout'} for {args.task}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
