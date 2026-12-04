"""Storage boundary tests for task records."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiflow import cli, storage
from aiflow.errors import ContractError, StorageError
from aiflow.storage import (
    atomic_write_json,
    atomic_write_yaml,
    read_task_json,
    read_task_yaml,
    reserve_task_id,
    resolve_task_path,
)


def test_yaml_cache_reads_equal_size_mutations_errors_and_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = tmp_path / ".ai" / "tasks" / "TASK-0001"
    t.mkdir(parents=True)
    p = t / "value.yaml"
    p.write_text("x: [original]\n", encoding="utf-8")
    read_task_yaml(tmp_path, "TASK-0001", "value.yaml")["x"].append("mut")
    assert read_task_yaml(tmp_path, "TASK-0001", "value.yaml") == {"x": ["original"]}
    st = p.stat()
    p.write_text("x: [modified]\n", encoding="utf-8")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert p.stat().st_size == st.st_size and read_task_yaml(
        tmp_path, "TASK-0001", "value.yaml"
    ) == {"x": ["modified"]}

    for rel, write_fn, code in [
        ("../value.yaml", None, "STORAGE_PATH_ESCAPE"),
        ("value.yaml", lambda x: x.unlink(), "STORAGE_READ_FAILED"),
        (
            "value.yaml",
            lambda x: x.write_text("items: [", encoding="utf-8"),
            "STORAGE_PARSE_FAILED",
        ),
    ]:
        if write_fn:
            write_fn(p)
        with pytest.raises(StorageError) as err:
            read_task_yaml(tmp_path, "TASK-0001", rel)
        assert err.value.code == code

    src = Path(__file__).resolve().parents[2]
    r2 = tmp_path / "sch"
    shutil.copytree(src / ".ai" / "schemas", r2 / ".ai" / "schemas")
    (r2 / ".ai/tasks/TASK-0001").mkdir(parents=True)
    shutil.copyfile(src / ".ai/policy/permissions.yaml", r2 / ".ai/tasks/TASK-0001/value.yaml")
    monkeypatch.chdir(r2)
    read_task_yaml(r2, "TASK-0001", "value.yaml", contract_name="policy")
    (r2 / ".ai/schemas/policy.schema.json").write_text(json.dumps({"not": {}}), encoding="utf-8")
    with pytest.raises(ContractError) as cerr:
        read_task_yaml(r2, "TASK-0001", "value.yaml", contract_name="policy")
    assert cerr.value.code == "CONTRACT_VALIDATION_FAILED"


def test_domain_error_representation_and_cli_no_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    err = StorageError("Could not store task", details={"task_id": "TASK-0001"})
    assert str(err) == "Could not store task" and err.to_dict() == {
        "code": "STORAGE_ERROR",
        "message": "Could not store task",
        "details": {"task_id": "TASK-0001"},
    }

    class FailingParser:
        def parse_args(self, _argv: object) -> None:
            raise StorageError("Readable storage failure", details={"secret": "not printed"})

    monkeypatch.setattr(cli, "build_parser", FailingParser)
    assert cli.main([]) == 1
    cap = capsys.readouterr()
    assert (
        cap.out == ""
        and cap.err == "Readable storage failure\n"
        and "Traceback" not in cap.err
        and "not printed" not in cap.err
    )


def test_task_id_reservation_paths_and_retry_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r1 = tmp_path / "first"
    assert reserve_task_id(r1) == "TASK-0001" and (r1 / ".ai/tasks/TASK-0001").is_dir()

    r2 = tmp_path / "scan"
    for n in ("TASK-0002", "TASK-0010", "TASK-nope", "TASK-1", "notes"):
        (r2 / ".ai/tasks" / n).mkdir(parents=True)
    assert (
        reserve_task_id(r2) == "TASK-0011"
        and reserve_task_id(tmp_path / "br", reserved_numbers={9, 4}) == "TASK-0010"
    )

    r3 = tmp_path / "race"
    orig, raced = storage._mkdir_reserved_directory, False

    def compete(p: Path) -> None:
        nonlocal raced
        if not raced:
            raced = True
            p.mkdir()
            raise FileExistsError(p)
        orig(p)

    monkeypatch.setattr(storage, "_mkdir_reserved_directory", compete)
    assert (
        reserve_task_id(r3) == "TASK-0002"
        and (r3 / ".ai/tasks/TASK-0001").is_dir()
        and (r3 / ".ai/tasks/TASK-0002").is_dir()
    )

    attempts = 0

    def always(_p: Path) -> None:
        nonlocal attempts
        attempts += 1
        raise FileExistsError

    monkeypatch.setattr(storage, "_mkdir_reserved_directory", always)
    with pytest.raises(StorageError, match="concurrent updates") as caught:
        reserve_task_id(tmp_path / "exhaust")
    assert attempts == 10 and caught.value.details == {"attempts": 10}


@pytest.mark.parametrize("task_id", ["TASK-1", "task-0001", "TASK-0001/child", "../TASK-0001"])
def test_resolve_rejects_invalid_task_ids(tmp_path: Path, task_id: str) -> None:
    with pytest.raises(StorageError, match="task ID") as err:
        resolve_task_path(tmp_path, task_id, "task.yaml")
    assert err.value.code == "STORAGE_INVALID_TASK_ID"


def test_resolve_rejects_escapes_and_absolute_paths(tmp_path: Path) -> None:
    for rel in ("../outside.json", Path("nested/../../outside.json")):
        with pytest.raises(StorageError, match="relative") as err:
            resolve_task_path(tmp_path, "TASK-0001", rel)
        assert err.value.code == "STORAGE_PATH_ESCAPE"
    with pytest.raises(StorageError, match="relative"):
        resolve_task_path(tmp_path, "TASK-0001", tmp_path / "outside.json")

    td, out = tmp_path / ".ai/tasks/TASK-0001", tmp_path / "outside"
    td.mkdir(parents=True)
    out.mkdir()
    link = td / "link"
    try:
        link.symlink_to(out, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            pytest.skip(f"symlink unavailable: {exc}")
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(out)],
            capture_output=True,
            check=False,
            text=True,
        )
        if res.returncode != 0:
            pytest.skip(f"junction unavailable: {res.stderr}")
    with pytest.raises(StorageError, match="escapes"):
        resolve_task_path(tmp_path, "TASK-0001", "link/value.json")


def test_atomic_writes_unicode_and_interrupted_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jt = tmp_path / "task.json"
    jt.write_text('{"old": true}\n', encoding="utf-8")
    atomic_write_json(jt, {"new": True})
    assert json.loads(jt.read_text(encoding="utf-8")) == {"new": True} and not list(
        tmp_path.glob(f".{jt.name}.*.tmp")
    )

    atomic_write_yaml(
        resolve_task_path(tmp_path, "TASK-0001", "value.yaml"),
        {"message": "中文😀\u0085middle\u2028next\u2029end"},
    )
    assert read_task_yaml(tmp_path, "TASK-0001", "value.yaml") == {
        "message": "中文😀\u0085middle\u2028next\u2029end"
    }

    yt = tmp_path / "task.yaml"
    yt.write_text("old: value\n", encoding="utf-8")
    monkeypatch.setattr(storage.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("sim")))
    with pytest.raises(StorageError, match="atomically") as err:
        atomic_write_yaml(yt, {"new": "value"})
    assert (
        err.value.code == "STORAGE_WRITE_FAILED"
        and yt.read_text(encoding="utf-8") == "old: value\n"
        and not list(tmp_path.glob(f".{yt.name}.*.tmp"))
    )


@pytest.mark.parametrize(
    ("fn", "bad", "reader"),
    [("task.json", "{not-json", read_task_json), ("task.yaml", "value: [not-yaml", read_task_yaml)],
)
def test_read_rejects_corrupt_non_utf8_and_bad_schema_version(
    tmp_path: Path, fn: str, bad: str, reader: Any
) -> None:
    p = tmp_path / ".ai/tasks/TASK-0001" / fn
    p.parent.mkdir(parents=True)
    p.write_text(bad, encoding="utf-8")
    with pytest.raises(StorageError, match="parse") as err1:
        reader(tmp_path, "TASK-0001", fn)
    assert err1.value.code == "STORAGE_PARSE_FAILED"

    raw = b"private-document-marker\xff"
    p.write_bytes(raw)
    with pytest.raises(StorageError) as err2:
        reader(tmp_path, "TASK-0001", fn)
    assert (
        err2.value.code == "STORAGE_READ_FAILED"
        and str(err2.value) == "Could not read task document"
    )
    assert err2.value.details == {"filename": fn} and isinstance(
        err2.value.__cause__, UnicodeDecodeError
    )
    assert "private-document-marker" not in json.dumps(err2.value.to_dict()) and str(
        tmp_path
    ) not in json.dumps(err2.value.to_dict())
    assert p.read_bytes() == raw

    if fn == "task.yaml":
        atomic_write_yaml(p, {"schema_version": "9.0"})
        with pytest.raises(ContractError) as err3:
            read_task_yaml(tmp_path, "TASK-0001", fn, contract_name="task")
        assert err3.value.code == "CONTRACT_VALIDATION_FAILED"
