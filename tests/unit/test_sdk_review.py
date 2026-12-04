"""Offline counterexamples for the opt-in fixed-document SDK review client."""

from __future__ import annotations

import builtins
import copy
import hashlib
import importlib
import importlib.metadata
import json
import shutil
import subprocess
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiflow import sdk_review
from tests._support import run_git, seed_tree_sha256


def commit(repository: Path, message: str, *, add: bool = True) -> str:
    if add:
        run_git(repository, "add", ".")
    run_git(
        repository,
        "-c",
        "user.name=SDK Review Tests",
        "-c",
        "user.email=sdk-review@example.invalid",
        "commit",
        "-m",
        message,
    )
    return run_git(repository, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def _repository_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, str, str]]:
    root = tmp_path_factory.mktemp("sdk-review-seed") / "repository"
    root.mkdir()
    run_git(root, "init", "--template=", "-b", "main")
    (root / "docs").mkdir()
    (root / ".gitignore").write_text("/build/\n", encoding="utf-8")
    (root / "docs/candidate.md").write_text(
        "# Contract\n\nOriginal requirement.\n", encoding="utf-8"
    )
    (root / "docs/reference.md").write_text("# Existing contract\n\nRead only.\n", encoding="utf-8")
    reference = commit(root, "docs: existing requirements")
    (root / "docs/candidate.md").write_text(
        "# Contract\n\nUpdated requirement.\n", encoding="utf-8"
    )
    candidate = commit(root, "docs: naturally required contract revision")
    expected = seed_tree_sha256(root)
    yield root, candidate, reference
    assert seed_tree_sha256(root) == expected


@pytest.fixture
def repository(tmp_path: Path, _repository_seed: tuple[Path, str, str]) -> tuple[Path, str, str]:
    seed_root, candidate, reference = _repository_seed
    root = tmp_path / "repository"
    shutil.copytree(seed_root, root, copy_function=shutil.copyfile)
    return root, candidate, reference


def request(fixture: tuple[Path, str, str], **changes: Any) -> dict[str, Any]:
    root, candidate, reference = fixture
    kw: dict[str, Any] = {
        "root": root,
        "candidate": candidate,
        "reference": reference,
        "documents": ["docs/candidate.md"],
        "reference_documents": ["docs/reference.md"],
        "question": "Does the candidate contradict the declared read-only contract?",
    }
    kw.update(changes)
    return sdk_review.prepare_request(**kw)


def report(**changes: Any) -> dict[str, Any]:
    return {"outcome": "APPROVE", "summary": "No contradiction found.", "findings": [], **changes}


def finding(**changes: Any) -> dict[str, Any]:
    return {
        "finding_id": "RF-001",
        "severity": "medium",
        "title": "The candidate conflicts with the existing requirement",
        "path": "docs/candidate.md",
        "line": 3,
        "evidence": "Candidate line 3 permits an action prohibited by the reference.",
        **changes,
    }


def arguments(fixture: tuple[Path, str, str], output: Path, *, execute: bool = False) -> list[str]:
    _root, candidate, reference = fixture
    vals = [
        "--candidate",
        candidate,
        "--reference",
        reference,
        "--document",
        "docs/candidate.md",
        "--reference-document",
        "docs/reference.md",
        "--question",
        "Check the read-only requirement against the reference.",
        "--output",
        str(output),
    ]
    return [*vals, "--execute"] if execute else vals


def runtime_result(raw: str | None = None, *, status: str = "completed") -> dict[str, Any]:
    return {
        "status": status,
        "report": json.dumps(report()) if raw is None else raw,
        "runtime_version": "0.163.0",
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "actual_model_identity": "unknown",
        "settled_cost": "unknown",
    }


def test_request_reads_fixed_blobs_and_hashes_the_supplied_prompt(
    repository: tuple[Path, str, str],
) -> None:
    root, candidate, reference = repository
    (root / "docs/candidate.md").write_text("UNCOMMITTED PRIVATE REPLACEMENT\n", encoding="utf-8")
    before = (root / "docs/candidate.md").read_bytes()
    prepared = request(repository)
    assert prepared["candidate"] == candidate and prepared["reference"] == reference
    assert (
        prepared["input_sha256"] == hashlib.sha256(prepared["prompt"].encode("utf-8")).hexdigest()
    )
    assert len(prepared["documents"]) == 2
    sel = next(v for v in prepared["documents"] if v["role"] == "candidate")
    expected = run_git(root, "show", f"{candidate}:docs/candidate.md") + "\n"
    assert sel["path"] == "docs/candidate.md" and sel["content"] == expected and sel["lines"] == 3
    assert sel["blob"] == run_git(root, "rev-parse", f"{candidate}:docs/candidate.md")
    assert sel["bytes"] == len(expected.encode("utf-8"))
    assert sel["sha256"] == hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assert expected in prepared["prompt"] and prepared["question"] in prepared["prompt"]
    assert "UNCOMMITTED PRIVATE REPLACEMENT" not in json.dumps(prepared)
    assert str(root) not in json.dumps(prepared["manifest"])
    assert (root / "docs/candidate.md").read_bytes() == before and not (root / "build").exists()


def test_same_path_at_distinct_commits_is_not_a_duplicate_selection(
    repository: tuple[Path, str, str],
) -> None:
    prepared = request(repository, reference_documents=["docs/candidate.md"])
    assert {v["role"] for v in prepared["documents"]} == {"candidate", "reference"}
    assert len({v["blob"] for v in prepared["documents"]}) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"candidate": "HEAD"},
        {"candidate": "a" * 12},
        {"candidate": "A" * 40},
        {"candidate": "0" * 40},
        {"reference": "HEAD"},
        {"reference": "a" * 12},
        {"reference": "A" * 40},
        {"reference": "0" * 40},
        {"documents": ["../docs/candidate.md"]},
        {"documents": ["/docs/candidate.md"]},
        {"documents": ["C:/docs/candidate.md"]},
        {"documents": ["docs\\candidate.md"]},
        {"documents": ["README.md"]},
        {"documents": ["docs/../docs/candidate.md"]},
        {"documents": ["docs//candidate.md"]},
        {"documents": ["docs/missing.md"]},
        {"documents": ["docs/candidate.md", "docs/candidate.md"]},
        {"reference_documents": ["docs/reference.md", "docs/reference.md"]},
        {"documents": []},
        {"question": "  "},
    ],
)
def test_request_rejects_invalid_inputs(
    repository: tuple[Path, str, str], changes: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        request(repository, **changes)


def test_request_rejects_symlink_git_entries_without_needing_windows_symlink_privileges(
    repository: tuple[Path, str, str],
) -> None:
    root, _c, _r = repository
    blob = (
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=root,
            input=b"candidate.md",
            capture_output=True,
            check=True,
            timeout=10,
        )
        .stdout.decode("ascii")
        .strip()
    )
    run_git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},docs/link.md")
    commit(root, "docs: represent a symlink entry", add=False)
    with pytest.raises(ValueError):
        request(
            repository, candidate=run_git(root, "rev-parse", "HEAD"), documents=["docs/link.md"]
        )


@pytest.mark.parametrize(
    "contents", [b"\xff", b"x" * 70_000], ids=["invalid-utf8", "too-many-bytes"]
)
def test_request_rejects_invalid_utf8_and_excess_input_bytes(
    repository: tuple[Path, str, str], contents: bytes
) -> None:
    root, _c, _r = repository
    (root / "docs/candidate.md").write_bytes(contents)
    cand = commit(root, "docs: invalid review material")
    with pytest.raises(ValueError):
        request(repository, candidate=cand)


def test_report_accepts_valid_reports(repository: tuple[Path, str, str]) -> None:
    req = request(repository)
    exp = report(outcome="REQUEST_CHANGES", findings=[finding()])
    assert sdk_review.validate_report(json.dumps(exp), req) == exp
    assert sdk_review.validate_report(json.dumps(report()), req) == report()


@pytest.mark.parametrize(
    "raw",
    [
        *[
            json.dumps(report(outcome="REQUEST_CHANGES", findings=[finding(**ch)]))
            for ch in (
                {"finding_id": "invented"},
                {"severity": "unknown"},
                {"title": " "},
                {"path": "docs/reference.md"},
                {"path": "../docs/candidate.md"},
                {"line": 0},
                {"line": 4},
                {"line": True},
                {"line": 1.0},
                {"evidence": " "},
            )
        ],
        "not json",
        "[]",
        '{"outcome":"APPROVE","outcome":"REQUEST_CHANGES","summary":"s","findings":[]}',
        json.dumps({"outcome": "APPROVE", "summary": "s"}),
        json.dumps(report(unexpected="private")),
        json.dumps(report(outcome="unknown")),
        json.dumps(report(summary=" ")),
        json.dumps(report(summary="x" * 70_000)),
        json.dumps(report(findings=[finding(), finding()])),
        json.dumps(report(findings=[finding(finding_id=f"RF-{i:03d}") for i in range(21)])),
        json.dumps(report(findings=[finding()])),
        json.dumps(report(outcome="REQUEST_CHANGES")),
    ],
    ids=[f"bad-output-{i}" for i in range(22)],
)
def test_report_rejects_invalid_outputs(repository: tuple[Path, str, str], raw: str) -> None:
    with pytest.raises(ValueError):
        sdk_review.validate_report(raw, request(repository))


def test_preview_does_not_import_sdk_start_runtime_or_create_output(
    repository: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _c, _r = repository
    monkeypatch.chdir(root)
    output = root / "build/review-preview"
    orig_imp, orig_run = builtins.__import__, subprocess.run
    cmds: list[list[str]] = []

    def guarded_import(name: str, *a: Any, **kw: Any) -> Any:
        assert not name.startswith(("codex", "openai_codex"))
        return orig_imp(name, *a, **kw)

    def guarded_run(cmd: list[str], **kw: Any) -> Any:
        cmds.append(cmd)
        assert cmd[0] == "git"
        return orig_run(cmd, **kw)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *a, **kw: pytest.fail("called SDK"))
    assert sdk_review.main(arguments(repository, output)) == 0
    assert (
        cmds and not output.exists() and not output.parent.exists() and not capsys.readouterr().err
    )


def test_execute_records_started_and_refuses_reuse(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _c, _r = repository
    monkeypatch.chdir(root)
    output = root / "build/review-success"
    calls: list[dict[str, Any]] = []
    run = subprocess.run
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    monkeypatch.setenv("AIFLOW_SDK_TEST_MARKER", "inherited")

    def read_only_git(cmd: list[str], **kw: Any) -> Any:
        assert kw["env"].get("GIT_OPTIONAL_LOCKS") == "0"
        assert kw["env"].get("AIFLOW_SDK_TEST_MARKER") == "inherited"
        return run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", read_only_git)

    def fake_sdk(prepared: dict[str, Any], _w: Path, _e: Any) -> dict[str, Any]:
        calls.append(copy.deepcopy(prepared))
        assert (
            json.loads((output / "receipt.json").read_text(encoding="utf-8"))["status"] == "started"
        )
        return runtime_result()

    monkeypatch.setattr(sdk_review, "_run_sdk", fake_sdk)
    assert sdk_review.main(arguments(repository, output, execute=True)) == 0
    receipt = json.loads((output / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "completed" and receipt["report"] == report()
    before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
    assert sdk_review.main(arguments(repository, output, execute=True)) == 1
    assert len(calls) == 1 and before == {
        p: p.read_bytes() for p in output.rglob("*") if p.is_file()
    }


@pytest.mark.parametrize("failure", ["failed", "unknown", "invalid-report", "exception"])
def test_execute_preserves_failure_receipts_and_never_replays(
    repository: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    root, _c, _r = repository
    monkeypatch.chdir(root)
    output = root / f"build/review-{failure}"
    calls = 0

    def fake_sdk(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if failure == "exception":
            raise RuntimeError("PRIVATE RUNTIME DETAIL MUST NOT APPEAR")
        return (
            runtime_result("PRIVATE MALFORMED")
            if failure == "invalid-report"
            else runtime_result(status=failure)
        )

    monkeypatch.setattr(sdk_review, "_run_sdk", fake_sdk)
    assert sdk_review.main(arguments(repository, output, execute=True)) == 1
    rpath = output / "receipt.json"
    assert json.loads(rpath.read_text(encoding="utf-8"))["status"] in {"failed", "unknown"}
    before = rpath.read_bytes()
    assert sdk_review.main(arguments(repository, output, execute=True)) == 1
    assert rpath.read_bytes() == before and calls == 1
    err = capsys.readouterr().err
    assert "PRIVATE" not in err and str(root) not in err


class DumpModel:
    def __init__(self, value: dict[str, Any]) -> None:
        self.value = value

    def model_dump(self, **_kw: Any) -> dict[str, Any]:
        return copy.deepcopy(self.value)


@pytest.fixture
def fake_sdk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    home = tmp_path / "sdk-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "programdata"))
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    st = SimpleNamespace(
        home=home,
        versions={"openai-codex": "0.163.0", "openai-codex-cli-bin": "0.163.0"},
        imports=[],
        constructors=[],
        requests=[],
        turns=[],
        run_calls=0,
        interrupt_calls=0,
        close_calls=0,
        runtime_version="0.163.0",
        account_type="chatgpt",
        config_change=lambda _v: None,
        thread_change=lambda _v: None,
        instruction_paths=[],
        result_status="completed",
        run_error=None,
        close_error=False,
        block_turn=False,
        block_startup=False,
        block_client_start=False,
        confirm_cancel=False,
        interrupt_error=False,
        approval_method=None,
        run_started=threading.Event(),
        run_release=threading.Event(),
        run_finished=threading.Event(),
        startup_started=threading.Event(),
        startup_release=threading.Event(),
        start_release=threading.Event(),
        late_close=threading.Event(),
    )
    real_imp, real_ver = importlib.import_module, importlib.metadata.version

    def version(dist: str) -> str:
        if dist not in st.versions:
            return real_ver(dist)
        if st.versions[dist] is None:
            raise importlib.metadata.PackageNotFoundError(dist)
        return str(st.versions[dist])

    class Handle:
        id = "owned-turn"

        def run(self) -> Any:
            st.run_calls += 1
            st.run_started.set()
            try:
                if st.block_turn:
                    st.run_release.wait()
                if st.run_error is not None:
                    raise st.run_error
                return SimpleNamespace(
                    status=SimpleNamespace(value=st.result_status),
                    final_response=json.dumps(report()),
                    usage=DumpModel({"input_tokens": 10, "output_tokens": 5}),
                )
            finally:
                st.run_finished.set()

        def interrupt(self) -> None:
            st.interrupt_calls += 1
            if st.interrupt_error:
                raise RuntimeError("PRIVATE INTERRUPT DETAIL")
            if st.confirm_cancel:
                st.result_status = "interrupted"
                st.run_release.set()

    class Thread:
        def __init__(self, _client: Any, identifier: str) -> None:
            assert identifier == "owned-thread"

        def turn(self, prompt: str, **kw: Any) -> Handle:
            st.turns.append({"prompt": prompt, **kw})
            if st.approval_method is not None:
                st.approval_response = st.approval_handler(st.approval_method, {})
            return Handle()

    class Client:
        def __init__(self, *, config: Any, approval_handler: Any) -> None:
            self.config = config
            st.constructors.append(config)
            st.approval_handler = approval_handler

        def start(self) -> None:
            st.startup_started.set()
            if st.block_client_start:
                st.start_release.wait()

        def initialize(self) -> Any:
            st.startup_started.set()
            if st.block_startup:
                st.startup_release.wait()
            return SimpleNamespace(serverInfo=SimpleNamespace(version=st.runtime_version))

        def request(self, method: str, params: dict[str, Any], **_kw: Any) -> Any:
            st.requests.append((method, copy.deepcopy(params)))
            if method == "account/read":
                return SimpleNamespace(
                    account=SimpleNamespace(root=SimpleNamespace(type=st.account_type))
                )
            if method == "config/read":
                cp = st.home / "config.toml"
                cfg = tomllib.loads(cp.read_text(encoding="utf-8")) if cp.is_file() else {}
                for ov in self.config.config_overrides:
                    k, sep, rv = ov.partition("=")
                    assert sep
                    dst = cfg
                    for part in k.split(".")[:-1]:
                        dst = dst.setdefault(part, {})
                    dst[k.split(".")[-1]] = tomllib.loads(f"value={rv}")["value"]
                st.effective_config = copy.deepcopy(cfg)
                st.config_change(cfg)
                return SimpleNamespace(config=DumpModel(cfg))
            assert method == "thread/start"
            started = SimpleNamespace(
                sandbox=SimpleNamespace(
                    root=SimpleNamespace(type="readOnly", network_access=False)
                ),
                approval_policy=SimpleNamespace(root=SimpleNamespace(value="never")),
                model_provider="openai",
                cwd=SimpleNamespace(root=self.config.cwd),
                instruction_sources=[SimpleNamespace(root=str(p)) for p in st.instruction_paths],
                thread=SimpleNamespace(id="owned-thread"),
                model="reported-model",
            )
            st.thread_change(started)
            return started

        def close(self) -> None:
            st.close_calls += 1
            if st.close_calls >= 2:
                st.late_close.set()
            st.run_release.set()
            st.startup_release.set()
            if st.close_error:
                raise RuntimeError("PRIVATE CLOSE DETAIL")

    st.sdk = SimpleNamespace(
        CodexConfig=lambda **kw: SimpleNamespace(**kw),
        Thread=Thread,
        ApprovalMode=SimpleNamespace(deny_all="fake-deny-all"),
        Sandbox=SimpleNamespace(read_only="fake-read-only"),
    )
    mods = {
        "openai_codex": st.sdk,
        "openai_codex.client": SimpleNamespace(CodexClient=Client),
        "openai_codex.generated.v2_all": SimpleNamespace(
            GetAccountResponse=object(), ConfigReadResponse=object(), ThreadStartResponse=object()
        ),
        "openai_codex._initialize_metadata": SimpleNamespace(
            validate_initialize_metadata=lambda v: v
        ),
    }

    def imp(name: str, pkg: str | None = None) -> Any:
        if name.startswith("openai_codex"):
            st.imports.append(name)
            return mods[name]
        return real_imp(name, pkg)

    monkeypatch.setattr(importlib.metadata, "version", version)
    monkeypatch.setattr(importlib, "import_module", imp)
    return st


def run_fake(
    fake_sdk: Any, tmp_path: Path, expected: dict[str, str] | None = None
) -> dict[str, Any]:
    return sdk_review._run_sdk(
        {"prompt": "Review the fixed supplied text.", "output_schema": sdk_review.OUTPUT_SCHEMA},
        tmp_path,
        {} if expected is None else expected,
    )


def test_runtime_uses_standard_read_only_and_codex_home(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sdk_review.sys, "platform", "win32")
    monkeypatch.setattr(
        Path, "home", classmethod(lambda _cls: (_ for _ in ()).throw(RuntimeError("no home")))
    )
    rcpt = run_fake(fake_sdk, tmp_path)
    assert (
        rcpt["status"] == "completed"
        and fake_sdk.run_calls == len(fake_sdk.turns) == 1 == fake_sdk.close_calls
    )
    params = next(p for m, p in fake_sdk.requests if m == "thread/start")
    assert (
        params["sandbox"] == "read-only"
        and params["approvalPolicy"] == "never"
        and params["ephemeral"] is True
    )
    assert fake_sdk.turns[0]["sandbox"] == fake_sdk.sdk.Sandbox.read_only
    assert fake_sdk.turns[0]["approval_mode"] == fake_sdk.sdk.ApprovalMode.deny_all


def test_execute_explicit_instruction_home_does_not_require_an_os_home(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _c, _r = repository
    home = root / "sdk-home"
    home.mkdir()
    inst = home / "AGENTS.md"
    inst.write_bytes(b"Declared global guidance.\n")
    digest = hashlib.sha256(inst.read_bytes()).hexdigest()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        Path, "home", classmethod(lambda _cls: (_ for _ in ()).throw(RuntimeError("no home")))
    )
    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *a: runtime_result())
    assert (
        sdk_review.main(
            [
                *arguments(repository, root / "build/explicit-home", execute=True),
                "--global-instructions-sha256",
                digest,
            ]
        )
        == 0
    )


def test_runtime_disables_inherited_notify_and_accepts_build_suffix(
    fake_sdk: Any, tmp_path: Path
) -> None:
    (fake_sdk.home / "config.toml").write_text(
        'notify=["private-notification-command"]\nchatgpt_base_url="https://chatgpt.com/backend-api/"\n',
        encoding="utf-8",
    )
    fake_sdk.runtime_version = "0.163.0 (stable build)"
    rcpt = run_fake(fake_sdk, tmp_path)
    assert rcpt["status"] == "completed" and rcpt["runtime_version"] == "0.163.0"
    assert fake_sdk.effective_config["notify"] == []


@pytest.mark.parametrize("change", ["notify", "endpoint"])
def test_runtime_rejects_notification_or_custom_chatgpt_endpoint(
    fake_sdk: Any, tmp_path: Path, change: str
) -> None:
    def corrupt(cfg: dict[str, Any]) -> None:
        cfg["notify" if change == "notify" else "chatgpt_base_url"] = (
            ["unexpected-command"]
            if change == "notify"
            else "https://unexpected.invalid/backend-api/"
        )

    fake_sdk.config_change = corrupt
    assert run_fake(fake_sdk, tmp_path)["status"] == "failed" and fake_sdk.turns == []


@pytest.mark.parametrize("distribution", ["openai-codex", "openai-codex-cli-bin"])
@pytest.mark.parametrize("version", [None, "0.162.0"])
def test_runtime_rejects_missing_or_wrong_packages_before_construction(
    fake_sdk: Any, tmp_path: Path, distribution: str, version: str | None
) -> None:
    fake_sdk.versions[distribution] = version
    assert run_fake(fake_sdk, tmp_path)["status"] != "completed"
    assert fake_sdk.constructors == fake_sdk.imports == fake_sdk.turns == []


@pytest.mark.parametrize(
    "name", ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_BASE_URL"]
)
def test_runtime_rejects_unexpected_billing_env(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "private-not-for-output")
    rcpt = run_fake(fake_sdk, tmp_path)
    assert (
        rcpt["status"] != "completed"
        and fake_sdk.constructors == fake_sdk.imports == fake_sdk.turns == []
    )
    assert "private-not-for-output" not in json.dumps(rcpt)


@pytest.mark.parametrize("change", ["account", "runtime", "shell", "mcp", "provider", "search"])
def test_runtime_rejects_bad_auth_or_config_before_turn(
    fake_sdk: Any, tmp_path: Path, change: str
) -> None:
    if change == "account":
        fake_sdk.account_type = "apiKey"
    elif change == "runtime":
        fake_sdk.runtime_version = "0.162.0"
    else:

        def corrupt(cfg: dict[str, Any]) -> None:
            if change == "shell":
                cfg["features"]["shell_tool"] = True
            elif change == "mcp":
                cfg["mcp_servers"] = {"unexpected": {"enabled": True}}
            elif change == "provider":
                cfg["model_provider"] = "other"
            else:
                cfg["web_search"] = "live"

        fake_sdk.config_change = corrupt
    assert run_fake(fake_sdk, tmp_path)["status"] != "completed"
    assert fake_sdk.turns == [] and fake_sdk.close_calls == 1


@pytest.mark.parametrize(
    "change", ["write", "network", "approval", "provider", "cwd", "instructions"]
)
def test_runtime_rejects_bad_thread_receipts_before_turn(
    fake_sdk: Any, tmp_path: Path, change: str
) -> None:
    def corrupt(started: Any) -> None:
        if change == "write":
            started.sandbox.root.type = "workspaceWrite"
        elif change == "network":
            started.sandbox.root.network_access = True
        elif change == "approval":
            started.approval_policy.root.value = "onRequest"
        elif change == "provider":
            started.model_provider = "other"
        elif change == "cwd":
            started.cwd.root = str(tmp_path.parent)
        else:
            started.instruction_sources = [SimpleNamespace(root=str(tmp_path / "unexpected.md"))]

    fake_sdk.thread_change = corrupt
    assert run_fake(fake_sdk, tmp_path)["status"] != "completed"
    assert fake_sdk.turns == [] and fake_sdk.close_calls == 1


def test_runtime_instruction_hash_binding_and_tamper(fake_sdk: Any, tmp_path: Path) -> None:
    inst = tmp_path / "instructions.md"
    inst.write_bytes(b"Declared global guidance.\n")
    digest = hashlib.sha256(inst.read_bytes()).hexdigest()
    fake_sdk.instruction_paths = [inst]
    rcpt = run_fake(fake_sdk, tmp_path, {str(inst): digest})
    assert rcpt["status"] == "completed" and rcpt["inherited_instruction_hashes"] == [digest]
    assert str(inst) not in json.dumps(rcpt)
    fake_sdk.thread_change = lambda _v: inst.write_bytes(b"Changed during setup.\n")
    assert run_fake(fake_sdk, tmp_path, {str(inst): digest})["status"] != "completed"


@pytest.mark.parametrize(
    ("final_status", "expected_status"),
    [("failed", "failed"), ("interrupted", "failed"), ("inProgress", "unknown")],
)
def test_runtime_preserves_noncomplete_final_results(
    fake_sdk: Any, tmp_path: Path, final_status: str, expected_status: str
) -> None:
    fake_sdk.result_status = final_status
    assert run_fake(fake_sdk, tmp_path)["status"] == expected_status
    assert fake_sdk.run_calls == len(fake_sdk.turns) == 1


@pytest.mark.parametrize("kind", ["close_error", "run_error"])
def test_runtime_errors_never_leak_or_succeed(fake_sdk: Any, tmp_path: Path, kind: str) -> None:
    if kind == "close_error":
        fake_sdk.close_error = True
    else:
        fake_sdk.run_error = RuntimeError("PRIVATE TURN DETAIL")
    rcpt = run_fake(fake_sdk, tmp_path)
    assert rcpt["status"] != "completed" and fake_sdk.run_calls == len(fake_sdk.turns) == 1
    assert "PRIVATE" not in json.dumps(rcpt)


def shorten_sdk_deadline(
    monkeypatch: pytest.MonkeyPatch, fake_sdk: Any, expired_wait: int
) -> list[float | None]:
    waits: list[float | None] = []

    class DeadlineEvent:
        def __init__(self) -> None:
            self.event = threading.Event()

        def set(self) -> None:
            self.event.set()

        def is_set(self) -> bool:
            return self.event.is_set()

        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout)
            if timeout == expired_wait:
                if timeout == 120:
                    assert fake_sdk.run_started.wait(1)
                elif timeout == 30:
                    assert fake_sdk.startup_started.wait(1)
                return False
            if timeout == 10 and not fake_sdk.confirm_cancel:
                return False
            return self.event.wait(None if timeout is None else min(timeout, 1))

    monkeypatch.setattr(
        sdk_review,
        "threading",
        SimpleNamespace(Thread=threading.Thread, Event=DeadlineEvent, Lock=threading.Lock),
    )
    return waits


@pytest.mark.parametrize("confirmed", [False, True])
def test_runtime_deadline_interrupts_only_owned_turn(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    fake_sdk.block_turn, fake_sdk.confirm_cancel = True, confirmed
    waits = shorten_sdk_deadline(monkeypatch, fake_sdk, 120)
    try:
        rcpt = run_fake(fake_sdk, tmp_path)
    finally:
        fake_sdk.run_release.set()
    assert rcpt["status"] == ("failed" if confirmed else "unknown")
    assert (
        rcpt["timeout"] is True
        and rcpt["cancel_requested"] is True
        and rcpt["cancel_confirmed"] is confirmed
    )
    assert (
        rcpt["report"] is None
        and fake_sdk.run_calls
        == len(fake_sdk.turns)
        == fake_sdk.interrupt_calls
        == 1
        == fake_sdk.close_calls
    )
    assert {120, 10, 5}.issubset(waits)


@pytest.mark.parametrize("mode", ["interrupt_err", "startup", "close"])
def test_runtime_deadlines_and_cancel_errors(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "interrupt_err":
        fake_sdk.block_turn, fake_sdk.interrupt_error, wait_s = True, True, 120
    elif mode == "startup":
        fake_sdk.block_startup, wait_s = True, 30
    else:
        wait_s = 5
    waits = shorten_sdk_deadline(monkeypatch, fake_sdk, wait_s)
    try:
        rcpt = run_fake(fake_sdk, tmp_path)
    finally:
        fake_sdk.run_release.set()
        fake_sdk.startup_release.set()
    assert rcpt["status"] == "unknown" and rcpt["report"] is None and wait_s in waits
    assert "PRIVATE" not in json.dumps(rcpt)
    if mode == "startup":
        assert fake_sdk.turns == [] and fake_sdk.interrupt_calls == 0 and 120 not in waits
    elif mode == "close":
        assert rcpt["close_error"] is True and fake_sdk.run_calls == fake_sdk.close_calls == 1


@pytest.mark.parametrize(
    "method",
    [
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "unexpected/method",
    ],
)
def test_runtime_server_side_tool_requests_rejected(
    fake_sdk: Any, tmp_path: Path, method: str
) -> None:
    fake_sdk.approval_method = method
    rcpt = run_fake(fake_sdk, tmp_path)
    assert (
        rcpt["status"] == "failed"
        and rcpt["unexpected_approval_request"] is True
        and rcpt["report"] is None
    )
    assert len(fake_sdk.turns) == 1 and fake_sdk.close_calls == 1
    if method != "unexpected/method":
        assert fake_sdk.approval_response == {"decision": "decline"}


def test_runtime_late_start_and_user_interrupt(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sdk.block_client_start = True
    shorten_sdk_deadline(monkeypatch, fake_sdk, 30)
    try:
        rcpt = run_fake(fake_sdk, tmp_path)
        assert rcpt["status"] == "unknown" and rcpt["timeout"] is True and fake_sdk.close_calls == 1
        snap = copy.deepcopy(rcpt)
        fake_sdk.start_release.set()
        assert (
            fake_sdk.late_close.wait(2)
            and fake_sdk.close_calls == 2
            and fake_sdk.turns == []
            and rcpt == snap
        )
    finally:
        fake_sdk.start_release.set()


def test_runtime_user_interrupt_cancels_once(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sdk.block_turn, fake_sdk.confirm_cancel = True, True
    shorten_sdk_deadline(monkeypatch, fake_sdk, -1)
    ev_cls = sdk_review.threading.Event
    orig_wait = ev_cls.wait
    interrupted = False

    def interrupt_once(ev: Any, timeout: float | None = None) -> bool:
        nonlocal interrupted
        if timeout == 120 and not interrupted:
            assert fake_sdk.run_started.wait(1)
            interrupted = True
            raise KeyboardInterrupt
        return bool(orig_wait(ev, timeout))

    monkeypatch.setattr(ev_cls, "wait", interrupt_once)
    try:
        rcpt = run_fake(fake_sdk, tmp_path)
    finally:
        fake_sdk.run_release.set()
    assert interrupted and rcpt["status"] == "failed" and rcpt["user_interrupted"] is True
    assert (
        rcpt["error_code"] == "SDK_REVIEW_USER_INTERRUPTED"
        and rcpt["cancel_requested"]
        and rcpt["cancel_confirmed"]
    )
    snap = copy.deepcopy(rcpt)
    assert fake_sdk.run_finished.wait(1) and rcpt == snap and str(tmp_path) not in json.dumps(rcpt)


def test_runtime_mcp_config_handling(fake_sdk: Any, tmp_path: Path) -> None:
    (fake_sdk.home / "config.toml").write_text(
        '[mcp_servers.fixture-server]\ncommand = "synthetic-command"\nenabled = true\n'
        '[mcp_servers.other_2]\ncommand = "synthetic-other"\nenabled = true\n',
        encoding="utf-8",
    )
    assert run_fake(fake_sdk, tmp_path)["status"] == "completed"
    assert fake_sdk.effective_config["mcp_servers"] == {
        "fixture-server": {"command": "synthetic-command", "enabled": False},
        "other_2": {"command": "synthetic-other", "enabled": False},
    }
    ovs = [v for v in fake_sdk.constructors[0].config_overrides if v.startswith("mcp_servers.")]
    assert set(ovs) == {
        "mcp_servers.fixture-server.enabled=false",
        "mcp_servers.other_2.enabled=false",
    }


@pytest.mark.parametrize("name", ["contains.dot", 'contains"quote'])
def test_runtime_rejects_unsupported_mcp_names(fake_sdk: Any, tmp_path: Path, name: str) -> None:
    (fake_sdk.home / "config.toml").write_text(
        f"[mcp_servers.{json.dumps(name)}]\nenabled = true\n", encoding="utf-8"
    )
    assert (
        run_fake(fake_sdk, tmp_path)["status"] == "failed"
        and fake_sdk.constructors == [] == fake_sdk.turns
    )


@pytest.mark.parametrize("supplemental", [False, True])
def test_shared_execution_receipt_and_trigger_binding(
    repository: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    supplemental: bool,
) -> None:
    root, cand, _r = repository
    prep = request(repository)
    output = root / "build/shared-review"
    binding = {
        "node": "review_context_implementation",
        "task_id": "TASK-0087",
        "context_sha256": "a" * 64,
    }
    exp = report(outcome="REQUEST_CHANGES", findings=[finding()]) if supplemental else report()
    calls = 0

    def fake(*_a: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        started = json.loads((output / "receipt.json").read_text(encoding="utf-8"))
        assert started["status"] == "started" and started.get("trigger_binding") == (
            binding if supplemental else None
        )
        return runtime_result(json.dumps(exp))

    monkeypatch.setattr(sdk_review, "_run_sdk", fake)
    rcpt = sdk_review.execute_review(
        root, prep, output, trigger_binding=binding if supplemental else None
    )
    assert (
        rcpt["status"] == "completed"
        and rcpt["report"] == exp
        and rcpt["manifest"]["candidate"] == cand
    )
    assert ("trigger_binding" in rcpt) is supplemental
    binding["task_id"] = "TASK-9999"
    if supplemental:
        assert rcpt["trigger_binding"]["task_id"] == "TASK-0087"
    with pytest.raises(ValueError):
        sdk_review.execute_review(root, prep, output)
    assert calls == 1 and capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "change",
    [{"node": "design"}, {"task_id": "TASK-87"}, {"context_sha256": "bad"}, {"authorization": "x"}],
)
def test_shared_execution_rejects_invalid_trigger_markers(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    root, _c, _r = repository
    output = root / "build/invalid-trigger"
    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *_a: pytest.fail("dispatched"))
    with pytest.raises(ValueError):
        sdk_review.execute_review(
            root,
            request(repository),
            output,
            trigger_binding={
                "node": "review_context_implementation",
                "task_id": "TASK-0087",
                "context_sha256": "a" * 64,
                **change,
            },
        )
    assert not output.exists()


@pytest.mark.parametrize("failure", ["failed", "unknown", "invalid-report", "exception"])
def test_shared_execution_preserves_failure_receipts(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root, _c, _r = repository
    output = root / f"build/shared-{failure}"
    binding = {
        "node": "review_context_implementation",
        "task_id": "TASK-0087",
        "context_sha256": "b" * 64,
    }

    def fake(*_a: Any) -> dict[str, Any]:
        if failure == "exception":
            raise RuntimeError("PRIVATE RUNTIME DETAIL")
        return (
            runtime_result("PRIVATE MALFORMED")
            if failure == "invalid-report"
            else runtime_result(status=failure)
        )

    monkeypatch.setattr(sdk_review, "_run_sdk", fake)
    if failure in {"exception", "invalid-report"}:
        with pytest.raises(ValueError) as raised:
            sdk_review.execute_review(root, request(repository), output, trigger_binding=binding)
        assert "PRIVATE" not in str(raised.value)
    else:
        assert (
            sdk_review.execute_review(root, request(repository), output, trigger_binding=binding)[
                "status"
            ]
            == failure
        )
    saved = json.loads((output / "receipt.json").read_text(encoding="utf-8"))
    assert (
        saved["status"] in {"failed", "unknown"}
        and saved["trigger_binding"] == binding
        and "report" not in saved
    )
    assert "PRIVATE" not in json.dumps(saved)


def test_standalone_execution_reuses_shared_executor(
    repository: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cand, ref = repository
    monkeypatch.chdir(root)
    output = root / "build/shared-cli"
    calls: list[Any] = []
    monkeypatch.setattr(
        sdk_review,
        "execute_review",
        lambda r, p, o, **kw: (
            calls.append((r, p, o, kw)),
            {"status": "completed", "input_sha256": p["input_sha256"]},
        )[1],
    )
    assert sdk_review.main(arguments(repository, output, execute=True)) == 0
    assert (
        calls[0][0] == root
        and calls[0][2] == output
        and calls[0][1]["candidate"] == cand
        and calls[0][1]["reference"] == ref
    )
    assert json.loads(capsys.readouterr().out) == {
        "status": "completed",
        "input_sha256": calls[0][1]["input_sha256"],
    }
