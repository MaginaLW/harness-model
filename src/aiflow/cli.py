"""Command-line interface for aiflow."""

from __future__ import annotations

import codecs
import json
import sys
from argparse import ArgumentParser, Namespace, RawDescriptionHelpFormatter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO, cast

from aiflow import __version__
from aiflow.advisory_service import advise_task, compact_advisory, format_advisory_text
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
from aiflow.task_limits import DESIGN_REVIEW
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
    "stop": [DESIGN_REVIEW],
    "stage": ["design", "implementation"],
    "fmt": ["text", "json"],
    "advise_fmt": ["text", "json", "compact"],
    "res": ["merged"],
    "atype": ["spec", "code", "action"],
    "auth": ["direct_human", "standing_delegation"],
    "route": ["ASK", "REVIEW", "BLOCK"],
    "erc": sorted(ESCALATION_REASON_CODES),
    "states": sorted(ALL_STATES),
}

_CMD_TABLE = """
start|create or recover an AI Flow task|\
--objective:h=task goal (required when creating a new task; conflicts with --recover)|\
--allow:+:=[]:h=allowed repository path or glob pattern (repeatable)|\
--forbid-action:+:=[]:h=explicitly forbidden action name (repeatable)|\
--allow-detached:*:h=allow starting a task on a detached HEAD|\
--recover:m=TASK-ID:h=complete an interrupted task creation from its creation marker \
(rejects already created tasks; conflicts with --objective, --allow, and --forbid-action)
facts|record explicit risk facts before classification|task_id:h=target task ID|\
--decision-unit:!:h=decision unit ID (e.g. DU-001)|\
--input:!:p:h=UTF-8 JSON file containing explicit risk facts|\
--actor:!:h=actor recording the risk facts|\
--dry-run:*:h=validate risk facts without modifying task files
classify|classify a task using the active Policy|task_id:h=target task ID|\
--actor:!:h=actor recording the classification
freeze|validate and freeze a task specification|task_id:h=target task ID|\
--actor:!:h=actor freezing the task specification|\
--stop-after:c=stop:h=limit this task to design review, including on subsequent freezes
answer|record an ASK selection and freeze its spec|task_id:h=target task ID|\
--options-file:!:p:h=JSON file listing candidate ASK options|\
--select:!:h=selected option ID|--actor:!:h=actor recording the ASK decision|\
--reason:!:h=rationale for the selected option|\
--stop-after:c=stop:h=limit the frozen task to design review
begin|begin implementation or retry|task_id:h=target task ID|\
--actor:!:h=actor starting or retrying implementation|\
--reason:h=nonblank retry reason (required when retrying a FAILED task; ignored on initial begin)
sync|synchronize an explicitly scoped task subject|task_id:h=target task ID|\
--actor:!:h=actor synchronizing the subject commit
verify|run controlled verification|task_id:h=target task ID|\
--actor:h=actor for local verification (or expected V2 verifier when supplied with --ci)|\
--reason:h=nonblank reason (required for --abandon; ignored otherwise)|\
--ci:*:h=run read-only CI verification without mutating the task ledger|\
--ci-run-dir:p:h=directory for CI verification run artifacts|\
--output:p:h=output path for CI verification evidence JSON (used only with --ci)|\
--node-materials:m=SHA256:h=bound Node material selector|\
--installed-mutations:m=IMUT-ID:h=completed local Node V2 mutation run
approve|record a version-bound approval|task_id:h=target task ID|\
--type:!:c=atype:h=approval type to record|--actor:!:h=actor recording the approval|\
--reason:!:h=justification for the approval|\
--action-file:p:h=action request JSON file (required for --type action)|\
--authorization-mode:c=auth:h=explicit authorization mode (direct_human or standing_delegation)
gate|evaluate the read-only merge gate|task_id:h=target task ID|\
--evidence:p:h=optional external evidence JSON file (e.g. from CI)|\
--format:c=fmt:=text:h=output format (default: text)
close|record an externally completed merge|task_id:h=target task ID|\
--result:!:c=res:h=externally completed merge outcome|\
--merge-commit:!:h=40-character merge commit SHA on target branch|\
--actor:!:h=actor recording the task closeout
escalate|raise a task's governance route|task_id:h=target task ID|\
--to:!:c=route:h=target governance route to raise to|\
--reason-code:!:c=erc:h=structured escalation reason code|\
--impact:!:h=summary of risk or scope impact|\
--next-step:!:h=required next action before continuing|\
--actor:!:h=actor recording the escalation|\
--existing-work:=preserve_and_reassess:h=disposition of existing work \
(default: preserve_and_reassess)
resolve|record evidence for an escalation condition (use 'review resolve' for review findings)|\
task_id:h=target task ID|--condition:!:h=escalation condition identifier being resolved|\
--evidence-ref:!:+:h=evidence reference supporting resolution (repeatable)|\
--reason:!:h=explanation of how the condition was resolved|\
--actor:!:h=actor recording the resolution|\
--authorize-downgrade:*:h=explicitly authorize route downgrade when permitted
list|list governed tasks without mutating files|--format:c=fmt:=text:h=output format (default: text)
status|show a read-only task summary|task_id:h=target task ID|\
--format:c=fmt:=text:h=output format (default: text)
advise|show a read-only non-scoring advisory report|task_id:h=target task ID|\
--format:c=advise_fmt:=text:h=output format (default: text). Use compact for one-line JSON \
with constraints, guidance and evidence references.
validate|validate governed task artifacts|task_id:h=target task ID
scope|validate the final task Git scope|task_id:h=target task ID
""".strip()

_REVIEW_TABLE = """
context|build a deterministic minimal review context|task_id:h=target task ID|\
--stage:!:c=stage:h=review stage to build context for|\
--output:p:h=write deterministic review context JSON to file|\
--sdk-review-enable-once:*:h=explicitly request one supplemental SDK document review once|\
--sdk-review-document:+:h=changed docs/ file path for supplemental SDK review (repeatable)|\
--sdk-review-reference-document:+:h=reference document path for \
supplemental SDK review (repeatable)|\
--sdk-review-question:h=review question for supplemental SDK review|\
--sdk-review-output:p:h=output path for supplemental SDK review receipt|\
--sdk-review-global-instructions-sha256:h=expected SHA-256 of global instructions for SDK review
record|persist an immutable structured review|task_id:h=target task ID|\
--input:!:p:h=UTF-8 JSON file containing the structured review record|\
--actor:!:h=reviewer actor recording the review
resolve|append a finding-resolution revision to a structured review|task_id:h=target task ID|\
--review:!:h=review ID containing the finding (e.g. REV-0001)|\
--finding:!:h=finding ID to mark resolved (e.g. RF-001)|\
--reason:!:h=explanation of how the finding was resolved|\
--actor:!:h=actor recording the finding resolution
show|show latest structured reviews|task_id:h=target task ID|\
--stage:c=stage:h=optional review stage filter|--format:c=fmt:=text:h=output format (default: text)
""".strip()

_INIT_TABLE = """
install|one-step install of .ai/, AGENTS, CI (recommended)|\
--target:!:p:h=target repository directory|\
--bundle-root:p:h=optional custom seed resource bundle root|\
--policy-candidate-root:p:h=optional candidate policy directory|\
--cov-target:h=coverage target package name for Python policy|\
--source:+:h=source directory for Python coverage policy (repeatable)|\
--dry-run:*:h=preview planned changes without writing files (default writes files)|\
--profile:=native-python-v1:h=initialization profile name (default: native-python-v1)|\
--reviewer:=self-install:h=reviewer label recorded in initialization receipt|\
--with-agents:*:h=also install repository AGENTS guidance file|\
--with-ci:*:h=also install CI quality-gate workflow
upgrade|non-destructively upgrade .ai/ files (recommended)|\
--target:!:p:h=target repository directory|\
--bundle-root:p:h=optional custom seed resource bundle root|\
--policy-candidate-root:p:h=optional candidate policy directory|\
--cov-target:h=coverage target package name for Python policy|\
--source:+:h=source directory for Python coverage policy (repeatable)|\
--dry-run:*:h=preview planned changes without writing files (default writes files)|\
--profile:h=optional initialization profile override|\
--reviewer:=self-upgrade:h=reviewer label recorded in upgrade receipt|\
--force:*:h=overwrite modified managed files when upgrading
uninstall|cleanly remove managed aiflow setup (recommended)|\
--target:!:p:h=target repository directory|\
--dry-run:*:h=preview planned removals without writing files (default writes changes)|\
--force:*:h=remove managed files even if locally modified
inspect|inspect repo layout and existing .ai/ state|--target:!:p:h=target repository directory
preview|render a read-only initialization preview plan|--target:!:p:h=target repository directory|\
--bundle-root:p:h=optional custom seed resource bundle root|\
--policy-candidate-root:p:h=optional candidate policy directory|\
--profile:=native-python-v1:h=initialization profile name (default: native-python-v1)
migration-plan|plan migration from unmanaged .ai/ files|--target:!:p:h=target repository directory|\
--bundle-root:p:h=optional custom seed resource bundle root|\
--policy-candidate-root:p:h=optional candidate policy directory|\
--profile:=native-python-v1:h=initialization profile name (default: native-python-v1)
apply|apply a reviewed preview and policy-review pair|--target:!:p:h=target repository directory|\
--bundle-root:p:h=optional custom seed resource bundle root|\
--policy-candidate-root:p:h=optional candidate policy directory|\
--preview:!:p:h=reviewed preview JSON file outside the target worktree|\
--policy-review:!:p:h=policy review JSON file outside the target worktree
render-python-policy|render portable Python coverage/CI policy files|\
--output-dir:!:p:h=output directory for rendered Python policy files|\
--cov-target:!:h=coverage target package name|\
--source:!:+:h=source directory for Python coverage policy (repeatable)|\
--bundle-root:p:h=optional custom seed resource bundle root
""".strip()

_CODEX_TABLE = """
render|render offline Codex permission profiles and execpolicy rules|\
--output-dir:p:h=directory to write rendered Codex bundle files|\
--profile:=aiflow-workspace:h=default Codex permission profile (default: aiflow-workspace)|\
--dry-run:*:h=preview planned changes without writing files (default writes files)|\
--format:c=fmt:=json:h=output format (default: json)
check|check a Codex config.toml for conflicts without activating|\
--config:!:p:h=Codex config.toml file to inspect|\
--user-config:p:h=also check for mixed sandbox settings across user and project layers|\
--format:c=fmt:=json:h=output format (default: json)
activate|plan or apply repo-local Codex permission activation|\
--profile:=aiflow-workspace:h=default Codex permission profile (default: aiflow-workspace)|\
--target-dir:p:h=optional target directory for repo-local activation|\
--apply:*:h=apply changes to disk (default is dry-run preview)|\
--format:c=fmt:=json:h=output format (default: json)
rollback|plan or apply atomic rollback of repo-local Codex activation|\
--target-dir:p:h=optional target directory for repo-local rollback|\
--apply:*:h=apply rollback changes to disk (default is dry-run preview)|\
--format:c=fmt:=json:h=output format (default: json)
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
        except LookupError:
            pass
    print(text, file=t)


def _is_utf8_encoding(encoding: object) -> bool:
    if not isinstance(encoding, str) or not encoding:
        return True
    try:
        return codecs.lookup(encoding).name == "utf-8"
    except LookupError:
        return False


def _write_compact_json(obj: object, *, stream: TextIO | None = None) -> None:
    """Write compact canonical JSON while keeping non-UTF-8 pipes RFC 8259 valid."""
    target = sys.stdout if stream is None else stream
    enc = getattr(target, "encoding", None)
    if _is_utf8_encoding(enc):
        text = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        target.write(text + "\n")
        return
    ascii_line = json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
    buf = getattr(target, "buffer", None)
    if buf is not None:
        target.flush()
        buf.write(ascii_line.encode("ascii"))
        buf.flush()
        return
    target.write(ascii_line)


def _add_specs(target: Any, specs: Sequence[str]) -> None:
    for spec in specs:
        head, has_help, help_text = spec.partition(":h=")
        flag, *parts = head.split(":")
        kw: dict[str, Any] = {}
        for p in parts:
            if p == "!":
                kw["required"] = True
            elif p == "p":
                kw["type"] = Path
            elif p == "+":
                kw["action"] = "append"
            elif p == "*":
                kw["action"] = "store_true"
            elif p.startswith("="):
                kw["default"] = [] if p[1:] == "[]" else p[1:]
            elif p.startswith("c="):
                kw["choices"] = _CHOICES[p[2:]]
            elif p.startswith("n="):
                kw["nargs"] = p[2:]
            elif p[:2] in {"m=", "d="}:
                kw[{"m": "metavar", "d": "dest"}[p[0]]] = p[2:]
            else:
                raise ValueError(f"Unsupported CLI argument spec token: {p!r}")
        if has_help:
            kw["help"] = help_text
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
    cmds["verify"].description = (
        "Run controlled verification. Exit code 0 means the command completed "
        "(recording verification evidence on normal/finalize paths, or recording FAILED "
        "without creating or updating evidence.json on --abandon); check the reported "
        "conclusion or run 'aiflow gate' for pass/reject exit status."
    )
    _add_specs(
        cmds["verify"].add_mutually_exclusive_group(),
        (
            "--check:+:=[]:h=run only the named check ID provisionally "
            "(repeatable; on V2 tasks, a provisional result also requires "
            "selecting and passing targeted_mutation or the task moves to FAILED)",
            "--finalize:*:h=finalize passed V2 verification evidence "
            "after an implementation review",
            "--abandon:*:h=abandon an interrupted verification run "
            "(records FAILED without updating evidence.json)",
        ),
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
        (
            "--keep-history:*:h=retain .ai/tasks and .ai/mutations history when uninstalling",
            "--purge-history:*:h=delete .ai/tasks and .ai/mutations history "
            "along with managed files",
        ),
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
            if args is not None and getattr(args, "format", None) in {"json", "compact"}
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
    "freeze": (lambda: freeze_task, "actor stop_after"),
    "answer": (
        lambda: answer_task,
        "options_file selected_option_id=select actor reason stop_after",
    ),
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
        if args.format == "compact":
            _write_compact_json(compact_advisory(rep))
        else:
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
        _write_compact_json(serialize_observation_result(obs))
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
