"""Ordinary-wheel acceptance for the closed installed-engine primitive."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import warnings
import zipfile
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest
from test_answer_command import specification
from test_resource_bundle_distribution import (
    _build,
    _environment,
    _installed_bundle,
    _source,
    _wheelhouse,
)

from tests._support import OwnedTempDir, _dir_identity, remove_test_tree

ROOT = Path(__file__).resolve().parents[2]
MODULES = ("installed_mutations.py", "installed_probe.py")
PROBES = tuple(f"MUT-V2-{n:03d}" for n in range(1, 6))
TASK = "TASK-0001"
_COVERAGE_MERGE_LOCK = threading.Lock()


def _copy_git(root: Path) -> Path:
    """Give the runtime ordinary copies of the fixed public Git host roles."""
    exe = shutil.which("git")
    assert exe, "Git is required for the synthetic task"
    ep = Path(exe).absolute()
    src = ep.parent.parent if ep.parent.name.casefold() == "cmd" else ep.parent.parent.parent
    if ep.parent.name.casefold() != "cmd":
        assert ep.parent.name.casefold() == "bin" and ep.parent.parent.name.casefold() == "mingw64"
    for rel in ("cmd", "mingw64/bin", "usr/bin"):
        for dp, names, files in os.walk(src / rel, followlinks=False):
            for name in (*names, *files):
                info = (Path(dp) / name).lstat()
                assert not stat.S_ISLNK(info.st_mode) and not (
                    getattr(info, "st_file_attributes", 0) & 0x400
                )
        shutil.copytree(src / rel, root / rel, copy_function=shutil.copyfile)
    for (
        rel
    ) in "cmd/git.exe mingw64/bin/git.exe mingw64/bin/git-upload-pack.exe usr/bin/sh.exe".split():
        a = root / rel
        assert a.read_bytes() == (src / rel).read_bytes() and a.lstat().st_nlink == 1
    return root / "cmd"


class OrdinaryEngine:
    def __init__(self, python: Path, root: Path, git: Path, wheel: Path, origin: str) -> None:
        self.python, self.root, self.git, self.wheel, self.origin = python, root, git, wheel, origin

    def run(
        self,
        target: Path,
        code: str,
        *arguments: str,
        original_git: bool = False,
        instrument: bool = True,
        env_root: Path | None = None,
    ) -> dict:
        import coverage

        active = coverage.Coverage.current() if instrument else None
        data_file = self.root / (".coverage-installed-" + uuid4().hex)
        installed = self.python.parents[1] / "Lib/site-packages/aiflow"
        if active is not None:
            wrapper = """import importlib.util, sys
from pathlib import Path
code, pkg, out = (sys.argv.pop(1) for _ in range(3))
spec = importlib.util.spec_from_file_location('coverage', pkg, submodule_search_locations=[
    str(Path(pkg).parent)])
mod = importlib.util.module_from_spec(spec); sys.modules['coverage'] = mod
spec.loader.exec_module(mod)
cov = mod.Coverage(data_file=out, branch=True, source=['aiflow'], config_file=False); cov.start()
try: exec(compile(code, '<installed-mutation-test>', 'exec'), {'__name__': '__main__'})
finally: cov.stop(); cov.save()
"""
            argv = [wrapper, code, str(Path(coverage.__file__)), str(data_file)]
        else:
            argv = [code]
        orig_git = shutil.which("git") if original_git else None
        assert not original_git or orig_git
        git = Path(orig_git).absolute().parent if orig_git else self.git
        owned_env = (
            OwnedTempDir(prefix="env-", dir=self.root, auto_cleanup=False)
            if env_root is None
            else None
        )
        iso_root = owned_env.path if owned_env is not None else env_root
        assert iso_root is not None
        try:
            env = {
                **_environment(iso_root),
                "PATH": f"{git}{os.pathsep}{_environment(iso_root)['PATH']}",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_OPTIONAL_LOCKS": "0",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            completed = subprocess.run(
                [str(self.python), "-I", "-B", "-c", *argv, str(target), *arguments],
                cwd=target,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=900,
                check=False,
            )
        finally:
            if owned_env is not None:
                owned_env.cleanup()
        if active is not None and data_file.exists():
            measured = coverage.CoverageData(basename=str(data_file))
            measured.read()
            with _COVERAGE_MERGE_LOCK:
                active.get_data().update(
                    measured,
                    map_path=lambda fn: str(
                        (
                            ROOT
                            / "src/aiflow"
                            / Path(fn).resolve().relative_to(installed.resolve())
                        ).resolve()
                    ),
                )
        assert completed.returncode == 0 and completed.stderr == "", (
            f"{completed.stdout}\n{completed.stderr}"
        )
        return json.loads(completed.stdout.strip())


@pytest.fixture(scope="session")
def ordinary_engines(tmp_path_factory: pytest.TempPathFactory) -> dict[str, OrdinaryEngine]:
    if sys.platform != "win32" or sys.version_info[:2] != (3, 11):
        pytest.skip("installed primitive execution supports Windows CPython 3.11")
    root = tmp_path_factory.mktemp("im")
    assert not root.resolve().is_relative_to(ROOT), "ordinary acceptance must run outside checkout"
    source = root / "s"
    _source(source, crlf=False, identity=b"public-synthetic-installed-mutations-only")
    source_sdist = root / "s-sd"
    shutil.copytree(source, source_sdist, copy_function=shutil.copyfile)
    wheels, envs = root / "wh", {n: root / f"env-{n}" for n in ("wd", "sd", "wr")}
    for d in envs.values():
        d.mkdir()
    with ThreadPoolExecutor(max_workers=4) as pool:
        git_f, wh_f = pool.submit(_copy_git, root / "g"), pool.submit(_wheelhouse, wheels)
        dir_f = pool.submit(_build, source, root / "wd", "wheel", envs["wd"])
        reb_f = pool.submit(
            lambda: _build(
                _build(source_sdist, root / "sd", "sdist", envs["sd"]),
                root / "wr",
                "wheel",
                envs["wr"],
            )
        )
        git, locked, direct, rebuilt = git_f.result(), wh_f.result(), dir_f.result(), reb_f.result()
    expected = {n: (ROOT / "src/aiflow" / n).read_bytes() for n in MODULES}
    for wheel in (direct, rebuilt):
        with zipfile.ZipFile(wheel) as zf:
            assert {n: zf.read("aiflow/" + n) for n in MODULES} == expected

    def install_origin(origin: str, wheel: Path) -> OrdinaryEngine:
        prefix, env_dir = root / origin, root / f"env-{origin}"
        env_dir.mkdir()
        _installed_bundle(wheel, wheels, locked, prefix, env_dir)
        if origin == "direct":
            cmd = [
                str(prefix / "Scripts/python.exe"),
                "-I",
                "-m",
                "pip",
                "uninstall",
                "-y",
                "pip",
                "setuptools",
            ]
            subprocess.run(
                cmd,
                cwd=env_dir,
                env=_environment(env_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=60,
            )
        return OrdinaryEngine(prefix / "Scripts/python.exe", root, git, wheel, origin)

    with ThreadPoolExecutor(max_workers=2) as pool:
        df, rf = (
            pool.submit(install_origin, "direct", direct),
            pool.submit(install_origin, "rebuilt", rebuilt),
        )
        return {"direct": df.result(), "rebuilt": rf.result()}


PREPARE = r"""import hashlib, json, os, subprocess, sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from aiflow.approval import approve_task, canonical_action_sha256
from aiflow.classification_service import classify_task
from aiflow.facts_service import record_risk_facts
from aiflow.initialization import preview_initialization, apply_initialization
from aiflow.installed_mutations import prepare_installed_mutations
from aiflow.review_service import build_review_context, record_review
from aiflow.storage import read_task_yaml, resolve_task_path
from aiflow.task_service import start_task, freeze_task, begin_task
from aiflow.verifier_service import build_verifier_context, save_verifier_context
root, copied_git, frozen_spec, rp_dev, rp_ino = (
    Path(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
)
git = lambda *a: subprocess.run(
    ['git', '-c', 'core.fsmonitor=false', *a], cwd=root, capture_output=True, text=True, check=True
).stdout.strip()
(root / 'src/aiflow').mkdir(parents=True)
(root / 'src/aiflow/fixture.py').write_text('value = 1\n', 'utf8')
(root / 'pyproject.toml').write_text('[project]\nname="installed-fixture"\n', 'utf8')
(root / '.gitignore').write_text('.ai/tasks/*/logs/\n__pycache__/\n', 'utf8')
cm = lambda m: git('-c', 'user.name=Fix', '-c', 'user.email=f@example.invalid', 'commit', '-m', m)
git('init', '-b', 'fixture'); git('add', '.'); cm('public synthetic initial tree')
pv = preview_initialization(root)
rev = dict(schema_version='1.0', kind='aiflow-policy-review', preview_sha256=pv['preview_sha256'],
    repository_id=pv['repository_id'], profile=pv['profile'],
    policy_version=pv['policy']['policy_version'], reviewer='fixture-policy-reviewer',
    policies=[dict(path=x['path'], sha256=x['sha256']) for x in pv['policy']['files']],
    outcome='APPROVE')
assert apply_initialization(root, pv, rev)['phase'] == 'installed'
git('add', '.ai'); cm('initialize independent fixture identity')
task = start_task(root, objective='installed-engine fixture',
    allowed_scope=['src/aiflow/fixture.py'], forbidden_actions=['push', 'deploy']).task_id
ip = root.parent / (root.name + '-facts.json')
assert task == 'TASK-0001'
record_risk_facts(root, task, decision_unit_id='DU-001', input_path=ip, actor='fixture-classifier')
resolve_task_path(root, task, 'spec.md').write_text(frozen_spec, 'utf8')
freeze_task(root, task, actor='fixture-specifier')
cls = classify_task(root, task, actor='fixture-classifier')
assert cls['effective_route'] == 'REVIEW' and cls['effective_verification_level'] == 'V2'
ctx = build_review_context(root, task, 'design')
record_review(root, task, actor='fixture-design-reviewer', input_path=dict(
    schema_version='1.0', review_id='REV-0001', review_stage='design', outcome='APPROVE',
    recorded_at=datetime.now(timezone.utc).isoformat(), context_sha256=ctx['context_sha256'],
    summary='Public synthetic fixture contract only', findings=[]))
approve_task(root, task, approval_type='spec', actor='project-owner', reason='Synthetic spec')
begin_task(root, task, actor='fixture-implementer')
save_verifier_context(root, task, build_verifier_context(root, task))
os.environ['PATH'] = copied_git + os.pathsep + os.environ['PATH']
snap = lambda: {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
before = snap()
inputs = prepare_installed_mutations(root, task, verifier_actor='fixture-independent-verifier')
assert before == snap()
assert read_task_yaml(root, task, 'task.yaml')['current_state'] == 'IMPLEMENTING'
ps = json.dumps(dict(kind='installed_engine_mutation_v1', inputs_sha256=inputs.sha256),
    ensure_ascii=False, sort_keys=True, separators=(',', ':'))
action = dict(action_type='installed_engine_mutation_v1', target=task, parameter_summary=ps,
    decision_unit_id='DU-001', classification_input_sha256=inputs.classification_input_sha256,
    subject_commit=inputs.subject_commit, conditions=['Public synthetic installed probes'],
    expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(), single_use=True)
draft = root / '.ai/tasks' / task / 'action-installed-engine-mutation-fixture.json'
draft.write_text(json.dumps(action), 'utf8')
rev = asdict(inputs) | dict(materials=json.loads(inputs.materials),
    materials_sha256=hashlib.sha256(inputs.materials).hexdigest(), inputs_sha256=inputs.sha256,
    action=action, action_sha256=canonical_action_sha256(action))
rp = root.parent / (root.name + '-prepared.json')
payload = json.dumps(rev, ensure_ascii=False, sort_keys=True, indent=2).encode('utf8')
rfd = os.open(rp, os.O_WRONLY)
try:
    rst = os.fstat(rfd)
    assert (int(rst.st_dev), int(rst.st_ino)) == (rp_dev, rp_ino), 'sidecar identity mismatch'
    os.ftruncate(rfd, 0)
    with os.fdopen(rfd, 'wb') as rhandle:
        rfd = -1
        rhandle.write(payload)
finally:
    if rfd >= 0:
        os.close(rfd)
print(json.dumps(dict(task=task, inputs_sha256=inputs.sha256, action=str(draft), review=str(rp),
    action_sha256=rev['action_sha256'], subject=inputs.subject_commit,
    verifier=inputs.verifier_actor, state='IMPLEMENTING')))
"""


class PreparedTask:
    def __init__(self, engine: OrdinaryEngine, root: Path, prepared: dict) -> None:
        self.engine, self.root, self.prepared = engine, root, prepared


def _ir_parent(tmp_path_factory: pytest.TempPathFactory) -> Path:
    temporary = tmp_path_factory.getbasetemp().parent
    return temporary.parent if temporary.name.startswith("aiflow-check-") else temporary


_FACTS = (
    '{"impact_categories":[],"controlled_actions":[],'
    '"permission_requirements":["action_approval"],"reversibility":"reversible",'
    '"business_direction_count":1,"scope":{"clear":true},"impact":{"level":"medium"},'
    '"protections":{"verified_backup":false,"dry_run":false},'
    '"verification":{"automatic":true,"tools_missing":false},"change_characteristics":'
    '{"mechanical":false,"behavior_changed":true,"code_modified":true,'
    '"interaction_scope":"cross_module","regression_risk":true,"error_detectability":"high"},'
    '"verification_requirements":{"acceptance_required":true,"integration_required":true,'
    '"targeted_mutation_required":true,"independent_verifier_required":true}}'
)


@dataclass
class _OwnedIrRecord:
    parent: Path
    target: Path
    parent_identity: tuple[int, int]
    target_identity: tuple[int, int]
    sidecars: list[tuple[Path, tuple[int, int]]] = field(default_factory=list)


_IR_LOCK = threading.Lock()
_IR_CREATED: list[_OwnedIrRecord] = []


def _file_identity(path: Path) -> tuple[int, int] | None:
    from aiflow.process_runner import is_reparse_or_link, stat_identity, win_long_path

    try:
        st = os.lstat(win_long_path(path))
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or is_reparse_or_link(st):
        return None
    return stat_identity(st)


def _unlink_owned_file(path: Path, expected_identity: tuple[int, int]) -> bool:
    from aiflow.process_runner import is_reparse_or_link, stat_identity, win_long_path

    lp = win_long_path(path)
    try:
        st = os.lstat(lp)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if (
        not stat.S_ISREG(st.st_mode)
        or is_reparse_or_link(st)
        or stat_identity(st) != expected_identity
    ):
        return False
    try:
        os.unlink(lp)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _ir_dir_still_owned(rec: _OwnedIrRecord) -> bool:
    from aiflow.process_runner import verify_owned_child_dir

    checked = verify_owned_child_dir(
        rec.parent,
        rec.target,
        parent_identity=rec.parent_identity,
        expected_identity=rec.target_identity,
    )
    return checked is not None and checked[0] != "absent"


def _cleanup_ir_created(*, force: bool = False, warn_remaining: bool = False) -> bool:
    if not force and os.environ.get("AIFLOW_KEEP_TEST_TEMP") == "1":
        return True
    with _IR_LOCK:
        records = list(reversed(_IR_CREATED))
        _IR_CREATED.clear()
    remaining: list[_OwnedIrRecord] = []
    for rec in records:
        dir_ok = remove_test_tree(
            rec.parent,
            rec.target,
            parent_identity=rec.parent_identity,
            expected_identity=rec.target_identity,
        )
        dir_still_owned = False if dir_ok else _ir_dir_still_owned(rec)
        remaining_sidecars: list[tuple[Path, tuple[int, int]]] = []
        for sc_path, sc_id in rec.sidecars:
            if not _unlink_owned_file(sc_path, sc_id) and _file_identity(sc_path) == sc_id:
                remaining_sidecars.append((sc_path, sc_id))
        if dir_still_owned or remaining_sidecars:
            remaining.append(
                _OwnedIrRecord(
                    parent=rec.parent,
                    target=rec.target,
                    parent_identity=rec.parent_identity,
                    target_identity=rec.target_identity,
                    sidecars=remaining_sidecars,
                )
            )
    if remaining:
        with _IR_LOCK:
            _IR_CREATED.extend(reversed(remaining))
        if warn_remaining:
            paths = ", ".join(str(rec.target) for rec in remaining)
            warnings.warn(
                f"Owned installed-mutation temp directories could not be removed: {paths}",
                ResourceWarning,
                stacklevel=2,
            )
        return False
    return True


def _atexit_cleanup_ir_created() -> None:
    _cleanup_ir_created(warn_remaining=True)


atexit.register(_atexit_cleanup_ir_created)


@pytest.fixture(scope="session", autouse=True)
def _ir_cleanup(request: pytest.FixtureRequest) -> None:
    request.addfinalizer(_cleanup_ir_created)


def _create_exclusive_sidecar(
    rec: _OwnedIrRecord, path: Path, payload: bytes | None = None
) -> tuple[int, int]:
    """Exclusively create a sidecar, record its fd identity immediately, then write payload."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        st = os.fstat(fd)
        sc_id = (int(st.st_dev), int(st.st_ino))
    except Exception:
        os.close(fd)
        raise
    with _IR_LOCK:
        rec.sidecars = [(p, fid) for p, fid in rec.sidecars if p != path]
        rec.sidecars.append((path, sc_id))
    with os.fdopen(fd, "wb") as handle:
        if payload:
            handle.write(payload)
    return sc_id


def _overwrite_owned_sidecar(
    path: Path, expected_identity: tuple[int, int], payload: bytes
) -> None:
    """Overwrite an already-owned sidecar only if its open fd still matches expected_identity."""
    fd = os.open(path, os.O_WRONLY)
    try:
        st = os.fstat(fd)
        if (int(st.st_dev), int(st.st_ino)) != expected_identity:
            raise OSError(f"Owned sidecar identity changed before write: {path}")
        os.ftruncate(fd, 0)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
    finally:
        if fd >= 0:
            os.close(fd)


def _prepare_task(engine: OrdinaryEngine, tmp_path_factory: pytest.TempPathFactory) -> PreparedTask:
    parent = _ir_parent(tmp_path_factory).resolve()
    parent_id = _dir_identity(parent)
    if parent_id is None:
        raise OSError(f"IR parent is not a verified directory: {parent}")
    target = Path(tempfile.mkdtemp(prefix="ir", dir=parent))
    target_id = _dir_identity(target)
    if target_id is None:
        raise OSError(f"Created IR directory failed identity check: {target}")
    rec = _OwnedIrRecord(
        parent=parent, target=target, parent_identity=parent_id, target_identity=target_id
    )
    with _IR_LOCK:
        _IR_CREATED.append(rec)
    facts_path = parent / f"{target.name}-facts.json"
    prepared_path = parent / f"{target.name}-prepared.json"
    _create_exclusive_sidecar(rec, facts_path, _FACTS.encode("utf-8"))
    prepared_id = _create_exclusive_sidecar(rec, prepared_path)
    prepared = engine.run(
        target,
        PREPARE,
        str(engine.git),
        specification(),
        str(prepared_id[0]),
        str(prepared_id[1]),
        original_git=True,
    )
    assert prepared["state"] == "IMPLEMENTING" and len(prepared["inputs_sha256"]) == 64
    rev_path = Path(prepared["review"])
    assert rev_path == prepared_path
    review = json.loads(rev_path.read_bytes())
    review["candidate"] = {
        "origin": engine.origin,
        "wheel": str(engine.wheel),
        "size": engine.wheel.stat().st_size,
        "sha256": hashlib.sha256(engine.wheel.read_bytes()).hexdigest(),
        "modules": {
            n: hashlib.sha256((ROOT / "src/aiflow" / n).read_bytes()).hexdigest() for n in MODULES
        },
    }
    _overwrite_owned_sidecar(
        prepared_path,
        prepared_id,
        json.dumps(review, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"),
    )
    return PreparedTask(engine, target, prepared)


def _clone_prepared_task(
    seed: PreparedTask, tmp_path_factory: pytest.TempPathFactory
) -> PreparedTask:
    if not seed.root.is_dir():
        raise FileNotFoundError(seed.root)
    parent = _ir_parent(tmp_path_factory).resolve()
    parent_id = _dir_identity(parent)
    if parent_id is None:
        raise OSError(f"IR parent is not a verified directory: {parent}")
    target = parent / f"ir-{uuid4().hex[:12]}"
    os.mkdir(target, 0o700)
    target_id = _dir_identity(target)
    if target_id is None:
        raise OSError(f"Created IR clone directory failed identity check: {target}")
    rec = _OwnedIrRecord(
        parent=parent, target=target, parent_identity=parent_id, target_identity=target_id
    )
    with _IR_LOCK:
        _IR_CREATED.append(rec)
    shutil.copytree(seed.root, target, copy_function=shutil.copyfile, dirs_exist_ok=True)
    cloned = dict(seed.prepared)
    cloned["action"] = str(
        target / ".ai/tasks" / TASK / "action-installed-engine-mutation-fixture.json"
    )
    rev_src, rev_dst = Path(seed.prepared["review"]), parent / f"{target.name}-prepared.json"
    if rev_src.is_file():
        _create_exclusive_sidecar(rec, rev_dst, rev_src.read_bytes())
    cloned["review"] = str(rev_dst)
    return PreparedTask(seed.engine, target, cloned)


def _host_fast_snapshot(root: Path) -> dict[str, tuple[int, int, int, int]]:
    res, stack = {}, [("", root)]
    while stack:
        pre, cur = stack.pop()
        with os.scandir(cur) as entries:
            for e in entries:
                rel = e.name if not pre else f"{pre}{os.sep}{e.name}"
                info = os.lstat(e.path)
                if stat.S_ISDIR(info.st_mode):
                    stack.append((rel, Path(e.path)))
                elif stat.S_ISREG(info.st_mode):
                    res[rel] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return res


@pytest.fixture(scope="module")
def prepared_origins(
    ordinary_engines: dict[str, OrdinaryEngine], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, PreparedTask]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        df, rf = (
            pool.submit(_prepare_task, ordinary_engines["direct"], tmp_path_factory),
            pool.submit(_prepare_task, ordinary_engines["rebuilt"], tmp_path_factory),
        )
        return {"direct": df.result(), "rebuilt": rf.result()}


def test_ordinary_wheel_prepares_real_current_inputs_without_consumption(
    prepared_origins: dict[str, PreparedTask],
) -> None:
    for origin in ("direct", "rebuilt"):
        task = prepared_origins[origin].root / ".ai/tasks" / TASK
        assert not list((task / "logs").glob("installed-action-*")) and not list(
            (task / "logs").glob("IMUT-*")
        )
        events = [json.loads(line) for line in (task / "events.jsonl").read_text().splitlines()]
        assert not any(ev["payload"].get("action_status") == "consumed" for ev in events)
        assert (
            json.loads(Path(prepared_origins[origin].prepared["action"]).read_text())["action_type"]
            == "installed_engine_mutation_v1"
        )


COLD_IMPORT = r"""import hashlib, json, os, sys
from pathlib import Path
root, site = Path(sys.argv[1]), Path(sys.prefix) / 'Lib/site-packages'
assert sys.dont_write_bytecode and 'aiflow.installed_mutations' not in sys.modules
snap = lambda: {str(p): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
    for d in (root, site) for p in d.rglob('*') if p.is_file()}
before, attempts = snap(), []
w_evs = ('subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.spawn', 'os.mkdir', 'os.remove',
    'os.rename', 'os.rmdir', 'os.truncate', 'os.chmod', 'os.utime')
wf = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
def audit(ev, args):
    if ev in w_evs or (ev == 'open' and isinstance(args[2], int) and bool(args[2] & wf)):
        attempts.append(ev); raise AssertionError('cold installed import attempted write')
sys.addaudithook(audit); import aiflow.installed_mutations as rt
assert not attempts and snap() == before and Path(rt.__file__).is_relative_to(site)
print(json.dumps(dict(read_only=True, engine=str(Path(rt.__file__)))))
"""


def test_cold_installed_import_has_no_process_or_filesystem_writes(
    ordinary_engines: dict[str, OrdinaryEngine], tmp_path: Path
) -> None:
    assert ordinary_engines["direct"].run(tmp_path, COLD_IMPORT, instrument=False)["read_only"]


REPLAY_BASE = r"""import builtins, hashlib, io, json, os, stat, subprocess, sys
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch
import aiflow, aiflow.installed_mutations as runtime
import aiflow.node_execution as node, aiflow.process_runner as processes
from aiflow.approval import approve_task
from aiflow.errors import AiflowError
from aiflow.storage import read_task_yaml
root, task, actor = Path(sys.argv[1]), 'TASK-0001', 'fixture-independent-verifier'
assert Path(aiflow.__file__).is_relative_to(Path(sys.prefix))
assert Path(runtime.__file__).is_relative_to(Path(sys.prefix))
def snapshot(full=True):
    res, stack = {}, [('', str(root))]
    while stack:
        pre, cur = stack.pop()
        with os.scandir(cur) as entries:
            for e in entries:
                rel = e.name if not pre else pre + os.sep + e.name; info = os.lstat(e.path)
                if stat.S_ISDIR(info.st_mode): stack.append((rel, e.path))
                elif stat.S_ISREG(info.st_mode):
                    meta = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                    if full:
                        with builtins.open(e.path, 'rb') as f:
                            meta += (hashlib.file_digest(f, 'sha256').hexdigest(),)
                    res[rel] = meta
    return res
fast_snapshot, attempts = lambda: snapshot(False), []
def forbidden(*a, **k):
    attempts.append((a, k)); raise AssertionError('pure replay attempted process or write')
def replay(reference, *, full_hash=True):
    snap = snapshot if full_hash else fast_snapshot; before = snap()
    try:
        with ExitStack() as st:
            for m, n in ((node, 'run_node_process'), (node, '_process'),
                    (processes, 'run_node_process'), (processes, 'run_execution')):
                st.enter_context(patch.object(m, n, forbidden))
            cur = runtime.collect_installed_mutation_current(root, reference, verifier_actor=actor)
    finally: assert not attempts and snap() == before
    with ExitStack() as st:
        os_w = 'mkdir makedirs remove unlink rmdir rename replace write ftruncate truncate chmod'
        p_w = 'write_bytes write_text mkdir unlink rmdir rename replace touch chmod'
        for m, names in ((subprocess, ('Popen', 'run', 'call', 'check_call', 'check_output')),
                (node, ('run_node_process', '_process')),
                (processes, ('run_node_process', 'run_execution')),
                (os, [*os_w.split(), 'utime']), (Path, p_w.split())):
            for n in names: st.enter_context(patch.object(m, n, forbidden))
        ao, aio = os.open, io.open
        wf = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        st.enter_context(patch.object(os, 'open',
            lambda p, f, *a, **k: forbidden(p, f) if f & wf else ao(p, f, *a, **k)))
        ro = lambda p, m='r', *a, **k: (
            forbidden(p, m) if any(x in m for x in 'wax+') else aio(p, m, *a, **k))
        for mod in (io, builtins): st.enter_context(patch.object(mod, 'open', ro))
        facts = runtime.replay_installed_mutations(root, reference, current=cur)
    assert not attempts and snap() == before; return facts
"""

CURRENT = (
    REPLAY_BASE
    + r"""inputs = runtime.prepare_installed_mutations(root, task, verifier_actor=actor)
rec_mut = lambda: runtime.record_installed_mutations(
    root, task, verifier_actor=actor, expected_inputs_sha256=inputs.sha256)
uses_fn = lambda: [e for e in map(json.loads, (root / '.ai/tasks' / task / 'events.jsonl'
    ).read_text().splitlines()) if e['payload'].get('action_status') == 'consumed']
def approve_fixture_action():
    action = root / '.ai/tasks' / task / 'action-installed-engine-mutation-fixture.json'
    val = json.loads(action.read_text())
    assert json.loads(val['parameter_summary']) == dict(
        kind='installed_engine_mutation_v1', inputs_sha256=inputs.sha256)
    assert val['classification_input_sha256'] == inputs.classification_input_sha256
    approve_task(root, task, approval_type='action', actor='project-owner',
        reason='Reviewed public synthetic installed-engine fixture action only', action_file=action)
"""
)

MISSING_REFERENCES_BATCH = (
    REPLAY_BASE
    + r"""refs, before, results = json.loads(sys.argv[2]), snapshot(), {}
for val in refs:
    ref = runtime.InstalledMutationReference(val, 1, '0' * 64)
    try: facts = replay(ref, full_hash=False)
    except AiflowError as err: assert err.code; cur, passed, reasons = False, False, [err.code]
    else:
        assert (
            not facts.current and not facts.all_killed and not facts.passed and facts.reason_codes
        )
        cur, passed, reasons = facts.current, facts.passed, facts.reason_codes
    assert not attempts; results[val] = dict(current=cur, passed=passed, reasons=reasons)
assert snapshot() == before and not attempts
assert read_task_yaml(root, task, 'task.yaml')['current_state'] == 'IMPLEMENTING'
print(json.dumps(results))
"""
)

MISSING_REFERENCE_CASES = (
    ".ai/tasks/TASK-0001/logs/IMUT-0000000000000000/run.json",
    "../outside.json",
    ".ai/tasks/TASK-0002/logs/IMUT-0000000000000000/run.json",
)


@pytest.fixture(scope="module")
def pure_reader_rejections(
    prepared_origins: dict[str, PreparedTask], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, dict]:
    prepared = _clone_prepared_task(prepared_origins["direct"], tmp_path_factory)
    return prepared.engine.run(
        prepared.root, MISSING_REFERENCES_BATCH, json.dumps(list(MISSING_REFERENCE_CASES))
    )


@pytest.mark.parametrize(
    "reference", list(MISSING_REFERENCE_CASES), ids=["missing-original", "traversal", "other-task"]
)
def test_pure_reader_rejects_missing_or_invalid_references_without_processes_or_writes(
    pure_reader_rejections: dict[str, dict], reference: str
) -> None:
    res = pure_reader_rejections[reference]
    assert not res["current"] and not res["passed"] and res["reasons"]


REAL_PAIRS = (
    CURRENT
    + r"""approve_fixture_action(); ref = rec_mut(); facts = replay(ref); path = root / ref.ref
raw_b = path.read_bytes(); doc = json.loads(raw_b); ids = [f'MUT-V2-{i:03d}' for i in range(1, 6)]
assert facts.current and facts.all_killed and facts.passed, asdict(facts)
assert list(facts.results) == [(i, 'killed') for i in ids]
assert path.is_file() and path.stat().st_size == ref.size
assert hashlib.sha256(raw_b).hexdigest() == ref.sha256 and [p['id'] for p in doc['pairs']] == ids
receipts, bad_k = [], ('timed_out', 'execution_error', 'stdout_overflow', 'stderr_overflow')
for pair in doc['pairs']:
    for role, code in [('baseline', 0), ('mutant', 1)]:
        r = pair[role]['receipt']
        assert r['returncode'] == code and r['cleanup'] == 'confirmed' and r['stdout_size'] > 0
        assert r['stderr_size'] == 0 and isinstance(r['receipt'], dict)
        assert not any(r[k] for k in bad_k); receipts.append(r)
assert len(receipts) == 10
assert read_task_yaml(root, task, 'task.yaml')['current_state'] == 'IMPLEMENTING'
assert len(uses_fn()) == 1; before = fast_snapshot()
try: rec_mut()
except AiflowError: assert fast_snapshot() == before
else: raise AssertionError('spent installed action was reused')
print(json.dumps(dict(reference=asdict(ref), facts=asdict(facts), processes=len(receipts),
    engine=str(Path(runtime.__file__)), inputs_sha256=inputs.sha256)))
"""
)


@pytest.fixture(scope="module")
def _installed_suite_runs(
    prepared_origins: dict[str, PreparedTask], tmp_path_factory: pytest.TempPathFactory
) -> Generator[dict[str, object], None, None]:
    rebuilt_task = _clone_prepared_task(prepared_origins["rebuilt"], tmp_path_factory)
    direct_task = _clone_prepared_task(prepared_origins["direct"], tmp_path_factory)

    def run_direct_and_faults() -> tuple[
        dict, dict[str, dict], dict[str, tuple[int, int, int, int]]
    ]:
        result = direct_task.engine.run(direct_task.root, REAL_PAIRS)
        faults = direct_task.engine.run(
            direct_task.root,
            REHASHED_FAULTS_BATCH,
            json.dumps(result["reference"]),
            json.dumps(list(FAULTS)),
        )
        return result, faults, _host_fast_snapshot(direct_task.root)

    with ThreadPoolExecutor(max_workers=2) as pool:
        rf = pool.submit(
            lambda: (
                rebuilt_task.engine.run(rebuilt_task.root, REAL_PAIRS),
                _host_fast_snapshot(rebuilt_task.root),
            )
        )
        df = pool.submit(run_direct_and_faults)
        rebuilt_res, rebuilt_snap = rf.result()
        direct_res, fault_res, direct_snap = df.result()

    yield {
        "runs": {"direct": (direct_task, direct_res), "rebuilt": (rebuilt_task, rebuilt_res)},
        "faults": fault_res,
    }
    assert _host_fast_snapshot(direct_task.root) == direct_snap
    assert _host_fast_snapshot(rebuilt_task.root) == rebuilt_snap


@pytest.fixture(params=["direct", "rebuilt"])
def recorded_task(
    _installed_suite_runs: dict[str, object], request: pytest.FixtureRequest
) -> tuple[PreparedTask, dict]:
    runs = _installed_suite_runs["runs"]
    assert isinstance(runs, dict)
    return runs[request.param]


def test_ordinary_wheel_runs_five_actual_pairs_and_independently_replays_originals(
    recorded_task: tuple[PreparedTask, dict],
) -> None:
    prepared, res = recorded_task
    assert res["facts"]["current"] is True and res["facts"]["all_killed"] is True
    assert res["facts"]["results"] == [[i, "killed"] for i in PROBES] and res["processes"] == 10
    assert Path(res["engine"]).is_relative_to(prepared.engine.python.parents[1])
    retained = prepared.root / res["reference"]["ref"]
    assert hashlib.sha256(retained.read_bytes()).hexdigest() == res["reference"]["sha256"]


INTERRUPTED_RECORD = (
    CURRENT
    + r"""from concurrent.futures import ThreadPoolExecutor
from threading import Event
approve_fixture_action(); mode, entered, release, starts = sys.argv[2], Event(), Event(), []
class SimulatedInterruption(BaseException): pass
def reject_process(argv, **kwargs):
    starts.append((argv, kwargs)); entered.set()
    if mode == 'concurrent': assert release.wait(30)
    if mode == 'interrupted': raise SimulatedInterruption()
    return processes.NodeProcessResult(None, False, b'', b'', False, False, 'not_started', True)
def attempt():
    try: ref = rec_mut()
    except SimulatedInterruption: return 'interrupted'
    except AiflowError as err:
        assert err.code == 'ACTION_APPROVAL_USED', err.code; return 'action-used'
    try: facts = replay(ref)
    except AiflowError as err:
        doc = json.loads((root / ref.ref).read_bytes())
        assert doc['failure'] == 'INSTALLED_MUTATION_ROOT_CHANGED'
        assert err.code == 'INSTALLED_MUTATION_INVALID'; return 'authority-rejected'
    assert not facts.passed and not facts.all_killed and facts.reason_codes
    assert not any(o == 'killed' for _p, o in facts.results); return 'recorded-failure'
with ExitStack() as st:
    for m in (runtime, node, processes):
        if hasattr(m, 'run_node_process'):
            st.enter_context(patch.object(m, 'run_node_process', reject_process))
    if mode == 'concurrent':
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(attempt); assert entered.wait(30)
            try: r2 = pool.submit(attempt).result(timeout=30); assert len(starts) == 1
            finally: release.set()
            r1 = f1.result(timeout=30)
        assert r2 == 'action-used', r2
    else: r2, r1 = None, attempt()
    exp = {'interrupted'} if mode == 'interrupted' else {'recorded-failure', 'authority-rejected'}
    assert r1 in exp and len(starts) == 1
    try: rec_mut()
    except AiflowError as err: assert err.code == 'ACTION_APPROVAL_USED'
    else: raise AssertionError('a failed/interrupted action was reusable')
    assert len(starts) == 1
uses = uses_fn(); logs = root / '.ai/tasks' / task / 'logs'
assert len(uses) == len(list(logs.glob('installed-action-use-*.json'))) == 1
assert len(list(logs.glob('installed-action-launch-*.json'))) == 1
assert read_task_yaml(root, task, 'task.yaml')['current_state'] == 'IMPLEMENTING'
print(json.dumps(dict(consumptions=len(uses), process_starts=len(starts), mode=mode,
    first_result=r1, second_result=r2)))
"""
)


@pytest.fixture(scope="module")
def interrupted_action_results(
    prepared_origins: dict[str, PreparedTask], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, dict]:
    modes = ("launch-error", "interrupted", "concurrent")
    clones = {m: _clone_prepared_task(prepared_origins["direct"], tmp_path_factory) for m in modes}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = {
            m: pool.submit(clones[m].engine.run, clones[m].root, INTERRUPTED_RECORD, m)
            for m in modes
        }
        return {m: futs[m].result() for m in modes}


@pytest.mark.parametrize("mode", "launch-error interrupted concurrent".split())
def test_failed_interrupted_and_concurrent_actions_remain_single_use(
    interrupted_action_results: dict[str, dict], mode: str
) -> None:
    res = interrupted_action_results[mode]
    assert res["consumptions"] == res["process_starts"] == 1 and res["mode"] == mode
    assert res["first_result"] in (
        {"interrupted"} if mode == "interrupted" else {"recorded-failure", "authority-rejected"}
    )
    assert res["second_result"] == ("action-used" if mode == "concurrent" else None)


@pytest.fixture(scope="module")
def probe_materials() -> dict:
    from aiflow import installed_mutations

    return {"probes": installed_mutations._probe_contract()}


def _probe_report(probe_id: str, materials: dict, phase: Path | None = None) -> dict:
    cases = [
        {
            "id": cid,
            **dict.fromkeys(("setup", "call", "teardown"), "passed"),
            "observed": dict(obs),
            "exception": None,
        }
        for cid, obs in materials["probes"]["cases"][probe_id]
    ]
    if phase is not None:
        anchor = materials["probes"]["anchors"][probe_id]
        frame = {
            "path": str(phase / "i/Lib/site-packages/aiflow/installed_probe.py"),
            **{k: anchor[k] for k in ("function", "line")},
        }
        cases[-1].update(
            call="failed",
            observed=dict(materials["probes"]["mutant_observations"][probe_id]),
            exception={"type": "AssertionError", "message": "", "frames": [frame]},
        )
    return {
        "protocol": "installed-probe-v1",
        "probe_id": probe_id,
        "terminal": "complete",
        "cases": cases,
    }


def test_pure_outcome_projection_distinguishes_survival_and_rejects_other_failures(
    tmp_path: Path, probe_materials: dict
) -> None:
    from aiflow import installed_mutations

    phase = tmp_path / "m"
    for probe_id in PROBES:
        base, mut = (
            _probe_report(probe_id, probe_materials),
            _probe_report(probe_id, probe_materials, phase),
        )
        assert installed_mutations._baseline_passes(base, probe_id, probe_materials)
        assert (
            installed_mutations._derive_mutant(base, probe_id, phase, probe_materials) == "survived"
        )
        assert not installed_mutations._baseline_passes(mut, probe_id, probe_materials)
        assert installed_mutations._derive_mutant(mut, probe_id, phase, probe_materials) == "killed"
    mutators = (
        lambda _r, c: c.update(setup="failed"),
        lambda _r, c: c["exception"].update(type="RuntimeError"),
        lambda _r, c: c.update(observed={"unrelated": True}),
        lambda _r, c: c["exception"]["frames"][-1].update(line=0),
        lambda r, _c: r["cases"][0].update(call="failed"),
    )
    for mutator in mutators:
        rep = _probe_report(PROBES[0], probe_materials, phase)
        mutator(rep, rep["cases"][-1])  # type: ignore[operator]
        assert (
            installed_mutations._derive_mutant(rep, PROBES[0], phase, probe_materials)
            == "unverified"
        )


FAULTS = ("missing_report", "closure_binding", "survived", "wrong_observation")

_REHASHED_FAULTS_BODY = r"""from copy import deepcopy
from aiflow.redaction import redact_text
path = root / reference.ref; run = path.parent; phase = run / '0/m'
jload = lambda p: json.loads(p.read_bytes())
base_doc, base_comp = jload(path), jload(run / 'completion.json')
base_outer = jload(phase / 'raw/stdout.raw')
base_survived = deepcopy(jload(run / '0/b/report.json')['probe'])
canonical = lambda v: json.dumps(
    v, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
content_snap = lambda: {k: (v[0], v[1], v[2], v[4]) for k, v in snapshot().items()}
initial, results = content_snap(), {}
for fault in faults:
    doc = deepcopy(base_doc); stage = doc['pairs'][0]['mutant']; originals = {}; moved = None
    def put(fn, data):
        if fn not in originals: originals[fn] = fn.read_bytes()
        fn.write_bytes(data)
    candidate = reference
    try:
        if fault == 'missing_report':
            missing, held = phase / 'report.json', run / 'held-original'; assert not held.exists()
            missing.rename(held); moved = (held, missing)
        else:
            if fault == 'closure_binding': stage['closure']['entries'][0]['identity']['inode'] += 1
            else:
                outer = deepcopy(base_outer); rec = deepcopy(stage['receipt'])
                if fault == 'wrong_observation':
                    outer['probe']['cases'][-1]['observed'] = {'error': 'unrelated'}
                else: outer['probe'] = deepcopy(base_survived); rec['returncode'] = 0
                wire = canonical(outer); put(phase / 'report.json', wire); wire += b'\n'
                put(phase / 'raw/stdout.raw', wire)
                put(phase / 'raw/stdout.log', redact_text(wire.decode()).encode())
                rec.update(stdout_size=len(wire), stdout_sha256=hashlib.sha256(wire).hexdigest())
                stage['receipt'] = rec; put(phase / 'raw/receipt.json', canonical(rec))
            raw = canonical(doc)
            candidate = replace(reference, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            put(path, raw); comp = deepcopy(base_comp); comp['reference'] = asdict(candidate)
            put(run / 'completion.json', canonical(comp))
        try: facts = replay(candidate, full_hash=False)
        except AiflowError as err:
            assert fault in ('missing_report', 'closure_binding') and err.code
        else:
            assert not facts.all_killed and not facts.passed
            if fault in ('survived', 'wrong_observation'):
                exp = 'survived' if fault == 'survived' else 'unverified'
                assert facts.current and facts.results[0] == ('MUT-V2-001', exp)
            else: assert not facts.current and facts.reason_codes
    finally:
        if moved is not None: moved[0].rename(moved[1])
        for fn, data in originals.items(): fn.write_bytes(data)
        assert all(fn.read_bytes() == data for fn, data in originals.items())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == reference.sha256
    results[fault] = dict(fault=fault, passed=False)
assert content_snap() == initial and replay(reference, full_hash=False).passed
print(json.dumps(results))
"""

REHASHED_FAULTS_BATCH = (
    REPLAY_BASE
    + "\nreference=runtime.InstalledMutationReference(**json.loads(sys.argv[2]))"
    + "\nfaults=json.loads(sys.argv[3])\n"
    + _REHASHED_FAULTS_BODY
)


def test_real_originals_reject_missing_or_self_rehashed_tampering(
    _installed_suite_runs: dict[str, object],
) -> None:
    faults = _installed_suite_runs["faults"]
    assert isinstance(faults, dict) and all(
        faults[f] == {"fault": f, "passed": False} for f in FAULTS
    )
