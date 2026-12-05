"""Real ordinary-wheel Node lifecycles and zero-execution rejection boundaries."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

# Keep focused integration invocations independent of pytest collection order.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

# ruff: noqa: E402 -- Shared test helper path is fixed above, never a product import path.
from node_helpers import (
    CHECKS,
    InstalledNodeEngine,
    expect_error,
    forbid_calls,
    node_policies,
    synthetic_source,
    tree_bytes,
)
from node_helpers import independent_node_git as independent_node_git
from node_helpers import installed_node_engine as installed_node_engine
from node_helpers import public_node_materials as public_node_materials
from test_answer_command import specification
from test_approve_command import review_package
from test_begin_close_commands import run_git

from aiflow import node_execution, verification_service


@pytest.fixture
def rejection_root(tmp_path: Path) -> Path:
    root = tmp_path / "rejection"
    root.mkdir()
    node_policies(root / ".ai/policy")
    return root


def test_zero_execution_rejection_boundaries(
    rejection_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = tree_bytes(rejection_root)
    forbid_calls(
        monkeypatch,
        (verification_service, "load_task_record"),
        (node_execution, "run_node_process"),
    )

    def _reject(code: str, **kw: object) -> None:
        expect_error(
            verification_service.verify_task,
            rejection_root,
            "TASK-0001",
            actor="verifier",
            code=code,
            **kw,
        )
        assert tree_bytes(rejection_root) == before

    for opts in ({"ci": True}, {"output": Path("external/evidence.json")}):
        _reject("VERIFY_NODE_CI_UNSUPPORTED", **opts)
    for opts in ({"check_ids": ("node_check",)}, {"finalize": True}):
        _reject("NODE_CAPABILITY_UNAVAILABLE", **opts)
    monkeypatch.setattr(
        verification_service, "_classification", lambda *_: {"effective_verification_level": "V0"}
    )
    for selector in (None, "../materials"):
        _reject("NODE_MATERIALS_REQUIRED", node_materials_sha256=selector)


def test_source_import_cannot_stand_in_for_an_ordinary_engine() -> None:
    expect_error(node_execution._engine, code="NODE_ENGINE_NOT_INSTALLED")


@pytest.fixture(scope="session")
def node_initialization_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from aiflow.resource_bundle import build_bundle

    root = tmp_path_factory.mktemp("node-init-bundle")
    manifest, content = build_bundle(Path(__file__).resolve().parents[2])
    for relative, data in content.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    return root


@pytest.fixture
def node_initialization_target(tmp_path: Path) -> Path:
    root = tmp_path / "node-target"
    root.mkdir()
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "node-init-fixture",
                "scripts": {"build": "tsc", "check": "npm test", "test": "vitest run"},
            }
        ),
        encoding="utf8",
    )
    (root / "example.ts").write_text("export const fixture = 1;\n", encoding="utf8")
    run_git(root, "init", "-b", "feature")
    run_git(root, "add", ".")
    run_git(root, "-c", "user.name=N", "-c", "user.email=n@example.invalid", "commit", "-m", "init")
    return root


def test_portable_node_initialization_namespace_is_not_execution_acceptance(
    tmp_path: Path,
    node_initialization_target: Path,
    node_initialization_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from initialization_helpers import PortableFilesystem
    from test_initialization import review

    from aiflow import initialization

    forbid_calls(
        monkeypatch,
        (initialization, "parse_verification_plan"),
        (node_execution, "prepare_node_materials"),
    )
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    policy = node_policies(tmp_path / "policies")
    root = node_initialization_target
    kw = dict(bundle_root=node_initialization_bundle, policy_directory=policy)
    proposal = initialization.preview_initialization(root, profile="agent-bridge-node@1", **kw)
    assert not (root / ".ai").exists()
    decision = review(proposal)
    assert (
        initialization.apply_initialization(root, proposal, decision, **kw)["phase"] == "installed"
    )
    initialization.require_initialization_ready(root)
    assert initialization.inspect_initialization(root)["profile"] == "agent-bridge-node@1"
    assert not any(
        (root / rel).exists()
        for rel in (".ai/tasks", ".ai/bootstrap-mode.yaml", "node_modules", "dist")
    )
    before = tree_bytes(root)
    assert (
        initialization.apply_initialization(root, proposal, decision, **kw)["phase"]
        == "already_complete"
    )
    migration = initialization.plan_initialization_migration(
        root, profile="agent-bridge-node@1", **kw
    )
    assert migration["read_only"] is True and migration["profile"] == "agent-bridge-node@1"
    assert tree_bytes(root) == before


def test_node_initialization_rejects_incomplete_drifted_or_invalid_inputs_without_writes(
    tmp_path: Path, node_initialization_target: Path, node_initialization_bundle: Path
) -> None:
    from aiflow.initialization import preview_initialization

    for case in ("missing-levels", "drift-unshipped", "pkg-policies"):
        policy = node_policies(tmp_path / case)
        if case == "missing-levels":
            (policy / "verification-levels.yaml").unlink()
        elif case == "drift-unshipped":
            for path in policy.iterdir():
                value = yaml.safe_load(path.read_text(encoding="utf8"))
                value["policy_version"] = "3.0.0"
                path.write_text(yaml.safe_dump(value), encoding="utf8")
        else:
            package = node_initialization_target / "package.json"
            doc = json.loads(package.read_bytes())
            doc["scripts"]["test"] = " "
            package.write_text(json.dumps(doc), encoding="utf8")
        expected = tree_bytes(node_initialization_target)
        expect_error(
            preview_initialization,
            node_initialization_target,
            bundle_root=node_initialization_bundle,
            policy_directory=policy,
            profile="agent-bridge-node@1",
        )
        assert tree_bytes(node_initialization_target) == expected


@pytest.fixture
def initialized_node_namespace(
    tmp_path: Path,
    node_initialization_target: Path,
    node_initialization_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    from initialization_helpers import PortableFilesystem
    from test_initialization import review

    from aiflow import initialization

    root = node_initialization_target
    policy = node_policies(tmp_path / "policies")
    with monkeypatch.context() as patch:
        patch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
        proposal = initialization.preview_initialization(
            root,
            bundle_root=node_initialization_bundle,
            policy_directory=policy,
            profile="agent-bridge-node@1",
        )
        initialization.apply_initialization(
            root,
            proposal,
            review(proposal),
            bundle_root=node_initialization_bundle,
            policy_directory=policy,
        )
    run_git(root, "add", ".ai")
    run_git(root, "-c", "user.name=N", "-c", "user.email=n@example.invalid", "commit", "-m", "base")
    return root


def _start_classified(root: Path, objective: str, **unit_kw):
    from test_classify_command import _unit

    from aiflow.classification_service import classify_task
    from aiflow.storage import atomic_write_yaml, read_task_yaml, resolve_task_path
    from aiflow.task_service import start_task

    tid = start_task(
        root, objective=objective, allowed_scope=["example.ts"], forbidden_actions=["push"]
    ).task_id
    task = read_task_yaml(root, tid, "task.yaml", contract_name="task")
    task["decision_units"] = [_unit(tid, impact_scope=["example.ts"], **unit_kw)]
    atomic_write_yaml(resolve_task_path(root, tid, "task.yaml"), task)
    return tid, classify_task(root, tid, actor="classifier")


def test_real_v2_blocked_and_missing_prepared_sha_rejections(
    tmp_path: Path, initialized_node_namespace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow.task_service import read_task_record_strict

    root = initialized_node_namespace
    t_v2, classification = _start_classified(
        root,
        "synthetic acceptance requirement",
        verification_requirements={
            "acceptance_required": True,
            **dict.fromkeys(
                (
                    "integration_required",
                    "targeted_mutation_required",
                    "independent_verifier_required",
                ),
                False,
            ),
        },
    )
    assert classification["effective_verification_level"] == "V2"
    assert classification["effective_route"] == "BLOCK"
    assert read_task_record_strict(root, t_v2).task["current_state"] == "BLOCKED"
    forbid_calls(
        monkeypatch,
        (node_execution, "run_node_process"),
        (verification_service, "load_task_record"),
    )
    before = tree_bytes(root / ".ai/tasks")
    expect_error(
        node_execution.prepare_node_materials,
        root,
        t_v2,
        payload_root=tmp_path / "absent",
        code="VERIFY_NODE_V2_UNSUPPORTED",
    )
    expect_error(
        verification_service.verify_task,
        root,
        t_v2,
        actor="verifier",
        node_materials_sha256="a" * 64,
        code="NODE_CAPABILITY_UNAVAILABLE",
    )
    assert tree_bytes(root / ".ai/tasks") == before


def test_real_missing_prepared_sha_rejects_before_recovery_state_or_process_writes(
    initialized_node_namespace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiflow.storage import resolve_task_path
    from aiflow.task_service import begin_task, freeze_task

    root = initialized_node_namespace
    t_v0, cl0 = _start_classified(root, "missing materials negative fixture")
    assert cl0["effective_verification_level"] == "V0"
    resolve_task_path(root, t_v0, "spec.md").write_text(specification(), encoding="utf8")
    freeze_task(root, t_v0, actor="specifier")
    begin_task(root, t_v0, actor="implementer")
    forbid_calls(
        monkeypatch,
        (verification_service, "load_task_record"),
        (node_execution, "run_node_process"),
    )
    before_v0 = tree_bytes(root / ".ai/tasks")
    expect_error(
        verification_service.verify_task,
        root,
        t_v0,
        actor="verifier",
        node_materials_sha256="a" * 64,
        run_id="missing-materials",
    )
    assert tree_bytes(root / ".ai/tasks") == before_v0


PREPARE_TASK = r"""
import json, subprocess, sys
from pathlib import Path
from aiflow.initialization import preview_initialization, apply_initialization
from aiflow.task_service import (
  begin_task, evaluate_and_sync_verification_subject, freeze_task, start_task)
from aiflow.classification_service import classify_task
from aiflow.storage import read_task_yaml, atomic_write_yaml, resolve_task_path
from aiflow.review_service import build_review_context, record_review
from aiflow.approval import approve_task
root, level, policies = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
prop = preview_initialization(root, policy_directory=policies, profile='agent-bridge-node@1')
review = dict(schema_version='1.0', kind='aiflow-policy-review',
  preview_sha256=prop['preview_sha256'], repository_id=prop['repository_id'],
  profile=prop['profile'], policy_version=prop['policy']['policy_version'],
  reviewer='independent-policy-reviewer', outcome='APPROVE',
  policies=[{'path': x['path'], 'sha256': x['sha256']} for x in prop['policy']['files']])
assert apply_initialization(root, prop, review, policy_directory=policies)['phase']=='installed'
def git(*a):
  c = ['git', '-c', 'core.fsmonitor=false', *a]
  return subprocess.run(c, cwd=root, capture_output=True, text=True, check=True).stdout.strip()
git('add', '.ai')
git('-c', 'user.name=N', '-c', 'user.email=n@example.invalid', 'commit', '-m', 'init')
tid = start_task(root, objective='bounded synthetic Node change',
  allowed_scope=['README.md', 'src/local/**', 'tests/local/**'], forbidden_actions=['push']
  ).task_id
assert tid == 'TASK-0001'
changed = root / ('README.md' if level == 'V0' else 'src/local/add.ts')
task = read_task_yaml(root, tid, 'task.yaml', contract_name='task')
task['decision_units'] = [dict(schema_version='1.0', task_id=tid, decision_unit_id='DU-001',
  goal='bounded fixture change', inputs=[], planned_actions=['edit'], controlled_actions=[],
  impact_categories=[], impact_scope=[changed.relative_to(root).as_posix()],
  reversibility='reversible', verification_methods=['complete fake suite'],
  external_side_effects=[], permission_requirements=[], scope={'clear': True},
  impact={'level': 'medium'}, protections={'verified_backup': True, 'dry_run': True},
  verification={'automatic': True, 'tools_missing': False},
  change_characteristics=dict(mechanical=level=='V0', behavior_changed=False,
    code_modified=level!='V0', interaction_scope='local', regression_risk=False,
    error_detectability='high'))]
atomic_write_yaml(resolve_task_path(root, tid, 'task.yaml'), task)
resolve_task_path(root, tid, 'spec.md').write_text(sys.argv[4], encoding='utf8')
assert classify_task(root, tid, actor='classifier')['effective_verification_level'] == level
freeze_task(root, tid, actor='specifier')
ctx = build_review_context(root, tid, 'design')
record_review(root, tid, actor='independent-design-reviewer', input_path=dict(schema_version='1.0',
  review_id='REV-0001', review_stage='design', recorded_at='2026-10-31T00:00:00Z',
  context_sha256=ctx['context_sha256'], outcome='APPROVE', summary='Design ok', findings=[]))
approve_task(root, tid, approval_type='spec', actor='project-owner', reason='spec approval')
begin_task(root, tid, actor='implementer')
txt = changed.read_text()
nw = (txt + 'Doc fixture.\n') if level == 'V0' else txt.replace('a + b;', 'a + b + 0;')
changed.write_text(nw, encoding='utf8', newline='\n')
git('add', str(changed.relative_to(root)))
git('-c', 'user.name=N', '-c', 'user.email=n@example.invalid', 'commit', '-m', 'chg')
evaluate_and_sync_verification_subject(root, tid, mode='final', actor='implementer')
resolve_task_path(root, tid, 'review-package.md').write_text(sys.argv[5], encoding='utf8')
print(json.dumps(dict(task_id=tid, level=level, profile=prop['profile'])))
"""


VERIFY_AND_GATE = r"""
import json, sys
from pathlib import Path
import aiflow.node_execution as runtime
from aiflow.errors import AiflowError
from aiflow.node_execution import prepare_node_materials, recheck_node_evidence
from aiflow.verification_service import verify_task
from aiflow.review_service import build_review_context, record_review
from aiflow.approval import approve_task
from aiflow.gate import evaluate_gate
from aiflow.storage import read_task_json
root, task = Path(sys.argv[1]), 'TASK-0001'
materials = prepare_node_materials(root, task, payload_root=Path(sys.argv[2]))
res = verify_task(root, task, actor='verifier', node_materials_sha256=materials, run_id='real-run')
ev = read_task_json(root, task, 'evidence.json', contract_name='evidence')
assert res.conclusion == 'passed' and ev['conclusion'] == 'passed', ev
facts = recheck_node_evidence(root, task, ev)
assert facts.current and facts.passed, facts
ctx = build_review_context(root, task, 'implementation')
record_review(root, task, actor='independent-implementation-reviewer', input_path=dict(
  schema_version='1.0', review_id='REV-0002', review_stage='implementation',
  recorded_at='2026-10-31T00:00:00Z', context_sha256=ctx['context_sha256'],
  outcome='APPROVE', summary='Synthetic impl reviewed', findings=[]))
approve_task(root, task, approval_type='code', actor='project-owner', reason='code approval')
decision = evaluate_gate(root, task); assert decision.passed, decision
rejected = []
def no_process(*a, **kw): raise AssertionError('an evidence consumer attempted process execution')
runtime.run_node_process = no_process
def expect_err(fn, msg):
  try: fn()
  except AiflowError: pass
  else: raise AssertionError(msg)
if ev['verification_level'] == 'V0':
  tdir = root / '.ai/tasks' / task
  raw = tdir / ev['checks'][0]['executions'][0]['stdout']['raw_ref']
  orig = raw.read_bytes(); raw.write_bytes(orig + b'changed')
  assert not recheck_node_evidence(root, task, ev).current
  raw.write_bytes(orig); rejected.append('raw_stream')
  run = tdir / ev['node_binding']['run']['ref']
  missing = run.with_suffix('.missing'); run.rename(missing)
  assert not recheck_node_evidence(root, task, ev).current
  missing.rename(run); rejected.append('missing_run')
  ev_p = tdir / 'evidence.json'; ev_b, run_b = ev_p.read_bytes(), run.read_bytes()
  assert 'build_dist' in json.loads(run_b)['outputs']
  for var in ['missing_build_dist', 'build_content', 'final_identity', 'final_content']:
    doc = json.loads(run_b)
    if var == 'missing_build_dist': del doc['outputs']['build_dist']
    else:
      key = 'build_dist' if var == 'build_content' else 'dist'
      row = next(i for i in doc['outputs'][key]['entries'] if i['kind'] == 'file')
      if var == 'final_identity': row['identity']['inode'] += 1
      else: row['sha256'] = '0' * 64
    alt = runtime._canonical(doc); cand = json.loads(ev_b)
    cand['node_binding']['run'].update(size=len(alt), sha256=runtime._sha(alt))
    cand['node_binding_sha256'] = runtime._sha(runtime._canonical(cand['node_binding']))
    try:
      run.write_bytes(alt); facts = recheck_node_evidence(root, task, cand)
      assert not facts.current and not facts.passed, (var, facts)
    finally: run.write_bytes(run_b)
    assert ev_p.read_bytes() == ev_b; rejected.append(var)
  first = ev['checks'][0]['executions'][0]['execution_id']
  rec_p = run.parent / 'raw' / first / 'receipt.json'; orig_rec = rec_p.read_bytes()
  for var in ['cleanup', 'duration', 'eof']:
    val = json.loads(orig_rec)
    if var == 'cleanup': val['cleanup'] = 'unknown'
    elif var == 'duration': val['duration_ms'] = float(val['duration_ms'])
    else: val['receipt']['stdout_eof'] = False
    rec_p.write_text(json.dumps(val), encoding='utf8')
    expect_err(lambda: runtime._validate_receipt(rec_p.parent, val), 'accepted ' + var)
    rec_p.write_bytes(orig_rec); rejected.append('receipt_' + var)
  (Path(sys.argv[2]) / 'node/node_modules/npm/unrecognized-material.txt').write_text(
    'undeclared', encoding='utf8')
  def meta():
    ps = list(tdir.glob('*')) + list((tdir / 'reviews').glob('*'))
    return {str(p.relative_to(tdir)): p.read_bytes() for p in ps if p.is_file()}
  before = meta()
  assert not recheck_node_evidence(root, task, ev).current
  from aiflow.status_service import summarize_task
  assert summarize_task(root, task).evidence != 'fresh'
  for fn in (lambda: build_review_context(root, task, 'implementation'),
      lambda: approve_task(root, task, approval_type='code', actor='project-owner', reason='r')):
    expect_err(fn, 'a consumer accepted undeclared material')
  try: assert not evaluate_gate(root, task).passed
  except AiflowError: pass
  assert meta() == before; rejected.append('material_extra')
else:
  run = root / '.ai/tasks' / task / ev['node_binding']['run']['ref']
  orig_run, ndir, chk = json.loads(run.read_bytes()), run.parent, run.parent / 'checkout'
  for var in ['map_lines', 'hit_float']:
    sel = ndir / ('expected-map.json' if var == 'map_lines' else 'coverage/coverage-final.json')
    orig = sel.read_bytes(); val = json.loads(orig)
    if var == 'map_lines':
      src = next(iter(val['files'].values())); assert src['lines']; src['lines'] = src['lines'][1:]
    else:
      src = next(iter(val.values())); k = next(iter(src['s'])); src['s'][k] = float(src['s'][k])
    sel.write_text(json.dumps(val), encoding='utf8')
    expect_err(lambda: runtime._coverage(chk, ndir, orig_run['inputs']['source'],
      ev['base_commit'], ev['subject_commit'], root), 'actual coverage accepted ' + var)
    sel.write_bytes(orig); rejected.append('coverage_' + var)
out = dict(materials=materials, evidence=ev, gate=decision.to_dict(), rejected=rejected)
print(json.dumps(out))
"""


def _real_node_target(
    tmp_path: Path,
    public_node_materials: Path,
    installed_node_engine: InstalledNodeEngine,
    level: str,
    *,
    pretest_build: bool,
    dist_edit: str | None = None,
) -> tuple[Path, Path]:
    repository = tmp_path / "t"
    synthetic_source(repository, public_node_materials)
    if pretest_build:
        package_path = repository / "package.json"
        package = json.loads(package_path.read_text(encoding="utf8"))
        package["scripts"]["pretest"] = "npm run build"
        package_path.write_text(json.dumps(package, indent=2) + "\n", encoding="utf8")
    if dist_edit is not None:
        docs = repository / "scripts/docs.mjs"
        op = (
            "files.appendFileSync('dist/local/add.js', '\\n// changed output\\n');"
            if dist_edit == "content"
            else "files.writeFileSync('dist/undeclared.txt', 'unexpected output');"
        )
        docs.write_text(
            docs.read_text(encoding="utf8") + "\nimport * as files from 'node:fs';\n" + op + "\n",
            encoding="utf8",
        )
    policies = node_policies(tmp_path / "node-policy")
    run_git(repository, "init", "-b", "feature")
    run_git(repository, "add", ".")
    run_git(
        repository, "-c", "user.name=N", "-c", "user.email=n@example.invalid", "commit", "-m", "src"
    )
    installed_node_engine.run(
        repository, PREPARE_TASK, level, str(policies), specification(), review_package()
    )
    payload = repository / ".ai/tasks/TASK-0001/logs/node-payload/p"
    payload.mkdir(parents=True)
    for sub in ("node", "dependencies"):
        shutil.copytree(public_node_materials / sub, payload / sub, copy_function=shutil.copyfile)
    return repository, payload


@pytest.mark.parametrize("level,logical,processes", [("V0", 6, 8), ("V1", 9, 10)])
@pytest.mark.parametrize("pretest_build", [False, True], ids=["single-build", "pretest-rebuild"])
def test_ordinary_wheel_real_node_lifecycle(
    tmp_path_factory: pytest.TempPathFactory,
    public_node_materials: Path,
    installed_node_engine: InstalledNodeEngine,
    independent_node_git: Path,
    level: str,
    logical: int,
    processes: int,
    pretest_build: bool,
) -> None:
    repository, payload = _real_node_target(
        tmp_path_factory.mktemp("n"),
        public_node_materials,
        installed_node_engine,
        level,
        pretest_build=pretest_build,
    )
    outcome = installed_node_engine.run(
        repository, VERIFY_AND_GATE, str(payload), git_directory=independent_node_git
    )
    evidence = outcome["evidence"]
    assert (
        evidence["schema_version"] == "3.1"
        and evidence["base_commit"] != evidence["subject_commit"]
    )
    assert evidence["verification_level"] == level and len(evidence["checks"]) == logical
    assert [c["check_id"] for c in evidence["checks"][:6]] == [name for name, _ in CHECKS]
    executed = {e["execution_id"] for c in evidence["checks"] for e in c["executions"]}
    assert len(executed) == processes and all(c["status"] == "passed" for c in evidence["checks"])
    assert outcome["gate"]["passed"] is True
    assert not (repository / "node_modules").exists() and not (repository / "dist").exists()
    public = json.dumps(evidence)
    assert str(repository) not in public and str(payload) not in public
    assert all(e["cleanup"] == "confirmed" for c in evidence["checks"] for e in c["executions"])
    if level == "V1":
        assert evidence["node_binding"]["coverage"] is not None
        assert outcome["rejected"] == ["coverage_map_lines", "coverage_hit_float"]
    else:
        assert outcome["rejected"] == [
            "raw_stream",
            "missing_run",
            "missing_build_dist",
            "build_content",
            "final_identity",
            "final_content",
            "receipt_cleanup",
            "receipt_duration",
            "receipt_eof",
            "material_extra",
        ]


VERIFY_OUTPUT_REJECTION = r"""
import json, sys
from pathlib import Path
from aiflow.node_execution import prepare_node_materials, recheck_node_evidence
from aiflow.storage import read_task_json
from aiflow.verification_service import verify_task
root=Path(sys.argv[1]); task='TASK-0001'
materials=prepare_node_materials(root,task,payload_root=Path(sys.argv[2]))
res=verify_task(root,task,actor='verifier',node_materials_sha256=materials,run_id='out-rej')
evidence=read_task_json(root,task,'evidence.json',contract_name='evidence')
assert res.conclusion=='failed' and evidence['conclusion']=='failed', evidence
assert not recheck_node_evidence(root,task,evidence).passed
checks={item['check_id']:item for item in evidence['checks']}
assert checks['node_build']['status']=='passed' and checks['node_check']['status']=='passed'
ex=[item for check in evidence['checks'] for item in check['executions']]
assert ex and all(item['returncode']==0 and item['cleanup']=='confirmed' for item in ex)
print(json.dumps(dict(evidence=evidence)))
"""


@pytest.mark.parametrize("dist_edit", ["content", "extra"])
def test_real_pretest_rebuild_rejects_changed_or_undeclared_output(
    tmp_path_factory: pytest.TempPathFactory,
    public_node_materials: Path,
    installed_node_engine: InstalledNodeEngine,
    independent_node_git: Path,
    dist_edit: str,
) -> None:
    repository, payload = _real_node_target(
        tmp_path_factory.mktemp("n"),
        public_node_materials,
        installed_node_engine,
        "V0",
        pretest_build=True,
        dist_edit=dist_edit,
    )
    outcome = installed_node_engine.run(
        repository, VERIFY_OUTPUT_REJECTION, str(payload), git_directory=independent_node_git
    )
    assert outcome["evidence"]["conclusion"] == "failed"
    assert not (repository / "node_modules").exists() and not (repository / "dist").exists()
