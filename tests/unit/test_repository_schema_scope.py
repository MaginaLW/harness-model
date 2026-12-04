"""Acceptance checks for repository-local, context-scoped contract resources."""

from __future__ import annotations

import json
from contextvars import Context, copy_context
from pathlib import Path
from typing import Any

import pytest

from aiflow import contracts, git_context

SCHEMA_URI = "https://aiflow.local/schemas/decision-unit.schema.json"


def _schemas(directory: Path, marker: str) -> Path:
    directory.mkdir(parents=True)
    common = {"$schema": "https://json-schema.org/draft/2020-12/schema"}
    primary = {
        **common,
        "$id": "https://aiflow.local/schemas/task.schema.json",
        "title": marker,
        "type": "object",
        "required": ["choice"],
        "properties": {"choice": {"$ref": SCHEMA_URI}},
    }
    (directory / "task.schema.json").write_text(json.dumps(primary), encoding="utf-8")
    (directory / "decision-unit.schema.json").write_text(
        json.dumps({**common, "$id": SCHEMA_URI, "enum": [marker]}), encoding="utf-8"
    )
    return directory


def _scope(d: Path) -> Any:
    return contracts.schema_directory_context(d)


def test_default_scope_overrides_and_nesting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _schemas(tmp_path / ".ai/schemas", "default")
    monkeypatch.chdir(tmp_path)
    with monkeypatch.context() as mp:
        mp.setattr(git_context, "_run_git", lambda *_a, **_k: pytest.fail("library Git"))
        assert (
            contracts.load_schema("task")["title"] == "default"
            and contracts.validate_contract("task", {"choice": "default"}) == []
        )
        contracts.require_valid_contract("task", {"choice": "default"})

    selected = _schemas(tmp_path / "repo/.ai/schemas", "selected")
    with _scope(selected):
        assert (
            contracts.load_schema("task")["title"] == "selected"
            and contracts.validate_contract("task", {"choice": "selected"}) == []
        )
        assert contracts.validate_contract("task", {"choice": "default"})
        contracts.require_valid_contract("task", {"choice": "selected"})
        with pytest.raises(contracts.ContractValidationError):
            contracts.require_valid_contract("task", {"choice": "default"})
    assert contracts.load_schema("task")["title"] == "default"

    with _scope(tmp_path / "uninitialized/.ai/schemas"):
        with pytest.raises(OSError):
            contracts.load_schema("task")
        with pytest.raises(OSError):
            contracts.validate_contract("task", {"choice": "default"})
    assert contracts.load_schema("task")["title"] == "default"

    explicit = _schemas(tmp_path / "explicit", "explicit")
    with _scope(selected):
        for d in (explicit, Path("explicit")):
            assert contracts.load_schema("task", d)["title"] == "explicit"
            assert (
                contracts._validate_contract_with_schema_directory(
                    "task", {"choice": "explicit"}, d
                )
                == []
            )
            contracts._require_valid_contract_with_schema_directory(
                "task", {"choice": "explicit"}, d
            )
            assert contracts._validate_contract_with_schema_directory(
                "task", {"choice": "selected"}, d
            )
        assert contracts.load_schema("task")["title"] == "selected"

    outer, inner = _schemas(tmp_path / "outer", "outer"), _schemas(tmp_path / "inner", "inner")
    before = contracts.SCHEMA_RELATIVE_DIRECTORY
    with _scope(outer):
        with pytest.raises(RuntimeError, match="scope sentinel"):
            with _scope(inner):
                assert (
                    contracts.load_schema("task")["title"] == "inner"
                    and Path.cwd() == tmp_path
                    and contracts.SCHEMA_RELATIVE_DIRECTORY == before
                )
                raise RuntimeError("scope sentinel")
        assert contracts.load_schema("task")["title"] == "outer"
    assert (
        contracts.load_schema("task")["title"] == "default"
        and Path.cwd() == tmp_path
        and contracts.SCHEMA_RELATIVE_DIRECTORY == before
    )


def test_independent_and_copied_contexts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _schemas(tmp_path / ".ai/schemas", "default")
    first, second = _schemas(tmp_path / "first", "first"), _schemas(tmp_path / "second", "second")
    monkeypatch.chdir(tmp_path)
    independent = Context()

    def read_second() -> str:
        with _scope(second):
            assert contracts.validate_contract("task", {"choice": "second"}) == []
            return str(contracts.load_schema("task")["title"])

    with _scope(first):
        saved = copy_context()
        assert independent.run(read_second) == "second"
        assert (
            contracts.validate_contract("task", {"choice": "first"}) == []
            and contracts.load_schema("task")["title"] == "first"
        )

    with _scope(second):
        assert saved.run(contracts.load_schema, "task")["title"] == "first"
        assert saved.run(contracts.validate_contract, "task", {"choice": "first"}) == []
        assert contracts.load_schema("task")["title"] == "second"

    assert (
        contracts.load_schema("task")["title"] == "default"
        and independent.run(contracts.load_schema, "task")["title"] == "default"
    )
