"""Acceptance checks for repository-local, context-scoped contract resources."""

from __future__ import annotations

import json
from contextvars import Context, copy_context
from pathlib import Path

import pytest

from aiflow import contracts, git_context

SCHEMA_URI = "https://aiflow.local/schemas/decision-unit.schema.json"


def _schemas(directory: Path, marker: str) -> Path:
    directory.mkdir(parents=True)
    common = {"$schema": "https://json-schema.org/draft/2020-12/schema"}
    (directory / "task.schema.json").write_text(
        json.dumps(
            {
                **common,
                "$id": "https://aiflow.local/schemas/task.schema.json",
                "title": marker,
                "type": "object",
                "required": ["choice"],
                "properties": {"choice": {"$ref": SCHEMA_URI}},
            }
        ),
        encoding="utf-8",
    )
    (directory / "decision-unit.schema.json").write_text(
        json.dumps({**common, "$id": SCHEMA_URI, "enum": [marker]}), encoding="utf-8"
    )
    return directory


def test_default_scope_overrides_nesting_and_contexts(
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
    with contracts.schema_directory_context(selected):
        assert (
            contracts.load_schema("task")["title"] == "selected"
            and contracts.validate_contract("task", {"choice": "selected"}) == []
        )
        assert contracts.validate_contract("task", {"choice": "default"})
        with pytest.raises(contracts.ContractValidationError):
            contracts.require_valid_contract("task", {"choice": "default"})
    assert contracts.load_schema("task")["title"] == "default"

    with (
        contracts.schema_directory_context(tmp_path / "uninitialized/.ai/schemas"),
        pytest.raises(OSError),
    ):
        contracts.load_schema("task")
    explicit = _schemas(tmp_path / "explicit", "explicit")
    with contracts.schema_directory_context(selected):
        for d in (explicit, Path("explicit")):
            assert (
                contracts.load_schema("task", d)["title"] == "explicit"
                and contracts._validate_contract_with_schema_directory(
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

    outer, inner = _schemas(tmp_path / "outer", "outer"), _schemas(tmp_path / "inner", "inner")
    before = contracts.SCHEMA_RELATIVE_DIRECTORY
    with contracts.schema_directory_context(outer):
        with (
            pytest.raises(RuntimeError, match="scope sentinel"),
            contracts.schema_directory_context(inner),
        ):
            assert (
                contracts.load_schema("task")["title"] == "inner"
                and Path.cwd() == tmp_path
                and contracts.SCHEMA_RELATIVE_DIRECTORY == before
            )
            raise RuntimeError("scope sentinel")
        assert contracts.load_schema("task")["title"] == "outer"

    first, second = _schemas(tmp_path / "first", "first"), _schemas(tmp_path / "second", "second")
    independent = Context()

    def read_second() -> str:
        with contracts.schema_directory_context(second):
            assert contracts.validate_contract("task", {"choice": "second"}) == []
            return str(contracts.load_schema("task")["title"])

    with contracts.schema_directory_context(first):
        saved = copy_context()
        assert (
            independent.run(read_second) == "second"
            and contracts.load_schema("task")["title"] == "first"
        )
    with contracts.schema_directory_context(second):
        assert (
            saved.run(contracts.load_schema, "task")["title"] == "first"
            and saved.run(contracts.validate_contract, "task", {"choice": "first"}) == []
        )
        assert contracts.load_schema("task")["title"] == "second"
    assert (
        contracts.load_schema("task")["title"] == "default"
        and independent.run(contracts.load_schema, "task")["title"] == "default"
    )
