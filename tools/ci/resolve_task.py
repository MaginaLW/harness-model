from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple, Sequence

import yaml

from aiflow.errors import ContractError
from aiflow.scope import matches_scope
from aiflow.task_service import COMMIT_PATTERN

TASK_PATTERN = re.compile(r"^\.ai/tasks/(TASK-[A-Z0-9][A-Z0-9-]*)/")


def git_bytes(root: Path, *args: str) -> bytes:
    res = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        check=False,
        timeout=20,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if res.returncode:
        raise ValueError(res.stderr.decode("utf-8", errors="replace").strip() or "Git check failed")
    return res.stdout


def _git_paths(root: Path, base: str, head: str) -> tuple[str, ...]:
    # Count both paths of a rename. The three-dot range excludes target-only changes.
    return tuple(
        p
        for p in git_bytes(
            root, "diff", "--no-renames", "--name-only", "-z", f"{base}...{head}", "--"
        )
        .decode("utf-8")
        .split("\0")
        if p
    )


def _git_path_statuses(root: Path, base: str, head: str) -> tuple[tuple[str, str], ...]:
    # Count both paths of a rename. The three-dot range excludes target-only changes.
    raw = git_bytes(
        root, "diff", "--no-renames", "--name-status", "-z", f"{base}...{head}", "--"
    ).decode("utf-8")
    if not raw:
        return ()
    tokens = (raw[:-1] if raw.endswith("\0") else raw).split("\0")
    if len(tokens) % 2:
        raise ValueError("git diff name-status output has unexpected token count")
    pairs: list[tuple[str, str]] = []
    for i in range(0, len(tokens), 2):
        status, path = tokens[i], tokens[i + 1]
        if not status or not path:
            raise ValueError("git diff name-status output contains empty status or path")
        pairs.append((status, path))
    return tuple(pairs)


def _scope_covers(allowed: object, paths: Sequence[str]) -> bool:
    if not isinstance(allowed, list) or not allowed:
        return False
    patterns: list[str] = []
    for pat in allowed:
        if not isinstance(pat, str) or not pat.strip() or pat.strip() == "**":
            return False
        patterns.append(pat)
    try:
        return all(any(matches_scope(path, pat) for pat in patterns) for path in paths)
    except ContractError:
        return False


def resolve_task_id(root: Path, base: str, head: str, explicit: str | None = None) -> str:
    if not (root / ".ai" / "repository-id").is_file():
        raise ValueError(".ai/repository-id is missing")
    req = (explicit or os.environ.get("AI_FLOW_TASK_ID", "")).strip()
    if req:
        if not re.fullmatch(r"TASK-[A-Z0-9][A-Z0-9-]*", req):
            raise ValueError("explicit task ID is invalid")
        if not (root / ".ai" / "tasks" / req).is_dir():
            raise ValueError("explicit task directory is missing")
        return req
    cands = {
        m.group(1) for p in _git_paths(root, base, head) if (m := TASK_PATTERN.match(p)) is not None
    }
    if len(cands) != 1:
        raise ValueError(
            "base-to-head diff must identify exactly one .ai/tasks/TASK-* directory; "
            "set AI_FLOW_TASK_ID when the task is intentionally explicit"
        )
    return next(iter(cands))


class PullRequestRoute(NamedTuple):
    bootstrap_active: bool
    task_id: str | None
    closeouts: tuple[str, ...]
    retained: tuple[str, ...]


def _bootstrap_active(root: Path, base: str) -> bool:
    path = ".ai/bootstrap-mode.yaml"
    if not git_bytes(root, "ls-tree", base, "--", path):
        return False
    lines = git_bytes(root, "show", f"{base}:{path}").splitlines()
    return b"mode: bootstrap_auto" in lines and b"status: active" in lines


def _governed_paths(root: Path, base: str, paths: Sequence[str]) -> set[str]:
    policy = yaml.safe_load(git_bytes(root, "show", f"{base}:.ai/policy/hard-rules.yaml"))
    for rule in policy["rules"]:
        if rule["id"] == "HARD-REVIEW-GOVERNANCE-SURFACE":
            for cond in rule["conditions"]:
                if cond["field"] == "impact_scope" and cond["operator"] == "overlaps_paths":
                    return {p for p in paths if any(matches_scope(p, pat) for pat in cond["value"])}
    raise ValueError("base policy is missing the governance scope rule")


def _task_at_commit(root: Path, head: str, task_id: str) -> dict[str, Any]:
    rec = yaml.safe_load(git_bytes(root, "show", f"{head}:.ai/tasks/{task_id}/task.yaml"))
    if not isinstance(rec, dict) or rec.get("task_id") != task_id:
        raise ValueError(f"task identity mismatch: {task_id}")
    return rec


def classify_pr(root: Path, base: str, head: str, explicit: str | None = None) -> PullRequestRoute:
    entries = _git_path_statuses(root, base, head)
    active = _bootstrap_active(root, base)
    outside = [p for _, p in entries if not TASK_PATTERN.match(p)]
    by_task: dict[str, list[tuple[str, str]]] = {}
    for st, path in entries:
        if m := TASK_PATTERN.match(path):
            by_task.setdefault(m[1], []).append((st, path))
    closeouts: list[str] = []
    retained: list[str] = []
    cands: list[str] = []
    deleted_tasks: set[str] = set()
    deleted_paths: list[str] = []
    restored_tasks: set[str] = set()
    restored_paths: list[str] = []
    recs: dict[str, dict[str, Any]] = {}
    for tid, task_entries in sorted(by_task.items()):
        if all(st == "D" for st, _ in task_entries):
            deleted_tasks.add(tid)
            deleted_paths.extend(path for _, path in task_entries)
            continue
        task_yaml_path = f".ai/tasks/{tid}/task.yaml"
        if (
            all(st == "A" for st, _ in task_entries)
            and task_yaml_path not in {p for _, p in task_entries}
            and git_bytes(root, "ls-tree", base, "--", task_yaml_path)
        ):
            rec = _task_at_commit(root, head, tid)
            if rec["current_state"] in {"MERGED", "APPROVED_FOR_MERGE"}:
                restored_tasks.add(tid)
                restored_paths.extend(path for _, path in task_entries)
                continue
        rec = _task_at_commit(root, head, tid)
        recs[tid] = rec
        st = rec["current_state"]
        (
            closeouts if st == "MERGED" else retained if st in {"FAILED", "BLOCKED"} else cands
        ).append(tid)
    needs_task = bool(cands or retained or deleted_paths or restored_paths) or (
        bool(_governed_paths(root, base, outside)) if active else bool(outside) or not closeouts
    )
    selected = None
    if needs_task:
        req = (explicit or os.environ.get("AI_FLOW_TASK_ID", "")).strip()
        if req:
            selected = resolve_task_id(root, base, head, req)
            if selected in deleted_tasks or selected in restored_tasks:
                raise ValueError("explicit task is not an implementation candidate for this PR")
            if (
                selected not in recs
                and _task_at_commit(root, head, selected)["current_state"] != "APPROVED_FOR_MERGE"
            ):
                raise ValueError("explicit task is not approved at the PR head")
            if selected in closeouts or selected in retained or (cands and selected not in cands):
                raise ValueError("explicit task is not an implementation candidate for this PR")
        elif len(cands) == 1:
            selected = cands[0]
        else:
            raise ValueError(
                "PR requires exactly one implementation task; set AI_FLOW_TASK_ID if ambiguous"
            )
        governed_task_paths = [*deleted_paths, *restored_paths]
        if governed_task_paths:
            if selected is None or selected not in cands:
                raise ValueError(
                    "deleted or restored task paths require an active implementation candidate"
                )
            if not _scope_covers(recs[selected].get("allowed_scope"), governed_task_paths):
                raise ValueError(
                    "selected task allowed_scope does not cover deleted or restored task paths"
                )
    return PullRequestRoute(active, selected, tuple(closeouts), tuple(retained))


def verify_implementation_range(root: Path, base: str, head: str, route: PullRequestRoute) -> None:
    """Require the PR's governed implementation to begin within the reviewed task range."""
    if route.task_id is None:
        return
    tbase = _task_at_commit(root, head, route.task_id).get("base_commit")
    if not isinstance(tbase, str) or not COMMIT_PATTERN.fullmatch(tbase):
        raise ValueError(f"{route.task_id}: invalid recorded base commit")
    companions = set(route.closeouts + route.retained)
    outside = sorted(
        p
        for p in _git_paths(root, base, tbase)
        if not (m := TASK_PATTERN.match(p)) or m[1] not in companions
    )
    if route.bootstrap_active and outside:
        outside = sorted(_governed_paths(root, base, outside))
    if outside:
        raise ValueError(f"{route.task_id}: PR changes precede task base: {', '.join(outside)}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Resolve task governance for CI")
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--task")
    p.add_argument("--output", type=Path)
    p.add_argument("--route", action="store_true", help="include maintenance and closeout routing")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.route:
            r = classify_pr(root, args.base, args.head, args.task)
            verify_implementation_range(root, args.base, args.head, r)
            lines = (
                f"bootstrap_active={str(r.bootstrap_active).lower()}\n"
                f"task_id={r.task_id or ''}\n"
                f"closeouts={' '.join(r.closeouts)}\n"
                f"retained={' '.join(r.retained)}\n"
            )
        else:
            lines = f"task_id={resolve_task_id(root, args.base, args.head, args.task)}\n"
    except (ValueError, KeyError, OSError, subprocess.TimeoutExpired, yaml.YAMLError) as error:
        print(str(error), file=sys.stderr)
        return 1
    if args.output is None:
        print(lines, end="")
    else:
        with args.output.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
