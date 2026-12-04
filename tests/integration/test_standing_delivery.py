"""Regression tests for bounded standing delivery authorization."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from test_begin_close_commands import create_repository as _build_base_repository
from test_governance_paths import _auto_unit
from test_verify_command import _plan

from aiflow import task_service, verification_service
from aiflow.cli import main
from aiflow.contracts import schema_directory_context
from aiflow.errors import PolicyError
from aiflow.policy import evaluate_action_permission, load_policy_bundle
from aiflow.storage import atomic_write_yaml, read_task_json, read_task_yaml, resolve_task_path
from aiflow.task_service import load_task_record, transition_task_record
from tests._support import seed_tree_sha256

ROOT = Path(__file__).resolve().parents[2]
ACTIONS = {"push", "merge", "deploy", "delete", "secret_export", "paid_external_call"}
OTHER_ACTIONS = ACTIONS - {"push", "merge"}

_STANDING_SEED_BASE_DIR: Path | None = None
_STANDING_SEED_ENTRIES: dict[str, tuple[Path, str]] = {}


@pytest.fixture(scope="module", autouse=True)
def _standing_module_seed_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    global _STANDING_SEED_BASE_DIR
    _STANDING_SEED_BASE_DIR = tmp_path_factory.mktemp("standing-delivery-seeds")
    _STANDING_SEED_ENTRIES.clear()
    try:
        yield
        for state, (sp, exp) in _STANDING_SEED_ENTRIES.items():
            assert seed_tree_sha256(sp) == exp, f"Standing delivery seed {state!r} mutated"
    finally:
        _STANDING_SEED_ENTRIES.clear()
        _STANDING_SEED_BASE_DIR = None


def _get_seed(state: str) -> Path:
    entry = _STANDING_SEED_ENTRIES.get(state)
    if entry is not None:
        return entry[0]
    assert _STANDING_SEED_BASE_DIR is not None
    repo = _STANDING_SEED_BASE_DIR / state / "repository"
    _build_base_repository(repo)
    if state == "started":
        with pytest.MonkeyPatch.context() as mp:
            assert _start(mp, repo) == 0
    _STANDING_SEED_ENTRIES[state] = (repo, seed_tree_sha256(repo))
    return repo


def create_repository(path: Path) -> Path:
    return Path(shutil.copytree(_get_seed("base"), path, copy_function=shutil.copyfile))


def _permissions(repo: Path) -> tuple[Path, dict[str, object]]:
    p = repo / ".ai" / "policy" / "permissions.yaml"
    val = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert isinstance(val, dict)
    return p, val


def _write_perms(p: Path, val: dict[str, object]) -> None:
    p.write_text(yaml.safe_dump(val, sort_keys=False), encoding="utf-8")


def _set_approval(val: dict[str, object], action: str, approval: str) -> None:
    next(r for r in val["rules"] if r["action"] == action)["required_approval"] = approval  # type: ignore[attr-defined]


def _set_v25(perms_path: Path, perms: dict[str, object]) -> None:
    for a in ("push", "merge"):
        _set_approval(perms, a, "action")
    perms["policy_version"] = "2.5.0"
    for name in ("hard-rules.yaml", "routing.yaml", "verification-levels.yaml"):
        p = perms_path.parent / name
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
        doc["policy_version"] = "2.5.0"
        _write_perms(p, doc)


def _start(mp: pytest.MonkeyPatch, repo: Path, *extra: str) -> int:
    mp.chdir(repo)
    return main(["start", "--objective", "bounded", "--allow", "src/**", *extra])


def test_active_policy_and_schema_standing_rules(tmp_path: Path) -> None:
    with schema_directory_context(ROOT / ".ai" / "schemas"):
        pol = load_policy_bundle(ROOT)
    for act in ACTIONS:
        dec = evaluate_action_permission(pol, act)
        assert not dec.allowed_automatically
        assert dec.required_approval == (
            "standing_or_action" if act in {"push", "merge"} else "action"
        )

    for act in ("push", "merge"):
        repo = create_repository(tmp_path / f"ok_{act}")
        p, perms = _permissions(repo)
        _set_approval(perms, act, "standing_or_action")
        _write_perms(p, perms)
        with schema_directory_context(repo / ".ai" / "schemas"):
            dec = evaluate_action_permission(load_policy_bundle(repo), act)
        assert dec.required_approval == "standing_or_action" and not dec.allowed_automatically

        repo_bad = create_repository(tmp_path / f"allow_{act}")
        pb, perms_b = _permissions(repo_bad)
        _set_approval(perms_b, act, "standing_or_action")
        next(r for r in perms_b["rules"] if r["action"] == act)["effect"] = "allow_automatic"  # type: ignore[attr-defined]
        _write_perms(pb, perms_b)
        with (
            schema_directory_context(repo_bad / ".ai" / "schemas"),
            pytest.raises(PolicyError) as err,
        ):
            load_policy_bundle(repo_bad)
        assert err.value.code == "POLICY_SCHEMA_INVALID"


@pytest.mark.parametrize("action", sorted(OTHER_ACTIONS))
def test_standing_approval_rejected_for_other_actions(tmp_path: Path, action: str) -> None:
    repo = create_repository(tmp_path / "repository")
    p, perms = _permissions(repo)
    _set_approval(perms, action, "standing_or_action")
    _write_perms(p, perms)
    with schema_directory_context(repo / ".ai" / "schemas"), pytest.raises(PolicyError) as err:
        load_policy_bundle(repo)
    assert err.value.code == "POLICY_SCHEMA_INVALID"


@pytest.mark.parametrize("with_merge", [False, True])
def test_legacy_v25_policy_loads_and_preserves_forbids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_merge: bool
) -> None:
    repo = create_repository(tmp_path / "repository")
    p, perms = _permissions(repo)
    _set_v25(p, perms)
    if with_merge:
        text = yaml.safe_dump(perms, sort_keys=False)
        push_h = "- id: PERMISSION-DENY-AUTO-PUSH\n"
        merge_b = (
            "- id: PERMISSION-DENY-AUTO-MERGE\n  priority: 680\n  action: merge\n"
            "  effect: deny_automatic\n  required_approval: action\n"
        )
        assert text.count(push_h) == text.count(merge_b) == 1
        text = text.replace(push_h, "- &push_rule\n  id: PERMISSION-DENY-AUTO-PUSH\n", 1).replace(
            merge_b,
            "- <<: *push_rule\n  id: PERMISSION-DENY-AUTO-MERGE\n"
            "  priority: 680\n  action: merge\n",
            1,
        )
        assert yaml.safe_load(text) == perms
        p.write_text(text, encoding="utf-8")
    else:
        _write_perms(p, perms)
    with schema_directory_context(repo / ".ai" / "schemas"):
        pol = load_policy_bundle(repo)
    assert evaluate_action_permission(pol, "push").required_approval == "action"
    assert _start(monkeypatch, repo) == 0
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict) and set(task["forbidden_actions"]) == ACTIONS


@pytest.mark.parametrize("explicit", [[], ["push"], ["merge"], ["push", "merge"]])
def test_new_task_preserves_explicit_and_standing_forbids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: list[str]
) -> None:
    repo = create_repository(tmp_path / "ex")
    assert _start(monkeypatch, repo, *[i for a in explicit for i in ("--forbid-action", a)]) == 0
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict) and set(task["forbidden_actions"]) == OTHER_ACTIONS | set(
        explicit
    )


@pytest.mark.parametrize("standing_action", ["push", "merge"])
def test_only_standing_action_omitted_and_existing_task_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standing_action: str
) -> None:
    repo = create_repository(tmp_path / "repo")
    p, perms = _permissions(repo)
    for a in ("push", "merge"):
        _set_approval(perms, a, "standing_or_action" if a == standing_action else "action")
    _write_perms(p, perms)
    assert _start(monkeypatch, repo) == 0
    task = read_task_yaml(repo, "TASK-0001", "task.yaml", contract_name="task")
    assert isinstance(task, dict) and set(task["forbidden_actions"]) == ACTIONS - {standing_action}

    tp = resolve_task_path(repo, "TASK-0001", "task.yaml")
    task["forbidden_actions"] = sorted(ACTIONS)
    atomic_write_yaml(tp, task)
    before = tp.read_bytes()
    assert _start(monkeypatch, repo) == 0 and tp.read_bytes() == before


@pytest.mark.parametrize("corruption", ["duplicate_rule", "standing_on_deploy", "unknown_approval"])
def test_invalid_policy_cannot_create_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    repo = create_repository(tmp_path / "repo")
    p, perms = _permissions(repo)
    if corruption == "duplicate_rule":
        perms["rules"].append(dict(perms["rules"][0]))  # type: ignore[attr-defined]
    else:
        _set_approval(
            perms,
            "deploy" if corruption == "standing_on_deploy" else "push",
            "standing_or_action" if corruption == "standing_on_deploy" else "invalid",
        )
    _write_perms(p, perms)
    assert _start(monkeypatch, repo) == 1 and not (repo / ".ai" / "tasks" / "TASK-0001").exists()


@pytest.mark.parametrize("dup", ["push_same", "push_override", "top_level", "anchored"])
def test_duplicate_yaml_keys_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dup: str
) -> None:
    repo = create_repository(tmp_path / "repo")
    p, perms = _permissions(repo)
    text = p.read_text(encoding="utf-8")
    if dup == "top_level":
        text += "\n" + yaml.safe_dump(
            {"forbidden_automatic_actions": perms["forbidden_automatic_actions"]}, sort_keys=False
        )
    else:
        cur = next(r for r in perms["rules"] if r["action"] == "push")["required_approval"]  # type: ignore[attr-defined]
        st_i, end_i = (
            text.index("  - id: PERMISSION-DENY-AUTO-PUSH"),
            text.index("\n  - id:", text.index("  - id: PERMISSION-DENY-AUTO-PUSH") + 1),
        )
        blk, orig = text[st_i:end_i], f"    required_approval: {cur}"
        if dup == "anchored":
            blk = blk.replace(
                "  - id: PERMISSION-DENY-AUTO-PUSH",
                "  - &push_rule\n    id: PERMISSION-DENY-AUTO-PUSH",
                1,
            ).replace(orig, f"{orig}\n{orig}", 1)
            text = (text[:st_i] + blk + text[end_i:]).replace(
                "  - id: PERMISSION-DENY-AUTO-MERGE",
                "  - <<: *push_rule\n    id: PERMISSION-DENY-AUTO-MERGE",
                1,
            )
            assert yaml.safe_load(text) == perms
        else:
            repl = (
                f"{orig}\n{orig}"
                if dup == "push_same"
                else "    required_approval: action\n    required_approval: standing_or_action"
            )
            text = text[:st_i] + blk.replace(orig, repl) + text[end_i:]
    p.write_text(text, encoding="utf-8")
    assert _start(monkeypatch, repo) == 1 and not (repo / ".ai" / "tasks").exists()


@pytest.mark.parametrize("kind", ["recursive_merge", "unhashable_key", "tag_single", "tag_dup"])
def test_malformed_and_value_tag_yaml_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo = create_repository(tmp_path / "repo")
    p, _ = _permissions(repo)
    text = p.read_text(encoding="utf-8")
    expected_code = "POLICY_READ_FAILED"
    if kind == "recursive_merge":
        text = text.replace(
            "  - id: PERMISSION-DENY-AUTO-PUSH",
            "  - &r\n    <<: *r\n    id: PERMISSION-DENY-AUTO-PUSH",
            1,
        )
    elif kind == "unhashable_key":
        text += "\n? [unhashable, key]\n: value\n"
    else:
        text += "\n=: value\n" + ('"=": value\n' if kind == "tag_dup" else "")
        expected_code = "POLICY_READ_FAILED" if kind == "tag_dup" else "POLICY_SCHEMA_INVALID"
    p.write_text(text, encoding="utf-8")
    with schema_directory_context(repo / ".ai" / "schemas"), pytest.raises(PolicyError) as err:
        load_policy_bundle(repo)
    assert err.value.code == expected_code
    assert (
        _start(monkeypatch, repo) == 1
        and "Traceback" not in capsys.readouterr().err
        and not (repo / ".ai" / "tasks").exists()
    )


def test_start_api_uses_target_repository_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create_repository(tmp_path / "repo")
    (repo / ".ai/schemas/policy.schema.json").write_text(json.dumps({"not": {}}), encoding="utf-8")
    monkeypatch.chdir(ROOT)
    with pytest.raises(PolicyError):
        task_service.start_task(
            repo, objective="bounded", allowed_scope=["src/**"], forbidden_actions=[]
        )
    assert not (repo / ".ai/tasks/TASK-0001").exists()


def _classified_auto(tmp_path: Path, mp: pytest.MonkeyPatch, action: str, explicit: bool) -> Path:
    key = f"classified:{action}:{explicit}"
    entry = _STANDING_SEED_ENTRIES.get(key)
    if entry is None:
        assert _STANDING_SEED_BASE_DIR is not None
        seed = _STANDING_SEED_BASE_DIR / f"seed-{len(_STANDING_SEED_ENTRIES)}" / "repository"
        shutil.copytree(_get_seed("started"), seed, copy_function=shutil.copyfile)
        with pytest.MonkeyPatch.context() as ctx_mp:
            ctx_mp.chdir(seed)
            tp = resolve_task_path(seed, "TASK-0001", "task.yaml")
            task = read_task_yaml(seed, "TASK-0001", "task.yaml", contract_name="task")
            assert isinstance(task, dict)
            task["forbidden_actions"] = sorted(OTHER_ACTIONS | ({action} if explicit else set()))
            unit = _auto_unit("TASK-0001")
            unit["planned_actions"] = [action]
            task["decision_units"] = [unit]
            atomic_write_yaml(tp, task)
            assert main(["classify", "TASK-0001", "--actor", "classifier"]) == 0
            assert (
                read_task_json(seed, "TASK-0001", "classification.json")["effective_route"]
                == "AUTO"
            )
            assert main(["freeze", "TASK-0001", "--actor", "specifier"]) == 0
        entry = (seed, seed_tree_sha256(seed))
        _STANDING_SEED_ENTRIES[key] = entry
    repo = tmp_path / "repository"
    shutil.copytree(entry[0], repo, copy_function=shutil.copyfile)
    mp.chdir(repo)
    return repo


@pytest.mark.parametrize(
    ("action", "explicit"),
    [("push", False), ("merge", False), ("push", True), ("merge", True), ("publish", True)],
)
def test_auto_begin_and_gate_reject_forbidden_declared_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    explicit: bool,
) -> None:
    repo = _classified_auto(tmp_path / "begin", monkeypatch, action, explicit)
    capsys.readouterr()
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 1
    assert "AUTO_FORBIDDEN_ACTION" in capsys.readouterr().err
    assert load_task_record(repo, "TASK-0001").task["current_state"] == "READY_TO_IMPLEMENT"

    repo_g = _classified_auto(tmp_path / "gate", monkeypatch, action, explicit)
    transition_task_record(
        repo_g,
        "TASK-0001",
        target_state="IMPLEMENTING",
        event_type="implementation_started",
        actor="fixture",
        payload={},
        satisfied_preconditions={"readiness_satisfied"},
    )
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    assert main(["gate", "TASK-0001", "--format", "json"]) == 2
    assert "GATE_SCOPE_CHANGED" in json.loads(capsys.readouterr().out)["reason_codes"]


def test_auto_gate_allows_unforbidden_edit_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _classified_auto(tmp_path, monkeypatch, "edit", False)
    assert main(["begin", "TASK-0001", "--actor", "implementer"]) == 0
    monkeypatch.setattr(verification_service, "parse_verification_plan", _plan())
    assert main(["verify", "TASK-0001", "--actor", "verifier"]) == 0
    capsys.readouterr()
    assert main(["gate", "TASK-0001", "--format", "json"]) == 0
    dec = json.loads(capsys.readouterr().out)
    assert dec["passed"] is True and dec["reason_codes"] == []
