from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from aiflow.cli import main as cli_main
from aiflow.errors import ContractError
from aiflow.observation import Observation, parse_observation
from aiflow.observation_adapter import (
    ObservationAdapterResult,
    ObservationMode,
    load_observation_file,
    parse_observation_mode,
    run_observation,
    serialize_observation_result,
)
from aiflow.observation_decision import DecisionRoute, VerificationLevel, decide_observation
from aiflow.observation_service import ObservationApplication

ROOT, TASK_ID, BASE, SUBJECT, POLICY = Path("."), "TASK-0022", "a" * 40, "b" * 40, "c" * 64


def _obs(source: str = "cli", path: str = "src/outside.py") -> Observation:
    return parse_observation(
        {
            "schema_version": "1.0",
            "task_id": TASK_ID,
            "base_commit": BASE,
            "subject_commit": SUBJECT,
            "policy_sha256": POLICY,
            "source": source,
            "kind": "scope_out_of_bounds",
            "summary": {"paths": [path]},
        }
    )


def _dec(obs: Observation):
    return decide_observation(obs, DecisionRoute.REVIEW, VerificationLevel.V1)


@pytest.mark.parametrize(
    "content",
    [
        "not-json SECRET_VALUE",
        "[]",
        '{"schema_version":"1.0","schema_version":"1.0","secret":"SECRET_VALUE"}',
        json.dumps(
            {
                "schema_version": "1.0",
                "task_id": TASK_ID,
                "base_commit": BASE,
                "subject_commit": SUBJECT,
                "policy_sha256": POLICY,
                "source": "cli",
                "kind": "scope_out_of_bounds",
                "summary": {"paths": ["../SECRET_VALUE"]},
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "task_id": TASK_ID,
                "base_commit": BASE,
                "subject_commit": SUBJECT,
                "policy_sha256": POLICY,
                "source": "cli",
                "kind": "scope_out_of_bounds",
                "summary": {"paths": ["src/outside.py"]},
                "unknown": "SECRET_VALUE",
            }
        ),
    ],
)
def test_load_observation_file_rejects_bad_input_without_echo(tmp_path: Path, content: str) -> None:
    p = tmp_path / "observation.json"
    p.write_text(content, encoding="utf-8")
    with pytest.raises(ContractError) as err:
        load_observation_file(p)
    assert "SECRET_VALUE" not in str(err.value)


def test_load_observation_valid_and_unreadable(tmp_path: Path) -> None:
    ok = tmp_path / "ok.json"
    ok.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "task_id": TASK_ID,
                "base_commit": BASE,
                "subject_commit": SUBJECT,
                "policy_sha256": POLICY,
                "source": "cli",
                "kind": "scope_out_of_bounds",
                "summary": {"paths": ["src/outside.py"]},
            }
        ),
        encoding="utf-8",
    )
    assert load_observation_file(ok) == _obs()
    with pytest.raises(ContractError) as err:
        load_observation_file(tmp_path / "SECRET_VALUE.json")
    assert err.value.code == "OBSERVATION_INPUT_INVALID" and "SECRET_VALUE" not in str(err.value)


@pytest.mark.parametrize(
    ("mode", "source", "actor", "ledger_effect", "service"),
    [
        (ObservationMode.APPLY, "cli", "reviewer", "task_local", "apply"),
        (ObservationMode.DRY_RUN, "cli", None, "none", "evaluate"),
        (ObservationMode.CI, "ci", None, "none", "evaluate"),
    ],
)
def test_closed_modes_delegate_to_expected_service(
    monkeypatch: pytest.MonkeyPatch,
    mode: ObservationMode,
    source: str,
    actor: str | None,
    ledger_effect: str,
    service: str,
) -> None:
    obs, calls = _obs(source), []
    monkeypatch.setattr(
        "aiflow.observation_adapter.apply_observation",
        lambda *_a, **kw: (
            calls.append(("apply", kw["actor"])),
            ObservationApplication(
                _dec(obs), {"event_type": "observation_refused", "sequence": 7, "payload": {}}, None
            ),
        )[1],
    )
    monkeypatch.setattr(
        "aiflow.observation_adapter.evaluate_observation",
        lambda *_a, **_k: (calls.append(("evaluate", None)), _dec(obs))[1],
    )
    res = run_observation(ROOT, TASK_ID, obs, mode=mode, actor=actor)
    ser = serialize_observation_result(res)
    assert (
        calls == [(service, actor if service == "apply" else None)]
        and res.ledger_effect == ser["ledger_effect"] == ledger_effect
    )
    assert (
        ser["mode"] == mode.value
        and ser["decision"]["execution_allowed"] is False
        and "observation" not in ser
        and "summary" not in json.dumps(ser)
    )
    assert ser["audit_event"] == (
        {"event_type": "observation_refused", "sequence": 7}
        if mode is ObservationMode.APPLY
        else None
    )
    assert ser["escalation_event"] is None


@pytest.mark.parametrize(
    ("mode", "source", "actor", "task_id", "code"),
    [
        (ObservationMode.APPLY, "ci", "reviewer", TASK_ID, "OBSERVATION_SOURCE_MODE_MISMATCH"),
        (ObservationMode.APPLY, "cli", None, TASK_ID, "OBSERVATION_ACTOR_REQUIRED"),
        (ObservationMode.APPLY, "cli", "   ", TASK_ID, "OBSERVATION_ACTOR_REQUIRED"),
        (ObservationMode.DRY_RUN, "ci", None, TASK_ID, "OBSERVATION_SOURCE_MODE_MISMATCH"),
        (ObservationMode.DRY_RUN, "cli", "reviewer", TASK_ID, "OBSERVATION_ACTOR_FORBIDDEN"),
        (ObservationMode.CI, "cli", None, TASK_ID, "OBSERVATION_SOURCE_MODE_MISMATCH"),
        (ObservationMode.CI, "ci", "reviewer", TASK_ID, "OBSERVATION_ACTOR_FORBIDDEN"),
        (ObservationMode.CI, "ci", None, "TASK-9999", "OBSERVATION_TASK_MISMATCH"),
    ],
)
def test_invalid_combinations_fail_before_services(
    monkeypatch: pytest.MonkeyPatch,
    mode: ObservationMode,
    source: str,
    actor: str | None,
    task_id: str,
    code: str,
) -> None:
    monkeypatch.setattr(
        "aiflow.observation_adapter.apply_observation", lambda *_a, **_k: pytest.fail("apply")
    )
    monkeypatch.setattr(
        "aiflow.observation_adapter.evaluate_observation", lambda *_a, **_k: pytest.fail("evaluate")
    )
    with pytest.raises(ContractError) as err:
        run_observation(ROOT, task_id, _obs(source), mode=mode, actor=actor)
    assert err.value.code == code


def test_serializer_mode_parser_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ContractError) as err:
        parse_observation_mode("SECRET_VALUE")
    assert err.value.code == "OBSERVATION_MODE_INVALID" and "SECRET_VALUE" not in str(err.value)

    res = ObservationAdapterResult(
        TASK_ID,
        ObservationMode.APPLY,
        "task_local",
        _dec(_obs()),
        {"event_type": "observation_refused", "sequence": 7},
    )
    for ch in (
        {"ledger_effect": "none"},
        {"audit_event": {"event_type": "observation_refused", "sequence": True}},
    ):
        with pytest.raises(ContractError) as serr:
            serialize_observation_result(replace(res, **ch))  # type: ignore[arg-type]
        assert serr.value.code == "OBSERVATION_RESULT_INVALID"

    with pytest.raises(SystemExit) as caught:
        cli_main(["observe", "--help"])
    norm = " ".join(capsys.readouterr().out.split())
    assert (
        caught.value.code == 0
        and "usage: aiflow observe TASK-ID --input FILE --mode {apply,dry-run,ci} [--actor ACTOR]"
        in norm
    )
    for txt in (
        "TASK-ID required explicit task ID",
        "--input FILE required local UTF-8 observation JSON file",
        "--mode {apply,dry-run,ci} required; apply writes task audit",
        "--actor ACTOR required for apply; forbidden for dry-run and ci",
    ):
        assert txt in norm


@pytest.mark.parametrize(
    "mode", [ObservationMode.APPLY, ObservationMode.DRY_RUN, ObservationMode.CI]
)
def test_cli_emits_canonical_json_and_denies_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: ObservationMode,
) -> None:
    obs = _obs("ci" if mode is ObservationMode.CI else "cli")
    exp = ObservationAdapterResult(
        TASK_ID,
        mode,
        "task_local" if mode is ObservationMode.APPLY else "none",
        _dec(obs),
        {"event_type": "observation_refused", "sequence": 7}
        if mode is ObservationMode.APPLY
        else None,
    )
    monkeypatch.setattr("aiflow.cli.run_observation_file", lambda *_a, **_k: exp)
    argv = ["observe", TASK_ID, "--input", str(tmp_path / "obs.json"), "--mode", mode.value] + (
        ["--actor", "reviewer"] if mode is ObservationMode.APPLY else []
    )
    assert cli_main(argv) == 2
    cap = capsys.readouterr()
    ser = serialize_observation_result(exp)
    assert (
        cap.err == ""
        and json.loads(cap.out) == ser
        and cap.out
        == json.dumps(ser, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    )

    for bad in (
        ["observe"],
        ["observe", TASK_ID],
        ["observe", TASK_ID, "--input", "x.json"],
        ["observe", TASK_ID, "--input", "x.json", "--mode", "SECRET_VALUE"],
    ):
        assert cli_main(bad) == 1
        bc = capsys.readouterr()
        assert bc.out == "" and "SECRET_VALUE" not in bc.err
