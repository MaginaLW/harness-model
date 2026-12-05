"""Verifier-context service regression tests."""

from __future__ import annotations

import json
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiflow.errors import ContractError
from aiflow.verifier_service import (
    _acceptance_conditions,
    _diff_summary,
    canonical_json,
    context_sha256,
    current_implementer_actor,
    load_verifier_context,
    save_verifier_context,
    validate_verifier_actor,
    validate_verifier_context,
    validate_verifier_context_current,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/contracts/valid/verifier-context.json"


def _context() -> dict[str, object]:
    value = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    value["context_sha256"] = context_sha256(value)
    return value


def test_canonical_json_hash_immutability_and_staleness(tmp_path: Path) -> None:
    context = _context()
    assert canonical_json(context) == canonical_json({k: context[k] for k in reversed(context)})
    validate_verifier_context(context)

    tampered = deepcopy(context)
    tampered["content"]["goal"] = "tampered"  # type: ignore[index]
    with pytest.raises(ContractError) as caught:
        validate_verifier_context(tampered)
    assert caught.value.code == "VERIFIER_CONTEXT_HASH_INVALID"

    (tmp_path / ".ai/tasks/TASK-0001").mkdir(parents=True)
    path = save_verifier_context(tmp_path, "TASK-0001", context)
    assert (
        path.name == f"{context['context_sha256']}.json"
        and load_verifier_context(tmp_path, "TASK-0001", str(context["context_sha256"])) == context
    )
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ContractError) as caught:
        save_verifier_context(tmp_path, "TASK-0001", context)
    assert caught.value.code == "VERIFIER_CONTEXT_IMMUTABLE"

    current = deepcopy(context)
    validate_verifier_context_current(context, current)
    current["subject_commit"] = "3" * 40
    current["context_sha256"] = context_sha256(current)
    with pytest.raises(ContractError) as caught:
        validate_verifier_context_current(context, current)
    assert caught.value.code == "VERIFIER_CONTEXT_STALE"


def test_actor_validation_and_acceptance_conditions() -> None:
    events = (
        {"event_type": "implementation_started", "actor": " first "},
        {"event_type": "implementation_retried", "actor": " second "},
    )
    assert current_implementer_actor(events) == "second"
    for empty in ((), ({"event_type": "implementation_started", "actor": "  "},)):
        with pytest.raises(ContractError) as caught:
            current_implementer_actor(empty)
        assert caught.value.code == "VERIFIER_IMPLEMENTER_MISSING"

    for imp, ver, code in (
        (" ", "verifier", "VERIFIER_IMPLEMENTER_MISSING"),
        ("implementer", " ", "VERIFIER_ACTOR_REQUIRED"),
        ("same", " same ", "VERIFIER_ACTOR_NOT_INDEPENDENT"),
    ):
        with pytest.raises(ContractError) as caught:
            validate_verifier_actor(imp, ver)
        assert caught.value.code == code

    spec = (
        "# Task\n\n## 验收条件\n\n- first condition\n- second condition\n\n## 禁止动作\n\n- none\n"
    )
    assert _acceptance_conditions(spec, {}) == ["first condition", "second condition"]
    task = {
        "decision_units": [
            {"verification_methods": [" first method ", "", 3]},
            {"verification_methods": ["second method", "first method"]},
            "invalid-unit",
        ]
    }
    assert _acceptance_conditions("# no heading\n", task) == ["first method", "second method"]
    assert _acceptance_conditions("# no heading\n", {}) == [
        "Meet the frozen task specification acceptance conditions"
    ]


def test_diff_summary_success_and_failures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "aiflow.verifier_service.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=0, stdout=b"2\t1\tsrc/text.py\n-\t-\tassets/blob.bin\n"
        ),
    )
    paths, summary = _diff_summary(tmp_path, "1" * 40, "2" * 40)
    assert paths == ["assets/blob.bin", "src/text.py"] and summary == {
        "files": 2,
        "additions": 2,
        "deletions": 1,
        "binary_files": 1,
    }

    for outcome, code in [
        (subprocess.TimeoutExpired(["git"], 1), "VERIFIER_CONTEXT_DIFF_TIMEOUT"),
        (OSError("git unavailable"), "VERIFIER_CONTEXT_DIFF_FAILED"),
        (SimpleNamespace(returncode=1, stdout=b""), "VERIFIER_CONTEXT_DIFF_FAILED"),
        (SimpleNamespace(returncode=0, stdout=b"\xff"), "VERIFIER_CONTEXT_DIFF_INVALID"),
        (
            SimpleNamespace(returncode=0, stdout=b"not-a-number\t2\tfile.py\n"),
            "VERIFIER_CONTEXT_DIFF_INVALID",
        ),
    ]:
        monkeypatch.setattr(
            "aiflow.verifier_service.subprocess.run",
            lambda *_a, o=outcome, **_k: (
                (_ for _ in ()).throw(o) if isinstance(o, BaseException) else o
            ),
        )
        with pytest.raises(ContractError) as caught:
            _diff_summary(tmp_path, "1" * 40, "2" * 40)
        assert caught.value.code == code
