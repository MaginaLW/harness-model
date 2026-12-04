"""Synthetic path, delta, material, receipt, git-audit, coverage, and metadata tests."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import stat
import subprocess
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
    forbid_calls,
    init_git_repo,
    write_review_files,
    write_tree,
)

import aiflow.node_execution as runtime
import aiflow.node_verification as node
from aiflow.errors import AiflowError, ContractError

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
    with pytest.raises(AiflowError):
        _delta([], [], [f"dist/{i:05}.js" for i in range(65_537)], protected=())

    class NoTraversal(list):
        def __iter__(self):
            pytest.fail("oversized inventory was traversed instead of rejected")

    for field in ("outputs", "before", "after", "protected_paths", "reserved_paths"):
        entry = item("dist/out.js", "ignored") if field in {"before", "after"} else "dist/out.js"
        args: dict[str, object] = {
            "before": [],
            "after": [],
            "outputs": (),
            "protected_paths": (),
            "reserved_paths": (),
        }
        args[field] = NoTraversal([entry] * 65_537)
        with pytest.raises(AiflowError):
            _delta(
                args["before"],
                args["after"],
                args["outputs"],
                protected=args["protected_paths"],
                reserved=args["reserved_paths"],
            )

    for valid, invalid in (
        (v := "/".join(["é" * 102] * 5), v + "é"),
        (s := "/".join(["a"] * 64), s + "/a"),
    ):
        _delta([], [item(valid, "ignored")], (valid,), protected=())
        with pytest.raises(AiflowError):
            _delta([], [], (invalid,), protected=())

    bad_collections: list[object] = [
        None,
        "dist/a.js",
        [1],
        ["dist/b.js", "dist/a.js"],
        ["dist/a.js", "dist/a.js"],
        ["dist/A.js", "dist/a.js"],
        ["dist/a", "dist/a/file.js"],
    ]
    for value in bad_collections:
        with pytest.raises(AiflowError):
            _delta([], [], value, protected=())

    bad_paths = (
        "",
        "/dist/a.js",
        "../outside.js",
        "dist/../outside.js",
        "dist/./a.js",
        "dist//a.js",
        "C:/outside.js",
        "dist\\a.js",
        "dist/*.js",
        "dist/file?.js",
        ".git",
        ".git/config",
        ".GIT/config",
        "dist/NUL.txt",
        "dist/CON/a.js",
        "dist/LPT1.js",
        "dist/file. ",
    )
    for value in bad_paths:
        with pytest.raises(AiflowError):
            _delta([], [], (value,), protected=())

    for existing in (False, True):
        before = ([item("dist/out.js", "ignored")] if existing else []) + before_state()
        after = deepcopy(before)
        if existing:
            after[0]["sha256"] = HASH_B
        else:
            after.insert(0, item("dist/out.js", "ignored", HASH_B))
        assert _delta(before, after, ("dist/out.js",)) is None

    base = [item("dist/out.js", "ignored"), *before_state()]
    ops = (
        lambda a: a.insert(0, item("dist/other.js", "ignored")),
        lambda a: a.insert(1, item("dist/out.js/child", "ignored")),
        lambda a: a.pop(0),
        lambda a: a.pop(2),
        lambda a: a[2].__setitem__("sha256", HASH_B),
        lambda a: a[1].__setitem__("sha256", HASH_B),
        lambda a: a[0].__setitem__("git_status", "untracked"),
        lambda a: a[0].__setitem__("extra", "unexpected"),
        lambda a: a.insert(1, deepcopy(a[0])),
        lambda a: a.reverse(),
        lambda a: a[0].__setitem__("git_status", "unknown"),
    )
    for op in ops:
        after = deepcopy(base)
        op(after)
        with pytest.raises(AiflowError):
            _delta(base, after, ("dist/out.js",))

    bs = before_state()
    for output in ("package.json", "src", "src/app.ts/child", "NODE_MODULES/pkg/index.js"):
        with pytest.raises(AiflowError):
            _delta(bs, deepcopy(bs), (output,))
    assert (
        _delta(
            bs,
            [item("dist/out.js", "ignored", HASH_B), *deepcopy(bs)],
            ("dist/out.js",),
            reserved=("logs/run/stdout",),
        )
        is None
    )
    for output in ("logs", "logs/run/stdout", "logs/run/stdout/child"):
        with pytest.raises(AiflowError):
            _delta(bs, deepcopy(bs), (output,), reserved=("logs/run/stdout",))
    missing = [e for e in bs if e["path"] != "src/app.ts"]
    with pytest.raises(AiflowError):
        _delta(missing, deepcopy(missing), ())
    for output in (".git", ".git/config", ".GIT/config"):
        with pytest.raises(AiflowError):
            _delta([], [], (output,), protected=())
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
    for name, maximum in (("MAX_ENTRIES", 1), ("MAX_FILE_BYTES", 3), ("MAX_TOTAL_BYTES", 7)):
        with monkeypatch.context() as mp:
            mp.setattr(runtime, name, maximum)
            with pytest.raises(AiflowError):
                runtime._inventory(lim_dir)

    hl = tmp_path / "hl"
    hl.mkdir()
    p1, p2 = hl / "one", hl / "two"
    p1.write_bytes(b"same bytes")
    os.link(p1, p2)
    for fn in (lambda: runtime._read(p1), lambda: runtime._inventory(hl)):
        with pytest.raises(AiflowError):
            fn()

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
        for bad, role in ((cmd, None), (os_sub / "alias.exe", "cmd"), (cmd, "git")):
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
            assert (
                type(info.st_nlink) is int
                and info.st_nlink > 0
                and runtime._read(paths[role], os_role=role)
            )

    for result in ("absolute", "zero", "full_buffer", "oversized", "relative"):
        with monkeypatch.context() as mp:
            wroot = tmp_path / f"Windows-系统-{result}"
            wroot.mkdir()
            mp.setattr(runtime, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
            mp.setenv("SystemRoot", str(tmp_path / "caller-controlled"))
            directory = "relative/Windows" if result == "relative" else str(wroot)
            calls: list[int] = []

            def get_win_dir(buffer, size, d=directory, r=result, c=calls):
                c.append(size)
                buffer.value = d
                return {"zero": 0, "full_buffer": size, "oversized": size + 1}.get(r, len(d))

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
                with pytest.raises(AiflowError) as caught:
                    runtime._windows_root()
                assert caught.value.code == "NODE_HOST_UNSUPPORTED"
            assert (
                calls == [32768]
                and get_win_dir.argtypes == (wintypes.LPWSTR, wintypes.UINT)
                and get_win_dir.restype is wintypes.UINT
            )

    # Git role paths & host tool catalog
    for entry in ("cmd/git.exe", "mingw64/bin/git.exe"):
        assert runtime._git_role_paths(tmp_path / entry) == {
            "git": tmp_path / entry,
            "git_backend": tmp_path / "mingw64/bin/git.exe",
            "git_upload_pack": tmp_path / "mingw64/bin/git-upload-pack.exe",
            "git_sh": tmp_path / "usr/bin/sh.exe",
        }
    for entry in ("tools/git.exe", "cmd/not-git.exe", "git.exe"):
        with pytest.raises(AiflowError):
            runtime._git_role_paths(tmp_path / entry)

    for role in (
        "git",
        "git_backend",
        "git_upload_pack",
        "git_sh",
        "config_added",
        "config_removed",
        "git_hardlink",
    ):
        with monkeypatch.context() as mp:
            sub = tmp_path / f"ht-{role}"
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
            config = windows / "System32/WindowsPowerShell/v1.0/powershell.exe.config"
            if role == "config_removed":
                config.write_bytes(b"controlled configuration")
            mp.setattr(runtime.shutil, "which", lambda _n, g=git: str(g))
            before = runtime._host_tools()
            if role == "config_added":
                config.write_bytes(b"new configuration")
            elif role == "config_removed":
                config.unlink()
            elif role == "git_hardlink":
                os.link(gr["git_upload_pack"], sub / "alias.exe")
                with pytest.raises(AiflowError):
                    runtime._host_tools()
                continue
            else:
                tgt = gr[role]
                r2 = tgt.with_name("replacement.exe")
                r2.write_bytes(tgt.read_bytes())
                os.replace(r2, tgt)
            assert runtime._canonical(runtime._host_tools()) != runtime._canonical(before)

    with monkeypatch.context() as mp:
        mp.setattr(runtime, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
        mp.setattr(runtime.shutil, "which", lambda _n: None)
        with pytest.raises(AiflowError, match="Bound Git is unavailable"):
            runtime._host_tools()

    # JSON, PE x64, limits, shims, coverage counters/deadline
    for data in (b'{"x":1,"x":1}', b'{"x":NaN}', b'{"x":1e9999}', b'"\\ud800"', b'"\xff"', b"["):
        with pytest.raises(AiflowError):
            runtime._json_bytes(data)

    for idx, mut in enumerate(
        (
            lambda e: e.__setitem__(slice(68, 70), (0xAA64).to_bytes(2, "little")),
            lambda e: e.__setitem__(slice(68, 70), (0x14C).to_bytes(2, "little")),
            lambda e: e.__setitem__(slice(64, 68), b"fake"),
            lambda e: e.__setitem__(slice(60, 64), (999).to_bytes(4, "little")),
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
        with pytest.raises(AiflowError):
            runtime._node_x64(pe)

    orig_p = tmp_path / "original"
    runtime._write_new(orig_p, b"1234")
    assert runtime._read(orig_p, limit=4) == b"1234"
    with pytest.raises(AiflowError):
        runtime._read(orig_p, limit=3)
    with pytest.raises(FileExistsError):
        runtime._write_new(orig_p, b"overwritten")
    assert orig_p.read_bytes() == b"1234"

    for suffix in (".cmd", ".exe", ".ps1"):
        sp = tmp_path / ("ordinary" + suffix)
        sp.write_bytes(b"ordinary immutable material")
        assert runtime._read(sp) == b"ordinary immutable material"

    f_dir, s_dir = tmp_path / "first", tmp_path / "second"
    f_dir.mkdir()
    s_dir.mkdir()
    (f_dir / "one").write_bytes(b"abcd")
    (s_dir / "two").write_bytes(b"efgh")
    budget = [2, 7]
    runtime._inventory(f_dir, budget=budget)
    with pytest.raises(AiflowError, match="Combined"):
        runtime._inventory(s_dir, budget=budget)

    for kind in ("command", "directory"):
        sh = tmp_path / f"shim-{kind}"
        (sh / ".bin").mkdir(parents=True)
        (sh / ".bin/unowned.cmd").write_bytes(
            b"@echo off\r\necho unowned\r\n"
        ) if kind == "command" else (sh / ".bin/unowned").mkdir()
        with pytest.raises(AiflowError):
            runtime._dependency_shims(sh, set(), runtime._inventory(sh))

    with monkeypatch.context() as mp:
        mp.setattr(node, "monotonic", iter((0.0, 31.0)).__next__)
        with pytest.raises(AiflowError) as caught:
            node.validate_node_line_coverage(
                {"src/local/example.ts": {}},
                tracked_sources={"src/local/example.ts": b"export const x = 1;\n"},
                changed_lines={},
                deleted_sources=(),
                expected_executable_lines={"src/local/example.ts": [1]},
            )
        assert caught.value.code == "NODE_COVERAGE_TIMEOUT"

    for counter, val in (("f", True), ("f", 1.0), ("b", [False]), ("b", [0.0]), ("b", 1)):
        report = {
            "path": "src/local/example.ts",
            "statementMap": {
                "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 19}}
            },
            "s": {"0": 1},
            counter: {"0": val},
        }
        with pytest.raises(AiflowError):
            node.validate_node_line_coverage(
                {"src/local/example.ts": report},
                tracked_sources={"src/local/example.ts": b"export const x = 1;\n"},
                expected_executable_lines={"src/local/example.ts": [1]},
                changed_lines={},
                deleted_sources=(),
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
        "unknown_field": lambda: document.__setitem__("unknown", True),
        "old_version": lambda: document.__setitem__("kind", "aiflow-node-prepared-3.0"),
        "version": lambda: document["versions"].__setitem__("node", "0.0.0"),
        "semantic": lambda: document.__setitem__("semantic_contract_sha256", "0" * 64),
        "manifest_count": refs.pop,
        "manifest_name": lambda: refs[0].__setitem__("name", "outside.json"),
        "manifest_bool": lambda: refs[0].__setitem__("size", True),
        "manifest_float": lambda: refs[0].__setitem__("size", float(refs[0]["size"])),
        "manifest_digest": lambda: refs[0].__setitem__("sha256", "0" * 64),
        "payload_parent": lambda: document["payload"].__setitem__("path", str(root)),
        "payload_identity": lambda: document["payload"]["identity"].__setitem__("inode", False),
    }
    if mutation in ops:
        ops[mutation]()
    data = runtime._canonical(document) + (b"\n" if mutation == "noncanonical" else b"")
    digest = runtime._sha(data)
    directory = task / "node-prepared" / digest
    directory.mkdir(parents=True)
    for name, value in {**originals, "prepared.json": data}.items():
        (directory / name).write_bytes(value)
    if mutation == "extra_original":
        (directory / "unknown.json").write_bytes(b"{}")
    if mutation == "mutated_original":
        (directory / "source.json").write_bytes(b"{}")
    return digest, binding


def test_prepared_loader_build_config_receipt_and_git_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = tmp_path / "prep-ok"
    digest, binding = _prepared_originals(sub)
    prepared, originals = runtime._load_prepared(sub, "TASK-0001", digest, binding)
    assert prepared["binding"] == binding and tuple(originals) == runtime.MANIFEST_NAMES

    for mutation in (
        "unknown_field",
        "old_version",
        "version",
        "semantic",
        "manifest_count",
        "manifest_name",
        "manifest_bool",
        "manifest_float",
        "manifest_digest",
        "payload_parent",
        "payload_identity",
        "noncanonical",
        "extra_original",
        "mutated_original",
    ):
        d, b = _prepared_originals(tmp_path / f"pm-{mutation}", mutation)
        with pytest.raises(AiflowError):
            runtime._load_prepared(tmp_path / f"pm-{mutation}", "TASK-0001", d, b)

    for selector in ("A" * 64, "0" * 63, "../outside", ""):
        with pytest.raises(AiflowError):
            runtime._load_prepared(tmp_path, "TASK-0001", selector, {})

    for source_root in ("src", "src/local"):
        bsub = tmp_path / f"dist-{source_root.replace('/', '_')}"
        bsub.mkdir()
        (bsub / "tsconfig.json").write_text(
            json.dumps(
                {
                    "compilerOptions": {
                        "outDir": "dist",
                        "rootDir": source_root,
                        "sourceMap": True,
                        "declaration": True,
                        "declarationMap": True,
                    }
                }
            ),
            encoding="utf-8",
        )
        outputs = runtime._dist_paths(bsub, {"files": [{"path": "src/local/example.ts"}]})
        stem = "dist/local/example" if source_root == "src" else "dist/example"
        assert outputs == tuple(sorted(stem + s for s in (".js", ".js.map", ".d.ts", ".d.ts.map")))
        for out in outputs:
            p = bsub / out
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"owned output")
        runtime._dist(bsub, outputs)
        (bsub / "dist/unexpected.js").write_bytes(b"unknown")
        with pytest.raises(AiflowError):
            runtime._dist(bsub, outputs)

    for mut in (
        ("set", "c", "extends", "outside.json"),
        ("set", "c", "compilerOptions", "rootDir", "unknown"),
        ("set", "c", "compilerOptions", "declaration", False),
        ("set", "c", "compilerOptions", "declarationMap", False),
        ("set", "c", "compilerOptions", "sourceMap", False),
        ("set", "c", "compilerOptions", "noEmit", True),
        ("set", "c", "compilerOptions", "emitDeclarationOnly", True),
    ):
        cfg = {
            "compilerOptions": {
                "outDir": "dist",
                "rootDir": "src",
                "sourceMap": True,
                "declaration": True,
                "declarationMap": True,
            }
        }
        apply_ops({"c": cfg}, mut)
        (tmp_path / "tsconfig.json").write_text(json.dumps(cfg), encoding="utf-8")
        with pytest.raises(AiflowError):
            runtime._dist_paths(tmp_path, {"files": []})

    if os.name == "nt":
        env = {"SystemRoot": os.environ["SystemRoot"]}
        rdir = tmp_path / "proc-stream"
        argv = (sys.executable, "-I", "-B", "-c", "print('token=private-value')")
        receipt = runtime._process(argv, cwd=tmp_path, environment=env, timeout=30, output=rdir)
        runtime._validate_receipt(rdir, receipt, argv=argv, cwd=tmp_path, environment=env)
        assert b"private-value" not in (rdir / "stdout.log").read_bytes()
        (rdir / "stdout.raw").write_bytes(b"forged output")
        with pytest.raises(AiflowError):
            runtime._validate_receipt(rdir, receipt)

        rdir2 = tmp_path / "proc-rebind"
        argv2 = (sys.executable, "-I", "-B", "-c", "pass")
        base_rec = runtime._process(argv2, cwd=tmp_path, environment=env, timeout=30, output=rdir2)
        for mut in (
            ("set", "c", "stdout_size", False),
            ("set", "c", "duration_ms", lambda e: float(e["c"]["duration_ms"])),
            ("set", "c", "argv", ["unbound"]),
            ("set", "c", "cwd", str(tmp_path / "other")),
            ("set", "c", "environment_sha256", "0" * 64),
            ("set", "c", "receipt", "stdout_eof", False),
        ):
            ch = deepcopy(base_rec)
            apply_ops({"c": ch}, mut)
            (rdir2 / "receipt.json").write_bytes(runtime._canonical(ch))
            with pytest.raises(AiflowError):
                runtime._validate_receipt(rdir2, ch, argv=argv2, cwd=tmp_path, environment=env)

    with pytest.raises(AiflowError) as caught:
        runtime._engine()
    assert caught.value.code == "NODE_ENGINE_NOT_INSTALLED"

    for nl in ("\n", "\r\n"):
        with monkeypatch.context() as mp:
            gdir, head, tree = tmp_path / "git", "a" * 40, "b" * 40
            calls, reads, ancestors = [], [], []
            mp.setattr(
                runtime,
                "_git",
                lambda r, *a, c=calls: (
                    c.append((r, a)) or (nl.join((str(gdir), head, tree)) + nl).encode()
                ),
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

    for fault in ("missing", "extra", "blank", "relative", "head", "tree", "uppercase", "encoding"):
        with monkeypatch.context() as mp:
            fields = [str(tmp_path / "git"), "a" * 40, "b" * 40]
            if fault == "missing":
                fields.pop()
            elif fault in {"extra", "blank"}:
                fields.append("unrecognized" if fault == "extra" else "")
            elif fault in {"relative", "head", "tree", "uppercase"}:
                idx, val = {
                    "relative": (0, "relative/git"),
                    "head": (1, "a" * 39),
                    "tree": (2, "not-a-tree"),
                    "uppercase": (1, "A" * 40),
                }[fault]
                fields[idx] = val
            raw = (b"\xff" if fault == "encoding" else b"") + ("\n".join(fields) + "\n").encode()
            mp.setattr(runtime, "_git", lambda *_, r=raw: r)
            forbid_calls(
                mp, (runtime, "_ancestors"), (runtime, "_read"), message="Malformed Git facts"
            )
            with pytest.raises(AiflowError) as caught:
                runtime._git_state(tmp_path)
            assert caught.value.code == "NODE_GIT_INVALID"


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


def _git_object(root: Path, data: bytes, *arguments: str) -> str:
    return (
        subprocess.run(
            ("git", *arguments), cwd=root, input=data, capture_output=True, check=True, timeout=30
        )
        .stdout.decode()
        .strip()
    )


def test_original_root_drift_refresh_and_review_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _original_root_seed: Path
) -> None:
    import aiflow.task_service
    from aiflow.git_context import _run_git

    assert (
        runtime._environment(
            tmp_path / "node/node.exe", tmp_path, tmp_path, tmp_path / "git/cmd/git.exe"
        )["NODE_DISABLE_COMPILE_CACHE"]
        == "1"
    )

    record = SimpleNamespace(task={"task_id": "TASK-0001"}, events=[])
    monkeypatch.setattr(aiflow.task_service, "read_task_record_strict", lambda *_: record)

    for mutation in ("nested", "ignored_new", "ignored_same_length"):
        root = _clone_original_root(tmp_path / f"mut-{mutation}", _original_root_seed)
        before = runtime._root_snapshot(root, "TASK-0001")
        if mutation in {"nested", "ignored_new"}:
            (
                root / ("untracked/new.txt" if mutation == "nested" else ".ai/private/new.txt")
            ).write_bytes(b"unknown")
        else:
            p = root / ".ai/private/note"
            info = p.stat()
            p.write_bytes(b"other")
            os.utime(p, ns=(info.st_atime_ns, info.st_mtime_ns))
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(root, "TASK-0001", before)
        assert caught.value.code == "NODE_ROOT_DRIFT"

    # Private contents never read + identical index refresh + leftover lock
    for refresh in ("git_status", "identical_atomic_index"):
        root = _clone_original_root(tmp_path / f"ref-{refresh}", _original_root_seed)
        private = root / ".ai/private/note"
        orig_read = runtime._read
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
        if refresh == "git_status":
            _run_git(
                root,
                ("status", "--porcelain=v1", "--untracked-files=all"),
                failure_code="GIT_STATUS_FAILED",
            )
        else:
            idx = root / ".git/index"
            rep = root / ".git/index.observed-refresh"
            rep.write_bytes(idx.read_bytes())
            rep.replace(idx)
        assert runtime._git_state(root) == before["git"]
        runtime._check_root(root, "TASK-0001", before)
        (root / ".git/index.lock").write_bytes(b"unowned active lock")
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(root, "TASK-0001", before)
        assert caught.value.code == "NODE_ROOT_DRIFT"

    # Owned run & free run exemption
    run_root = _clone_original_root(tmp_path / "owned-run", _original_root_seed)
    logs = run_root / ".ai/tasks/TASK-0001/logs"
    logs.mkdir()
    run = logs / "controlled-run"
    before = runtime._root_snapshot(run_root, "TASK-0001", run)
    (run / "node/raw").mkdir(parents=True)
    (run / "node/raw/output").write_bytes(b"owned output")
    runtime._check_root(run_root, "TASK-0001", before, run)
    (logs / "unowned-output").write_bytes(b"not owned by run")
    for target in (run, run_root / "untracked"):
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(run_root, "TASK-0001", before, target)
        assert caught.value.code == "NODE_ROOT_DRIFT"

    # Review resolution tracking
    for fault in (None, "severity", "removed", "reviewer", "actor", "float"):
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
                    "actor": "reviewer",
                    "resolved_at": resolved["recorded_at"],
                },
            )
            event = {
                "event_type": "review_finding_resolved",
                "actor": "reviewer",
                "payload": {"review_id": "REV-0001", "revision": 2, "finding_id": "RF-001"},
            }
            if fault == "severity":
                resolved["findings"][0]["severity"] = "low"
            elif fault == "removed":
                resolved["findings"] = []
            elif fault == "reviewer":
                resolved["reviewer"] = "other"
            elif fault == "actor":
                resolved["findings"][0]["resolution"]["actor"] = "other"
            elif fault == "float":
                event["payload"]["revision"] = 2.0
            rpath = tdir / "reviews/REV-0001-r0002.json"
            rpath.write_bytes(runtime._canonical(resolved))
            ev_list.append(event)
            if fault is not None:
                with pytest.raises(AiflowError):
                    runtime._check_root(root, "TASK-0001", before)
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

    for history in ("reverted_change", "merge_ancestor", "unrelated_root"):
        root = _clone_original_root(tmp_path / f"hist-{history}", _original_root_seed)
        ancestor = run_git(root, "rev-parse", "HEAD")
        if history == "merge_ancestor":
            (root / "protected.txt").write_bytes(b"already reviewed subject\n")
            run_git(root, "add", "protected.txt")
            run_git(root, "commit", "--quiet", "-m", "Synthetic reviewed subject")
        before = runtime._root_snapshot(root, "TASK-0001")
        old, tree = before["git"]["head"], run_git(root, "rev-parse", "HEAD^{tree}")
        if history == "reverted_change":
            blob = _git_object(
                root, b"unrelated intermediate content\n", "hash-object", "-w", "--stdin"
            )
            changed = [
                f"100644 blob {blob}\tprotected.txt" if r.endswith("\tprotected.txt") else r
                for r in run_git(root, "ls-tree", tree).splitlines()
            ]
            middle = run_git(
                root,
                "commit-tree",
                _git_object(root, ("\n".join(changed) + "\n").encode(), "mktree"),
                "-p",
                old,
                "-m",
                "Unrelated change",
            )
            parents: tuple[str, ...] = ("-p", middle)
        elif history == "merge_ancestor":
            parents = ("-p", old, "-p", ancestor)
        else:
            parents = ("-p", old, "-p", run_git(root, "commit-tree", tree, "-m", "Unrelated root"))
        msg = "Synthetic final governance commit"
        new = run_git(root, "commit-tree", tree, *parents, "-m", msg)
        run_git(root, "update-ref", "-m", "commit: " + msg, "HEAD", new, old)
        (root / ".git/COMMIT_EDITMSG").write_bytes((msg + "\n").encode())
        assert run_git(root, "diff", "--name-only", old, new) == ""
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(root, "TASK-0001", before)
        assert caught.value.code == "NODE_ROOT_DRIFT"

    for packed in (False, True):
        root = _clone_original_root(tmp_path / f"pack-{packed}", _original_root_seed)
        if packed:
            run_git(root, "pack-refs", "--all")
        before = runtime._root_snapshot(root, "TASK-0001")
        _audit_commit(root)
        runtime._check_root(root, "TASK-0001", before)

    for mutation in ("config", "hook", "info", "old_object", "unknown"):
        root = _clone_original_root(tmp_path / f"adm-{mutation}", _original_root_seed)
        before = runtime._root_snapshot(root, "TASK-0001")
        _audit_commit(root)
        gdir = root / ".git"
        if mutation == "config":
            with (gdir / "config").open("ab") as s:
                s.write(b"\n[synthetic]\nvalue = changed\n")
        elif mutation in {"hook", "info", "unknown"}:
            (
                gdir
                / {
                    "hook": "hooks/pre-commit.sample",
                    "info": "info/exclude",
                    "unknown": "unknown-admin-file",
                }[mutation]
            ).write_bytes(b"unknown\n")
        else:
            p = Path(
                next(
                    r["path"]
                    for r in before["metadata"]
                    if "/objects/" in r["path"].replace("\\", "/")
                    and stat.S_ISREG(r["identity"]["mode"])
                )
            )
            info, data = p.stat(), p.read_bytes()
            p.chmod(0o666)
            p.write_bytes(data)
            os.utime(p, ns=(info.st_atime_ns, info.st_mtime_ns))
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(root, "TASK-0001", before)
        assert caught.value.code == "NODE_ROOT_DRIFT"

    for mutation in ("prefix", "chain", "message", "unknown_object"):
        root = _clone_original_root(tmp_path / f"forg-{mutation}", _original_root_seed)
        before = runtime._root_snapshot(root, "TASK-0001")
        _audit_commit(root)
        gdir = root / ".git"
        if mutation == "message":
            (gdir / "COMMIT_EDITMSG").write_bytes(b"not current commit message\n")
        elif mutation == "unknown_object":
            (gdir / "objects/aa").mkdir(exist_ok=True)
            (gdir / ("objects/aa/" + "b" * 38)).write_bytes(b"not a reachable object")
        else:
            lp = gdir / "logs/HEAD"
            data, size = lp.read_bytes(), before["git_audit"]["logs"][str(lp)]["size"]
            lp.write_bytes(
                (b"1" + data[1:])
                if mutation == "prefix"
                else (data[:size] + b"0" * 40 + data[size + 40 :])
            )
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(root, "TASK-0001", before)
        assert caught.value.code == "NODE_ROOT_DRIFT"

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
    with pytest.raises(AiflowError) as caught:
        runtime._check_root(linked, "TASK-0001", before)
    assert caught.value.code == "NODE_ROOT_DRIFT"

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
    for mutation in ("paths", "bool_size", "sha", "prefix_extra", "logs_type", "extra"):
        snap = deepcopy(base_snap)
        audit = snap["git_audit"]
        prefix = next(iter(audit["logs"].values()))
        if mutation == "paths":
            audit["logs"][str(private)] = {"size": 0, "sha256": runtime._sha(b"")}
        elif mutation == "bool_size":
            prefix["size"] = True
        elif mutation == "sha":
            prefix["sha256"] = "not-a-digest"
        elif mutation == "prefix_extra":
            prefix["extra"] = True
        elif mutation == "logs_type":
            audit["logs"] = []
        else:
            audit["extra"] = True
        with pytest.raises(AiflowError) as caught:
            runtime._check_root(role_root, "TASK-0001", snap)
        assert caught.value.code == "NODE_ROOT_DRIFT"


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
    entry = {
        "path": path,
        "statementMap": {
            "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 23}}
        },
        "s": {"0": 1},
    }
    counts = {"lines": {"total": 1, "covered": 1, "skipped": 0, "pct": 100}}
    (reports / "coverage-final.json").write_text(json.dumps({path: entry}), encoding="utf-8")
    (reports / "coverage-summary.json").write_text(
        json.dumps({path: counts, "total": counts}), encoding="utf-8"
    )
    mapping = {
        "schema_version": "1.0",
        "method": runtime.COVERAGE_METHOD,
        "files": {
            "src/local/example.ts": {
                "sha256": runtime._sha((root / "src/local/example.ts").read_bytes()),
                "lines": [1],
            }
        },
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
    assert (
        runtime._coverage(root, ok_dir, source, base, subject, root) == result
        and runtime._coverage_originals(ok_dir, result) != originals
    )

    def _patch_json(p: Path, mut) -> None:
        d = json.loads(p.read_text())
        res = mut(d)
        p.write_text(json.dumps(d if res is None else res))

    for fault, target_rel, fn in (
        ("extra_report", "coverage/unknown.json", lambda p: p.write_bytes(b"{}")),
        (
            "missing_map",
            "expected-map.json",
            lambda p: _patch_json(p, lambda d: d.__setitem__("files", {})),
        ),
        (
            "map_hash",
            "expected-map.json",
            lambda p: p.write_text(
                p.read_text().replace(
                    runtime._sha((root / "src/local/example.ts").read_bytes()), "0" * 64
                )
            ),
        ),
        (
            "map_lines",
            "expected-map.json",
            lambda p: p.write_text(p.read_text().replace("[1]", "[]")),
        ),
        (
            "external_source",
            "coverage/coverage-final.json",
            lambda p: _patch_json(
                p, lambda d: {str(p.parents[1] / "outside.ts"): d.pop(next(iter(d)))}
            ),
        ),
        (
            "path_identity",
            "coverage/coverage-final.json",
            lambda p: _patch_json(
                p, lambda d: d[next(iter(d))].__setitem__("path", "../outside.ts")
            ),
        ),
        (
            "missing_summary",
            "coverage/coverage-summary.json",
            lambda p: _patch_json(p, lambda d: d.pop(next(k for k in d if k != "total")) and None),
        ),
        (
            "summary_extra",
            "coverage/coverage-summary.json",
            lambda p: _patch_json(p, lambda d: d.__setitem__("unknown", d["total"])),
        ),
        (
            "summary_count",
            "coverage/coverage-summary.json",
            lambda p: _patch_json(
                p,
                lambda d: d[next(k for k in d if k != "total")]["lines"].__setitem__("covered", 0),
            ),
        ),
        (
            "summary_bool",
            "coverage/coverage-summary.json",
            lambda p: _patch_json(
                p,
                lambda d: d[next(k for k in d if k != "total")]["lines"].__setitem__("total", True),
            ),
        ),
        ("missing_diff", "source.diff", lambda p: p.unlink()),
        ("wrong_diff", "source.diff", lambda p: p.write_bytes(b"forged")),
    ):
        sub = tmp_path / f"cov-{fault}"
        _coverage_reports(root, sub)
        (sub / "source.diff").write_bytes(diff)
        fn(sub / target_rel)
        with pytest.raises(AiflowError):
            runtime._coverage(root, sub, source, base, subject, root)


def test_native_metadata_same_handle_and_uncertainty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))

    def run_case(kind: str = "file", fault: str | None = None):
        sub = tmp_path / f"nm-{kind}-{fault}"
        sub.mkdir()
        path = sub / kind
        path.mkdir() if kind == "directory" else path.write_bytes(b"metadata only")
        directory = kind == "directory"
        attrs, mode = (
            (0x10 if directory else 0x20),
            ((stat.S_IFDIR | 0o755) if directory else (stat.S_IFREG | 0o644)),
        )
        state = SimpleNamespace(opened=[], held=[], basic=[], closed=[], stat_reads=[])
        expected = {
            "device": 71,
            "inode": (3 << 32) | 19,
            "nlink": 1,
            "size": (5 << 32) | 23,
            "mtime_ns": WRITTEN_NS,
            "ctime_ns": CREATED_NS,
            "mode": (stat.S_IFDIR if directory else stat.S_IFREG) | 0o644,
            "attributes": attrs,
        }

        def safe_info(selected, *, directory=False):
            assert selected == path and directory is (kind == "directory")
            state.stat_reads.append(selected)
            return SimpleNamespace(
                st_dev=71,
                st_ino=expected["inode"]
                + int(fault == "path_replaced" and len(state.stat_reads) == 2),
                st_nlink=1,
                st_size=expected["size"],
                st_mtime_ns=WRITTEN_NS,
                st_ctime_ns=CREATED_NS,
                st_mode=mode,
                st_file_attributes=attrs,
            )

        def create(*args):
            state.opened.append(args)
            return (
                None
                if fault == "open_none"
                else (ctypes.c_void_p(-1).value if fault == "open_invalid" else HANDLE)
            )

        def information(handle, pointer):
            state.held.append(handle)
            if fault == "information_unavailable":
                return False
            held = pointer._obj
            held.attributes = attrs ^ (0x10 if fault == "object_type" else 0)
            held.volume, held.index_high, held.index_low = (
                71 + int(fault == "volume"),
                3 + int(fault == "file_id"),
                19,
            )
            held.links, held.size_high, held.size_low = (
                (2 if fault == "link_count" else 1),
                5 + int(fault == "size"),
                23,
            )
            for fld, unix_ns in (("creation", CREATED_NS), ("write", WRITTEN_NS)):
                ticks = FILETIME_EPOCH + unix_ns // 100 + int(fault == fld + "_time")
                setattr(held, fld + "_low", ticks & 0xFFFFFFFF)
                setattr(held, fld + "_high", ticks >> 32)
            return True

        def basic_information(handle, info_cls, pointer, size):
            state.basic.append((handle, info_cls, size))
            if fault == "basic_unavailable" or (
                fault == "final_unavailable" and len(state.basic) == 2
            ):
                return False
            basic = pointer._obj
            assert size == ctypes.sizeof(basic)
            basic.creation, basic.access, basic.write = (
                FILETIME_EPOCH + CREATED_NS // 100,
                FILETIME_EPOCH + CREATED_NS // 100 + len(state.basic),
                FILETIME_EPOCH + WRITTEN_NS // 100,
            )
            basic.change, basic.attributes = (
                CHANGE_TIME + int(fault == "change_time" and len(state.basic) == 2),
                attrs,
            )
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

    for kind in ("file", "directory"):
        path, expected, state = run_case(kind)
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

    for fault in (
        "open_none",
        "open_invalid",
        "information_unavailable",
        "basic_unavailable",
        "volume",
        "file_id",
        "link_count",
        "size",
        "object_type",
        "creation_time",
        "write_time",
        "path_replaced",
        "final_unavailable",
        "change_time",
        "close_failed",
    ):
        path, _exp, state = run_case(fault=fault)
        with pytest.raises(ContractError) as failure:
            runtime._metadata_identity(path)
        assert failure.value.code == "NODE_ROOT_DRIFT"
        assert state.closed == ([] if fault in {"open_none", "open_invalid"} else [HANDLE])
        if fault == "information_unavailable":
            assert state.basic == []
