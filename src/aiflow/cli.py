"""Command-line interface for aiflow."""

from __future__ import annotations

import json
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO, cast

from aiflow import __version__
from aiflow.advisory_service import advise_task, format_advisory_text
from aiflow.approval import approve_task
from aiflow.ask_service import answer_task
from aiflow.classification_service import classify_task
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
start|create or recover an AI Flow task|--objective|--allow:+:=[]|--forbid-action:+:=[]\
|--allow-detached:*|--recover:m=TASK-ID
facts|record explicit risk facts before classification|task_id|--decision-unit:!|--input:!:p\
|--actor:!|--dry-run:*
begin|begin implementation or retry|task_id|--actor:!|--reason
close|record an externally completed merge|task_id|--result:!:c=res|--merge-commit:!\
|--actor:!
classify|classify a task using the active Policy|task_id|--actor:!
freeze|validate and freeze a task specification|task_id|--actor:!
sync|synchronize an explicitly scoped task subject|task_id|--actor:!
answer|record an ASK selection and freeze its spec|task_id|--options-file:!:p|--select:!\
|--actor:!|--reason:!
approve|record a version-bound approval|task_id|--type:!:c=atype|--actor:!|--reason:!\
|--action-file:p|--authorization-mode:c=auth:h=explicit authorization mode \
(direct_human or standing_delegation)
escalate|raise a task's governance route|task_id|--to:!:c=route|--reason-code:!:c=erc\
|--impact:!|--next-step:!|--actor:!|--existing-work:=preserve_and_reassess
resolve|record evidence for an escalation condition|task_id|--condition:!\
|--evidence-ref:!:^+|--reason:!|--actor:!|--authorize-downgrade:*
status|show a read-only task summary|task_id|--format:c=fmt:=text
advise|show a read-only non-scoring advisory report|task_id|--format:c=fmt:=text
gate|evaluate the read-only merge gate|task_id|--evidence:p|--format:c=fmt:=text
validate|validate governed task artifacts|task_id
scope|validate the final task Git scope|task_id
""".strip()

_REVIEW_TABLE = """
context|build a deterministic minimal review context|task_id|--stage:!:c=stage|--output:p\
|--sdk-review-enable-once:*:h=explicitly request one supplemental SDK document review once\
|--sdk-review-document:+|--sdk-review-reference-document:+|--sdk-review-question\
|--sdk-review-output:p|--sdk-review-global-instructions-sha256
record|persist an immutable structured review|task_id|--input:!:p|--actor:!
resolve|append a finding-resolution revision|task_id|--review:!|--finding:!\
|--reason:!|--actor:!
show|show latest structured reviews|task_id|--stage:c=stage|--format:c=fmt:=text
""".strip()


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
                kmap = {"m": "metavar", "d": "dest", "h": "help"}
                kw[kmap[p[0]]] = p[2:]
        target.add_argument(flag, **kw)


def _cmd(sp: Any, name: str, hlp: str | None, specs: Sequence[str], **extra: Any) -> ArgumentParser:
    if hlp is not None:
        extra["help"] = hlp
    p = cast(ArgumentParser, sp.add_parser(name, **extra))
    _add_specs(p, specs)
    return p


def build_parser() -> ArgumentParser:
    """Build the stage-one command parser."""
    parser = ArgumentParser(prog="aiflow", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")
    for row in _CMD_TABLE.splitlines():
        name, hlp, *args = row.split("|")
        _cmd(sub, name, hlp, args)
    rev = _cmd(sub, "review", "manage structured staged reviews", ()).add_subparsers(
        dest="review_command", required=True
    )
    for row in _REVIEW_TABLE.splitlines():
        name, hlp, *args = row.split("|")
        _cmd(rev, name, hlp, args)
    lp = _cmd(sub, "list", "list governed tasks without mutating files", ())
    _add_specs(
        lp.add_mutually_exclusive_group(),
        (
            "--all:*:d=include_merged:h=include MERGED tasks in the output",
            "--state:+:d=states:=[]::c=states:h=filter to explicit task states".replace("::", ":"),
        ),
    )
    lp.add_argument("--format", choices=_CHOICES["fmt"], default="text")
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
    vp = _cmd(
        sub,
        "verify",
        "run controlled verification",
        (
            "task_id",
            "--actor",
            "--reason",
            "--ci:*",
            "--ci-run-dir:p",
            "--output:p",
            "--node-materials:m=SHA256:h=bound Node material selector",
            "--installed-mutations:m=IMUT-ID:h=completed local Node V2 mutation run",
        ),
    )
    _add_specs(vp.add_mutually_exclusive_group(), ("--check:+:=[]", "--finalize:*", "--abandon:*"))
    init = _cmd(sub, "init", "preview or apply reviewed repository resources", ()).add_subparsers(
        dest="init_command", required=True
    )
    for name in ("preview", "apply", "inspect", "migration-plan"):
        sp = ["--target:!:p"] + (
            [] if name == "inspect" else ["--bundle-root:p", "--policy-candidate-root:p"]
        )
        sp += ["--profile:=native-python-v1"] if name in {"preview", "migration-plan"} else []
        sp += ["--preview:!:p", "--policy-review:!:p"] if name == "apply" else []
        _cmd(init, name, None, sp)
    _cmd(
        init,
        "render-python-policy",
        None,
        ("--output-dir:!:p", "--cov-target:!", "--source:!:^+", "--bundle-root:p"),
    )
    for name, prof, rev_d, tail in (
        ("install", "native-python-v1", "self-install", ("--with-agents:*", "--with-ci:*")),
        ("upgrade", None, "self-upgrade", ("--force:*",)),
    ):
        ex = (f"--profile:={prof}",) if prof else ("--profile",)
        sp_i = (
            "--target:!:p",
            *ex,
            "--bundle-root:p",
            "--policy-candidate-root:p",
            "--cov-target",
            "--source:+",
            f"--reviewer:={rev_d}",
            "--dry-run:*",
            *tail,
        )
        _cmd(init, name, None, sp_i)
    up = _cmd(init, "uninstall", None, ("--target:!:p", "--dry-run:*", "--force:*"))
    _add_specs(up.add_mutually_exclusive_group(), ("--keep-history:*", "--purge-history:*"))
    return parser


def _dispatch_initialization(args: Namespace) -> int:
    from aiflow import initialization as init
    from aiflow import initialization_manage as init_m
    from aiflow.initialization_git import resolve_initialization_root

    n = args.init_command
    if n == "inspect":
        res: Any = init.inspect_initialization(args.target)
    elif n == "render-python-policy":
        res = init.render_python_policy(
            args.output_dir,
            cov_target=args.cov_target,
            sources=args.source,
            bundle_root=args.bundle_root,
        )
    elif n in {"install", "upgrade"}:
        fn = init_m.install_initialization if n == "install" else init_m.upgrade_initialization
        ex = (
            {"with_agents": args.with_agents, "with_ci": args.with_ci}
            if n == "install"
            else {"force": args.force}
        )
        res = fn(
            args.target,
            profile=args.profile,
            bundle_root=args.bundle_root,
            policy_directory=args.policy_candidate_root,
            cov_target=args.cov_target,
            sources=args.source,
            reviewer=args.reviewer,
            dry_run=args.dry_run,
            **ex,
        )
    elif n == "uninstall":
        res = init_m.uninstall_initialization(
            args.target,
            keep_history=args.keep_history,
            purge_history=args.purge_history,
            force=args.force,
            dry_run=args.dry_run,
        )
    elif n == "apply":
        root = resolve_initialization_root(args.target)
        if any(p.resolve().is_relative_to(root) for p in (args.preview, args.policy_review)):
            raise AiflowError(
                "Initialization inputs must be outside target worktree",
                code="INITIALIZATION_INPUT_LOCATION_INVALID",
            )
        res = init.apply_initialization(
            args.target,
            init.read_initialization_json(args.preview),
            init.read_initialization_json(args.policy_review),
            bundle_root=args.bundle_root,
            policy_directory=args.policy_candidate_root,
        )
    else:
        pfn = init.preview_initialization if n == "preview" else init.plan_initialization_migration
        res = pfn(
            args.target,
            profile=args.profile,
            bundle_root=args.bundle_root,
            policy_directory=args.policy_candidate_root,
        )
    _write_line(json.dumps(res, sort_keys=True))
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
    if bad:
        raise AiflowError(
            "Supplemental SDK review requires current implementation context and evidence",
            code="SDK_REVIEW_CONTEXT_NOT_READY",
        )


def _run_sdk_context_supplement(args: Namespace, root: Path, ctx: Mapping[str, Any]) -> int:
    _require_sdk_context_ready(root, args.task_id, ctx)
    changed = set(ctx["content"]["diff_summary"]["changed_paths"])
    if (
        not all(p.startswith("docs/") for p in args.sdk_review_document)
        or not set(args.sdk_review_document) <= changed
    ):
        raise AiflowError(
            "Supplemental SDK documents must be changed paths in context",
            code="SDK_REVIEW_DOCUMENT_NOT_CHANGED",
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
        if not args.sdk_review_enable_once and any(v is not None for v in sdk_opts):
            raise AiflowError(
                "Supplemental SDK options require --sdk-review-enable-once",
                code="SDK_REVIEW_NOT_ENABLED",
            )
        if args.sdk_review_enable_once:
            if args.stage != "implementation":
                raise AiflowError(
                    "Supplemental SDK review requires an implementation context",
                    code="SDK_REVIEW_STAGE_INVALID",
                )
            missing = (
                not args.sdk_review_document
                or not args.sdk_review_reference_document
                or not args.sdk_review_question
                or not args.sdk_review_question.strip()
                or args.sdk_review_output is None
            )
            if missing:
                raise AiflowError(
                    "Supplemental SDK documents, references, question and output are required",
                    code="SDK_REVIEW_INPUT_REQUIRED",
                )
        ctx = build_review_context(root, args.task_id, args.stage)
        if args.output is not None:
            atomic_write_json(args.output, ctx)
            _write_line(str(args.output.resolve()))
        else:
            _write_line(json.dumps(ctx, ensure_ascii=True, sort_keys=True))
        return _run_sdk_context_supplement(args, root, ctx) if args.sdk_review_enable_once else 0
    if sub in {"record", "resolve"}:
        res = (
            record_review(root, args.task_id, input_path=args.input, actor=args.actor)
            if sub == "record"
            else resolve_review_finding(
                root,
                args.task_id,
                review_id=args.review,
                finding_id=args.finding,
                reason=args.reason,
                actor=args.actor,
            )
        )
        _write_line(f"{args.task_id} {res.record['review_id']} r{int(res.record['revision']):04d}")
        return 0
    reviews = list_review_records(root, args.task_id, stage=args.stage)
    if args.format == "json":
        _write_line(
            json.dumps(
                {"task_id": args.task_id, "reviews": list(reviews)},
                ensure_ascii=True,
                sort_keys=True,
            )
        )
    else:
        for r in reviews:
            _write_line(
                f"{r['review_id']} r{int(r['revision']):04d} {r['review_stage']} {r['outcome']}"
            )
    return 0


def _dispatch(args: Namespace, root: Path) -> int:
    """Pass the root to services while explicit file arguments retain invocation cwd."""
    cmd = args.command
    if cmd == "start":
        if args.recover is not None:
            if args.objective is not None or args.allow or args.forbid_action:
                raise AiflowError(
                    "Recovery cannot combine with creation arguments", code="START_INPUT_INVALID"
                )
            sres = recover_task(root, args.recover)
        else:
            sres = start_task(
                root,
                objective=args.objective,
                allowed_scope=args.allow,
                forbidden_actions=args.forbid_action,
                allow_detached=args.allow_detached,
            )
        _write_line(sres.task_id)
        _write_line(str(sres.task_directory.resolve()))
        return 0
    if cmd == "facts":
        f = record_risk_facts(
            root,
            args.task_id,
            decision_unit_id=args.decision_unit,
            input_path=args.input,
            actor=args.actor,
            dry_run=args.dry_run,
        )
        _write_line(json.dumps(f, ensure_ascii=True, sort_keys=True))
        return 0
    transitions: dict[str, Callable[[], Any]] = {
        "approve": lambda: approve_task(
            root,
            args.task_id,
            approval_type=args.type,
            actor=args.actor,
            reason=args.reason,
            action_file=args.action_file,
            authorization_mode=args.authorization_mode,
        ),
        "begin": lambda: begin_task(root, args.task_id, actor=args.actor, reason=args.reason),
        "close": lambda: close_task(
            root, args.task_id, result=args.result, merge_commit=args.merge_commit, actor=args.actor
        ),
        "freeze": lambda: freeze_task(root, args.task_id, actor=args.actor),
        "answer": lambda: answer_task(
            root,
            args.task_id,
            options_file=args.options_file,
            selected_option_id=args.select,
            actor=args.actor,
            reason=args.reason,
        ),
        "escalate": lambda: escalate_task(
            root,
            args.task_id,
            target_route=args.to,
            reason_code=args.reason_code,
            impact=args.impact,
            next_step=args.next_step,
            actor=args.actor,
            existing_work_disposition=args.existing_work,
        ),
        "resolve": lambda: record_resolution(
            root,
            args.task_id,
            condition=args.condition,
            evidence_refs=args.evidence_ref,
            actor=args.actor,
            reason=args.reason,
            authorize_downgrade=args.authorize_downgrade,
        ),
    }
    if cmd in transitions:
        _write_line(f"{args.task_id} {transitions[cmd]().task['current_state']}")
        if cmd == "answer":
            _write_line("ASK option structure was validated; semantic exclusivity was not proven.")
        return 0
    if cmd == "classify":
        r = classify_task(root, args.task_id, actor=args.actor)["effective_route"]
        _write_line(f"{args.task_id} {r}")
        return 0
    if cmd == "review":
        return _dispatch_review(args, root)
    if cmd in {"status", "list", "gate"}:
        obj: Any = (
            summarize_task(root, args.task_id)
            if cmd == "status"
            else list_tasks(root, states=args.states, include_merged=args.include_merged)
            if cmd == "list"
            else evaluate_gate(root, args.task_id, evidence_path=args.evidence)
        )
        _write_line(obj.to_json() if args.format == "json" else obj.to_text())
        return 0 if cmd != "gate" or obj.passed else 2
    if cmd == "advise":
        rep = advise_task(root, args.task_id)
        _write_line(
            json.dumps(rep, ensure_ascii=True, sort_keys=True)
            if args.format == "json"
            else format_advisory_text(rep)
        )
        return 0
    if cmd == "observe":
        if args.task_id is None or args.input is None or args.mode is None:
            raise AiflowError(
                "Observation task, input and mode are required", code="OBSERVATION_ADAPTER_INVALID"
            )
        obs = run_observation_file(
            root, args.task_id, args.input, mode=parse_observation_mode(args.mode), actor=args.actor
        )
        print(
            json.dumps(
                serialize_observation_result(obs),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0 if obs.decision.execution_allowed else 2
    elif cmd == "verify":
        ex = (
            {"node_installed_mutation_run": args.installed_mutations}
            if args.installed_mutations
            else {}
        )
        vr = verify_task(
            root,
            args.task_id,
            actor=args.actor,
            check_ids=args.check,
            ci=args.ci,
            ci_run_dir=args.ci_run_dir,
            output=args.output,
            finalize=args.finalize,
            abandon=args.abandon,
            reason=args.reason,
            node_materials_sha256=args.node_materials,
            **ex,
        )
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
