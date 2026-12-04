"""Isolated, replayable scenario execution contracts."""

from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from aiflow.cli import main as cli_main
from aiflow.errors import ContractError
from aiflow.scope import matches_scope, normalize_repository_path
from aiflow.state import replay_events
from aiflow.storage import read_task_json, resolve_task_path
from aiflow.task_service import read_task_record_strict
from tests._support import run_git

_RUNTIME_KEYS = frozenset(
    {
        "attestation_head",
        "base_commit",
        "classified_at",
        "created_at",
        "evidence_path",
        "expires_at",
        "frozen_at",
        "merge_commit",
        "occurred_at",
        "observed_head",
        "repository_path_at_creation",
        "run_id",
        "spec_frozen_at",
        "subject_commit",
        "updated_at",
    }
)


@dataclass(frozen=True)
class ScenarioOperation:
    argv: tuple[str, ...]
    actor: str | None
    allowed_changes: tuple[str, ...]
    expected_state: str | None
    expected_gate_reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScenarioDefinition:
    scenario_id: str
    operations: tuple[ScenarioOperation, ...]


@dataclass(frozen=True)
class ScenarioRepository:
    root: Path
    initial_commit: str
    scenario_id: str


@dataclass(frozen=True)
class ScenarioCommandResult:
    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    observed_state: str | None
    gate_reason_codes: tuple[str, ...]


@dataclass(frozen=True)
class ScenarioResult:
    scenario_id: str
    task_id: str
    commands: tuple[ScenarioCommandResult, ...]
    event_states: tuple[str, ...]
    materialized_state: str
    replayed_state: str
    task: dict[str, Any]
    classification: dict[str, Any] | None
    approvals: tuple[dict[str, Any], ...]
    evidence: dict[str, Any] | None
    gate: dict[str, Any] | None

    def semantic_view(self) -> dict[str, Any]:
        val = _semantic_value(
            {
                "scenario_id": self.scenario_id,
                "task_id": self.task_id,
                "commands": [
                    {
                        "argv": r.argv,
                        "exit_code": r.exit_code,
                        "observed_state": r.observed_state,
                        "gate_reason_codes": r.gate_reason_codes,
                    }
                    for r in self.commands
                ],
                "event_states": self.event_states,
                "materialized_state": self.materialized_state,
                "replayed_state": self.replayed_state,
                "task": self.task,
                "classification": self.classification,
                "approvals": self.approvals,
                "evidence": self.evidence,
                "gate": self.gate,
            }
        )
        assert isinstance(val, dict)
        return val


def _semantic_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _semantic_value(v) for k, v in sorted(value.items()) if k not in _RUNTIME_KEYS}
    if isinstance(value, (list, tuple)):
        return [_semantic_value(i) for i in value]
    return value.name if isinstance(value, Path) else value


def _run_git(root: Path, *args: str) -> str:
    try:
        return run_git(root, *args)
    except subprocess.CalledProcessError as err:
        raise ContractError(
            "Could not prepare isolated scenario repository",
            code="SCENARIO_GIT_FAILED",
            details={"stderr": (err.stderr or "").strip()},
        ) from err


def prepare_scenario_repository(
    source_repository: Path, destination: Path, scenario_id: str
) -> ScenarioRepository:
    source, target = source_repository.resolve(), destination.resolve()
    if target.exists():
        raise ContractError(
            "Scenario destination already exists", code="SCENARIO_DESTINATION_EXISTS"
        )
    scenario = source / "examples" / "scenarios" / scenario_id
    if not scenario.is_dir():
        raise ContractError("Scenario input is missing", code="SCENARIO_INPUT_MISSING")
    target.mkdir(parents=True)
    for name in ("policy", "schemas", "templates"):
        shutil.copytree(source / ".ai" / name, target / ".ai" / name)
    shutil.copy2(source / ".ai" / "repository-id", target / ".ai" / "repository-id")
    shutil.copytree(scenario, target / "scenario")
    _run_git(target, "init")
    _run_git(target, "config", "user.name", "AI Flow Scenario Runner")
    _run_git(target, "config", "user.email", "scenario@example.invalid")
    _run_git(target, "add", ".")
    _run_git(target, "commit", "-m", f"scenario baseline: {scenario_id}")
    return ScenarioRepository(target, _run_git(target, "rev-parse", "HEAD"), scenario_id)


def _changed_paths(root: Path) -> frozenset[str]:
    res = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=root,
        capture_output=True,
        check=False,
        timeout=20,
    )
    if res.returncode != 0:
        raise ContractError("Could not inspect scenario changes", code="SCENARIO_GIT_FAILED")
    records = [i for i in res.stdout.decode("utf-8").split("\0") if i]
    paths: set[str] = set()
    idx = 0
    while idx < len(records):
        rec = records[idx]
        paths.add(rec[3:])
        if "R" in rec[:2] or "C" in rec[:2]:
            idx += 1
            if idx >= len(records):
                raise ContractError(
                    "Could not inspect scenario changes", code="SCENARIO_GIT_FAILED"
                )
            paths.add(records[idx])
        idx += 1
    return frozenset(normalize_repository_path(p) for p in paths)


def _expanded_argv(op: ScenarioOperation, task_id: str | None) -> tuple[str, ...]:
    if not op.argv:
        raise ContractError("Scenario command is empty", code="SCENARIO_OPERATION_INVALID")
    out: list[str] = []
    for v in op.argv:
        if "{task_id}" in v:
            if task_id is None:
                raise ContractError(
                    "Scenario task ID is not available", code="SCENARIO_TASK_ID_MISSING"
                )
            v = v.replace("{task_id}", task_id)
        out.append(v)
    if op.actor and "--actor" not in out:
        out.extend(("--actor", op.actor))
    return tuple(out)


def _optional_json(root: Path, task_id: str, filename: str) -> dict[str, Any] | None:
    if not resolve_task_path(root, task_id, filename).is_file():
        return None
    val = read_task_json(root, task_id, filename)
    if not isinstance(val, dict):
        raise ContractError("Scenario artifact is invalid", code="SCENARIO_ARTIFACT_INVALID")
    return val


def run_scenario(repository: ScenarioRepository, definition: ScenarioDefinition) -> ScenarioResult:
    if definition.scenario_id != repository.scenario_id or not definition.operations:
        raise ContractError("Scenario definition is invalid", code="SCENARIO_DEFINITION_INVALID")
    prev = _changed_paths(repository.root)
    if prev:
        raise ContractError(
            "Scenario repository must start clean",
            code="SCENARIO_REPOSITORY_DIRTY",
            details={"paths": sorted(prev)},
        )
    task_id: str | None = None
    cmds: list[ScenarioCommandResult] = []
    gate: dict[str, Any] | None = None
    with chdir(repository.root):
        for op in definition.operations:
            argv = _expanded_argv(op, task_id)
            out_io, err_io = StringIO(), StringIO()
            with redirect_stdout(out_io), redirect_stderr(err_io):
                rc = cli_main(argv)
            out = out_io.getvalue().strip()
            if task_id is None and argv[0] == "start" and rc == 0:
                task_id = out.splitlines()[0]
            curr = _changed_paths(repository.root)
            unexp = sorted(
                p
                for p in curr - prev
                if not (
                    (task_id and matches_scope(p, f".ai/tasks/{task_id}/**"))
                    or any(matches_scope(p, pat) for pat in op.allowed_changes)
                )
            )
            if unexp:
                raise ContractError(
                    "Scenario command changed paths outside its declaration",
                    code="SCENARIO_SCOPE_EXPANDED",
                    details={"paths": unexp},
                )
            prev = curr
            obs_state = (
                str(read_task_record_strict(repository.root, task_id).task["current_state"])
                if task_id
                else None
            )
            if op.expected_state is not None and obs_state != op.expected_state:
                raise ContractError(
                    "Scenario state did not match its declaration",
                    code="SCENARIO_STATE_MISMATCH",
                    details={"expected": op.expected_state, "observed": obs_state},
                )
            rcodes: tuple[str, ...] = ()
            if argv[0] == "gate" and out:
                parsed = json.loads(out)
                if not isinstance(parsed, dict):
                    raise ContractError(
                        "Scenario Gate output is invalid", code="SCENARIO_GATE_INVALID"
                    )
                gate = parsed
                rcodes = tuple(str(i) for i in parsed.get("reason_codes", []))
            if rcodes != op.expected_gate_reason_codes:
                raise ContractError(
                    "Scenario Gate reasons did not match its declaration",
                    code="SCENARIO_GATE_MISMATCH",
                )
            cmds.append(
                ScenarioCommandResult(argv, rc, out, err_io.getvalue().strip(), obs_state, rcodes)
            )
    if task_id is None:
        raise ContractError("Scenario did not create a task", code="SCENARIO_TASK_ID_MISSING")
    rec = read_task_record_strict(repository.root, task_id)
    apps = read_task_json(repository.root, task_id, "approvals.json")
    if not isinstance(apps, list) or not all(isinstance(i, dict) for i in apps):
        raise ContractError("Scenario approvals are invalid", code="SCENARIO_ARTIFACT_INVALID")
    return ScenarioResult(
        definition.scenario_id,
        task_id,
        tuple(cmds),
        tuple(str(e["to_state"]) for e in rec.events),
        str(rec.task["current_state"]),
        replay_events(rec.events, task_id=task_id),
        dict(rec.task),
        _optional_json(repository.root, task_id, "classification.json"),
        tuple(dict(i) for i in apps),
        _optional_json(repository.root, task_id, "evidence.json"),
        gate,
    )
