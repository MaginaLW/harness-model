"""Synthetic path, delta, material, receipt, git-audit, coverage, and metadata tests."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import stat
import sys
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from _support import run_git, seed_tree_sha256
from node_helpers import (
    apply_ops,
    assert_checkout_module,
    expect_error,
    forbid_calls,
    init_git_repo,
    write_review_files,
    write_tree,
)

import aiflow.node_execution as runtime
import aiflow.node_verification as node
from aiflow.errors import AiflowError

assert_checkout_module(runtime, "src/aiflow/node_execution.py")
assert_checkout_module(node, "src/aiflow/node_verification.py")

HASH_A, HASH_B = "a" * 64, "b" * 64
PROTECTED = ("node_modules/pkg/index.js", "package.json", "src/app.ts")
FILETIME_EPOCH = 116444736000000000
CREATED_NS = 1_700_000_000_000_000_000
WRITTEN_NS = CREATED_NS + 200
CHANGE_TIME = FILETIME_EPOCH + CREATED_NS // 100 + 17
HANDLE = 81


def item(path: str, status: str, digest: str = HASH_A) -> dict[str, str]:
    return {"path": path, "git_status": status, "sha256": digest}


def before_state() -> list[dict[str, str]]:
    return [
        item("node_modules/pkg/index.js", "ignored"),
        item("package.json", "tracked"),
        item("src/app.ts", "tracked"),
    ]


def _delta(before, after, outputs, *, protected=PROTECTED, reserved=()) -> None:
    node.validate_node_v0_output_delta(
        before, after, outputs, protected_paths=protected, reserved_paths=reserved
    )


def _init_git_repo(root: Path) -> None:
    init_git_repo(root)


def assert_eq(name: str, expected: str, use_last_error: bool) -> None:
    assert name == expected and use_last_error is True


def test_output_delta_bounds_paths_and_mutations() -> None:
    class NoTraversal(list):
        def __iter__(self):
            pytest.fail("oversized inventory was traversed instead of rejected")

    for field in ("outputs", "before"):
        entry = item("dist/out.js", "ignored") if field == "before" else "dist/out.js"
        args: dict[str, object] = {"before": [], "after": [], "outputs": (), "protected_paths": ()}
        args[field] = NoTraversal([entry] * 65_537)
        expect_error(
            _delta,
            args["before"],
            args["after"],
            args["outputs"],
            protected=args["protected_paths"],
        )

    for valid, invalid in (
        (v := "/".join(["é" * 102] * 5), v + "é"),
        (s := "/".join(["a"] * 64), s + "/a"),
    ):
        _delta([], [item(valid, "ignored")], (valid,), protected=())
        expect_error(_delta, [], [], (invalid,), protected=())

    for value in (None, ["dist/b.js", "dist/a.js"], ["dist/a", "dist/a/file.js"]):
        expect_error(_delta, [], [], value, protected=())
    for value in ("", "dist/../outside.js", ".git"):
        expect_error(_delta, [], [], (value,), protected=())

    for existing in (False, True):
        before = ([item("dist/out.js", "ignored")] if existing else []) + before_state()
        after = deepcopy(before)
        if existing:
            after[0]["sha256"] = HASH_B
        else:
            after.insert(0, item("dist/out.js", "ignored", HASH_B))
        assert _delta(before, after, ("dist/out.js",)) is None

    base = [item("dist/out.js", "ignored"), *before_state()]
    for op in (
        lambda a: a.insert(0, item("dist/other.js", "ignored")),
        lambda a: a[2].__setitem__("sha256", HASH_B),
    ):
        after = deepcopy(base)
        op(after)
        expect_error(_delta, base, after, ("dist/out.js",))

    bs = before_state()
    for output in ("package.json", "NODE_MODULES/pkg/index.js"):
        expect_error(_delta, bs, deepcopy(bs), (output,))
    assert (
        _delta(
            bs,
            [item("dist/out.js", "ignored", HASH_B), *deepcopy(bs)],
            ("dist/out.js",),
            reserved=("logs/run/stdout",),
        )
        is None
    )
    for output in ("logs", "logs/run/stdout/child"):
        expect_error(_delta, bs, deepcopy(bs), (output,), reserved=("logs/run/stdout",))
    missing = [e for e in bs if e["path"] != "src/app.ts"]
    expect_error(_delta, missing, deepcopy(missing), ())
    with pytest.raises(TypeError):
        node.validate_node_v0_output_delta([], [], (), protected_paths=())
    assert (
        _delta([], [item(".github/report.txt", "untracked")], (".github/report.txt",), protected=())
        is None
    )


def test_materials_host_roles_pe_json_shims_and_coverage_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ctypes import wintypes

    # Material inventory & replacement + limits + hardlinks + private reads + budget
    original = tmp_path / "materials"
    (original / "nested/empty").mkdir(parents=True)
    file = original / "nested/tool.js"
    file.write_bytes(b"export default 1;\n")
    inventory = runtime._inventory(original)
    runtime._unchanged(inventory)
    assert runtime._content(
        runtime._copy_tree(original, tmp_path / "copy", inventory)
    ) == runtime._content(inventory)
    rep = original / "replacement"
    rep.write_bytes(file.read_bytes())
    os.replace(rep, file)
    with pytest.raises(AiflowError, match="changed"):
        runtime._unchanged(inventory)

    lim_dir = tmp_path / "lim"
    lim_dir.mkdir()
    (lim_dir / "one").write_bytes(b"a" * 4)
    (lim_dir / "two").write_bytes(b"b" * 4)
    with monkeypatch.context() as mp:
        mp.setattr(runtime, "MAX_ENTRIES", 1)
        expect_error(runtime._inventory, lim_dir)

    hl = tmp_path / "hl"
    hl.mkdir()
    p1, p2 = hl / "one", hl / "two"
    p1.write_bytes(b"same bytes")
    os.link(p1, p2)
    expect_error(runtime._inventory, hl)

    with pytest.raises(AiflowError) as caught:
        runtime._load_prepared(tmp_path, "TASK-0001", "0" * 64, {})
    assert caught.value.code == "NODE_MATERIALS_INVALID"

    # OS hardlink exception & Windows root lookup
    with monkeypatch.context() as mp:
        os_sub = tmp_path / "osrole"
        os_sub.mkdir()
        mp.setattr(runtime, "_windows_root", lambda: os_sub)
        cmd = os_sub / "System32/cmd.exe"
        cmd.parent.mkdir()
        cmd.write_bytes(b"controlled host-role fixture; never executed")
        os.link(cmd, os_sub / "alias.exe")
        assert runtime._read(cmd, os_role="cmd") == cmd.read_bytes()
        for bad, role in ((cmd, None), (os_sub / "alias.exe", "cmd")):
            with pytest.raises(AiflowError):
                runtime._read(bad, **({"os_role": role} if role else {}))
        with pytest.raises(AiflowError):
            runtime._safe_info(os_sub / "System32", directory=True, os_role="cmd")

    if os.name == "nt":
        real_root = runtime._windows_root()
        with monkeypatch.context() as mp:
            mp.setenv("SystemRoot", str(real_root / "not-the-system-root"))
            assert runtime._windows_root() == real_root
        paths = runtime._os_tool_paths()
        assert set(paths) == set(runtime._OS_TOOL_PATHS) | {
            r + "_config" for r in runtime._OS_TOOL_PATHS
        }
        for role in runtime._OS_TOOL_PATHS:
            info = runtime._safe_info(paths[role], os_role=role)
            assert info.st_nlink > 0 and runtime._read(paths[role], os_role=role)

    for result in ("absolute", "relative"):
        with monkeypatch.context() as mp:
            wroot = tmp_path / f"Windows-系统-{result}"
            wroot.mkdir()
            mp.setattr(runtime, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
            mp.setenv("SystemRoot", str(tmp_path / "caller-controlled"))
            directory = "relative/Windows" if result == "relative" else str(wroot)
            calls: list[int] = []

            def get_win_dir(buffer, size, d=directory, c=calls):
                c.append(size)
                buffer.value = d
                return len(d)

            mp.setattr(
                ctypes,
                "WinDLL",
                lambda n, *, use_last_error: (
                    assert_eq(n, "kernel32", use_last_error)
                    or SimpleNamespace(GetWindowsDirectoryW=get_win_dir)
                ),
                raising=False,
            )
            if result == "absolute":
                assert runtime._windows_root() == wroot
            else:
                expect_error(runtime._windows_root, code="NODE_HOST_UNSUPPORTED")
            assert (
                calls == [32768]
                and get_win_dir.argtypes == (wintypes.LPWSTR, wintypes.UINT)
                and get_win_dir.restype is wintypes.UINT
            )

    assert runtime._git_role_paths(tmp_path / "cmd/git.exe") == {
        "git": tmp_path / "cmd/git.exe",
        "git_backend": tmp_path / "mingw64/bin/git.exe",
        "git_upload_pack": tmp_path / "mingw64/bin/git-upload-pack.exe",
        "git_sh": tmp_path / "usr/bin/sh.exe",
    }
    for entry in ("tools/git.exe", "cmd/not-git.exe"):
        expect_error(runtime._git_role_paths, tmp_path / entry)

    with monkeypatch.context() as mp:
        sub = tmp_path / "ht-git_hardlink"
        sub.mkdir()
        mp.setattr(runtime, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
        python, git = sub / "python.exe", sub / "Git/cmd/git.exe"
        python.write_bytes(b"controlled Python fixture; never executed")
        mp.setattr(runtime, "sys", SimpleNamespace(executable=str(python)))
        gr = runtime._git_role_paths(git)
        windows = sub / "Windows"
        write_tree(
            sub,
            {
                **{
                    str(pt.relative_to(sub).as_posix()): ("controlled tool " + rn).encode()
                    for rn, pt in gr.items()
                },
                **{
                    f"Windows/{rel}": b"controlled fixed OS-role fixture"
                    for rel in runtime._OS_TOOL_PATHS.values()
                },
            },
        )
        mp.setattr(runtime, "_windows_root", lambda w=windows: w)
        mp.setattr(runtime.shutil, "which", lambda _n, g=git: str(g))
        runtime._host_tools()
        os.link(gr["git_upload_pack"], sub / "alias.exe")
        expect_error(runtime._host_tools)

    with monkeypatch.context() as mp:
        mp.setattr(runtime, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
        mp.setattr(runtime.shutil, "which", lambda _n: None)
        expect_error(runtime._host_tools, match="Bound Git is unavailable")

    for data in (b'{"x":1,"x":1}', b'{"x":NaN}'):
        expect_error(runtime._json_bytes, data)

    for idx, mut in enumerate(
        (
            lambda e: e.__setitem__(slice(68, 70), (0xAA64).to_bytes(2, "little")),
            lambda e: e[:60],
        )
    ):
        exe = bytearray(128)
        exe[:2], exe[60:64], exe[64:68] = b"MZ", (64).to_bytes(4, "little"), b"PE\0\0"
        exe[68:70], exe[88:90] = (0x8664).to_bytes(2, "little"), (0x20B).to_bytes(2, "little")
        pe = tmp_path / f"node-pe-{idx}.exe"
        pe.write_bytes(exe)
        runtime._node_x64(pe)
        res = mut(exe)
        pe.write_bytes(res if isinstance(res, bytearray) else exe)
        expect_error(runtime._node_x64, pe)

    orig_p = tmp_path / "original.cmd"
    runtime._write_new(orig_p, b"1234")
    assert runtime._read(orig_p, limit=4) == b"1234"
    expect_error(runtime._read, orig_p, limit=3)
    with pytest.raises(FileExistsError):
        runtime._write_new(orig_p, b"overwritten")
    assert orig_p.read_bytes() == b"1234"

    f_dir, s_dir = tmp_path / "first", tmp_path / "second"
    for d, fn, data in ((f_dir, "one", b"abcd"), (s_dir, "two", b"efgh")):
        d.mkdir()
        (d / fn).write_bytes(data)
    budget = [2, 7]
    runtime._inventory(f_dir, budget=budget)
    expect_error(runtime._inventory, s_dir, budget=budget, match="Combined")

    for kind in ("command", "directory"):
        sh = tmp_path / f"shim-{kind}"
        (sh / ".bin").mkdir(parents=True)
        (sh / ".bin/unowned.cmd").write_bytes(b"@echo off\r\n") if kind == "command" else (
            sh / ".bin/unowned"
        ).mkdir()
        expect_error(runtime._dependency_shims, sh, set(), runtime._inventory(sh))
    sh_ok = tmp_path / "shim-ok"
    write_tree(
        sh_ok,
        {
            "pkg/package.json": runtime._canonical({"bin": {"tool": "cli.js"}}),
            "pkg/cli.js": b"#!/usr/bin/env node\n",
        },
    )
    for sfx, body in (
        (".cmd", runtime._CMD_SHIM),
        ("", runtime._SH_SHIM),
        (".ps1", runtime._PS_SHIM),
    ):
        rep = r"..\pkg\cli.js" if sfx == ".cmd" else "../pkg/cli.js"
        data = body.replace("{target}", rep)
        write_tree(
            sh_ok,
            {f".bin/tool{sfx}": (data.replace("\n", "\r\n") if sfx == ".cmd" else data).encode()},
        )
    runtime._dependency_shims(sh_ok, {"pkg"}, runtime._inventory(sh_ok))
    (sh_ok / ".bin/tool").write_bytes(b"forged")
    expect_error(runtime._dependency_shims, sh_ok, {"pkg"}, runtime._inventory(sh_ok))

    with monkeypatch.context() as mp:
        mp.setattr(node, "monotonic", iter((0.0, 31.0)).__next__)
        expect_error(
            node.validate_node_line_coverage,
            {"src/local/example.ts": {}},
            tracked_sources={"src/local/example.ts": b"export const x = 1;\n"},
            changed_lines={},
            deleted_sources=(),
            expected_executable_lines={"src/local/example.ts": [1]},
            code="NODE_COVERAGE_TIMEOUT",
        )


def _prepared_originals(root: Path, mutation: str = "") -> tuple[str, dict]:
    task = root / ".ai/tasks/TASK-0001/logs"
    payload = task / "node-payload/preparation"
    (payload / "node").mkdir(parents=True)
    (payload / "dependencies/node_modules").mkdir(parents=True)
    binding = {"task_id": "TASK-0001", "profile": runtime.PROFILE}
    originals = {name: runtime._canonical({"role": name}) for name in runtime.MANIFEST_NAMES}
    refs = [{"name": n, "size": len(d), "sha256": runtime._sha(d)} for n, d in originals.items()]
    document = {
        "schema_version": "1.0",
        "kind": "aiflow-node-prepared-3.1",
        "binding": binding,
        "payload": {"path": str(payload), "identity": runtime._identity(payload.lstat())},
        "manifests": refs,
        "versions": deepcopy(runtime.VERSIONS),
        "semantic_contract_sha256": runtime.SEMANTIC_CONTRACT_SHA256,
    }
    ops = {
        "semantic": lambda: document.__setitem__("semantic_contract_sha256", "0" * 64),
        "manifest_digest": lambda: refs[0].__setitem__("sha256", "0" * 64),
        "payload_identity": lambda: document["payload"]["identity"].__setitem__("inode", False),
    }
    if mutation in ops:
        ops[mutation]()
    data = runtime._canonical(document)
    digest = runtime._sha(data)
    directory = task / "node-prepared" / digest
    directory.mkdir(parents=True)
    for name, value in {**originals, "prepared.json": data}.items():
        (directory / name).write_bytes(value)
    return digest, binding


def test_prepared_loader_build_config_receipt_and_git_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = tmp_path / "prep-ok"
    digest, binding = _prepared_originals(sub)
    prepared, originals = runtime._load_prepared(sub, "TASK-0001", digest, binding)
    assert prepared["binding"] == binding and tuple(originals) == runtime.MANIFEST_NAMES

    for mutation in ("semantic", "payload_identity"):
        d, b = _prepared_originals(tmp_path / f"pm-{mutation}", mutation)
        expect_error(runtime._load_prepared, tmp_path / f"pm-{mutation}", "TASK-0001", d, b)

    expect_error(runtime._load_prepared, tmp_path, "TASK-0001", "../outside", {})

    bsub = tmp_path / "dist-src"
    bsub.mkdir()
    base_tsconfig = {
        "compilerOptions": {
            "outDir": "dist",
            "rootDir": "src",
            "sourceMap": True,
            "declaration": True,
            "declarationMap": True,
        }
    }
    (bsub / "tsconfig.json").write_text(json.dumps(base_tsconfig), encoding="utf-8")
    outputs = runtime._dist_paths(bsub, {"files": [{"path": "src/local/example.ts"}]})
    assert outputs == tuple(
        sorted("dist/local/example" + s for s in (".js", ".js.map", ".d.ts", ".d.ts.map"))
    )
    for out in outputs:
        p = bsub / out
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"owned output")
    runtime._dist(bsub, outputs)
    (bsub / "dist/unexpected.js").write_bytes(b"unknown")
    expect_error(runtime._dist, bsub, outputs)

    for mut in (
        ("set", "c", "extends", "outside.json"),
        ("set", "c", "compilerOptions", "noEmit", True),
    ):
        cfg = deepcopy(base_tsconfig)
        apply_ops({"c": cfg}, mut)
        (tmp_path / "tsconfig.json").write_text(json.dumps(cfg), encoding="utf-8")
        expect_error(runtime._dist_paths, tmp_path, {"files": []})

    if os.name == "nt":
        env = {"SystemRoot": os.environ["SystemRoot"]}
        rdir = tmp_path / "proc-stream"
        argv = (sys.executable, "-I", "-B", "-c", "print('token=private-value')")
        receipt = runtime._process(argv, cwd=tmp_path, environment=env, timeout=30, output=rdir)
        runtime._validate_receipt(rdir, receipt, argv=argv, cwd=tmp_path, environment=env)
        assert b"private-value" not in (rdir / "stdout.log").read_bytes()
        for mut in (
            {"stdout_size": True},
            {"duration_ms": -1},
            {"timed_out": "no"},
            {"returncode": 1},
            {"receipt": {**receipt["receipt"], "process_id": 0}},
            {"argv": ["bad"]},
        ):
            expect_error(
                runtime._validate_receipt,
                rdir,
                {**receipt, **mut},
                argv=argv,
                cwd=tmp_path,
                environment=env,
            )
        (rdir / "stdout.raw").write_bytes(b"forged output")
        expect_error(runtime._validate_receipt, rdir, receipt)

    expect_error(runtime._engine, code="NODE_ENGINE_NOT_INSTALLED")

    with monkeypatch.context() as mp:
        gdir, head, tree = tmp_path / "git", "a" * 40, "b" * 40
        calls, reads, ancestors = [], [], []
        mp.setattr(
            runtime,
            "_git",
            lambda r, *a, c=calls: c.append((r, a)) or (f"{gdir}\n{head}\n{tree}\n").encode(),
        )
        mp.setattr(runtime, "_read", lambda p, rd=reads: rd.append(p) or b"bound index bytes")
        mp.setattr(runtime, "_ancestors", ancestors.append)
        assert runtime._git_state(tmp_path) == {
            "head": head,
            "tree": tree,
            "index_sha256": runtime._sha(b"bound index bytes"),
            "git_directory": str(gdir),
        }
        assert (
            calls == [(tmp_path, ("rev-parse", "--absolute-git-dir", "HEAD", "HEAD^{tree}"))]
            and ancestors == [gdir]
            and reads == [gdir / "index"]
        )

    for fault in ("missing", "relative", "head"):
        with monkeypatch.context() as mp:
            fields = [str(tmp_path / "git"), "a" * 40, "b" * 40]
            if fault == "missing":
                fields.pop()
            else:
                idx, val = (0, "relative/git") if fault == "relative" else (1, "a" * 39)
                fields[idx] = val
            raw = ("\n".join(fields) + "\n").encode()
            mp.setattr(runtime, "_git", lambda *_, r=raw: r)
            forbid_calls(
                mp, (runtime, "_ancestors"), (runtime, "_read"), message="Malformed Git facts"
            )
            expect_error(runtime._git_state, tmp_path, code="NODE_GIT_INVALID")


@pytest.fixture(scope="module")
def _original_root_seed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    seed = tmp_path_factory.mktemp("original-root-seed")
    _init_git_repo(seed)
    (seed / "protected.txt").write_bytes(b"protected\n")
    (seed / ".gitignore").write_bytes(b".ai/\n")
    run_git(seed, "add", ".")
    run_git(seed, "commit", "--quiet", "-m", "Synthetic baseline")
    task = seed / ".ai/tasks/TASK-0001"
    task.mkdir(parents=True)
    (task / "approvals.json").write_bytes(b"[]")
    (seed / "untracked").mkdir()
    (seed / ".ai/private").mkdir()
    (seed / ".ai/private/note").write_bytes(b"first")
    expected = seed_tree_sha256(seed)
    yield seed
    assert seed_tree_sha256(seed) == expected


def _clone_original_root(root: Path, seed: Path) -> Path:
    shutil.copytree(seed, root, dirs_exist_ok=True, copy_function=shutil.copyfile)
    return root


def _audit_commit(root: Path, message: str = "Synthetic governance update") -> None:
    (root / ".ai/tasks/TASK-0001/task.yaml").write_bytes(b"synthetic: governance-only\n")
    run_git(root, "add", "--force", ".ai/tasks/TASK-0001/task.yaml")
    run_git(root, "commit", "--quiet", "-m", message)


def test_original_root_drift_refresh_and_review_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _original_root_seed: Path
) -> None:
    import aiflow.task_service

    assert (
        runtime._environment(
            tmp_path / "node/node.exe", tmp_path, tmp_path, tmp_path / "git/cmd/git.exe"
        )["NODE_DISABLE_COMPILE_CACHE"]
        == "1"
    )
    record = SimpleNamespace(task={"task_id": "TASK-0001"}, events=[])
    monkeypatch.setattr(aiflow.task_service, "read_task_record_strict", lambda *_: record)
    root = _clone_original_root(tmp_path / "mut-ignored", _original_root_seed)
    before = runtime._root_snapshot(root, "TASK-0001")
    p = root / ".ai/private/note"
    info = p.stat()
    p.write_bytes(b"other")
    os.utime(p, ns=(info.st_atime_ns, info.st_mtime_ns))
    expect_error(runtime._check_root, root, "TASK-0001", before, code="NODE_ROOT_DRIFT")

    root = _clone_original_root(tmp_path / "ref-idx", _original_root_seed)
    private, orig_read = root / ".ai/private/note", runtime._read
    with monkeypatch.context() as mp:
        mp.setattr(
            runtime,
            "_read",
            lambda p, o=orig_read, pr=private, **kw: (
                o(p, **kw) if p != pr else pytest.fail("private read")
            ),
        )
        before = runtime._root_snapshot(root, "TASK-0001")
        runtime._check_root(root, "TASK-0001", before)
        assert any(r["path"] == str(private) for r in before["metadata"])
    idx, rep = root / ".git/index", root / ".git/index.observed-refresh"
    rep.write_bytes(idx.read_bytes())
    rep.replace(idx)
    assert runtime._git_state(root) == before["git"]
    runtime._check_root(root, "TASK-0001", before)
    (root / ".git/index.lock").write_bytes(b"unowned active lock")
    expect_error(runtime._check_root, root, "TASK-0001", before, code="NODE_ROOT_DRIFT")

    run_root = _clone_original_root(tmp_path / "owned-run", _original_root_seed)
    logs = run_root / ".ai/tasks/TASK-0001/logs"
    logs.mkdir()
    run = logs / "controlled-run"
    before = runtime._root_snapshot(run_root, "TASK-0001", run)
    (run / "node/raw").mkdir(parents=True)
    (run / "node/raw/output").write_bytes(b"owned output")
    runtime._check_root(run_root, "TASK-0001", before, run)
    (logs / "unowned-output").write_bytes(b"not owned by run")
    expect_error(runtime._check_root, run_root, "TASK-0001", before, run, code="NODE_ROOT_DRIFT")

    for fault in (None, "actor"):
        root = _clone_original_root(tmp_path / f"rev-{fault}", _original_root_seed)
        ev_list: list = []
        with monkeypatch.context() as mp:
            mp.setattr(
                aiflow.task_service,
                "read_task_record_strict",
                lambda *_, el=ev_list: SimpleNamespace(task={"task_id": "TASK-0001"}, events=el),
            )
            tdir = root / ".ai/tasks/TASK-0001"
            _ctx, prev, _rp, _cp, ev0 = write_review_files(
                tdir,
                repo_id="00000000-0000-4000-8000-000000000001",
                branch="feature",
                reviewer="reviewer",
                summary="Synthetic review resolution boundary",
                findings=[
                    {
                        "finding_id": "RF-001",
                        "severity": "medium",
                        "title": "Finding",
                        "location": {"path": "protected.txt"},
                        "evidence_refs": [],
                        "status": "open",
                    }
                ],
            )
            ev_list.append(ev0)
            before = runtime._root_snapshot(root, "TASK-0001")
            resolved = deepcopy(prev)
            resolved.update(revision=2, recorded_at="2026-10-31T00:00:01Z")
            resolved["findings"][0].update(
                status="resolved",
                resolution={
                    "reason": "Reviewed resolution",
                    "actor": "other" if fault == "actor" else "reviewer",
                    "resolved_at": resolved["recorded_at"],
                },
            )
            rpath = tdir / "reviews/REV-0001-r0002.json"
            rpath.write_bytes(runtime._canonical(resolved))
            ev_list.append(
                {
                    "event_type": "review_finding_resolved",
                    "actor": "reviewer",
                    "payload": {"review_id": "REV-0001", "revision": 2, "finding_id": "RF-001"},
                }
            )
            if fault is not None:
                expect_error(runtime._check_root, root, "TASK-0001", before)
            else:
                runtime._check_root(root, "TASK-0001", before)
                after = runtime._governance_snapshot(root, "TASK-0001", ev_list)
                assert str(rpath.relative_to(root).as_posix()) in after["paths"]
                assert all(
                    after["immutable"][p] == d for p, d in before["governance"]["immutable"].items()
                )


def test_original_root_git_audit_history_admin_worktree_and_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _original_root_seed: Path
) -> None:
    import aiflow.task_service

    monkeypatch.setattr(
        aiflow.task_service,
        "read_task_record_strict",
        lambda *_: SimpleNamespace(task={"task_id": "TASK-0001"}, events=[]),
    )

    root = _clone_original_root(tmp_path / "hist-merge", _original_root_seed)
    ancestor = run_git(root, "rev-parse", "HEAD")
    (root / "protected.txt").write_bytes(b"already reviewed subject\n")
    run_git(root, "add", "protected.txt")
    run_git(root, "commit", "--quiet", "-m", "Synthetic reviewed subject")
    before = runtime._root_snapshot(root, "TASK-0001")
    old, tree = before["git"]["head"], run_git(root, "rev-parse", "HEAD^{tree}")
    msg = "Synthetic final governance commit"
    new = run_git(root, "commit-tree", tree, "-p", old, "-p", ancestor, "-m", msg)
    run_git(root, "update-ref", "-m", "commit: " + msg, "HEAD", new, old)
    (root / ".git/COMMIT_EDITMSG").write_bytes((msg + "\n").encode())
    assert run_git(root, "diff", "--name-only", old, new) == ""
    expect_error(runtime._check_root, root, "TASK-0001", before, code="NODE_ROOT_DRIFT")

    root = _clone_original_root(tmp_path / "pack-True", _original_root_seed)
    run_git(root, "pack-refs", "--all")
    before = runtime._root_snapshot(root, "TASK-0001")
    _audit_commit(root)
    runtime._check_root(root, "TASK-0001", before)

    root = _clone_original_root(tmp_path / "adm-obj", _original_root_seed)
    before = runtime._root_snapshot(root, "TASK-0001")
    _audit_commit(root)
    p = Path(
        next(
            r["path"]
            for r in before["metadata"]
            if "/objects/" in r["path"].replace("\\", "/") and stat.S_ISREG(r["identity"]["mode"])
        )
    )
    info, data = p.stat(), p.read_bytes()
    p.chmod(0o666)
    p.write_bytes(data)
    os.utime(p, ns=(info.st_atime_ns, info.st_mtime_ns))
    expect_error(runtime._check_root, root, "TASK-0001", before, code="NODE_ROOT_DRIFT")

    w_root = _clone_original_root(tmp_path / "wt-orig", _original_root_seed)
    linked = tmp_path / "wt-linked"
    run_git(w_root, "worktree", "add", "--quiet", "-b", "synthetic-linked", str(linked))
    ltask = linked / ".ai/tasks/TASK-0001"
    ltask.mkdir(parents=True)
    (ltask / "approvals.json").write_bytes(b"[]")
    before = runtime._root_snapshot(linked, "TASK-0001")
    common_config = w_root / ".git/config"
    assert any(r["path"] == str(common_config) for r in before["metadata"])
    with common_config.open("ab") as s:
        s.write(b"\n[synthetic]\nvalue = changed\n")
    expect_error(runtime._check_root, linked, "TASK-0001", before, code="NODE_ROOT_DRIFT")

    role_root = _clone_original_root(tmp_path / "role-root", _original_root_seed)
    base_snap = runtime._root_snapshot(role_root, "TASK-0001")
    _audit_commit(role_root)
    private = role_root / ".ai/private/note"
    orig_read = runtime._read
    monkeypatch.setattr(
        runtime,
        "_read",
        lambda p, o=orig_read, pr=private, **kw: (
            o(p, **kw) if p != pr else pytest.fail("private read")
        ),
    )
    for mutation in ("paths", "logs_type"):
        snap = deepcopy(base_snap)
        audit = snap["git_audit"]
        if mutation == "paths":
            audit["logs"][str(private)] = {"size": 0, "sha256": runtime._sha(b"")}
        else:
            audit["logs"] = []
        expect_error(runtime._check_root, role_root, "TASK-0001", snap, code="NODE_ROOT_DRIFT")


@pytest.fixture(scope="module")
def coverage_originals(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str, str, dict]:
    root = tmp_path_factory.mktemp("node-coverage-git")
    _init_git_repo(root)
    (root / "src/local").mkdir(parents=True)
    (root / "src/local/example.ts").write_bytes(b"export const value = 0;\n")
    run_git(root, "add", ".")
    run_git(root, "commit", "--quiet", "-m", "Synthetic baseline")
    base = run_git(root, "rev-parse", "HEAD")
    (root / "src/local/example.ts").write_bytes(b"export const value = 1;\n")
    run_git(root, "add", ".")
    run_git(root, "commit", "--quiet", "-m", "Synthetic subject")
    subject = run_git(root, "rev-parse", "HEAD")
    return root, base, subject, runtime._source(root, subject)


def _coverage_reports(root: Path, directory: Path) -> None:
    reports = directory / "coverage"
    reports.mkdir(parents=True, exist_ok=True)
    path = str(root / "src/local/example.ts")
    loc = {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 23}}
    entry = {"path": path, "statementMap": {"0": loc}, "s": {"0": 1}}
    counts = {"lines": {"total": 1, "covered": 1, "skipped": 0, "pct": 100}}
    (reports / "coverage-final.json").write_text(json.dumps({path: entry}), encoding="utf-8")
    (reports / "coverage-summary.json").write_text(
        json.dumps({path: counts, "total": counts}), encoding="utf-8"
    )
    sha = runtime._sha((root / "src/local/example.ts").read_bytes())
    mapping = {
        "schema_version": "1.0",
        "method": runtime.COVERAGE_METHOD,
        "files": {"src/local/example.ts": {"sha256": sha, "lines": [1]}},
    }
    (directory / "expected-map.json").write_text(json.dumps(mapping), encoding="utf-8")


def test_coverage_originals_recompute_digest_and_rejections(
    tmp_path: Path, coverage_originals: tuple[Path, str, str, dict]
) -> None:
    root, base, subject, source = coverage_originals
    ok_dir = tmp_path / "cov-ok"
    _coverage_reports(root, ok_dir)
    changed, deleted, diff = runtime._changed_lines(root, base, subject)
    assert changed == {"src/local/example.ts": [1]} and deleted == ()
    (ok_dir / "source.diff").write_bytes(diff)
    result = runtime._coverage(root, ok_dir, source, base, subject, root)
    assert result["changed"] == {
        "covered": 1,
        "executable": 1,
        "threshold": 90,
        "applicability": "applicable",
    }

    (ok_dir / "source-manifest.json").write_bytes(
        runtime._canonical(
            {
                "root": str(root),
                "files": [{"path": r["path"], "sha256": r["sha256"]} for r in source["files"]],
            }
        )
    )
    originals = runtime._coverage_originals(ok_dir, result)
    cf = ok_dir / "coverage/coverage-final.json"
    ch = json.loads(cf.read_text())
    ch[next(iter(ch))]["s"]["0"] = 2
    cf.write_text(json.dumps(ch), encoding="utf-8")
    assert runtime._coverage(root, ok_dir, source, base, subject, root) == result
    assert runtime._coverage_originals(ok_dir, result) != originals

    def _patch_json(p: Path, mut) -> None:
        d = json.loads(p.read_text())
        res = mut(d)
        p.write_text(json.dumps(d if res is None else res))

    src_sha = runtime._sha((root / "src/local/example.ts").read_bytes())
    for fault, target_rel, fn in (
        (
            "map_hash",
            "expected-map.json",
            lambda p: p.write_text(p.read_text().replace(src_sha, "0" * 64)),
        ),
        ("wrong_diff", "source.diff", lambda p: p.write_bytes(b"forged")),
        (
            "summary_count",
            "coverage/coverage-summary.json",
            lambda p: _patch_json(
                p,
                lambda d: d[next(k for k in d if k != "total")]["lines"].__setitem__("covered", 0),
            ),
        ),
    ):
        sub = tmp_path / f"cov-{fault}"
        _coverage_reports(root, sub)
        (sub / "source.diff").write_bytes(diff)
        fn(sub / target_rel)
        expect_error(runtime._coverage, root, sub, source, base, subject, root)


def test_native_metadata_same_handle_and_uncertainty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    def run_case(fault: str | None = None):
        sub = tmp_path / f"nm-{fault}"
        sub.mkdir()
        path = sub / "file"
        path.write_bytes(b"metadata only")
        attrs, mode = 0x20, stat.S_IFREG | 0o644
        state = SimpleNamespace(opened=[], held=[], basic=[], closed=[], stat_reads=[])
        expected = {
            "device": 71,
            "inode": (3 << 32) | 19,
            "nlink": 1,
            "size": (5 << 32) | 23,
            "mtime_ns": WRITTEN_NS,
            "ctime_ns": CREATED_NS,
            "mode": mode,
            "attributes": attrs,
        }

        def safe_info(selected, *, directory=False):
            assert selected == path and not directory
            state.stat_reads.append(selected)
            return SimpleNamespace(
                st_dev=71,
                st_nlink=1,
                st_size=expected["size"],
                st_ino=expected["inode"]
                + int(fault == "path_replaced" and len(state.stat_reads) == 2),
                st_mtime_ns=WRITTEN_NS,
                st_ctime_ns=CREATED_NS,
                st_mode=mode,
                st_file_attributes=attrs,
            )

        def create(*args):
            state.opened.append(args)
            return None if fault == "open_none" else HANDLE

        def information(handle, pointer):
            state.held.append(handle)
            if fault == "information_unavailable":
                return False
            held = pointer._obj
            held.attributes, held.volume, held.index_high, held.index_low = (
                attrs,
                71 + int(fault == "volume"),
                3,
                19,
            )
            held.links, held.size_high, held.size_low = 1, 5, 23
            for fld, unix_ns in (("creation", CREATED_NS), ("write", WRITTEN_NS)):
                ticks = FILETIME_EPOCH + unix_ns // 100
                setattr(held, fld + "_low", ticks & 0xFFFFFFFF)
                setattr(held, fld + "_high", ticks >> 32)
            return True

        def basic_information(handle, info_cls, pointer, size):
            state.basic.append((handle, info_cls, size))
            if fault == "basic_unavailable":
                return False
            basic = pointer._obj
            assert size == ctypes.sizeof(basic)
            basic.creation = FILETIME_EPOCH + CREATED_NS // 100
            basic.access = FILETIME_EPOCH + CREATED_NS // 100 + len(state.basic)
            basic.write = FILETIME_EPOCH + WRITTEN_NS // 100
            basic.change, basic.attributes = CHANGE_TIME, attrs
            return True

        kernel = SimpleNamespace(
            CreateFileW=create,
            GetFileInformationByHandle=information,
            GetFileInformationByHandleEx=basic_information,
            CloseHandle=lambda h: state.closed.append(h) or fault != "close_failed",
        )
        monkeypatch.setattr(runtime, "_safe_info", safe_info)
        monkeypatch.setattr(
            ctypes,
            "WinDLL",
            lambda n, *, use_last_error: assert_eq(n, "kernel32", use_last_error) or kernel,
            raising=False,
        )
        return path, expected, state

    path, expected, state = run_case()
    actual = runtime._metadata_identity(path)
    assert (
        actual == {**expected, "change_time_ns": CHANGE_TIME * 100}
        and actual["change_time_ns"] != actual["ctime_ns"]
    )
    assert state.opened == [(str(path), 0x80, 7, None, 3, 0x02200000, None)] and state.held == [
        HANDLE
    ]
    assert (
        [c[:2] for c in state.basic] == [(HANDLE, 0), (HANDLE, 0)]
        and len(state.stat_reads) == 2
        and state.closed == [HANDLE]
    )

    for fault in ("open_none", "information_unavailable", "basic_unavailable", "path_replaced"):
        path, _exp, state = run_case(fault=fault)
        expect_error(runtime._metadata_identity, path, code="NODE_ROOT_DRIFT")
        assert state.closed == ([] if fault == "open_none" else [HANDLE])
        if fault == "information_unavailable":
            assert state.basic == []


def test_read_cross_api_windows_and_posix_identity_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    from aiflow.errors import ContractError

    target = tmp_path / "material.txt"
    payload = b"verified-material\n"
    target.write_bytes(payload)
    real = target.lstat()
    birth_ns = 1_700_000_000_000_000_000
    change_ns = birth_ns + 5_000_000

    def mkstat(*, ctime_ns: int, birth: object = "OMIT", **overrides: object) -> SimpleNamespace:
        data: dict[str, object] = {
            "st_mode": stat.S_IFREG | 0o644,
            "st_dev": real.st_dev,
            "st_ino": real.st_ino or 202,
            "st_nlink": 1,
            "st_size": len(payload),
            "st_mtime_ns": real.st_mtime_ns,
            "st_ctime_ns": ctime_ns,
            "st_file_attributes": 0,
        }
        if birth != "OMIT":
            data["st_birthtime_ns"] = birth
        data.update(overrides)
        return SimpleNamespace(**data)

    def run_read(
        lstats: list[SimpleNamespace], fstats: list[SimpleNamespace], *, is_windows: bool
    ) -> bytes:
        l_iter, f_iter = iter(lstats), iter(fstats)
        orig_safe = runtime._safe_info
        with monkeypatch.context() as mp:
            mp.setattr(runtime, "_is_windows", lambda: is_windows)
            mp.setattr(
                runtime,
                "_safe_info",
                lambda p, *, directory=False, os_role=None: (
                    next(l_iter)
                    if (p == target and not directory)
                    else orig_safe(p, directory=directory, os_role=os_role)
                ),
            )
            mp.setattr(runtime.os, "fstat", lambda _fd: next(f_iter))
            return runtime._read(target)

    win_ls = mkstat(ctime_ns=birth_ns, birth=birth_ns)
    win_fs = mkstat(ctime_ns=change_ns, birth=birth_ns)
    assert run_read([win_ls, win_ls], [win_fs, win_fs], is_windows=True) == payload

    # Legacy Python 3.11 / SimpleNamespace without st_birthtime_ns
    leg_same = mkstat(ctime_ns=birth_ns)
    leg_diff = mkstat(ctime_ns=change_ns)
    assert run_read([leg_same, leg_same], [leg_same, leg_same], is_windows=True) == payload
    with pytest.raises(ContractError, match="changed while opening"):
        run_read([leg_same, leg_same], [leg_diff, leg_diff], is_windows=True)

    # Opening rejections on Windows and POSIX
    open_bad = [
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=birth_ns + 1)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=0)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=True)] * 2, True),
        ([win_ls, win_ls], [mkstat(ctime_ns=change_ns, birth=None)] * 2, True),
        ([win_ls, win_ls], [win_fs, win_fs], False),
    ]
    for lstats, fstats, is_win in open_bad:
        with pytest.raises(ContractError, match="changed while opening"):
            run_read(lstats, fstats, is_windows=is_win)

    # Reading rejections (same-API fstat drift & same-API lstat drift)
    read_bad = [
        ([win_ls, win_ls], [win_fs, mkstat(ctime_ns=change_ns + 1, birth=birth_ns)], True),
        ([win_ls, win_ls], [win_fs, mkstat(ctime_ns=change_ns, birth=birth_ns + 1)], True),
        ([win_ls, win_ls], [win_fs, mkstat(ctime_ns=change_ns)], True),
        ([win_ls, mkstat(ctime_ns=birth_ns + 1, birth=birth_ns)], [win_fs, win_fs], True),
        ([win_ls, mkstat(ctime_ns=birth_ns, birth=birth_ns + 1)], [win_fs, win_fs], True),
        ([win_ls, mkstat(ctime_ns=birth_ns)], [win_fs, win_fs], True),
    ]
    for lstats, fstats, is_win in read_bad:
        with pytest.raises(ContractError, match="changed while reading"):
            run_read(lstats, fstats, is_windows=is_win)

    # POSIX accepts matching st_ctime_ns
    assert run_read([win_ls, win_ls], [win_ls, win_ls], is_windows=False) == payload
