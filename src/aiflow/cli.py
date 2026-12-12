"""Command-line interface for aiflow."""

from __future__ import annotations

import json
import sys
from argparse import ArgumentParser, Namespace, RawDescriptionHelpFormatter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO, cast

from aiflow import __version__
from aiflow.advisory_service import advise_task, format_advisory_text
from aiflow.approval import approve_task
from aiflow.ask_service import answer_task
from aiflow.classification_service import classify_task
from aiflow.codex_permissions import (
    apply_codex_activation,
    check_codex_config_file,
    render_codex_bundle,
    rollback_codex_activation,
)
from aiflow.contracts import SCHEMA_RELATIVE_DIRECTORY, schema_directory_context
from aiflow.errors import AiflowError
from aiflow.escalation import ESCALATION_REASON_CODES, escalate_task, record_resolution
from aiflow.facts_service import record_risk_facts
from aiflow.gate import evaluate_gate
from aiflow.git_context import resolve_repository_root
from aiflow.observation_adapter import (
    parse_observation_mode,
    run_observation_file,
    serialize_observation_result,
)
from aiflow.review_service import (
    build_review_context,
    list_review_records,
    record_review,
    resolve_review_finding,
    validate_review_context,
)
from aiflow.state import ALL_STATES
from aiflow.status_service import list_tasks, summarize_task
from aiflow.storage import atomic_write_json
from aiflow.task_service import (
    begin_task,
    close_task,
    evaluate_and_sync_verification_subject,
    freeze_task,
    recover_task,
    start_task,
)
from aiflow.verification_checks import validate_task_artifacts, validate_task_scope
from aiflow.verification_service import verify_task

DESCRIPTION = "Auditable AI code collaboration CLI"

_EPILOG = (
    "Command groups:\n"
    "  Lifecycle          : start, facts, classify, freeze, answer, begin, sync, "
    "verify, gate, close\n"
    "  Review & Governance: review, approve, escalate, resolve, observe\n"
    "  Read-Only Inspect  : list, status, advise, validate, scope\n"
    "  Cross-Repo Init    : init (install, upgrade, uninstall, inspect, preview, "
    "migration-plan, apply, render-python-policy)\n"
    "  Codex Prep         : codex (render, check, activate, rollback)\n\n"
    "Quick start:\n"
    "  python examples/showcase/run_demo.py\n"
    "  python -m aiflow init install --target <DIR> --with-agents --with-ci --dry-run"
)

_CHOICES: dict[str, list[str]] = {
    "stage": ["design", "implementation"],
    "fmt": ["text", "json"],
    "res": ["merged"],
    "atype": ["spec", "code", "action"],
    "auth": ["direct_human", "standing_delegation"],
    "route": ["ASK", "REVIEW", "BLOCK"],
    "erc": sorted(ESCALATION_REASON_CODES),
    "states": sorted(ALL_STATES),
}

_CMD_TABLE = """
start|create or recover an AI Flow task|--objective|--allow:+:=[]|--forbid-action:+:=[]|\
--allow-detached:*|--recover:m=TASK-ID
facts|record explicit risk facts before classification|task_id|--decision-unit:!|--input:!:p|\
--actor:!|--dry-run:*
classify|classify a task using the active Policy|task_id|--actor:!
freeze|validate and freeze a task specification|task_id|--actor:!
answer|record an ASK selection and freeze its spec|task_id|--options-file:!:p|--select:!|\
--actor:!|--reason:!
begin|begin implementation or retry|task_id|--actor:!|--reason
sync|synchronize an explicitly scoped task subject|task_id|--actor:!
verify|run controlled verification|task_id|--actor|--reason|--ci:*|--ci-run-dir:p|--output:p|\
--node-materials:m=SHA256:h=bound Node material selector|\
--installed-mutations:m=IMUT-ID:h=completed local Node V2 mutation run
approve|record a version-bound approval|task_id|--type:!:c=atype|--actor:!|--reason:!|\
--action-file:p|--authorization-mode:c=auth:h=explicit authorization mode \
(direct_human or standing_delegation)
gate|evaluate the read-only merge gate|task_id|--evidence:p|--format:c=fmt:=text
close|record an externally completed merge|task_id|--result:!:c=res|--merge-commit:!|--actor:!
escalate|raise a task's governance route|task_id|--to:!:c=route|--reason-code:!:c=erc|\
--impact:!|--next-step:!|--actor:!|--existing-work:=preserve_and_reassess
resolve|record evidence for an escalation condition|task_id|--condition:!|--evidence-ref:!:^+|\
--reason:!|--actor:!|--authorize-downgrade:*
list|list governed tasks without mutating files|--format:c=fmt:=text
status|show a read-only task summary|task_id|--format:c=fmt:=text
advise|show a read-only non-scoring advisory report|task_id|--format:c=fmt:=text
validate|validate governed task artifacts|task_id
scope|validate the final task Git scope|task_id
""".strip()

_REVIEW_TABLE = """
context|build a deterministic minimal review context|task_id|--stage:!:c=stage|--output:p|\
--sdk-review-enable-once:*:h=explicitly request one supplemental SDK document review once|\
--sdk-review-document:+|--sdk-review-reference-document:+|--sdk-review-question|\
--sdk-review-output:p|--sdk-review-global-instructions-sha256
record|persist an immutable structured review|task_id|--input:!:p|--actor:!
resolve|append a finding-resolution revision|task_id|--review:!|--finding:!|--reason:!|--actor:!
show|show latest structured reviews|task_id|--stage:c=stage|--format:c=fmt:=text
""".strip()

_INIT_TABLE = """
inspect|inspect repo layout and existing .ai/ state|--target:!:p
preview|render a read-only initialization preview plan|--target:!:p|--bundle-root:p|\
--policy-candidate-root:p|--profile:=native-python-v1
migration-plan|plan migration from unmanaged .ai/ files|--target:!:p|--bundle-root:p|\
--policy-candidate-root:p|--profile:=native-python-v1
apply|apply a reviewed preview and policy-review pair|--target:!:p|--bundle-root:p|\
--policy-candidate-root:p|--preview:!:p|--policy-review:!:p
render-python-policy|render portable Python coverage/CI policy files|--output-dir:!:p|\
--cov-target:!|--source:!:^+|--bundle-root:p
install|one-step install of .ai/, AGENTS, CI (recommended)|\
--target:!:p|--bundle-root:p|--policy-candidate-root:p|--cov-target|--source:+|--dry-run:*|\
--profile:=native-python-v1|--reviewer:=self-install|--with-agents:*|--with-ci:*
upgrade|non-destructively upgrade .ai/ files (recommended)|--target:!:p|\
--bundle-root:p|--policy-candidate-root:p|--cov-target|--source:+|--dry-run:*|\
--profile|--reviewer:=self-upgrade|--force:*
uninstall|cleanly remove managed aiflow setup (recommended)|--target:!:p|--dry-run:*|\
--force:*
""".strip()

_CODEX_TABLE = """
render|render offline Codex permission profiles and execpolicy rules|--output-dir:p|\
--profile:=aiflow-workspace|--dry-run:*|--format:c=fmt:=json
check|check a Codex config.toml for conflicts without activating|--config:!:p|\
--user-config:p:h=also check for mixed sandbox settings across user and project layers|\
--format:c=fmt:=json
activate|plan or apply repo-local Codex permission activation|--profile:=aiflow-workspace|\
--target-dir:p|--apply:*|--format:c=fmt:=json
rollback|plan or apply atomic rollback of repo-local Codex activation|--target-dir:p|\
--apply:*|--format:c=fmt:=json
""".strip()


def _jdump(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=True, sort_keys=True)


def _write_line(text: str, *, stream: TextIO | None = None) -> None:
    """Write a line, backslash-escaping characters the target encoding cannot represent."""
    t = sys.stdout if stream is None else stream
    enc = getattr(t, "encoding", None)
    if isinstance(enc, str) and enc:
        try:
            text.encode(enc)
        except UnicodeEncodeError:
            text = text.encode(enc, errors="backslashreplace").decode(enc)
    print(text, file=t)


def _add_specs(target: Any, specs: Sequence[str]) -> None:
    for spec in specs:
        flag, *parts = spec.split(":")
        kw: dict[str, Any] = {}
        for p in parts:
            if p == "!":
                kw["required"] = True
            elif p == "p":
                kw["type"] = Path
            elif p in {"+", "^+"}:
                kw["action"] = "append"
            elif p == "*":
                kw["action"] = "store_true"
            elif p.startswith("="):
                kw["default"] = [] if p[1:] == "[]" else p[1:]
            elif p.startswith("c="):
                kw["choices"] = _CHOICES[p[2:]]
            elif p.startswith("n="):
                kw["nargs"] = p[2:]
            elif p[:2] in {"m=", "d=", "h="}:
                kw[{"m": "metavar", "d": "dest", "h": "help"}[p[0]]] = p[2:]
        target.add_argument(flag, **kw)


def _cmd(sp: Any, name: str, hlp: str | None, specs: Sequence[str], **extra: Any) -> ArgumentParser:
    if hlp is not None:
        extra["help"] = hlp
    p = cast(ArgumentParser, sp.add_parser(name, **extra))
    _add_specs(p, specs)
    return p


def build_parser() -> ArgumentParser:
    """Build the stage-one command parser."""
    parser = ArgumentParser(
        prog="aiflow",
        description=DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")
    cmds = {
        name: _cmd(sub, name, hlp, args)
        for row in _CMD_TABLE.splitlines()
        for name, hlp, *args in (row.split("|"),)
    }
    rev = _cmd(sub, "review", "manage structured staged reviews", ()).add_subparsers(
        dest="review_command", required=True
    )
    for row in _REVIEW_TABLE.splitlines():
        name, hlp, *args = row.split("|")
        _cmd(rev, name, hlp, args)
    _add_specs(
        cmds["list"].add_mutually_exclusive_group(),
        (
            "--all:*:d=include_merged:h=include MERGED tasks in the output",
            "--state:+:d=states:=[]:c=states:h=filter to explicit task states",
        ),
    )
    obs_h = "required; apply writes task audit, dry-run and ci are read-only"
    _cmd(
        sub,
        "observe",
        "apply or read-only evaluate one immutable observation",
        (
            "task_id:n=?:m=TASK-ID:h=required explicit task ID",
            "--input:p:m=FILE:h=required local UTF-8 observation JSON file",
            f"--mode:m={{apply,dry-run,ci}}:h={obs_h}",
            "--actor:m=ACTOR:h=required for apply; forbidden for dry-run and ci",
        ),
        usage="aiflow observe TASK-ID --input FILE --mode {apply,dry-run,ci} [--actor ACTOR]",
    )
    _add_specs(
        cmds["verify"].add_mutually_exclusive_group(),
        ("--check:+:=[]", "--finalize:*", "--abandon:*"),
    )
    init = _cmd(sub, "init", "preview or apply reviewed repository resources", ()).add_subparsers(
        dest="init_command", required=True
    )
    init_cmds = {
        name: _cmd(init, name, hlp, args)
        for row in _INIT_TABLE.splitlines()
        for name, hlp, *args in (row.split("|"),)
    }
    _add_specs(
        init_cmds["uninstall"].add_mutually_exclusive_group(),
        ("--keep-history:*", "--purge-history:*"),
    )
    codex = _cmd(
        sub, "codex", "prepare offline Codex permission profiles and checks", ()
    ).add_subparsers(dest="codex_command", required=True)
    for row in _CODEX_TABLE.splitlines():
        name, hlp, *args = row.split("|")
        _cmd(codex, name, hlp, args)
    return parser


def _kw(args: Namespace, spec: str) -> dict[str, Any]:
    return {s.split("=")[0]: getattr(args, s.split("=")[-1]) for s in spec.split()}


def _dispatch_initialization(args: Namespace) -> int:
    from aiflow import initialization as init
    from aiflow import initialization_manage as init_m
    from aiflow.initialization_git import resolve_initialization_root

    n = args.init_command
    pre_kw = "profile bundle_root policy_directory=policy_candidate_root"
    inst_kw = f"{pre_kw} cov_target sources=source reviewer dry_run"
    if n == "apply":
        root = resolve_initialization_root(args.target)
        _need(
            not any(p.resolve().is_relative_to(root) for p in (args.preview, args.policy_review)),
            "Initialization inputs must be outside target worktree",
            "INITIALIZATION_INPUT_LOCATION_INVALID",
        )
        fn: Callable[..., Any] = init.apply_initialization
        pos: tuple[Any, ...] = (
            args.target,
            init.read_initialization_json(args.preview),
            init.read_initialization_json(args.policy_review),
        )
        ks = "bundle_root policy_directory=policy_candidate_root"
    elif n == "render-python-policy":
        fn, pos, ks = (
            init.render_python_policy,
            (args.output_dir,),
            "cov_target sources=source bundle_root",
        )
    else:
        ops: dict[str, tuple[Callable[..., Any], str]] = {
            "inspect": (init.inspect_initialization, ""),
            "install": (init_m.install_initialization, f"{inst_kw} with_agents with_ci"),
            "upgrade": (init_m.upgrade_initialization, f"{inst_kw} force"),
            "uninstall": (
                init_m.uninstall_initialization,
                "keep_history purge_history force dry_run",
            ),
            "preview": (init.preview_initialization, pre_kw),
            "migration-plan": (init.plan_initialization_migration, pre_kw),
        }
        fn, ks = ops[n]
        pos = (args.target,)
    _write_line(json.dumps(fn(*pos, **_kw(args, ks)), sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse repository-free entry points, then dispatch within one repository scope."""
    raw = list(sys.argv[1:] if argv is None else argv)
    args: Namespace | None = None
    try:
        args = build_parser().parse_args(raw)
        if args.command is None:
            return 0
        if args.command == "init":
            return _dispatch_initialization(args)
        root = resolve_repository_root(Path.cwd())
        from aiflow.initialization import require_initialization_ready

        require_initialization_ready(root)
        with schema_directory_context(root / SCHEMA_RELATIVE_DIRECTORY):
            return _dispatch(args, root)
    except AiflowError as err:
        msg = (
            json.dumps({"code": err.code, "message": err.message})
            if args is not None and getattr(args, "format", None) == "json"
            else err.message
        )
        _write_line(msg, stream=sys.stderr)
        return 1


def _need(cond: bool, msg: str, code: str) -> None:
    if not cond:
        raise AiflowError(msg, code=code)


def _require_sdk_context_ready(root: Path, task_id: str, ctx: Mapping[str, Any]) -> None:
    validate_review_context(ctx)
    s = summarize_task(root, task_id)
    bad = (
        s.current_state != "WAITING_FOR_FINAL_REVIEW"
        or s.classification != "fresh"
        or s.evidence != "passed"
        or ctx.get("review_stage") != "implementation"
        or any(
            ctx.get(k) != getattr(s, k)
            for k in ("task_id", "repository_id", "base_commit", "subject_commit")
        )
        or build_review_context(root, task_id, "implementation") != ctx
    )
    _need(
        not bad,
        "Supplemental SDK review requires current implementation context and evidence",
        "SDK_REVIEW_CONTEXT_NOT_READY",
    )


def _run_sdk_context_supplement(args: Namespace, root: Path, ctx: Mapping[str, Any]) -> int:
    _require_sdk_context_ready(root, args.task_id, ctx)
    changed = set(ctx["content"]["diff_summary"]["changed_paths"])
    _need(
        all(p.startswith("docs/") for p in args.sdk_review_document)
        and set(args.sdk_review_document) <= changed,
        "Supplemental SDK documents must be changed paths in context",
        "SDK_REVIEW_DOCUMENT_NOT_CHANGED",
    )
    try:
        # The ordinary context path does not even import the optional runner module.
        from aiflow.sdk_review import execute_review, prepare_request

        req = prepare_request(
            root,
            ctx["subject_commit"],
            ctx["base_commit"],
            args.sdk_review_document,
            args.sdk_review_reference_document,
            args.sdk_review_question,
        )
        _require_sdk_context_ready(root, args.task_id, ctx)
        binding = {
            "node": "review_context_implementation",
            "task_id": args.task_id,
            "context_sha256": ctx["context_sha256"],
        }
        rcpt = execute_review(
            root,
            req,
            args.sdk_review_output,
            global_instructions_sha256=args.sdk_review_global_instructions_sha256,
            trigger_binding=binding,
        )
    except AiflowError:
        raise
    except (Exception, KeyboardInterrupt) as error:
        raise AiflowError(
            "Supplemental SDK review is unavailable; no automatic retry",
            code="SDK_REVIEW_UNAVAILABLE",
        ) from error
    st = rcpt.get("status", "unknown")
    _write_line(f"Supplemental SDK review: {st}", stream=sys.stderr)
    return 0 if st == "completed" else 1


def _dispatch_review(args: Namespace, root: Path) -> int:
    sub = args.review_command
    if sub == "context":
        sdk_opts = (
            args.sdk_review_document,
            args.sdk_review_reference_document,
            args.sdk_review_question,
            args.sdk_review_output,
            args.sdk_review_global_instructions_sha256,
        )
        _need(
            args.sdk_review_enable_once or not any(v is not None for v in sdk_opts),
            "Supplemental SDK options require --sdk-review-enable-once",
            "SDK_REVIEW_NOT_ENABLED",
        )
        if args.sdk_review_enable_once:
            _need(
                args.stage == "implementation",
                "Supplemental SDK review requires an implementation context",
                "SDK_REVIEW_STAGE_INVALID",
            )
            ok_in = bool(
                args.sdk_review_document
                and args.sdk_review_reference_document
                and args.sdk_review_question
                and args.sdk_review_question.strip()
                and args.sdk_review_output is not None
            )
            _need(
                ok_in,
                "Supplemental SDK documents, references, question and output are required",
                "SDK_REVIEW_INPUT_REQUIRED",
            )
        ctx = build_review_context(root, args.task_id, args.stage)
        if args.output is not None:
            atomic_write_json(args.output, ctx)
            _write_line(str(args.output.resolve()))
        else:
            _write_line(_jdump(ctx))
        return _run_sdk_context_supplement(args, root, ctx) if args.sdk_review_enable_once else 0
    if sub in {"record", "resolve"}:
        res = (
            record_review(root, args.task_id, input_path=args.input, actor=args.actor)
            if sub == "record"
            else resolve_review_finding(
                root, args.task_id, **_kw(args, "review_id=review finding_id=finding reason actor")
            )
        )
        _write_line(f"{args.task_id} {res.record['review_id']} r{int(res.record['revision']):04d}")
        return 0
    reviews = list_review_records(root, args.task_id, stage=args.stage)
    if args.format == "json":
        _write_line(_jdump({"task_id": args.task_id, "reviews": list(reviews)}))
    else:
        for r in reviews:
            _write_line(
                f"{r['review_id']} r{int(r['revision']):04d} {r['review_stage']} {r['outcome']}"
            )
    return 0


def _dispatch_codex(args: Namespace, root: Path) -> int:
    if args.codex_command == "render":
        res = render_codex_bundle(
            root,
            default_profile=args.profile,
            dry_run=args.dry_run,
            output_dir=args.output_dir,
        )
        if args.format == "json":
            _write_line(_jdump(res))
        else:
            _write_line(
                f"codex render {res['activation_status']} profile={res['default_profile']} "
                f"dry_run={res['dry_run']}"
            )
        return 0
    if args.codex_command == "activate":
        res = apply_codex_activation(
            root,
            default_profile=args.profile,
            target_dir=args.target_dir,
            dry_run=not args.apply,
        )
        if args.format == "json":
            _write_line(_jdump(res))
        else:
            _write_line(
                f"codex activate {res['activation_status']} profile={res['default_profile']} "
                f"changed={res['changed']} dry_run={res['dry_run']}"
            )
            for diff_text in res["unified_diff"].values():
                if diff_text:
                    _write_line(diff_text.rstrip("\n"))
        return 0
    if args.codex_command == "rollback":
        res = rollback_codex_activation(
            root,
            target_dir=args.target_dir,
            dry_run=not args.apply,
        )
        if args.format == "json":
            _write_line(_jdump(res))
        else:
            _write_line(
                f"codex rollback {res['activation_status']} changed={res['changed']} "
                f"dry_run={res['dry_run']}"
            )
        return 0
    chk = check_codex_config_file(args.config, user_config=args.user_config)
    if args.format == "json":
        _write_line(_jdump(chk))
    else:
        status = "PASS" if chk["passed"] else f"FAIL ({len(chk['findings'])} findings)"
        _write_line(f"codex check {status}")
        for item in chk["findings"]:
            _write_line(f"- [{item['severity']}] {item['code']}: {item['message']}")
    return 0 if chk["passed"] else 2


_STATE_CMDS: dict[str, tuple[Callable[[], Callable[..., Any]], str]] = {
    "approve": (
        lambda: approve_task,
        "approval_type=type actor reason action_file authorization_mode",
    ),
    "begin": (lambda: begin_task, "actor reason"),
    "close": (lambda: close_task, "result merge_commit actor"),
    "freeze": (lambda: freeze_task, "actor"),
    "answer": (lambda: answer_task, "options_file selected_option_id=select actor reason"),
    "escalate": (
        lambda: escalate_task,
        "target_route=to reason_code impact next_step actor "
        "existing_work_disposition=existing_work",
    ),
    "resolve": (
        lambda: record_resolution,
        "condition evidence_refs=evidence_ref actor reason authorize_downgrade",
    ),
}


def _dispatch(args: Namespace, root: Path) -> int:
    """Pass the root to services while explicit file arguments retain invocation cwd."""
    cmd = args.command
    if cmd == "start":
        if args.recover is not None:
            _need(
                args.objective is None and not args.allow and not args.forbid_action,
                "Recovery cannot combine with creation arguments",
                "START_INPUT_INVALID",
            )
            sres = recover_task(root, args.recover)
        else:
            sk = "objective allowed_scope=allow forbidden_actions=forbid_action allow_detached"
            sres = start_task(root, **_kw(args, sk))
        _write_line(sres.task_id)
        _write_line(str(sres.task_directory.resolve()))
    elif cmd == "facts":
        fk = "decision_unit_id=decision_unit input_path=input actor dry_run"
        _write_line(_jdump(record_risk_facts(root, args.task_id, **_kw(args, fk))))
    elif cmd in _STATE_CMDS:
        get_fn, specs = _STATE_CMDS[cmd]
        st = get_fn()(root, args.task_id, **_kw(args, specs)).task["current_state"]
        _write_line(f"{args.task_id} {st}")
        if cmd == "answer":
            _write_line("ASK option structure was validated; semantic exclusivity was not proven.")
    elif cmd == "classify":
        route = classify_task(root, args.task_id, actor=args.actor)["effective_route"]
        _write_line(f"{args.task_id} {route}")
    elif cmd == "review":
        return _dispatch_review(args, root)
    elif cmd == "codex":
        return _dispatch_codex(args, root)
    elif cmd in {"status", "list", "gate"}:
        obj: Any = (
            summarize_task(root, args.task_id)
            if cmd == "status"
            else (
                list_tasks(root, states=args.states, include_merged=args.include_merged)
                if cmd == "list"
                else evaluate_gate(root, args.task_id, evidence_path=args.evidence)
            )
        )
        _write_line(obj.to_json() if args.format == "json" else obj.to_text())
        return 0 if cmd != "gate" or obj.passed else 2
    elif cmd == "advise":
        rep = advise_task(root, args.task_id)
        _write_line(_jdump(rep) if args.format == "json" else format_advisory_text(rep))
    elif cmd == "observe":
        _need(
            args.task_id is not None and args.input is not None and args.mode is not None,
            "Observation task, input and mode are required",
            "OBSERVATION_ADAPTER_INVALID",
        )
        obs = run_observation_file(
            root, args.task_id, args.input, mode=parse_observation_mode(args.mode), actor=args.actor
        )
        obs_out = json.dumps(
            serialize_observation_result(obs),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        print(obs_out)
        return 0 if obs.decision.execution_allowed else 2
    elif cmd == "verify":
        ex = (
            {"node_installed_mutation_run": args.installed_mutations}
            if args.installed_mutations
            else {}
        )
        vk = (
            "actor check_ids=check ci ci_run_dir output finalize abandon reason "
            "node_materials_sha256=node_materials"
        )
        vr = verify_task(root, args.task_id, **_kw(args, vk), **ex)
        _write_line(f"{vr.task_id} {vr.state or 'CI'} {vr.conclusion}")
    elif cmd in {"validate", "scope", "sync"}:
        if cmd == "validate":
            validate_task_artifacts(root, args.task_id)
            out = "valid"
        elif cmd == "scope":
            validate_task_scope(root, args.task_id)
            out = "scope-valid"
        else:
            out = evaluate_and_sync_verification_subject(
                root, args.task_id, mode="final", actor=args.actor
            ).subject_commit
        _write_line(f"{args.task_id} {out}")
    return 0
