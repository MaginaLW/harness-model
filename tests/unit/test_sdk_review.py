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

NS = SimpleNamespace


def commit(repo: Path, msg: str, *, add: bool = True) -> str:
    if add:
        run_git(repo, "add", ".")
    run_git(repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-m", msg)
    return run_git(repo, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def _seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, str, str]]:
    root = tmp_path_factory.mktemp("sdk-review-seed") / "repository"
    root.mkdir()
    run_git(root, "init", "--template=", "-b", "main")
    (root / "docs").mkdir()
    (root / ".gitignore").write_text("/build/\n", encoding="utf-8")
    (root / "docs/candidate.md").write_text("# Contract\n\nOriginal.\n", encoding="utf-8")
    (root / "docs/reference.md").write_text("# Existing\n\nRead only.\n", encoding="utf-8")
    ref = commit(root, "docs: existing")
    (root / "docs/candidate.md").write_text("# Contract\n\nUpdated.\n", encoding="utf-8")
    cand = commit(root, "docs: revision")
    exp = seed_tree_sha256(root)
    yield root, cand, ref
    assert seed_tree_sha256(root) == exp


@pytest.fixture
def repo(tmp_path: Path, _seed: tuple[Path, str, str]) -> tuple[Path, str, str]:
    seed_root, cand, ref = _seed
    root = tmp_path / "repository"
    shutil.copytree(seed_root, root, copy_function=shutil.copyfile)
    return root, cand, ref


def req(fx: tuple[Path, str, str], **ch: Any) -> dict[str, Any]:
    root, cand, ref = fx
    kw: dict[str, Any] = {
        "root": root,
        "candidate": cand,
        "reference": ref,
        "documents": ["docs/candidate.md"],
        "reference_documents": ["docs/reference.md"],
        "question": "Does candidate contradict reference?",
        **ch,
    }
    return sdk_review.prepare_request(**kw)


def rpt(**ch: Any) -> dict[str, Any]:
    return {"outcome": "APPROVE", "summary": "No contradiction found.", "findings": [], **ch}


def fnd(**ch: Any) -> dict[str, Any]:
    return {
        "finding_id": "RF-001",
        "severity": "medium",
        "path": "docs/candidate.md",
        "line": 3,
        "title": "Conflict",
        "evidence": "Line 3 conflicts.",
        **ch,
    }


def argv(fx: tuple[Path, str, str], out: Path, *, exe: bool = False) -> list[str]:
    _, cand, ref = fx
    base = [
        "--candidate",
        cand,
        "--reference",
        ref,
        "--document",
        "docs/candidate.md",
        "--reference-document",
        "docs/reference.md",
        "--question",
        "Check contract.",
        "--output",
        str(out),
    ]
    return [*base, "--execute"] if exe else base


def rres(raw: str | None = None, *, status: str = "completed") -> dict[str, Any]:
    return {
        "status": status,
        "report": json.dumps(rpt()) if raw is None else raw,
        "runtime_version": "0.163.0",
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "actual_model_identity": "unknown",
        "settled_cost": "unknown",
    }


def test_request_and_report_validation(repo: tuple[Path, str, str]) -> None:
    root, cand, ref = repo
    (root / "docs/candidate.md").write_text("UNCOMMITTED PRIVATE\n", encoding="utf-8")
    prep = req(repo)
    assert prep["candidate"] == cand and prep["reference"] == ref
    assert prep["input_sha256"] == hashlib.sha256(prep["prompt"].encode()).hexdigest()
    sel = next(v for v in prep["documents"] if v["role"] == "candidate")
    exp = run_git(root, "show", f"{cand}:docs/candidate.md") + "\n"
    assert (sel["path"], sel["content"], sel["lines"]) == ("docs/candidate.md", exp, 3)
    assert "UNCOMMITTED PRIVATE" not in json.dumps(prep)
    assert str(root) not in json.dumps(prep["manifest"])
    same = req(repo, reference_documents=["docs/candidate.md"])
    assert {v["role"] for v in same["documents"]} == {"candidate", "reference"}

    for ch in (
        {"candidate": "HEAD"},
        {"candidate": "0" * 40},
        {"reference": "0" * 40},
        {"documents": ["../docs/candidate.md"]},
        {"documents": ["/docs/candidate.md"]},
        {"documents": ["README.md"]},
        {"documents": ["docs/missing.md"]},
        {"documents": ["docs/candidate.md", "docs/candidate.md"]},
        {"documents": []},
        {"question": "  "},
    ):
        with pytest.raises(ValueError):
            req(repo, **ch)

    blob = (
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=root,
            input=b"candidate.md",
            capture_output=True,
            check=True,
            timeout=10,
        )
        .stdout.decode()
        .strip()
    )
    run_git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},docs/link.md")
    sym = commit(root, "docs: symlink", add=False)
    with pytest.raises(ValueError):
        req(repo, candidate=sym, documents=["docs/link.md"])
    for raw_b in (b"\xff", b"x" * 70_000):
        (root / "docs/candidate.md").write_bytes(raw_b)
        with pytest.raises(ValueError):
            req(repo, candidate=commit(root, "docs: invalid"))

    exp_req = rpt(outcome="REQUEST_CHANGES", findings=[fnd()])
    assert sdk_review.validate_report(json.dumps(exp_req), prep) == exp_req
    assert sdk_review.validate_report(json.dumps(rpt()), prep) == rpt()
    bad_rpt = [
        *[
            json.dumps(rpt(outcome="REQUEST_CHANGES", findings=[fnd(**c)]))
            for c in (
                {"finding_id": "bad"},
                {"severity": "unknown"},
                {"title": " "},
                {"path": "docs/reference.md"},
                {"line": 0},
                {"line": True},
                {"evidence": " "},
            )
        ],
        "not json",
        '{"outcome":"APPROVE","outcome":"REQUEST_CHANGES","summary":"s","findings":[]}',
        json.dumps({"outcome": "APPROVE", "summary": "s"}),
        json.dumps(rpt(unexpected="x")),
        json.dumps(rpt(outcome="unknown")),
        json.dumps(rpt(summary=" ")),
        json.dumps(rpt(findings=[fnd(), fnd()])),
        json.dumps(rpt(findings=[fnd()])),
        json.dumps(rpt(outcome="REQUEST_CHANGES")),
    ]
    for raw in bad_rpt:
        with pytest.raises(ValueError):
            sdk_review.validate_report(raw, prep)


def test_preview_and_execute_receipts(
    repo: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _, _ = repo
    monkeypatch.chdir(root)
    out = root / "build/review-preview"
    orig_imp, orig_run = builtins.__import__, subprocess.run

    def g_imp(name: str, *a: Any, **kw: Any) -> Any:
        assert not name.startswith(("codex", "openai_codex"))
        return orig_imp(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", g_imp)
    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *a, **kw: pytest.fail("called SDK"))
    assert sdk_review.main(argv(repo, out)) == 0
    assert not out.exists() and not capsys.readouterr().err
    monkeypatch.undo()
    monkeypatch.chdir(root)

    out_ok = root / "build/review-success"
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    monkeypatch.setenv("AIFLOW_SDK_TEST_MARKER", "inherited")

    def ro_git(cmd: list[str], **kw: Any) -> Any:
        assert kw["env"].get("GIT_OPTIONAL_LOCKS") == "0"
        assert kw["env"].get("AIFLOW_SDK_TEST_MARKER") == "inherited"
        return orig_run(cmd, **kw)

    def fake_ok(prep: dict[str, Any], _w: Any, _e: Any) -> dict[str, Any]:
        calls.append(copy.deepcopy(prep))
        assert json.loads((out_ok / "receipt.json").read_text())["status"] == "started"
        return rres()

    monkeypatch.setattr(subprocess, "run", ro_git)
    monkeypatch.setattr(sdk_review, "_run_sdk", fake_ok)
    assert sdk_review.main(argv(repo, out_ok, exe=True)) == 0
    rcpt = json.loads((out_ok / "receipt.json").read_text(encoding="utf-8"))
    assert rcpt["status"] == "completed" and rcpt["report"] == rpt()
    before = {p: p.read_bytes() for p in out_ok.rglob("*") if p.is_file()}
    assert sdk_review.main(argv(repo, out_ok, exe=True)) == 1
    assert len(calls) == 1 and before == {
        p: p.read_bytes() for p in out_ok.rglob("*") if p.is_file()
    }


@pytest.mark.parametrize("failure", ["failed", "invalid-report", "exception"])
def test_execute_failure_receipts_never_replay(
    repo: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    root, _, _ = repo
    monkeypatch.chdir(root)
    out, calls = root / f"build/review-{failure}", 0

    def fake(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if failure == "exception":
            raise RuntimeError("PRIVATE RUNTIME DETAIL")
        return rres("PRIVATE MALFORMED") if failure == "invalid-report" else rres(status=failure)

    monkeypatch.setattr(sdk_review, "_run_sdk", fake)
    assert sdk_review.main(argv(repo, out, exe=True)) == 1
    rpath = out / "receipt.json"
    assert json.loads(rpath.read_text(encoding="utf-8"))["status"] in {"failed", "unknown"}
    bef = rpath.read_bytes()
    assert (
        sdk_review.main(argv(repo, out, exe=True)) == 1 and rpath.read_bytes() == bef and calls == 1
    )
    err = capsys.readouterr().err
    assert "PRIVATE" not in err and str(root) not in err


class _Dump:
    def __init__(self, v: dict[str, Any]) -> None:
        self.v = v

    def model_dump(self, **_kw: Any) -> dict[str, Any]:
        return copy.deepcopy(self.v)


@pytest.fixture
def fake_sdk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    home = tmp_path / "sdk-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "programdata"))
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    st = NS(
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

    def ver(dist: str) -> str:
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
                return NS(
                    status=NS(value=st.result_status),
                    final_response=json.dumps(rpt()),
                    usage=_Dump({"input_tokens": 10, "output_tokens": 5}),
                )
            finally:
                st.run_finished.set()

        def interrupt(self) -> None:
            st.interrupt_calls += 1
            if st.interrupt_error:
                raise RuntimeError("PRIVATE INTERRUPT")
            if st.confirm_cancel:
                st.result_status = "interrupted"
                st.run_release.set()

    class Thread:
        def __init__(self, _c: Any, tid: str) -> None:
            assert tid == "owned-thread"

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
            return NS(serverInfo=NS(version=st.runtime_version))

        def request(self, method: str, params: dict[str, Any], **_kw: Any) -> Any:
            st.requests.append((method, copy.deepcopy(params)))
            if method == "account/read":
                return NS(account=NS(root=NS(type=st.account_type)))
            if method == "config/read":
                cp = st.home / "config.toml"
                cfg = tomllib.loads(cp.read_text(encoding="utf-8")) if cp.is_file() else {}
                for ov in self.config.config_overrides:
                    k, _, rv = ov.partition("=")
                    dst = cfg
                    for part in k.split(".")[:-1]:
                        dst = dst.setdefault(part, {})
                    dst[k.split(".")[-1]] = tomllib.loads(f"value={rv}")["value"]
                st.effective_config = copy.deepcopy(cfg)
                st.config_change(cfg)
                return NS(config=_Dump(cfg))
            started = NS(
                sandbox=NS(root=NS(type="readOnly", network_access=False)),
                approval_policy=NS(root=NS(value="never")),
                model_provider="openai",
                cwd=NS(root=self.config.cwd),
                instruction_sources=[NS(root=str(p)) for p in st.instruction_paths],
                thread=NS(id="owned-thread"),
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
                raise RuntimeError("PRIVATE CLOSE")

    st.sdk = NS(
        CodexConfig=lambda **kw: NS(**kw),
        Thread=Thread,
        ApprovalMode=NS(deny_all="fake-deny-all"),
        Sandbox=NS(read_only="fake-read-only"),
    )
    mods = {
        "openai_codex": st.sdk,
        "openai_codex.client": NS(CodexClient=Client),
        "openai_codex.generated.v2_all": NS(
            GetAccountResponse=object(), ConfigReadResponse=object(), ThreadStartResponse=object()
        ),
        "openai_codex._initialize_metadata": NS(validate_initialize_metadata=lambda v: v),
    }

    def imp(n: str, p: str | None = None) -> Any:
        if n.startswith("openai_codex"):
            st.imports.append(n)
            return mods[n]
        return real_imp(n, p)

    monkeypatch.setattr(importlib.metadata, "version", ver)
    monkeypatch.setattr(importlib, "import_module", imp)
    return st


def run_fake(fx: Any, tmp: Path, exp: dict[str, str] | None = None) -> dict[str, Any]:
    return sdk_review._run_sdk(
        {"prompt": "Review supplied text.", "output_schema": sdk_review.OUTPUT_SCHEMA},
        tmp,
        {} if exp is None else exp,
    )


def test_runtime_standard_instructions_and_notify(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: tuple[Path, str, str]
) -> None:
    monkeypatch.setattr(sdk_review.sys, "platform", "win32")
    monkeypatch.setattr(
        Path, "home", classmethod(lambda _c: (_ for _ in ()).throw(RuntimeError("x")))
    )
    rcpt = run_fake(fake_sdk, tmp_path)
    assert rcpt["status"] == "completed" and fake_sdk.run_calls == fake_sdk.close_calls == 1
    params = next(p for m, p in fake_sdk.requests if m == "thread/start")
    assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
    assert params["ephemeral"] is True

    (fake_sdk.home / "config.toml").write_text(
        'notify=["private"]\nchatgpt_base_url="https://chatgpt.com/backend-api/"\n',
        encoding="utf-8",
    )
    fake_sdk.runtime_version = "0.163.0 (stable build)"
    r2 = run_fake(fake_sdk, tmp_path)
    assert r2["status"] == "completed" and r2["runtime_version"] == "0.163.0"
    assert fake_sdk.effective_config["notify"] == []

    inst = tmp_path / "instructions.md"
    inst.write_bytes(b"Declared global guidance.\n")
    dig = hashlib.sha256(inst.read_bytes()).hexdigest()
    fake_sdk.instruction_paths, fake_sdk.runtime_version = [inst], "0.163.0"
    r3 = run_fake(fake_sdk, tmp_path, {str(inst): dig})
    assert r3["status"] == "completed" and r3["inherited_instruction_hashes"] == [dig]
    fake_sdk.thread_change = lambda _v: inst.write_bytes(b"Changed.\n")
    assert run_fake(fake_sdk, tmp_path, {str(inst): dig})["status"] != "completed"

    root, _, _ = repo
    ehome = root / "sdk-home"
    ehome.mkdir()
    einst = ehome / "AGENTS.md"
    einst.write_bytes(b"Declared global guidance.\n")
    edig = hashlib.sha256(einst.read_bytes()).hexdigest()
    monkeypatch.setenv("CODEX_HOME", str(ehome))
    monkeypatch.chdir(root)
    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *a: rres())
    cmd = [*argv(repo, root / "build/eh", exe=True), "--global-instructions-sha256", edig]
    assert sdk_review.main(cmd) == 0


def test_runtime_rejections_and_mcp_handling(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for ch in ("account", "runtime", "shell", "mcp", "provider", "search", "notify", "endpoint"):
        fake_sdk.account_type, fake_sdk.runtime_version = "chatgpt", "0.163.0"
        fake_sdk.config_change = lambda _cfg: None
        if ch == "account":
            fake_sdk.account_type = "apiKey"
        elif ch == "runtime":
            fake_sdk.runtime_version = "0.162.0"
        else:
            k, v = {
                "shell": ("features", {"shell_tool": True}),
                "mcp": ("mcp_servers", {"unexpected": {"enabled": True}}),
                "provider": ("model_provider", "other"),
                "search": ("web_search", "live"),
                "notify": ("notify", ["x"]),
                "endpoint": ("chatgpt_base_url", "https://unexpected.invalid/backend-api/"),
            }[ch]
            fake_sdk.config_change = lambda cfg, key=k, val=v: cfg.__setitem__(key, val)
        assert run_fake(fake_sdk, tmp_path)["status"] != "completed" and fake_sdk.turns == []
    fake_sdk.config_change = lambda _cfg: None

    for ch in ("write", "network", "approval", "provider", "cwd", "inst"):

        def corrupt(s: Any, mode: str = ch) -> None:
            if mode == "write":
                s.sandbox.root.type = "workspaceWrite"
            elif mode == "network":
                s.sandbox.root.network_access = True
            elif mode == "approval":
                s.approval_policy.root.value = "onRequest"
            elif mode == "provider":
                s.model_provider = "other"
            elif mode == "cwd":
                s.cwd.root = str(tmp_path.parent)
            else:
                s.instruction_sources = [NS(root=str(tmp_path / "unexpected.md"))]

        fake_sdk.thread_change = corrupt
        assert run_fake(fake_sdk, tmp_path)["status"] != "completed" and fake_sdk.turns == []
    fake_sdk.thread_change = lambda _s: None

    fake_sdk.constructors.clear()
    (fake_sdk.home / "config.toml").write_text(
        '[mcp_servers.srv-1]\ncommand = "cmd"\nenabled = true\n', encoding="utf-8"
    )
    assert run_fake(fake_sdk, tmp_path)["status"] == "completed"
    assert "mcp_servers.srv-1.enabled=false" in fake_sdk.constructors[0].config_overrides
    fake_sdk.constructors.clear()
    (fake_sdk.home / "config.toml").write_text(
        '[mcp_servers."a.b"]\nenabled = true\n', encoding="utf-8"
    )
    assert run_fake(fake_sdk, tmp_path)["status"] == "failed" and fake_sdk.constructors == []
    (fake_sdk.home / "config.toml").unlink()

    for kind in ("missing_pkg", "bad_pkg", "billing"):
        fake_sdk.versions["openai-codex"] = "0.163.0"
        if kind in {"missing_pkg", "bad_pkg"}:
            fake_sdk.versions["openai-codex"] = None if kind == "missing_pkg" else "0.162.0"
        else:
            monkeypatch.setenv("OPENAI_API_KEY", "private-not-for-output")
        rcpt = run_fake(fake_sdk, tmp_path)
        assert rcpt["status"] != "completed" and "private-not-for-output" not in json.dumps(rcpt)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def test_runtime_noncomplete_errors_and_approvals(fake_sdk: Any, tmp_path: Path) -> None:
    for fst, est in [("interrupted", "failed"), ("inProgress", "unknown")]:
        fake_sdk.result_status = fst
        assert run_fake(fake_sdk, tmp_path)["status"] == est
    fake_sdk.result_status, fake_sdk.close_error = "completed", True
    r1 = run_fake(fake_sdk, tmp_path)
    fake_sdk.close_error, fake_sdk.run_error = False, RuntimeError("PRIVATE TURN DETAIL")
    r2 = run_fake(fake_sdk, tmp_path)
    for rcpt in (r1, r2):
        assert rcpt["status"] != "completed" and "PRIVATE" not in json.dumps(rcpt)
    fake_sdk.run_error = None
    for method in ("item/commandExecution/requestApproval", "unexpected/method"):
        fake_sdk.approval_method = method
        rcpt = run_fake(fake_sdk, tmp_path)
        assert rcpt["status"] == "failed" and rcpt["unexpected_approval_request"] is True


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
        NS(Thread=threading.Thread, Event=DeadlineEvent, Lock=threading.Lock),
    )
    return waits


@pytest.mark.parametrize("confirmed", [False, True])
def test_runtime_deadline_interrupts_owned_turn(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    fake_sdk.block_turn, fake_sdk.confirm_cancel = True, confirmed
    waits = shorten_sdk_deadline(monkeypatch, fake_sdk, 120)
    try:
        rcpt = run_fake(fake_sdk, tmp_path)
    finally:
        fake_sdk.run_release.set()
    exp = "failed" if confirmed else "unknown"
    assert (
        rcpt["status"] == exp and rcpt["timeout"] is True and rcpt["cancel_confirmed"] is confirmed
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
    assert rcpt["status"] == "unknown" and wait_s in waits and "PRIVATE" not in json.dumps(rcpt)


def test_runtime_late_start(fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_sdk.block_client_start = True
    shorten_sdk_deadline(monkeypatch, fake_sdk, 30)
    try:
        rcpt = run_fake(fake_sdk, tmp_path)
        assert rcpt["status"] == "unknown" and rcpt["timeout"] is True
        snap = copy.deepcopy(rcpt)
        fake_sdk.start_release.set()
        assert fake_sdk.late_close.wait(2) and fake_sdk.close_calls == 2 and rcpt == snap
    finally:
        fake_sdk.start_release.set()


def test_runtime_user_interrupt_cancels_once(
    fake_sdk: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sdk.block_turn, fake_sdk.confirm_cancel = True, True
    shorten_sdk_deadline(monkeypatch, fake_sdk, -1)
    ev_cls = sdk_review.threading.Event
    orig_wait, interrupted = ev_cls.wait, False

    def interrupt_once(ev: Any, timeout: float | None = None) -> bool:
        nonlocal interrupted
        if timeout == 120 and not interrupted:
            assert fake_sdk.run_started.wait(1)
            interrupted = True
            raise KeyboardInterrupt
        return bool(orig_wait(ev, timeout))

    monkeypatch.setattr(ev_cls, "wait", interrupt_once)
    try:
        r2 = run_fake(fake_sdk, tmp_path)
    finally:
        fake_sdk.run_release.set()
    assert (
        interrupted and r2["error_code"] == "SDK_REVIEW_USER_INTERRUPTED" and r2["cancel_confirmed"]
    )


def test_shared_execution_receipt_rejections_and_cli(
    repo: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cand, ref = repo
    prep, out = req(repo), root / "build/shared-review"
    bind = {
        "node": "review_context_implementation",
        "task_id": "TASK-0087",
        "context_sha256": "a" * 64,
    }
    monkeypatch.setattr(
        sdk_review,
        "_run_sdk",
        lambda *_a: rres(json.dumps(rpt(outcome="REQUEST_CHANGES", findings=[fnd()]))),
    )
    rcpt = sdk_review.execute_review(root, prep, out, trigger_binding=bind)
    assert rcpt["status"] == "completed" and rcpt["trigger_binding"] == bind
    with pytest.raises(ValueError):
        sdk_review.execute_review(root, prep, out)

    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *_a: pytest.fail("dispatched"))
    for ch in (
        {"node": "design"},
        {"task_id": "TASK-87"},
        {"context_sha256": "bad"},
        {"extra": "x"},
    ):
        with pytest.raises(ValueError):
            sdk_review.execute_review(
                root, req(repo), root / "build/bad", trigger_binding={**bind, **ch}
            )
    monkeypatch.setattr(sdk_review, "_run_sdk", lambda *_a: rres("PRIVATE"))
    with pytest.raises(ValueError) as err:
        sdk_review.execute_review(root, req(repo), root / "build/shared-fail", trigger_binding=bind)
    assert "PRIVATE" not in str(err.value)

    monkeypatch.chdir(root)
    calls: list[Any] = []

    def fake_exec(r: Path, p: dict[str, Any], _o: Path, **_kw: Any) -> dict[str, Any]:
        calls.append((r, p))
        return {"status": "completed", "input_sha256": p["input_sha256"]}

    monkeypatch.setattr(sdk_review, "execute_review", fake_exec)
    assert sdk_review.main(argv(repo, root / "build/shared-cli", exe=True)) == 0
    assert (
        calls[0][0] == root and calls[0][1]["candidate"] == cand and calls[0][1]["reference"] == ref
    )
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
