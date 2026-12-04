"""Ordinary-wheel acceptance for the closed installed-engine primitive."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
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

ROOT = Path(__file__).resolve().parents[2]
MODULES = ("installed_mutations.py", "installed_probe.py")
PROBES = tuple(f"MUT-V2-{n:03d}" for n in range(1, 6))
TASK = "TASK-0001"
_COVERAGE_MERGE_LOCK = threading.Lock()


def _copy_git(root: Path) -> Path:
    """Give the runtime ordinary copies of the fixed public Git host roles."""
    exe = shutil.which("git")
    assert exe, "Git is required for the synthetic task"
    entry = Path(exe).absolute()
    if entry.parent.name.casefold() == "cmd":
        src = entry.parent.parent
    else:
        assert (
            entry.parent.name.casefold() == "bin"
            and entry.parent.parent.name.casefold() == "mingw64"
        )
        src = entry.parent.parent.parent
    for rel in ("cmd", "mingw64/bin", "usr/bin"):
        for dirpath, names, files in os.walk(src / rel, followlinks=False):
            for name in (*names, *files):
                info = (Path(dirpath) / name).lstat()
                assert (
                    not stat.S_ISLNK(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & 0x400
                )
        shutil.copytree(src / rel, root / rel, copy_function=shutil.copyfile)
    for rel in (
        "cmd/git.exe",
        "mingw64/bin/git.exe",
        "mingw64/bin/git-upload-pack.exe",
        "usr/bin/sh.exe",
    ):
        actual = root / rel
        assert actual.read_bytes() == (src / rel).read_bytes() and actual.lstat().st_nlink == 1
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
            src_files = {
                p.relative_to(ROOT / "src/aiflow"): p.read_bytes()
                for p in (ROOT / "src/aiflow").rglob("*.py")
            }
            assert src_files == {
                p.relative_to(installed): p.read_bytes() for p in installed.rglob("*.py")
            }, "instrumentation requires current, byte-identical ordinary engine sources"
            wrapper = """
import importlib.util, sys
from pathlib import Path
code, package, output = (sys.argv.pop(1) for _ in range(3))
spec = importlib.util.spec_from_file_location('coverage', package,
    submodule_search_locations=[str(Path(package).parent)])
module = importlib.util.module_from_spec(spec)
sys.modules['coverage'] = module
spec.loader.exec_module(module)
collector = module.Coverage(data_file=output, branch=True, source=['aiflow'], config_file=False)
collector.start()
try:
    exec(compile(code, '<installed-mutation-test>', 'exec'), {'__name__': '__main__'})
finally:
    collector.stop()
    collector.save()
"""
            argv = [wrapper, code, str(Path(coverage.__file__)), str(data_file)]
        else:
            argv = [code]
        orig_git = shutil.which("git")
        assert orig_git
        git = Path(orig_git).absolute().parent if original_git else self.git
        temp_env: tempfile.TemporaryDirectory[str] | None = None
        if env_root is None:
            temp_env = tempfile.TemporaryDirectory(
                prefix="env-", dir=self.root, ignore_cleanup_errors=True
            )
            iso_root = Path(temp_env.name)
        else:
            iso_root = env_root
        try:
            env = _environment(iso_root)
            env.update(
                PATH=f"{git}{os.pathsep}{env['PATH']}",
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_OPTIONAL_LOCKS="0",
                PYTHONDONTWRITEBYTECODE="1",
            )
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
            if temp_env is not None:
                temp_env.cleanup()
        if active is not None and data_file.exists():
            measured = coverage.CoverageData(basename=str(data_file))
            measured.read()

            def source_path(filename: str) -> str:
                p = Path(filename).resolve()
                src_p = ROOT / "src/aiflow" / p.relative_to(installed.resolve())
                assert src_p.read_bytes() == p.read_bytes(), "installed/source bytes differ"
                return str(src_p.resolve())

            with _COVERAGE_MERGE_LOCK:
                active.get_data().update(measured, map_path=source_path)
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}"
        assert completed.stderr == "", completed.stderr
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
    wheels = root / "wh"
    env_wd, env_sd, env_wr = (root / n for n in ("env-wd", "env-sd", "env-wr"))
    for d in (env_wd, env_sd, env_wr):
        d.mkdir()

    def build_rebuilt() -> Path:
        return _build(
            _build(source_sdist, root / "sd", "sdist", env_sd), root / "wr", "wheel", env_wr
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        git_f = pool.submit(_copy_git, root / "g")
        wh_f = pool.submit(_wheelhouse, wheels)
        dir_f = pool.submit(_build, source, root / "wd", "wheel", env_wd)
        reb_f = pool.submit(build_rebuilt)
        git, locked, direct, rebuilt = git_f.result(), wh_f.result(), dir_f.result(), reb_f.result()

    contents = []
    for wheel in (direct, rebuilt):
        with zipfile.ZipFile(wheel) as zf:
            payload = {n: zf.read("aiflow/" + n) for n in MODULES}
        assert payload == {n: (ROOT / "src/aiflow" / n).read_bytes() for n in MODULES}
        contents.append(payload)
    assert contents[0] == contents[1]

    def install_origin(origin: str, wheel: Path) -> OrdinaryEngine:
        prefix, env_dir = root / origin, root / f"env-{origin}"
        env_dir.mkdir()
        _installed_bundle(wheel, wheels, locked, prefix, env_dir)
        if origin == "direct":
            subprocess.run(
                [
                    str(prefix / "Scripts/python.exe"),
                    "-I",
                    "-m",
                    "pip",
                    "uninstall",
                    "-y",
                    "pip",
                    "setuptools",
                ],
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
        d_f = pool.submit(install_origin, "direct", direct)
        r_f = pool.submit(install_origin, "rebuilt", rebuilt)
        return {"direct": d_f.result(), "rebuilt": r_f.result()}


PREPARE = r"""
import hashlib, json, os, subprocess, sys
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

root, copied_git, frozen_spec = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def git(*args):
    return subprocess.run(
        ['git', '-c', 'core.fsmonitor=false', *args],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout.strip()

(root/'src/aiflow').mkdir(parents=True)
(root/'src/aiflow/fixture.py').write_text('value = 1\n',encoding='utf8')
(root/'pyproject.toml').write_text('[project]\nname="installed-fixture"\n',encoding='utf8')
(root/'.gitignore').write_text('.ai/tasks/*/logs/\n__pycache__/\n',encoding='utf8')
git('init','-b','fixture'); git('add','.')
git('-c','user.name=Public Fixture','-c','user.email=fixture@example.invalid',
    'commit','-m','public synthetic initial tree')
preview=preview_initialization(root)
review=dict(schema_version='1.0',kind='aiflow-policy-review',
    preview_sha256=preview['preview_sha256'],repository_id=preview['repository_id'],
    profile=preview['profile'],policy_version=preview['policy']['policy_version'],
    policies=[dict(path=x['path'],sha256=x['sha256']) for x in preview['policy']['files']],
    reviewer='fixture-policy-reviewer',outcome='APPROVE')
assert apply_initialization(root,preview,review)['phase']=='installed'
git('add','.ai')
git('-c','user.name=Public Fixture','-c','user.email=fixture@example.invalid',
    'commit','-m','initialize independent fixture identity')
task=start_task(root,objective='public synthetic installed-engine guard acceptance',
    allowed_scope=['src/aiflow/fixture.py'],forbidden_actions=['push','deploy']).task_id
assert task=='TASK-0001'
facts=dict(impact_categories=[],controlled_actions=[],permission_requirements=['action_approval'],
    reversibility='reversible',business_direction_count=1,scope={'clear':True},impact={'level':'medium'},
    protections={'verified_backup':False,'dry_run':False},verification={'automatic':True,'tools_missing':False},
    change_characteristics=dict(mechanical=False,behavior_changed=True,code_modified=True,
        interaction_scope='cross_module',regression_risk=True,error_detectability='high'),
    verification_requirements={k:True for k in ('acceptance_required','integration_required',
        'targeted_mutation_required','independent_verifier_required')})
input_path=root.parent/(root.name+'-facts.json')
input_path.write_text(json.dumps(facts),encoding='utf8')
record_risk_facts(root,task,decision_unit_id='DU-001',input_path=input_path,actor='fixture-classifier')
resolve_task_path(root,task,'spec.md').write_text(frozen_spec,encoding='utf8')
freeze_task(root,task,actor='fixture-specifier')
cls=classify_task(root,task,actor='fixture-classifier')
assert cls['effective_route']=='REVIEW' and cls['effective_verification_level']=='V2'
ctx=build_review_context(root,task,'design')
record_review(root,task,actor='fixture-design-reviewer',input_path=dict(schema_version='1.0',
    review_id='REV-0001',review_stage='design',recorded_at=datetime.now(timezone.utc).isoformat(),
    context_sha256=ctx['context_sha256'],outcome='APPROVE',
    summary='Public synthetic fixture contract only',findings=[]))
approve_task(root,task,approval_type='spec',actor='project-owner',reason='Synthetic fixture spec')
begin_task(root,task,actor='fixture-implementer')
save_verifier_context(root,task,build_verifier_context(root,task))
os.environ['PATH']=copied_git+os.pathsep+os.environ['PATH']
before={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
inputs=prepare_installed_mutations(root,task,verifier_actor='fixture-independent-verifier')
assert before=={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
assert read_task_yaml(root,task,'task.yaml')['current_state']=='IMPLEMENTING'
action=dict(action_type='installed_engine_mutation_v1',target=task,
    parameter_summary=json.dumps(dict(kind='installed_engine_mutation_v1',inputs_sha256=inputs.sha256),
        ensure_ascii=False,sort_keys=True,separators=(',',':')),
    decision_unit_id='DU-001',classification_input_sha256=inputs.classification_input_sha256,
    subject_commit=inputs.subject_commit,
    conditions=['Only fixed public synthetic installed probes'],
    expires_at=(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat(),single_use=True)
draft=root/'.ai/tasks'/task/'action-installed-engine-mutation-fixture.json'
draft.write_text(json.dumps(action),encoding='utf8')
rev=asdict(inputs); rev['materials']=json.loads(inputs.materials)
rev['materials_sha256']=hashlib.sha256(inputs.materials).hexdigest()
rev['inputs_sha256']=inputs.sha256; rev['action']=action
rev['action_sha256']=canonical_action_sha256(action)
rev_path=root.parent/(root.name+'-prepared.json')
rev_path.write_text(json.dumps(rev,ensure_ascii=False,sort_keys=True,indent=2),encoding='utf8')
print(json.dumps(dict(task=task,inputs_sha256=inputs.sha256,action=str(draft),review=str(rev_path),
    action_sha256=rev['action_sha256'],subject=inputs.subject_commit,verifier=inputs.verifier_actor,state='IMPLEMENTING')))
"""


class PreparedTask:
    def __init__(self, engine: OrdinaryEngine, root: Path, prepared: dict) -> None:
        self.engine, self.root, self.prepared = engine, root, prepared


def _ir_parent(tmp_path_factory: pytest.TempPathFactory) -> Path:
    temporary = tmp_path_factory.getbasetemp().parent
    return temporary.parent if temporary.name.startswith("aiflow-check-") else temporary


def _prepare_task(engine: OrdinaryEngine, tmp_path_factory: pytest.TempPathFactory) -> PreparedTask:
    target = Path(tempfile.mkdtemp(prefix="ir", dir=_ir_parent(tmp_path_factory)))
    prepared = engine.run(target, PREPARE, str(engine.git), specification(), original_git=True)
    assert prepared["state"] == "IMPLEMENTING" and len(prepared["inputs_sha256"]) == 64
    rev_path = Path(prepared["review"])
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
    rev_path.write_text(
        json.dumps(review, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf8"
    )
    return PreparedTask(engine, target, prepared)


def _clone_prepared_task(
    seed: PreparedTask, tmp_path_factory: pytest.TempPathFactory
) -> PreparedTask:
    target = _ir_parent(tmp_path_factory) / f"ir-{uuid4().hex[:12]}"
    shutil.copytree(seed.root, target, copy_function=shutil.copyfile)
    cloned = dict(seed.prepared)
    cloned["action"] = str(
        target / ".ai/tasks" / TASK / "action-installed-engine-mutation-fixture.json"
    )
    rev_src, rev_dst = Path(seed.prepared["review"]), target.parent / f"{target.name}-prepared.json"
    if rev_src.is_file():
        shutil.copyfile(rev_src, rev_dst)
    cloned["review"] = str(rev_dst)
    return PreparedTask(seed.engine, target, cloned)


def _host_fast_snapshot(root: Path) -> dict[str, tuple[int, int, int, int]]:
    result: dict[str, tuple[int, int, int, int]] = {}
    stack: list[tuple[str, Path]] = [("", root)]
    while stack:
        prefix, cur = stack.pop()
        with os.scandir(cur) as entries:
            for entry in entries:
                rel = entry.name if not prefix else f"{prefix}{os.sep}{entry.name}"
                info = os.lstat(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    stack.append((rel, Path(entry.path)))
                elif stat.S_ISREG(info.st_mode):
                    result[rel] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return result


@pytest.fixture(scope="module")
def prepared_origins(
    ordinary_engines: dict[str, OrdinaryEngine], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, PreparedTask]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        d_f = pool.submit(_prepare_task, ordinary_engines["direct"], tmp_path_factory)
        r_f = pool.submit(_prepare_task, ordinary_engines["rebuilt"], tmp_path_factory)
        return {"direct": d_f.result(), "rebuilt": r_f.result()}


@pytest.mark.parametrize("origin", ["direct", "rebuilt"])
def test_ordinary_wheel_prepares_real_current_inputs_without_consumption(
    prepared_origins: dict[str, PreparedTask], origin: str
) -> None:
    prepared = prepared_origins[origin]
    task = prepared.root / ".ai/tasks" / TASK
    assert not list((task / "logs").glob("installed-action-*")) and not list(
        (task / "logs").glob("IMUT-*")
    )
    events = [json.loads(line) for line in (task / "events.jsonl").read_text().splitlines()]
    assert not any(ev["payload"].get("action_status") == "consumed" for ev in events)
    assert (
        json.loads(Path(prepared.prepared["action"]).read_text())["action_type"]
        == "installed_engine_mutation_v1"
    )


COLD_IMPORT = r"""
import hashlib, json, os, sys
from pathlib import Path
root, site = Path(sys.argv[1]), Path(sys.prefix)/'Lib/site-packages'
assert sys.dont_write_bytecode and 'aiflow.installed_mutations' not in sys.modules
def snapshot():
    return {str(p):(p.stat().st_size,hashlib.sha256(p.read_bytes()).hexdigest())
        for d in (root,site) for p in d.rglob('*') if p.is_file()}
before, attempts = snapshot(), []
def audit(event, args):
    writes = event in ('subprocess.Popen','os.system','os.posix_spawn','os.spawn',
        'os.mkdir','os.remove','os.rename','os.rmdir','os.truncate','os.chmod','os.utime')
    if event == 'open':
        ro = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        writes = isinstance(args[2], int) and bool(args[2] & ro)
    if writes:
        attempts.append(event)
        raise AssertionError('cold installed import attempted a write or process')
sys.addaudithook(audit)
import aiflow.installed_mutations as runtime
assert not attempts and snapshot() == before and Path(runtime.__file__).is_relative_to(site)
print(json.dumps(dict(read_only=True, engine=str(Path(runtime.__file__)))))
"""


def test_cold_installed_import_has_no_process_or_filesystem_writes(
    ordinary_engines: dict[str, OrdinaryEngine], tmp_path: Path
) -> None:
    res = ordinary_engines["direct"].run(tmp_path, COLD_IMPORT, instrument=False)
    assert res["read_only"] is True


REPLAY_BASE = r"""
import builtins, hashlib, io, json, os, stat, subprocess, sys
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
assert (Path(aiflow.__file__).is_relative_to(Path(sys.prefix))
    and Path(runtime.__file__).is_relative_to(Path(sys.prefix)))
def snapshot(full=True):
    res, stack = {}, [('', str(root))]
    while stack:
        pre, cur = stack.pop()
        with os.scandir(cur) as entries:
            for e in entries:
                rel = e.name if not pre else pre + os.sep + e.name
                info = os.lstat(e.path)
                if stat.S_ISDIR(info.st_mode): stack.append((rel, e.path))
                elif stat.S_ISREG(info.st_mode):
                    meta = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                    if full:
                        with builtins.open(e.path, 'rb') as f:
                            meta += (hashlib.file_digest(f, 'sha256').hexdigest(),)
                    res[rel] = meta
    return res
fast_snapshot = lambda: snapshot(False)
attempts = []
def forbidden(*args, **kwargs):
    attempts.append((args, kwargs))
    raise AssertionError('pure replay attempted a process or filesystem write')
def replay(reference, *, full_hash=True):
    snap = snapshot if full_hash else fast_snapshot
    before = snap()
    try:
        with ExitStack() as st:
            for m, n in ((node, 'run_node_process'), (node, '_process'),
                    (processes, 'run_node_process'), (processes, 'run_execution')):
                st.enter_context(patch.object(m, n, forbidden))
            current = runtime.collect_installed_mutation_current(
                root, reference, verifier_actor=actor)
    finally:
        assert not attempts and snap() == before
    with ExitStack() as st:
        os_w = ('mkdir makedirs remove unlink rmdir rename replace '
            'write ftruncate truncate chmod utime')
        p_w = 'write_bytes write_text mkdir unlink rmdir rename replace touch chmod'
        for m, names in ((subprocess, ('Popen', 'run', 'call', 'check_call', 'check_output')),
                (node, ('run_node_process', '_process')),
                (processes, ('run_node_process', 'run_execution')),
                (os, os_w.split()), (Path, p_w.split())):
            for n in names: st.enter_context(patch.object(m, n, forbidden))
        ao, aio = os.open, io.open
        wf = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        st.enter_context(patch.object(os, 'open',
            lambda p, f, *a, **k: (forbidden(p, f) if f & wf else ao(p, f, *a, **k))))
        ro_stream = lambda p, m='r', *a, **k: (
            forbidden(p, m) if any(x in m for x in 'wax+') else aio(p, m, *a, **k))
        st.enter_context(patch.object(io, 'open', ro_stream))
        st.enter_context(patch.object(builtins, 'open', ro_stream))
        facts = runtime.replay_installed_mutations(root, reference, current=current)
    assert not attempts and snap() == before
    return facts
"""

CURRENT = (
    REPLAY_BASE
    + r"""
inputs=runtime.prepare_installed_mutations(root,task,verifier_actor=actor)
def approve_fixture_action():
    action=root/'.ai/tasks'/task/'action-installed-engine-mutation-fixture.json'
    val=json.loads(action.read_text())
    assert (json.loads(val['parameter_summary'])
        == dict(kind='installed_engine_mutation_v1', inputs_sha256=inputs.sha256))
    assert val['classification_input_sha256']==inputs.classification_input_sha256
    approve_task(root,task,approval_type='action',actor='project-owner',
        reason='Reviewed public synthetic installed-engine fixture action only',action_file=action)
"""
)

MISSING_REFERENCES_BATCH = (
    REPLAY_BASE
    + r"""
refs, before, results = json.loads(sys.argv[2]), snapshot(), {}
for val in refs:
    ref = runtime.InstalledMutationReference(val, 1, '0'*64)
    try: facts = replay(ref, full_hash=False)
    except AiflowError as err:
        assert err.code
        cur, passed, reasons, by = False, False, [err.code], 'authority'
    else:
        assert (not facts.current and not facts.all_killed
            and not facts.passed and facts.reason_codes)
        cur, passed, reasons, by = facts.current, facts.passed, facts.reason_codes, 'reader'
    assert not attempts
    results[val] = dict(current=cur, passed=passed, reasons=reasons, rejected_by=by)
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
    + r"""
approve_fixture_action()
ref=runtime.record_installed_mutations(root,task,verifier_actor=actor,expected_inputs_sha256=inputs.sha256)
facts=replay(ref)
assert facts.current and facts.all_killed and facts.passed,asdict(facts)
assert list(facts.results)==[(f'MUT-V2-{i:03d}','killed') for i in range(1,6)]
path=root/ref.ref
assert (path.is_file() and path.stat().st_size==ref.size
    and hashlib.sha256(path.read_bytes()).hexdigest()==ref.sha256)
doc=json.loads(path.read_bytes())
assert [p['id'] for p in doc['pairs']]==[f'MUT-V2-{i:03d}' for i in range(1,6)]
receipts=[]
for pair in doc['pairs']:
    for role,code in [('baseline',0),('mutant',1)]:
        r=pair[role]['receipt']
        assert r['returncode']==code and r['cleanup']=='confirmed'
        assert not any(
            r[k] for k in ('timed_out', 'execution_error', 'stdout_overflow', 'stderr_overflow'))
        assert r['stdout_size']>0 and r['stderr_size']==0 and isinstance(r['receipt'],dict)
        receipts.append(r)
assert len(receipts)==10 and read_task_yaml(root,task,'task.yaml')['current_state']=='IMPLEMENTING'
uses=[e for e in map(json.loads,(root/'.ai/tasks'/task/'events.jsonl').read_text().splitlines())
    if e['payload'].get('action_status')=='consumed']
assert len(uses)==1
before=fast_snapshot()
try: runtime.record_installed_mutations(
    root,task,verifier_actor=actor,expected_inputs_sha256=inputs.sha256)
except AiflowError: pass
else: raise AssertionError('spent installed action was reused')
assert fast_snapshot()==before,'reused action wrote or started another run'
print(json.dumps(dict(reference=asdict(ref),facts=asdict(facts),processes=len(receipts),
    engine=str(Path(runtime.__file__)),inputs_sha256=inputs.sha256)))
"""
)


@pytest.fixture(scope="module")
def _installed_suite_runs(
    prepared_origins: dict[str, PreparedTask], tmp_path_factory: pytest.TempPathFactory
) -> Generator[dict[str, object], None, None]:
    rebuilt_task = _clone_prepared_task(prepared_origins["rebuilt"], tmp_path_factory)
    direct_task = _clone_prepared_task(prepared_origins["direct"], tmp_path_factory)

    def run_rebuilt() -> tuple[dict, dict[str, tuple[int, int, int, int]]]:
        return rebuilt_task.engine.run(rebuilt_task.root, REAL_PAIRS), _host_fast_snapshot(
            rebuilt_task.root
        )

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
        rf, df = pool.submit(run_rebuilt), pool.submit(run_direct_and_faults)
        rebuilt_res, rebuilt_snap = rf.result()
        direct_res, fault_res, direct_snap = df.result()

    runs = {"direct": (direct_task, direct_res), "rebuilt": (rebuilt_task, rebuilt_res)}
    yield {"runs": runs, "faults": fault_res}
    assert _host_fast_snapshot(direct_task.root) == direct_snap
    assert _host_fast_snapshot(rebuilt_task.root) == rebuilt_snap


@pytest.fixture(scope="module")
def recorded_runs(_installed_suite_runs: dict[str, object]) -> dict[str, tuple[PreparedTask, dict]]:
    runs = _installed_suite_runs["runs"]
    assert isinstance(runs, dict)
    return runs


@pytest.fixture(params=["direct", "rebuilt"])
def recorded_task(
    recorded_runs: dict[str, tuple[PreparedTask, dict]], request: pytest.FixtureRequest
) -> tuple[PreparedTask, dict]:
    return recorded_runs[request.param]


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
    + r"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
approve_fixture_action()
mode, entered, release, starts = sys.argv[2], Event(), Event(), []
class SimulatedInterruption(BaseException): pass
def reject_process(argv, **kwargs):
    starts.append((argv, kwargs)); entered.set()
    if mode == 'concurrent': assert release.wait(30)
    if mode == 'interrupted': raise SimulatedInterruption()
    return processes.NodeProcessResult(None, False, b'', b'', False, False, 'not_started', True)
def attempt():
    try: ref = runtime.record_installed_mutations(
        root, task, verifier_actor=actor, expected_inputs_sha256=inputs.sha256)
    except SimulatedInterruption: return 'interrupted'
    except AiflowError as err:
        assert err.code == 'ACTION_APPROVAL_USED', err.code; return 'action-used'
    try: facts = replay(ref)
    except AiflowError as err:
        doc = json.loads((root / ref.ref).read_bytes())
        assert (doc['failure'] == 'INSTALLED_MUTATION_ROOT_CHANGED'
            and err.code == 'INSTALLED_MUTATION_INVALID')
        return 'authority-rejected'
    assert not facts.passed and not facts.all_killed and facts.reason_codes
    assert not any(out == 'killed' for _p, out in facts.results)
    return 'recorded-failure'
with ExitStack() as st:
    for m in (runtime, node, processes):
        if hasattr(m, 'run_node_process'):
            st.enter_context(patch.object(m, 'run_node_process', reject_process))
    if mode == 'concurrent':
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(attempt); assert entered.wait(30)
            try:
                r2 = pool.submit(attempt).result(timeout=30); assert len(starts) == 1
            finally: release.set()
            r1 = f1.result(timeout=30)
        assert r2 == 'action-used', r2
    else: r2, r1 = None, attempt()
    exp = {'interrupted'} if mode == 'interrupted' else {'recorded-failure', 'authority-rejected'}
    assert r1 in exp and len(starts) == 1
    try: runtime.record_installed_mutations(
        root, task, verifier_actor=actor, expected_inputs_sha256=inputs.sha256)
    except AiflowError as err: assert err.code == 'ACTION_APPROVAL_USED'
    else: raise AssertionError('a failed/interrupted action was reusable')
    assert len(starts) == 1
uses = [e for e in map(json.loads,(root/'.ai/tasks'/task/'events.jsonl').read_text().splitlines())
    if e['payload'].get('action_status')=='consumed']
logs = root / '.ai/tasks' / task / 'logs'
assert (len(uses) == len(list(logs.glob('installed-action-use-*.json')))
    == len(list(logs.glob('installed-action-launch-*.json'))) == 1)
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
    exp = {"interrupted"} if mode == "interrupted" else {"recorded-failure", "authority-rejected"}
    assert res["first_result"] in exp
    assert res["second_result"] == ("action-used" if mode == "concurrent" else None)


@pytest.fixture(scope="module")
def probe_materials() -> dict:
    from aiflow import installed_mutations

    return {"probes": installed_mutations._probe_contract()}


def _baseline_report(probe_id: str, materials: dict) -> dict:
    return {
        "protocol": "installed-probe-v1",
        "probe_id": probe_id,
        "terminal": "complete",
        "cases": [
            {
                "id": cid,
                "setup": "passed",
                "call": "passed",
                "teardown": "passed",
                "observed": dict(obs),
                "exception": None,
            }
            for cid, obs in materials["probes"]["cases"][probe_id]
        ],
    }


def _mutant_report(probe_id: str, phase: Path, materials: dict) -> dict:
    report = _baseline_report(probe_id, materials)
    anchor = materials["probes"]["anchors"][probe_id]
    report["cases"][-1].update(
        call="failed",
        observed=dict(materials["probes"]["mutant_observations"][probe_id]),
        exception={
            "type": "AssertionError",
            "message": "",
            "frames": [
                {
                    "path": str(phase / "i/Lib/site-packages/aiflow/installed_probe.py"),
                    "function": anchor["function"],
                    "line": anchor["line"],
                }
            ],
        },
    )
    return report


@pytest.mark.parametrize("probe_id", PROBES)
def test_pure_outcome_projection_distinguishes_survival_from_the_exact_assertion(
    tmp_path: Path, probe_materials: dict, probe_id: str
) -> None:
    from aiflow import installed_mutations

    phase = tmp_path / "m"
    base = _baseline_report(probe_id, probe_materials)
    assert installed_mutations._baseline_passes(base, probe_id, probe_materials)
    assert installed_mutations._derive_mutant(base, probe_id, phase, probe_materials) == "survived"
    mut = _mutant_report(probe_id, phase, probe_materials)
    assert not installed_mutations._baseline_passes(mut, probe_id, probe_materials)
    assert installed_mutations._derive_mutant(mut, probe_id, phase, probe_materials) == "killed"


@pytest.mark.parametrize("probe_id", PROBES)
@pytest.mark.parametrize(
    "fault",
    (
        "setup teardown not_run exception_type missing_exception wrong_observation "
        "assertion_line assertion_function assertion_path other_case_failed"
    ).split(),
)
def test_pure_outcome_projection_rejects_other_failures(
    tmp_path: Path, probe_materials: dict, probe_id: str, fault: str
) -> None:
    from aiflow import installed_mutations

    phase = tmp_path / "m"
    rep = _mutant_report(probe_id, phase, probe_materials)
    case = rep["cases"][-1]
    if fault in {"setup", "teardown"}:
        case[fault] = "failed"
    elif fault == "not_run":
        case["call"] = "not_run"
    elif fault == "exception_type":
        case["exception"]["type"] = "RuntimeError"
    elif fault == "missing_exception":
        case["exception"] = None
    elif fault == "wrong_observation":
        case["observed"] = {"unrelated": True}
    elif fault == "assertion_line":
        case["exception"]["frames"][-1]["line"] += 1
    elif fault == "assertion_function":
        case["exception"]["frames"][-1]["function"] = "unrelated_assertion"
    elif fault == "assertion_path":
        case["exception"]["frames"][-1]["path"] = str(tmp_path / "wrong_module.py")
    else:
        rep["cases"][0]["call"] = "failed"
    assert installed_mutations._derive_mutant(rep, probe_id, phase, probe_materials) == "unverified"


FAULTS = tuple(
    (
        "missing_report missing_receipt missing_completion closure_binding root_snapshot_rows "
        "root_snapshot_metadata context_binding extra_report_field duplicate_json_key "
        "wrong_loaded_origin loaded_name_path_mismatch unreported_stderr wrong_observation "
        "unrelated_assertion setup_error teardown_error survived receipt_cleanup receipt_eof "
        "process_timeout output_overflow"
    ).split()
)

_REHASHED_FAULTS_BODY = r"""
from copy import deepcopy
from aiflow.redaction import redact_text
path = root / reference.ref; run = path.parent; phase = run / '0/m'
base_doc = json.loads(path.read_bytes())
base_comp = json.loads((run / 'completion.json').read_bytes())
base_outer = json.loads((phase / 'raw/stdout.raw').read_bytes())
base_survived = deepcopy(json.loads((run / '0/b/report.json').read_bytes())['probe'])
canonical = lambda v: json.dumps(
    v, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
content_snap = lambda: {k: (v[0], v[1], v[2], v[4]) for k, v in snapshot().items()}
initial, results = content_snap(), {}
for fault in faults:
    doc = deepcopy(base_doc); stage = doc['pairs'][0]['mutant']; originals = {}; moved = None
    def put(fn, data):
        if fn not in originals: originals[fn] = fn.read_bytes()
        fn.write_bytes(data)
    def write_outer_and_receipt(outer, rec):
        wire = canonical(outer); put(phase / 'report.json', wire)
        if fault == 'duplicate_json_key':
            wire = b'{"kind":"installed-probe-execution-v1",' + wire[1:]
        wire += b'\n'
        put(phase / 'raw/stdout.raw', wire)
        put(phase / 'raw/stdout.log', redact_text(wire.decode()).encode())
        rec.update(stdout_size=len(wire), stdout_sha256=hashlib.sha256(wire).hexdigest())
        if fault == 'survived': rec['returncode'] = 0
        stage['receipt'] = rec; put(phase / 'raw/receipt.json', canonical(rec))
    candidate = reference
    try:
        if fault in ('missing_report', 'missing_receipt', 'missing_completion'):
            missing = {'missing_report': phase / 'report.json',
                'missing_receipt': phase / 'raw/receipt.json',
                'missing_completion': run / 'completion.json'}[fault]
            held = run / 'held-original'; assert not held.exists()
            missing.rename(held); moved = (held, missing)
        else:
            if fault in ('root_snapshot_rows', 'root_snapshot_metadata'):
                k = 'files' if fault == 'root_snapshot_rows' else 'metadata'
                assert doc['before'][k]; doc['before'][k] = []; doc['after'][k] = []
            elif fault == 'closure_binding':
                stage['closure']['entries'][0]['identity']['inode'] += 1
            elif fault == 'context_binding': doc['inputs']['verifier_context_sha256'] = '0' * 64
            elif fault in ('receipt_cleanup', 'receipt_eof', 'process_timeout',
                    'output_overflow', 'unreported_stderr'):
                rec = deepcopy(stage['receipt'])
                if fault == 'receipt_cleanup': rec['cleanup'] = 'unknown'
                elif fault == 'receipt_eof': rec['receipt']['stdout_eof'] = False
                elif fault == 'process_timeout': rec['timed_out'] = True
                elif fault == 'output_overflow': rec['stdout_overflow'] = True
                else:
                    se = b'Traceback (most recent call last):\nRuntimeError: unrelated error\n'
                    put(phase / 'raw/stderr.raw', se)
                    put(phase / 'raw/stderr.log', redact_text(se.decode()).encode())
                    rec.update(stderr_size=len(se), stderr_sha256=hashlib.sha256(se).hexdigest())
                stage['receipt'] = rec; put(phase / 'raw/receipt.json', canonical(rec))
            else:
                outer = deepcopy(base_outer); neg = outer['probe']['cases'][-1]
                if fault == 'extra_report_field': outer['probe']['unbound'] = True
                elif fault == 'wrong_loaded_origin':
                    next(r for r in outer['loaded'] if r['name'] == 'aiflow.policy')['path'] = (
                        'aiflow/unbound.py')
                elif fault == 'loaded_name_path_mismatch':
                    row = next(r for r in outer['loaded'] if r['name'] == 'aiflow.policy')
                    orig = next(e for e in stage['closure']['entries']
                        if e['path'] == 'Lib/site-packages/aiflow/errors.py')
                    row.update(path='aiflow/errors.py', size=orig['size'], sha256=orig['sha256'])
                elif fault == 'wrong_observation': neg['observed'] = {'error': 'unrelated'}
                elif fault == 'unrelated_assertion':
                    neg['exception']['frames'][-1]['function'] = 'different_assertion'
                elif fault == 'setup_error':
                    neg.update(setup='failed', call='not_run', observed=None)
                elif fault == 'teardown_error': neg['teardown'] = 'failed'
                elif fault == 'survived': outer['probe'] = deepcopy(base_survived)
                elif fault != 'duplicate_json_key': raise AssertionError('unknown fault')
                write_outer_and_receipt(outer, deepcopy(stage['receipt']))
            raw = canonical(doc)
            candidate = replace(reference, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            put(path, raw); comp = deepcopy(base_comp); comp['reference'] = asdict(candidate)
            put(run / 'completion.json', canonical(comp))
        outcome_faults = ('survived', 'wrong_observation',
            'unrelated_assertion', 'setup_error', 'teardown_error')
        try: facts = replay(candidate, full_hash=False)
        except AiflowError as err:
            assert fault not in outcome_faults and err.code
            passed, is_cur, by = False, False, 'authority'
        else:
            assert not facts.all_killed and not facts.passed
            if fault == 'survived':
                assert facts.current and facts.results[0] == ('MUT-V2-001', 'survived')
            elif fault in outcome_faults:
                assert facts.current and facts.results[0] == ('MUT-V2-001', 'unverified')
            else: assert not facts.current and facts.reason_codes
            passed, is_cur, by = facts.passed, facts.current, 'reader'
    finally:
        if moved is not None: moved[0].rename(moved[1])
        for fn, data in originals.items(): fn.write_bytes(data)
        assert all(fn.read_bytes() == data for fn, data in originals.items())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == reference.sha256
    results[fault] = dict(fault=fault, passed=passed, current=is_cur, rejected_by=by)
assert content_snap() == initial and replay(reference, full_hash=False).passed
print(json.dumps(results))
"""

REHASHED_FAULTS_BATCH = (
    REPLAY_BASE
    + "\nreference=runtime.InstalledMutationReference(**json.loads(sys.argv[2]))"
    + "\nfaults=json.loads(sys.argv[3])\n"
    + _REHASHED_FAULTS_BODY
)


@pytest.fixture(scope="module")
def rehashed_fault_results(_installed_suite_runs: dict[str, object]) -> dict[str, dict]:
    faults = _installed_suite_runs["faults"]
    assert isinstance(faults, dict)
    return faults


@pytest.mark.parametrize("fault", FAULTS)
def test_real_originals_reject_missing_or_self_rehashed_tampering(
    rehashed_fault_results: dict[str, dict], fault: str
) -> None:
    checked = rehashed_fault_results[fault]
    assert checked["fault"] == fault and checked["passed"] is False
