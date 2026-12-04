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
from aiflow.errors import AiflowError
from aiflow.policy import POLICY_FILES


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
    ci_cases = [
        {"ci": True},
        {"ci": True, "abandon": True, "reason": "recovery must not run"},
        {"ci": True, "finalize": True},
        {"ci": True, "check_ids": ("node_check",)},
        {"ci_run_dir": Path("external")},
        {"output": Path("external/evidence.json")},
        {"ci": True, "ci_run_dir": Path("external"), "output": Path("external/evidence.json")},
    ]
    for options in ci_cases:
        with pytest.raises(AiflowError) as caught:
            verification_service.verify_task(
                rejection_root, "TASK-0001", actor="verifier", **options
            )
        assert (
            caught.value.code == "VERIFY_NODE_CI_UNSUPPORTED"
            and tree_bytes(rejection_root) == before
        )

    for options in ({"check_ids": ("node_check",)}, {"provisional": True}, {"finalize": True}):
        with pytest.raises(AiflowError) as caught:
            verification_service.verify_task(
                rejection_root, "TASK-0001", actor="verifier", **options
            )
        assert (
            caught.value.code == "NODE_CAPABILITY_UNAVAILABLE"
            and tree_bytes(rejection_root) == before
        )

    monkeypatch.setattr(
        verification_service, "_classification", lambda *_: {"effective_verification_level": "V0"}
    )
    for selector in (None, "", "A" * 64, "a" * 63, "../materials", True):
        with pytest.raises(AiflowError) as caught:
            verification_service.verify_task(
                rejection_root, "TASK-0001", actor="verifier", node_materials_sha256=selector
            )
        assert (
            caught.value.code == "NODE_MATERIALS_REQUIRED" and tree_bytes(rejection_root) == before
        )


def test_source_import_cannot_stand_in_for_an_ordinary_engine() -> None:
    with pytest.raises(AiflowError) as caught:
        node_execution._engine()
    assert caught.value.code == "NODE_ENGINE_NOT_INSTALLED"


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
    run_git(
        root,
        "-c",
        "user.name=Node Fixture",
        "-c",
        "user.email=node@example.invalid",
        "commit",
        "-m",
        "node initialization fixture",
    )
    return root


def test_portable_node_initialization_namespace_is_not_execution_acceptance(
    tmp_path: Path,
    node_initialization_target: Path,
    node_initialization_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from initialization_helpers import PortableFilesystem

    from aiflow import initialization

    forbid_calls(
        monkeypatch,
        (initialization, "parse_verification_plan"),
        (node_execution, "prepare_node_materials"),
    )
    monkeypatch.setattr(initialization, "WindowsFilesystem", PortableFilesystem)
    policy = node_policies(tmp_path / "policies")
    root = node_initialization_target
    proposal = initialization.preview_initialization(
        root,
        bundle_root=node_initialization_bundle,
        policy_directory=policy,
        profile="agent-bridge-node@1",
    )
    assert not (root / ".ai").exists()
    decision = {
        "schema_version": "1.0",
        "kind": "aiflow-policy-review",
        "preview_sha256": proposal["preview_sha256"],
        "repository_id": proposal["repository_id"],
        "profile": proposal["profile"],
        "policy_version": proposal["policy"]["policy_version"],
        "policies": [
            {"path": r["path"], "sha256": r["sha256"]} for r in proposal["policy"]["files"]
        ],
        "reviewer": "independent-policy-reviewer",
        "outcome": "APPROVE",
    }
    assert (
        initialization.apply_initialization(
            root,
            proposal,
            decision,
            bundle_root=node_initialization_bundle,
            policy_directory=policy,
        )["phase"]
        == "installed"
    )
    initialization.require_initialization_ready(root)
    assert initialization.inspect_initialization(root)["profile"] == "agent-bridge-node@1"
    assert not any(
        (root / rel).exists()
        for rel in (".ai/tasks", ".ai/bootstrap-mode.yaml", "node_modules", "dist")
    )
    before = tree_bytes(root)
    assert (
        initialization.apply_initialization(
            root,
            proposal,
            decision,
            bundle_root=node_initialization_bundle,
            policy_directory=policy,
        )["phase"]
        == "already_complete"
    )
    migration = initialization.plan_initialization_migration(
        root,
        bundle_root=node_initialization_bundle,
        policy_directory=policy,
        profile="agent-bridge-node@1",
    )
    assert migration["read_only"] is True and migration["profile"] == "agent-bridge-node@1"
    assert tree_bytes(root) == before


def test_node_initialization_rejects_incomplete_drifted_or_invalid_inputs_without_writes(
    tmp_path: Path, node_initialization_target: Path, node_initialization_bundle: Path
) -> None:
    from aiflow.initialization import preview_initialization

    before = tree_bytes(node_initialization_target)
    for missing in (None, *POLICY_FILES):
        policy = node_policies(tmp_path / f"missing-{missing}") if missing is not None else None
        if missing is not None:
            assert policy is not None
            (policy / missing).unlink()
        with pytest.raises(AiflowError):
            preview_initialization(
                node_initialization_target,
                bundle_root=node_initialization_bundle,
                policy_directory=policy,
                profile="agent-bridge-node@1",
            )
        assert tree_bytes(node_initialization_target) == before

    for variant in ("unshipped", "mixed", "revision_bool", "revision_float"):
        policy = node_policies(tmp_path / f"drift-{variant}")
        for path in policy.iterdir():
            value = yaml.safe_load(path.read_text(encoding="utf8"))
            if variant == "unshipped":
                value["policy_version"] = "3.0.0"
            elif variant == "mixed" and path.name == "routing.yaml":
                value["policy_version"] = "2.6.0"
            elif variant.startswith("revision") and path.name == "verification-levels.yaml":
                value["profile"]["revision"] = True if variant == "revision_bool" else 1.0
            path.write_text(yaml.safe_dump(value), encoding="utf8")
        with pytest.raises(AiflowError):
            preview_initialization(
                node_initialization_target,
                bundle_root=node_initialization_bundle,
                policy_directory=policy,
                profile="agent-bridge-node@1",
            )
        assert tree_bytes(node_initialization_target) == before

    policy = node_policies(tmp_path / "pkg-policies")
    package = node_initialization_target / "package.json"
    orig_pkg = package.read_bytes()
    for variant in ("missing", "invalid", "duplicate", "name", "script", "empty"):
        package.write_bytes(orig_pkg)
        if variant == "missing":
            package.unlink()
        elif variant == "invalid":
            package.write_bytes(b"not-json")
        elif variant == "duplicate":
            package.write_bytes(b'{"name":"fixture","name":"duplicate","scripts":{}}')
        else:
            doc = json.loads(orig_pkg)
            if variant == "name":
                doc["name"] = True
            elif variant == "script":
                doc["scripts"]["build"] = 1
            else:
                doc["scripts"]["test"] = " "
            package.write_text(json.dumps(doc), encoding="utf8")
        expected = tree_bytes(node_initialization_target)
        with pytest.raises(AiflowError):
            preview_initialization(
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
    run_git(
        root,
        "-c",
        "user.name=Node Fixture",
        "-c",
        "user.email=node@example.invalid",
        "commit",
        "-m",
        "initialized Node namespace baseline",
    )
    return root


def test_real_v2_blocked_and_missing_prepared_sha_rejections(
    tmp_path: Path, initialized_node_namespace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_classify_command import _unit

    from aiflow.classification_service import classify_task
    from aiflow.storage import atomic_write_yaml, read_task_yaml, resolve_task_path
    from aiflow.task_service import read_task_record_strict, start_task

    root = initialized_node_namespace
    t_v2 = start_task(
        root,
        objective="synthetic acceptance requirement",
        allowed_scope=["example.ts"],
        forbidden_actions=["push"],
    ).task_id
    task = read_task_yaml(root, t_v2, "task.yaml", contract_name="task")
    task["decision_units"] = [
        _unit(
            t_v2,
            impact_scope=["example.ts"],
            verification_requirements={
                "acceptance_required": True,
                "integration_required": False,
                "targeted_mutation_required": False,
                "independent_verifier_required": False,
            },
        )
    ]
    atomic_write_yaml(resolve_task_path(root, t_v2, "task.yaml"), task)
    classification = classify_task(root, t_v2, actor="classifier")
    assert (
        classification["effective_verification_level"] == "V2"
        and classification["effective_route"] == "BLOCK"
    )
    assert read_task_record_strict(root, t_v2).task["current_state"] == "BLOCKED"

    forbid_calls(
        monkeypatch,
        (node_execution, "run_node_process"),
        (verification_service, "load_task_record"),
    )
    before = tree_bytes(root / ".ai/tasks")
    with pytest.raises(AiflowError) as caught:
        node_execution.prepare_node_materials(root, t_v2, payload_root=tmp_path / "absent")
    assert caught.value.code == "VERIFY_NODE_V2_UNSUPPORTED"
    with pytest.raises(AiflowError) as caught:
        verification_service.verify_task(
            root, t_v2, actor="verifier", node_materials_sha256="a" * 64
        )
    assert (
        caught.value.code == "NODE_CAPABILITY_UNAVAILABLE"
        and tree_bytes(root / ".ai/tasks") == before
    )


def test_real_missing_prepared_sha_rejects_before_recovery_state_or_process_writes(
    initialized_node_namespace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_classify_command import _unit

    from aiflow.classification_service import classify_task
    from aiflow.storage import atomic_write_yaml, read_task_yaml, resolve_task_path
    from aiflow.task_service import begin_task, freeze_task, start_task

    root = initialized_node_namespace
    t_v0 = start_task(
        root,
        objective="missing materials negative fixture",
        allowed_scope=["example.ts"],
        forbidden_actions=["push"],
    ).task_id
    task0 = read_task_yaml(root, t_v0, "task.yaml", contract_name="task")
    task0["decision_units"] = [_unit(t_v0, impact_scope=["example.ts"])]
    atomic_write_yaml(resolve_task_path(root, t_v0, "task.yaml"), task0)
    assert classify_task(root, t_v0, actor="classifier")["effective_verification_level"] == "V0"
    resolve_task_path(root, t_v0, "spec.md").write_text(specification(), encoding="utf8")
    freeze_task(root, t_v0, actor="specifier")
    begin_task(root, t_v0, actor="implementer")
    forbid_calls(
        monkeypatch,
        (verification_service, "load_task_record"),
        (node_execution, "run_node_process"),
    )
    before_v0 = tree_bytes(root / ".ai/tasks")
    with pytest.raises(AiflowError):
        verification_service.verify_task(
            root, t_v0, actor="verifier", node_materials_sha256="a" * 64, run_id="missing-materials"
        )
    assert tree_bytes(root / ".ai/tasks") == before_v0


PREPARE_TASK = r"""
import json, os, subprocess, sys
from pathlib import Path
from aiflow.initialization import preview_initialization, apply_initialization
from aiflow.task_service import (
    start_task, freeze_task, begin_task, evaluate_and_sync_verification_subject
)
from aiflow.classification_service import classify_task
from aiflow.storage import read_task_yaml, atomic_write_yaml, resolve_task_path
from aiflow.review_service import build_review_context, record_review
from aiflow.approval import approve_task
root, level, policies = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
proposal = preview_initialization(root, policy_directory=policies, profile='agent-bridge-node@1')
review = dict(schema_version='1.0', kind='aiflow-policy-review',
    preview_sha256=proposal['preview_sha256'], repository_id=proposal['repository_id'],
    profile=proposal['profile'], policy_version=proposal['policy']['policy_version'],
    policies=[dict(path=x['path'],sha256=x['sha256']) for x in proposal['policy']['files']],
    reviewer='independent-policy-reviewer', outcome='APPROVE')
inst = apply_initialization(root, proposal, review, policy_directory=policies)
assert inst['phase'] == 'installed'
def git(*args):
    p = subprocess.run(
        ['git','-c','core.fsmonitor=false',*args],
        cwd=root, capture_output=True, text=True, check=True
    )
    return p.stdout.strip()
git('add','.ai')
git('-c','user.name=Node Fixture','-c','user.email=node@example.invalid','commit','-m','init')
started = start_task(
    root, objective='bounded synthetic Node change',
    allowed_scope=['README.md','src/local/**','tests/local/**'], forbidden_actions=['push']
)
task_id = started.task_id
assert task_id == 'TASK-0001'
changed = root / ('README.md' if level == 'V0' else 'src/local/add.ts')
task = read_task_yaml(root,task_id,'task.yaml',contract_name='task')
task['decision_units']=[dict(schema_version='1.0',task_id=task_id,decision_unit_id='DU-001',
    goal='bounded fixture change',inputs=[],planned_actions=['edit'],controlled_actions=[],
    impact_categories=[],impact_scope=[changed.relative_to(root).as_posix()],
    reversibility='reversible',verification_methods=['complete fake suite'],
    external_side_effects=[],permission_requirements=[],scope={'clear':True},impact={'level':'medium'},
    protections={'verified_backup':True,'dry_run':True},
    verification={'automatic':True,'tools_missing':False},
    change_characteristics=dict(mechanical=level=='V0',behavior_changed=False,code_modified=level!='V0',
        interaction_scope='local',regression_risk=False,error_detectability='high'))]
atomic_write_yaml(resolve_task_path(root,task_id,'task.yaml'),task)
resolve_task_path(root,task_id,'spec.md').write_text(sys.argv[4],encoding='utf8')
assert classify_task(root,task_id,actor='classifier')['effective_verification_level']==level
freeze_task(root,task_id,actor='specifier')
context=build_review_context(root,task_id,'design')
record_review(root,task_id,actor='independent-design-reviewer',input_path=dict(
    schema_version='1.0',review_id='REV-0001',review_stage='design',
    recorded_at='2026-10-31T00:00:00Z',context_sha256=context['context_sha256'],
    outcome='APPROVE',summary='Synthetic design reviewed',findings=[]))
approve_task(root,task_id,approval_type='spec',actor='project-owner',reason='spec approval')
begin_task(root,task_id,actor='implementer')
body = (changed.read_text()+'Documented synthetic fixture.\n') if level=='V0' else (
    changed.read_text().replace('return a + b;', 'return a + b + 0;'))
changed.write_text(body, encoding='utf8', newline='\n')
git('add',str(changed.relative_to(root)))
git('-c','user.name=Node Fixture','-c','user.email=node@example.invalid','commit','-m','change')
evaluate_and_sync_verification_subject(root,task_id,mode='final',actor='implementer')
resolve_task_path(root,task_id,'review-package.md').write_text(sys.argv[5],encoding='utf8')
print(json.dumps(dict(task_id=task_id,level=level,profile=proposal['profile'])))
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
root=Path(sys.argv[1]); task='TASK-0001'
materials=prepare_node_materials(root,task,payload_root=Path(sys.argv[2]))
result=verify_task(root,task,actor='verifier',node_materials_sha256=materials,run_id='real-node-run')
evidence=read_task_json(root,task,'evidence.json',contract_name='evidence')
assert result.conclusion=='passed' and evidence['conclusion']=='passed', evidence
facts=recheck_node_evidence(root,task,evidence)
assert facts.current and facts.passed, facts
context=build_review_context(root,task,'implementation')
record_review(root,task,actor='independent-implementation-reviewer',input_path=dict(
    schema_version='1.0',review_id='REV-0002',review_stage='implementation',
    recorded_at='2026-10-31T00:00:00Z',context_sha256=context['context_sha256'],
    outcome='APPROVE',summary='Synthetic impl reviewed',findings=[]))
approve_task(root,task,approval_type='code',actor='project-owner',reason='code approval')
decision=evaluate_gate(root,task)
assert decision.passed, decision
rejected=[]
def no_process(*args,**kwargs):
    raise AssertionError('an evidence consumer attempted process execution')
runtime.run_node_process=no_process
def expect_err(fn, msg):
    try: fn()
    except AiflowError: pass
    else: raise AssertionError(msg)
if evidence['verification_level']=='V0':
    task_directory=root/'.ai/tasks'/task
    raw=task_directory/evidence['checks'][0]['executions'][0]['stdout']['raw_ref']
    original=raw.read_bytes(); raw.write_bytes(original+b'changed')
    assert not recheck_node_evidence(root,task,evidence).current
    raw.write_bytes(original); rejected.append('raw_stream')
    run=task_directory/evidence['node_binding']['run']['ref']
    missing=run.with_suffix('.missing'); run.rename(missing)
    assert not recheck_node_evidence(root,task,evidence).current
    missing.rename(run); rejected.append('missing_run')
    ev_path = task_directory/'evidence.json'
    ev_bytes = ev_path.read_bytes()
    run_bytes = run.read_bytes()
    assert 'build_dist' in json.loads(run_bytes)['outputs']
    for variant in ['missing_build_dist','build_content','final_identity','final_content']:
        doc=json.loads(run_bytes)
        if variant=='missing_build_dist': del doc['outputs']['build_dist']
        else:
            key = 'build_dist' if variant=='build_content' else 'dist'
            row=next(i for i in doc['outputs'][key]['entries'] if i['kind']=='file')
            if variant=='final_identity': row['identity']['inode']+=1
            else: row['sha256']='0'*64
        altered=runtime._canonical(doc); candidate=json.loads(ev_bytes)
        candidate['node_binding']['run'].update(size=len(altered),sha256=runtime._sha(altered))
        b=candidate['node_binding']
        candidate['node_binding_sha256']=runtime._sha(runtime._canonical(b))
        try:
            run.write_bytes(altered); facts=recheck_node_evidence(root,task,candidate)
            assert not facts.current and not facts.passed, (variant,facts)
        finally: run.write_bytes(run_bytes)
        assert ev_path.read_bytes()==ev_bytes; rejected.append(variant)
    first=evidence['checks'][0]['executions'][0]['execution_id']
    receipt=run.parent/'raw'/first/'receipt.json'; orig_rec=receipt.read_bytes()
    for variant in ['cleanup','duration','eof']:
        val=json.loads(orig_rec)
        if variant=='cleanup': val['cleanup']='unknown'
        elif variant=='duration': val['duration_ms']=float(val['duration_ms'])
        else: val['receipt']['stdout_eof']=False
        receipt.write_text(json.dumps(val),encoding='utf8')
        expect_err(lambda: runtime._validate_receipt(receipt.parent,val), 'accepted '+variant)
        receipt.write_bytes(orig_rec); rejected.append('receipt_'+variant)
    extra=Path(sys.argv[2])/'node/node_modules/npm/unrecognized-material.txt'
    extra.write_text('undeclared',encoding='utf8')
    def metadata():
        paths=list(task_directory.glob('*'))+list((task_directory/'reviews').glob('*'))
        return {str(p.relative_to(task_directory)):p.read_bytes() for p in paths if p.is_file()}
    before=metadata(); facts=recheck_node_evidence(root,task,evidence)
    assert not facts.current and not facts.passed
    from aiflow.status_service import summarize_task
    assert summarize_task(root,task).evidence!='fresh'
    for fn in (
        lambda:build_review_context(root,task,'implementation'),
        lambda:approve_task(root,task,approval_type='code',actor='project-owner',reason='retry'),
    ):
        expect_err(fn, 'a consumer accepted undeclared material')
    try: assert not evaluate_gate(root,task).passed
    except AiflowError: pass
    assert metadata()==before; rejected.append('material_extra')
else:
    run=root/'.ai/tasks'/task/evidence['node_binding']['run']['ref']
    orig_run=json.loads(run.read_bytes()); node_dir=run.parent; checkout=node_dir/'checkout'
    for variant in ['map_lines','hit_float']:
        rel='expected-map.json' if variant=='map_lines' else 'coverage/coverage-final.json'
        sel=node_dir/rel
        orig=sel.read_bytes(); val=json.loads(orig)
        if variant=='map_lines':
            src=next(iter(val['files'].values())); assert src['lines']
            src['lines']=src['lines'][1:]
        else:
            src=next(iter(val.values())); ident=next(iter(src['s']))
            src['s'][ident]=float(src['s'][ident])
        sel.write_text(json.dumps(val),encoding='utf8')
        expect_err(
            lambda: runtime._coverage(
                checkout,node_dir,orig_run['inputs']['source'],
                evidence['base_commit'],evidence['subject_commit'],root),
            'actual coverage originals accepted '+variant)
        sel.write_bytes(orig); rejected.append('coverage_'+variant)
print(json.dumps(dict(
    materials=materials,evidence=evidence,gate=decision.to_dict(),rejected=rejected
)))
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
        repository,
        "-c",
        "user.name=Node Fixture",
        "-c",
        "user.email=node@example.invalid",
        "commit",
        "-m",
        "synthetic source",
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
