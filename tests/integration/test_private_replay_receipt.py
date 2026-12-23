from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from aiflow.evidence import verification_snapshot_sha256
from tools.ci import verify_private_replay_receipt as verifier

ROOT = Path(__file__).resolve().parents[2]
REPO = "MaginaLW/harness-model"
ORDINARY = ".github/workflows/ai-quality-gate.yml"
PROTECTED = ".github/workflows/private-replay-receipt.yml"
PROTECTED_REF, DOMAIN = f"{REPO}/{PROTECTED}@refs/heads/main", "aiflow-private-v2-receipt-v1"
BASE, SUBJECT, HEAD, WF_BLOB = (d * 40 for d in "1234")
TASK, BRANCH = "TASK-9999", "codex/synthetic-verification"
MUTATION, ENGINE, VERIFIER = "a" * 64, "b" * 64, "c" * 64
MAIN, PR, RUN, CHECK = "git/ref/heads/main", "pulls/71", "actions/runs/83", "check-runs/97"
WORKFLOW = "actions/workflows/ai-quality-gate.yml"
EVIDENCE = f"contents/.ai/tasks/{TASK}/evidence.json?ref={HEAD}"
MISSING = object()
Json = dict[str, Any]
V2, V3, MERGE = "aiflow-private-v2-receipt-v2", "aiflow-private-v2-receipt-v3", "5" * 40
CHECKS = (
    "contract scope ruff_check ruff_format_check smoke unit_tests regression_tests mypy "
    "coverage_xml diff_coverage acceptance integration targeted_mutation independent_verifier"
).split()
JOBS, PROTECTED_RUN = "actions/runs/83/attempts/2/jobs?per_page=100", "actions/runs/89"
ORDINARY_CHECK, POLICY = "check-runs/101", ".ai/policy/verification-levels.yaml"
_SIG_CACHE: dict[tuple[Path, bytes, str], str] = {}


@pytest.fixture(scope="module")
def keys() -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory() as d:
        trusted, other = Path(d, "trusted"), Path(d, "other")
        for p in (trusted, other):
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "s", "-f", str(p)],
                check=True,
                capture_output=True,
                timeout=10,
            )
        yield trusted, other


def _digs(keys: tuple[Path, Path]) -> dict[Path, str]:
    return {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for k in keys
        for p in (k, k.with_suffix(".pub"))
    }


@pytest.fixture(scope="module", autouse=True)
def _keys_guard(keys: tuple[Path, Path]) -> Iterator[None]:
    bef = _digs(keys)
    _SIG_CACHE.clear()
    try:
        yield
        assert _digs(keys) == bef
    finally:
        _SIG_CACHE.clear()


def _sign(key: Path, body: bytes, ns: str = DOMAIN) -> str:
    ck = (key.resolve(), body, ns)
    if ck not in _SIG_CACHE:
        _SIG_CACHE[ck] = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", ns],
            input=body,
            check=True,
            capture_output=True,
            timeout=10,
        ).stdout.decode("ascii")
    return _SIG_CACHE[ck]


@pytest.fixture
def env(keys: tuple[Path, Path]) -> dict[str, str]:
    pub = keys[0].with_suffix(".pub").read_text(encoding="ascii").split()
    return {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": PROTECTED_REF,
        "GITHUB_SHA": BASE,
        "GITHUB_WORKFLOW_SHA": BASE,
        "TRUSTED_WORKFLOW_SHA": BASE,
        "PR_NUMBER": "71",
        "TASK_ID": TASK,
        "ORDINARY_RUN_ID": "83",
        "GITHUB_RUN_ID": "89",
        "GITHUB_RUN_ATTEMPT": "3",
        "RECEIPT_APP_ID": "91",
        "CHECK_RUN_ID": "97",
        "ENGINE_SHA256": ENGINE,
        "VERIFIER_SHA256": VERIFIER,
        "RECEIPT_PUBLIC_KEY": " ".join(pub[:2]),
    }


@pytest.fixture
def evidence() -> Json:
    val = json.loads((ROOT / "tests/fixtures/contracts/valid/evidence-v2.json").read_bytes())
    val.update(
        repository_id="b85e5a53-4935-4436-bdbc-c26a241bfae8",
        task_id=TASK,
        branch=BRANCH,
        base_commit=BASE,
        subject_commit=SUBJECT,
        reproduce_command=["synthetic", "合成"],
    )
    val["targeted_mutation"]["evidence_ref"] = val["targeted_mutation"]["evidence_ref"].replace(
        "TASK-0001", TASK
    )
    val["targeted_mutation"]["mutation_evidence_sha256"] = MUTATION
    val["verification_snapshot_sha256"] = verification_snapshot_sha256(val)
    return val


def _contents(val: Json) -> Json:
    raw = json.dumps(val, ensure_ascii=False).encode("utf-8")
    return {"encoding": "base64", "content": base64.encodebytes(raw).decode("ascii")}


def _signed_bytes(snap: str) -> bytes:
    return (
        f'{{"app_id":91,"base":"{BASE}","check_run":97,"engine_sha256":"{ENGINE}",'
        f'"head":"{HEAD}","mutation_evidence_sha256":"{MUTATION}","ordinary_attempt":2,'
        f'"ordinary_run":83,"ordinary_workflow":"{ORDINARY}","ordinary_workflow_blob":'
        f'"{WF_BLOB}","pr":71,"protected_attempt":3,"protected_run":89,'
        f'"protected_workflow":"{PROTECTED_REF}","protected_workflow_sha":"{BASE}",'
        f'"protocol":"{DOMAIN}","repository":"{REPO}","result":"private-v2-gates-passed",'
        f'"subject":"{SUBJECT}","task":"{TASK}","verification_snapshot_sha256":"{snap}",'
        f'"verifier_sha256":"{VERIFIER}"}}'
    ).encode("ascii")


@pytest.fixture
def api(evidence: Json, keys: tuple[Path, Path]) -> dict[str, Json]:
    repo = {"full_name": REPO}
    sig = _sign(keys[0], _signed_bytes(evidence["verification_snapshot_sha256"]))
    return {
        MAIN: {"object": {"sha": BASE}},
        PR: {
            "number": 71,
            "state": "open",
            "base": {"repo": dict(repo), "ref": "main", "sha": BASE},
            "head": {"repo": dict(repo), "ref": BRANCH, "sha": HEAD},
        },
        RUN: {
            "repository": dict(repo),
            "head_repository": dict(repo),
            "id": 83,
            "event": "pull_request",
            "workflow_id": 79,
            "head_branch": BRANCH,
            "head_sha": HEAD,
            "run_attempt": 2,
            "pull_requests": [{"number": 71, "base": {"sha": BASE}, "head": {"sha": HEAD}}],
        },
        WORKFLOW: {"id": 79, "path": ORDINARY},
        f"contents/{ORDINARY}?ref={BASE}": {"sha": WF_BLOB},
        f"contents/{ORDINARY}?ref={HEAD}": {"sha": WF_BLOB},
        EVIDENCE: _contents(evidence),
        f"compare/{BASE}...{SUBJECT}?per_page=1": {"merge_base_commit": {"sha": BASE}},
        f"compare/{SUBJECT}...{HEAD}?per_page=1": {"merge_base_commit": {"sha": SUBJECT}},
        CHECK: {
            "id": 97,
            "app": {"id": 91},
            "name": "private-v2-receipt/staged",
            "head_sha": HEAD,
            "status": "completed",
            "conclusion": "success",
            "output": {"summary": sig},
        },
    }


def _stage_ev(api: dict, ev: Json, key: Path) -> None:
    snap = verification_snapshot_sha256(ev)
    ev["verification_snapshot_sha256"] = snap
    api[EVIDENCE] = _contents(ev)
    api[CHECK]["output"]["summary"] = _sign(key, _signed_bytes(snap))


def _set_nested(obj: Any, path: tuple[Any, ...] | str, val: Any) -> Any:
    parts = path.split(".") if isinstance(path, str) else path
    tgt = obj
    for k in parts[:-1]:
        tgt = tgt[k]
    old = tgt[parts[-1]]
    tgt[parts[-1]] = val
    return old


def _fail(env: dict, api: dict, match: str | None = None) -> None:
    with pytest.raises(ValueError, match=match):
        verifier.verify(env, api.__getitem__)


def test_v1_accepts_rejections_evidence_and_rechecks(
    monkeypatch: pytest.MonkeyPatch, env: dict, api: dict, evidence: Json, keys: tuple[Path, Path]
) -> None:
    stmt = verifier.statement_for(env, api.__getitem__)
    assert verifier.canonical(stmt) == _signed_bytes(evidence["verification_snapshot_sha256"])
    verifier.verify(env, api.__getitem__)
    evidence["decision_unit_ids"] = ["DU-1000", "DU-001"]
    _stage_ev(api, evidence, keys[0])
    verifier.verify(env, api.__getitem__)

    for k, v in [("spec_sha256", MISSING), ("decision_unit_ids", ["DU-01"])]:
        ev_c = dict(evidence)
        ev_c.pop(k) if v is MISSING else ev_c.__setitem__(k, v)
        _stage_ev(api, ev_c, keys[0])
        _fail(env, api, k)
    _stage_ev(api, evidence, keys[0])

    seen = []

    def fake_gh(a: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(a)
        return subprocess.CompletedProcess(a, 0, stdout=b'{"number":71}')

    monkeypatch.setattr(subprocess, "run", fake_gh)
    assert verifier.github_read(PR) == {"number": 71}
    assert seen == [
        ["gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{REPO}/{PR}"]
    ]
    monkeypatch.undo()

    for k, v in [
        ("GITHUB_REPOSITORY", "example/other"),
        ("GITHUB_WORKFLOW_REF", f"{REPO}/{ORDINARY}@refs/heads/main"),
        ("ENGINE_SHA256", "d" * 64),
        ("RECEIPT_PUBLIC_KEY", ""),
    ]:
        orig = env[k]
        env[k] = v
        _fail(env, api)
        env[k] = orig

    for p, f, v in [
        (MAIN, "object.sha", SUBJECT),
        (PR, "state", "closed"),
        (RUN, "run_attempt", True),
        (WORKFLOW, "path", PROTECTED),
        (CHECK, "conclusion", "failure"),
        (EVIDENCE, "encoding", "utf-8"),
    ]:
        old = _set_nested(api[p], f, v)
        _fail(env, api)
        _set_nested(api[p], f, old)

    for f, v, rsn in [
        ("task_id", "TASK-9998", "Invalid public final evidence"),
        ("reproduce_command", ["different"], "Stale snapshot"),
    ]:
        old = evidence[f]
        evidence[f] = v
        api[EVIDENCE] = _contents(evidence)
        _fail(env, api, rsn)
        evidence[f] = old
    api[EVIDENCE] = _contents(evidence)

    for diff in ("key", "namespace", "mutation"):
        body = _signed_bytes(evidence["verification_snapshot_sha256"])
        if diff == "mutation":
            body = body.replace(MUTATION.encode(), b"f" * 64)
        key = keys[1] if diff == "key" else keys[0]
        ns = "other" if diff == "namespace" else DOMAIN
        api[CHECK]["output"]["summary"] = _sign(key, body, ns)
        _fail(env, api, "signature rejected")
    _stage_ev(api, evidence, keys[0])

    ev_b = json.loads(json.dumps(evidence))
    ev_b["targeted_mutation"]["results"][0]["outcome"] = "survived"
    _stage_ev(api, ev_b, keys[0])
    _fail(env, api)
    _stage_ev(api, evidence, keys[0])

    reads = 0

    def drift(req: str) -> Json:
        nonlocal reads
        if req == PR:
            reads += 1
            if reads == 2:
                api[PR]["head"]["sha"] = SUBJECT
        return api[req]

    with pytest.raises(ValueError, match="changed during verification"):
        verifier.verify(env, drift)


def test_workflow_is_opt_in_read_only_and_pinned() -> None:
    wf = yaml.load((ROOT / PROTECTED).read_bytes(), Loader=yaml.BaseLoader)
    assert set(wf["on"]) == {"workflow_dispatch"}
    assert wf["permissions"] == dict.fromkeys(
        ("actions", "contents", "pull-requests", "checks"), "read"
    )
    (job,) = wf["jobs"].values()
    assert "permissions" not in job and job["environment"] == "private-replay-verification"
    assert " ".join(job["if"].split()) == (
        f"github.repository == '{REPO}' && github.ref == 'refs/heads/main' && "
        "github.event.repository.visibility == 'public' && "
        "toJSON(github.event.repository.private) == 'false' && "
        "vars.PRIVATE_REPLAY_ENABLED == 'true'"
    )
    (step,) = job["steps"]
    boot = step["run"]
    assert "uses" not in step and "checkout" not in boot and "${{" not in boot
    assert step["env"]["TRUSTED_WORKFLOW_SHA"] == "${{ vars.PRIVATE_REPLAY_WORKFLOW_SHA }}"
    req = (
        "set -euo pipefail",
        '"$GITHUB_WORKFLOW_SHA" == "$TRUSTED_WORKFLOW_SHA"',
        'is_public=$(gh api --hostname github.com "repos/$GITHUB_REPOSITORY" '
        """--jq '.visibility == "public" and .private == false')""",
        '[[ "$is_public" == true ]]',
        "contents/tools/ci/verify_private_replay_receipt.py?ref=$TRUSTED_WORKFLOW_SHA",
        "sha256sum --check --status",
        'python -I "$verifier"',
    )
    pos = [boot.index(p) for p in req]
    assert pos == sorted(pos)


@pytest.mark.parametrize(
    ("result", "status", "allowed"),
    [
        ("true", 0, True),
        ("false", 0, False),
        ("", 0, False),
        ("null", 0, False),
        ("true", 1, False),
    ],
)
def test_workflow_rechecks_visibility_before_download(
    env: dict[str, str], result: str, status: int, allowed: bool
) -> None:
    wf = yaml.load((ROOT / PROTECTED).read_bytes(), Loader=yaml.BaseLoader)
    (step,) = wf["jobs"]["verify-receipt"]["steps"]
    # Run only the real pre-download checks, with no token or network access.
    guard, marker, _ = step["run"].partition('verifier="$(mktemp ')
    assert marker
    bash = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        assert git
        bash = str(Path(git).parent.parent / "bin" / "bash.exe")
    assert bash
    stub = 'gh() { echo "$RESULT"; return "$STATUS"; }\n'
    run = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", stub + guard + "echo download"],
        env={**env, "RESULT": result, "STATUS": str(status)},
        capture_output=True,
        timeout=10,
    )
    assert (run.returncode == 0) is allowed, run.stderr
    assert (run.stdout.strip() == b"download") is allowed


def _git_contents(raw: bytes) -> Json:
    sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    return {"sha": sha, "encoding": "base64", "content": base64.encodebytes(raw).decode("ascii")}


def _attempt_steps() -> list[Json]:
    specs = [
        (1, "Set up job", "success"),
        (2, f"Replay request merge={MERGE} workflow={MERGE}", "success"),
        (3, "Run actions/checkout@v7", "success"),
        (4, "Run actions/setup-python@v7", "success"),
        (5, "Run astral-sh/setup-uv@v10.0.1", "success"),
        (6, "Install locked project environment", "success"),
        (7, "Resolve PR governance", "success"),
        (8, "Attach exact PR head branch", "success"),
        (9, "Read repository identity", "success"),
        (10, "Validate contracts", "success"),
        (11, "Validate retained task records", "skipped"),
        (12, "Verify and Gate", "failure"),
        (13, "Maintenance quality checks", "skipped"),
        (14, "Upload AI Flow diagnostics", "success"),
        (26, "Post Run astral-sh/setup-uv@v10.0.1", "skipped"),
        (27, "Post Run actions/setup-python@v7", "skipped"),
        (28, "Post Run actions/checkout@v7", "success"),
        (29, "Complete job", "success"),
    ]
    return [
        {"number": n, "name": name, "status": "completed", "conclusion": r} for n, name, r in specs
    ]


@pytest.fixture
def synthetic_fields(api: dict, evidence: Json) -> Json:
    co = b"      - uses: actions/checkout@v7\n"
    bef = b"jobs:\n  synthetic:\n    steps:\n" + co
    aft = bef.replace(
        co,
        b"      - name: Replay request merge=${{ github.sha }} "
        b"workflow=${{ github.workflow_sha }}\n        run: ':'\n" + co,
        1,
    )
    for ref, raw in [(BASE, bef), (HEAD, aft), (MERGE, aft)]:
        api[f"contents/{ORDINARY}?ref={ref}"] = _git_contents(raw)
    api[f"contents/{POLICY}?ref={BASE}"] = {"sha": "ec1511b24896fe5c7c169ec4c397c07eaa406ca8"}
    for b in ("base", "head"):
        api[PR][b]["repo"]["id"] = 73
    for n in ("repository", "head_repository"):
        api[RUN][n]["id"] = 73
    api[RUN].update(
        name="ai-quality-gate",
        path=ORDINARY,
        status="completed",
        conclusion="failure",
        check_suite_id=103,
        referenced_workflows=[],
    )
    job = {
        "id": 101,
        "run_id": 83,
        "run_attempt": 2,
        "head_sha": HEAD,
        "name": "ai-quality-gate",
        "workflow_name": "ai-quality-gate",
        "status": "completed",
        "conclusion": "failure",
        "steps": _attempt_steps(),
        "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/101",
    }
    api[JOBS] = {"total_count": 1, "jobs": [job]}
    api[ORDINARY_CHECK] = {
        "id": 101,
        "name": "ai-quality-gate",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "failure",
        "check_suite": {"id": 103},
        "app": {"id": 15368},
        "details_url": f"https://github.com/{REPO}/actions/runs/83/job/101",
    }
    api[f"git/commits/{MERGE}"] = {"sha": MERGE, "parents": [{"sha": BASE}, {"sha": HEAD}]}
    api[PROTECTED_RUN] = {
        "id": 89,
        "run_attempt": 3,
        "head_sha": BASE,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "path": PROTECTED,
        "repository": {"full_name": REPO},
    }
    api[f"compare/{BASE}...{SUBJECT}?per_page=1"]["files"] = [
        {"filename": ORDINARY, "status": "modified"}
    ]
    api[f"compare/{SUBJECT}...{HEAD}?per_page=1"]["files"] = [
        {"filename": f".ai/tasks/{TASK}/approvals.json", "status": "modified"}
    ]
    evidence["checks"] = [dict(evidence["checks"][0], check_id=n) for n in CHECKS]
    evidence["verification_snapshot_sha256"] = verification_snapshot_sha256(evidence)
    api[EVIDENCE] = _contents(evidence)
    maint = [
        "maintenance_coverage",
        "whitespace",
        "maintenance_lint",
        "maintenance_format",
        "maintenance_mypy",
    ]
    ev_map = {
        n: hashlib.sha256(("synthetic/" + n).encode()).hexdigest()
        for n in ["redacted_receipt_sha256", "ci_sha256", "ci_snapshot", "gate_sha256"]
    }
    return {
        "repository": REPO,
        "github_repository_id": 73,
        "pr": 71,
        "task_id": TASK,
        "decision_unit_ids": evidence["decision_unit_ids"],
        "head_ref": BRANCH,
        "base": BASE,
        "subject": SUBJECT,
        "head": HEAD,
        "ordinary": {
            "workflow_path": ORDINARY,
            "workflow_id": 79,
            "event": "pull_request",
            "run_id": 83,
            "run_attempt": 2,
            "check_run_id": 101,
            "app_id": 15368,
            "conclusion": "failure",
            "merge_sha": MERGE,
            "merge_parents": [BASE, HEAD],
            "workflow_sha": MERGE,
            "base_workflow_blob": _git_contents(bef)["sha"],
            "head_workflow_blob": _git_contents(aft)["sha"],
            "executed_workflow_blob": _git_contents(aft)["sha"],
        },
        "replay": {
            "round": "R2",
            "attestation": {
                "mode": "ci",
                "verification_level": "V2",
                "phase": "pre_implementation_review",
                "conclusion": "passed",
                "attestation_head": HEAD,
                "attestation_governance_only": True,
            },
            "checks_passed": list(CHECKS),
            "existing_mutations_killed": 5,
            "new_mutation_actions": 0,
            "pytest_passed": 37,
            "pytest_skipped": 2,
            "core_coverage": {
                "lines-covered": 97,
                "lines-valid": 100,
                "branches-covered": 19,
                "branches-valid": 20,
            },
            "no_mapped_core_diff": True,
            "maintenance_exit_codes": dict.fromkeys(maint, 0),
            "gate": {
                "route": "REVIEW",
                "verification_level": "V2",
                "passed": True,
                "reason_codes": [],
                "exit_code": 0,
            },
        },
        "evidence": {
            "spec_sha256": evidence["spec_sha256"],
            "policy_sha256": evidence["policy_sha256"],
            "classification_input_sha256": evidence["classification_input_sha256"],
            "local_final_snapshot": evidence["verification_snapshot_sha256"],
            "mutation_evidence_sha256": MUTATION,
            **ev_map,
        },
    }


@pytest.fixture
def v2_fields(synthetic_fields: Json, monkeypatch: pytest.MonkeyPatch) -> Json:
    monkeypatch.setattr(
        verifier, "_BASE_WORKFLOW_BLOB", synthetic_fields["ordinary"]["base_workflow_blob"]
    )
    monkeypatch.setattr(
        verifier, "_MARKED_WORKFLOW_BLOB", synthetic_fields["ordinary"]["head_workflow_blob"]
    )
    return synthetic_fields


@pytest.fixture(params=[V2, V3], ids=["v2", "v3"])
def versioned_fields(request: Any, v2_fields: Json) -> tuple[str, Json]:
    if request.param == V3:
        del v2_fields["replay"]["round"]
    return request.param, v2_fields


def _stage(
    env: dict,
    api: dict,
    body: str,
    key: Path,
    *,
    protocol: str = V2,
    ns: str | None = None,
    domain: str | None = None,
) -> None:
    dig = hashlib.sha256(body.encode("utf-8")).digest()
    env["V2_APPROVAL_COMMITMENT"] = hashlib.sha256(
        (domain or protocol).encode("ascii") + b"\0" + dig
    ).hexdigest()
    raw_pub = base64.b64decode(env["RECEIPT_PUBLIC_KEY"].split()[1])
    fp = base64.b64encode(hashlib.sha256(raw_pub).digest()).decode("ascii").rstrip("=")
    stmt = {
        "protocol": protocol,
        "algorithm": "ssh-ed25519",
        "signer_fingerprint": f"SHA256:{fp}",
        "protected_workflow_ref": PROTECTED_REF,
        "protected_workflow_sha": env["TRUSTED_WORKFLOW_SHA"],
        "verifier_sha256": VERIFIER,
        "engine_sha256": ENGINE,
        "protected_run": 89,
        "protected_attempt": 3,
        "app_id": 91,
        "staging_check_id": 97,
        "final_check_name": "private-v2-receipt/verified",
        "fixed_fields_sha256": dig.hex(),
    }
    raw_stmt = json.dumps(stmt, separators=(",", ":"), sort_keys=True).encode("ascii")
    api[CHECK]["output"] = {"summary": _sign(key, raw_stmt, ns or protocol), "text": body}


def _doc(fields: Json) -> str:
    return json.dumps(fields, indent=2) + "\n"


def test_accepts_independent_sshsig_and_enforces_versioned_domains(
    env: dict, api: dict, versioned_fields: tuple[str, Json], keys: tuple[Path, Path]
) -> None:
    proto, fields = versioned_fields
    _stage(env, api, _doc(fields), keys[0], protocol=proto)
    verifier.verify(env, api.__getitem__)
    other = V3 if proto == V2 else V2
    for mismatch in ("commitment", "statement", "sshsig"):
        _stage(
            env,
            api,
            _doc(fields),
            keys[0],
            protocol=other if mismatch == "statement" else proto,
            ns=other if mismatch == "sshsig" else proto,
            domain=other if mismatch == "commitment" else proto,
        )
        _fail(
            env,
            api,
            "Fixed receipt fields differ" if mismatch == "commitment" else "signature rejected",
        )


def test_v2_v3_pins_auth_shape_semantics_and_bindings(
    env: dict,
    api: dict,
    evidence: Json,
    synthetic_fields: Json,
    keys: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert verifier._BASE_WORKFLOW_BLOB == "e8f71c6a189446b0ba8f5b61e22cbd8ea9b7c2d9"
    assert verifier._MARKED_WORKFLOW_BLOB == "5027a41d3fbc9b64e189b6d6c337636a4b5c4e37"
    _stage(env, api, _doc(synthetic_fields), keys[0])
    _fail(env, api, "Unreviewed ordinary workflow")

    monkeypatch.setattr(
        verifier, "_BASE_WORKFLOW_BLOB", synthetic_fields["ordinary"]["base_workflow_blob"]
    )
    monkeypatch.setattr(
        verifier, "_MARKED_WORKFLOW_BLOB", synthetic_fields["ordinary"]["head_workflow_blob"]
    )
    f = synthetic_fields

    for proto, rv in [(V2, MISSING), (V3, "R2")]:
        prev = f["replay"].get("round", MISSING)
        f["replay"].pop("round", None) if rv is MISSING else f["replay"].__setitem__("round", rv)
        _stage(env, api, _doc(f), keys[0], protocol=proto)
        _fail(env, api, "Fixed receipt fields differ")
        if prev is not MISSING:
            f["replay"]["round"] = prev

    saved_eng = env["ENGINE_SHA256"]
    for case in (
        "missing_pin",
        "wrong_pin",
        "changed_text",
        "changed_sig",
        "runtime",
        "key",
        "v1_ns",
    ):
        _stage(
            env,
            api,
            _doc(f),
            keys[1] if case == "key" else keys[0],
            ns=DOMAIN if case == "v1_ns" else V2,
        )
        if case == "missing_pin":
            del env["V2_APPROVAL_COMMITMENT"]
        elif case == "wrong_pin":
            env["V2_APPROVAL_COMMITMENT"] = "a" * 64
        elif case == "changed_text":
            api[CHECK]["output"]["text"] = _doc(dict(f, replay=dict(f["replay"], pytest_passed=38)))
        elif case == "changed_sig":
            ar = api[CHECK]["output"]["summary"].splitlines()
            raw = bytearray(base64.b64decode("".join(ar[1:-1])))
            raw[-1] ^= 1
            b64 = base64.encodebytes(raw).decode("ascii").rstrip()
            api[CHECK]["output"]["summary"] = "\n".join([ar[0], b64, ar[-1], ""])
        elif case == "runtime":
            env["ENGINE_SHA256"] = "d" * 64
        _fail(env, api)
        env["ENGINE_SHA256"] = saved_eng

    for raw in (
        _doc(dict(f, extra="x")),
        _doc(f).replace('"pr": 71', '"pr": 71, "pr": 71'),
        _doc(f).rstrip("\n"),
    ):
        _stage(env, api, raw, keys[0])
        _fail(env, api)

    for sec, fld, val in [
        ("ordinary", "conclusion", "success"),
        ("replay", "checks_passed", CHECKS[:-1]),
        ("attestation", "attestation_head", SUBJECT),
        ("gate", "exit_code", False),
        ("core_coverage", "lines-covered", 10),
        ("evidence", "ci_sha256", "z" * 64),
    ]:
        t = f if sec in f else f["replay"]
        old = t[sec][fld]
        t[sec][fld] = val
        _stage(env, api, _doc(f), keys[0])
        _fail(env, api)
        t[sec][fld] = old

    _stage(env, api, _doc(f), keys[0])
    for p, flds, val in [
        (JOBS, ("total_count",), 2),
        (RUN, ("referenced_workflows",), [{"path": "other.yml", "sha": BASE}]),
        (ORDINARY_CHECK, ("app", "id"), 92),
        (
            f"compare/{SUBJECT}...{HEAD}?per_page=1",
            ("files",),
            [{"filename": "src/aiflow/gate.py", "status": "modified"}],
        ),
    ]:
        old = _set_nested(api[p], flds, val)
        _fail(env, api)
        _set_nested(api[p], flds, old)

    evidence["checks"].append(dict(evidence["checks"][0], required=False))
    _stage_ev(api, evidence, keys[0])
    f["evidence"]["local_final_snapshot"] = evidence["verification_snapshot_sha256"]
    _stage(env, api, _doc(f), keys[0])
    _fail(env, api, "Duplicate final check ID")


def test_versioned_rechecks_and_new_main_rejection(
    env: dict, api: dict, evidence: Json, v2_fields: Json, keys: tuple[Path, Path]
) -> None:
    _stage(env, api, _doc(v2_fields), keys[0])
    obs = 0

    def read(p: str) -> Json:
        nonlocal obs
        if p == CHECK:
            obs += 1
            if obs == 2:
                api[p]["output"]["text"] += "\n"
        return api[p]

    with pytest.raises(ValueError):
        verifier.verify(env, read)
    assert obs == 2

    nb, nm, nrid = "6" * 40, "7" * 40, 84
    for n in ("TRUSTED_WORKFLOW_SHA", "GITHUB_SHA", "GITHUB_WORKFLOW_SHA"):
        env[n] = nb
    api[MAIN]["object"]["sha"] = api[PR]["base"]["sha"] = api[PROTECTED_RUN]["head_sha"] = nb
    env["ORDINARY_RUN_ID"] = str(nrid)
    api[f"actions/runs/{nrid}"] = {
        **api[RUN],
        "id": nrid,
        "check_suite_id": 104,
        "pull_requests": [{"number": 71, "base": {"sha": nb}, "head": {"sha": HEAD}}],
    }
    job = {
        **api[JOBS]["jobs"][0],
        "id": 102,
        "run_id": nrid,
        "steps": _attempt_steps(),
        "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/102",
    }
    job["steps"][1]["name"] = f"Replay request merge={nm} workflow={nm}"
    api[f"actions/runs/{nrid}/attempts/2/jobs?per_page=100"] = {"total_count": 1, "jobs": [job]}
    api["check-runs/102"] = {
        **api[ORDINARY_CHECK],
        "id": 102,
        "check_suite": {"id": 104},
        "details_url": f"https://github.com/{REPO}/actions/runs/{nrid}/job/102",
    }
    api[f"git/commits/{nm}"] = {"sha": nm, "parents": [{"sha": nb}, {"sha": HEAD}]}
    api[f"contents/{ORDINARY}?ref={nm}"] = api[f"contents/{ORDINARY}?ref={MERGE}"]
    for p in (ORDINARY, POLICY):
        api[f"contents/{p}?ref={nb}"] = api[f"contents/{p}?ref={BASE}"]
    api[f"compare/{nb}...{SUBJECT}?per_page=1"] = {
        **api[f"compare/{BASE}...{SUBJECT}?per_page=1"],
        "merge_base_commit": {"sha": nb},
    }
    _stage(env, api, _doc(v2_fields), keys[0])
    _fail(env, api, "Invalid public final evidence")
    evidence["base_commit"] = nb
    _stage_ev(api, evidence, keys[0])
    _fail(env, api, "Fixed receipt fields differ")
