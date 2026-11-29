"""Command-line interface for aiflow."""

from __future__ import annotations

import json
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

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


def _write_line(text: str, *, stream: TextIO | None = None) -> None:
    """Write a line, backslash-escaping characters the target encoding cannot represent."""
    target = sys.stdout if stream is None else stream
    encoding = getattr(target, "encoding", None)
    if isinstance(encoding, str) and encoding:
        try:
            text.encode(encoding)
        except UnicodeEncodeError:
            text = text.encode(encoding, errors="backslashreplace").decode(encoding)
    print(text, file=target)


def build_parser() -> ArgumentParser:
    """Build the stage-one command parser."""
    parser = ArgumentParser(prog="aiflow", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command")
    start = subparsers.add_parser("start", help="create or recover an AI Flow task")
    start.add_argument("--objective")
    start.add_argument("--allow", action="append", default=[])
    start.add_argument("--forbid-action", action="append", default=[])
    start.add_argument("--allow-detached", action="store_true")
    start.add_argument("--recover", metavar="TASK-ID")
    facts = subparsers.add_parser("facts", help="record explicit risk facts before classification")
    facts.add_argument("task_id")
    facts.add_argument("--decision-unit", required=True)
    facts.add_argument("--input", required=True, type=Path)
    facts.add_argument("--actor", required=True)
    facts.add_argument("--dry-run", action="store_true")
    begin = subparsers.add_parser("begin", help="begin implementation or retry")
    begin.add_argument("task_id")
    begin.add_argument("--actor", required=True)
    begin.add_argument("--reason")
    close = subparsers.add_parser("close", help="record an externally completed merge")
    close.add_argument("task_id")
    close.add_argument("--result", required=True, choices=["merged"])
    close.add_argument("--merge-commit", required=True)
    close.add_argument("--actor", required=True)
    classify = subparsers.add_parser("classify", help="classify a task using the active Policy")
    classify.add_argument("task_id")
    classify.add_argument("--actor", required=True)
    freeze = subparsers.add_parser("freeze", help="validate and freeze a task specification")
    freeze.add_argument("task_id")
    freeze.add_argument("--actor", required=True)
    answer = subparsers.add_parser("answer", help="record an ASK selection and freeze its spec")
    answer.add_argument("task_id")
    answer.add_argument("--options-file", required=True, type=Path)
    answer.add_argument("--select", required=True)
    answer.add_argument("--actor", required=True)
    answer.add_argument("--reason", required=True)
    approve = subparsers.add_parser("approve", help="record a version-bound approval")
    approve.add_argument("task_id")
    approve.add_argument("--type", required=True, choices=["spec", "code", "action"])
    approve.add_argument("--actor", required=True)
    approve.add_argument("--reason", required=True)
    approve.add_argument("--action-file", type=Path)
    approve.add_argument(
        "--authorization-mode",
        choices=["direct_human", "standing_delegation"],
        help="explicit authorization mode (direct_human or standing_delegation)",
    )
    escalate = subparsers.add_parser("escalate", help="raise a task's governance route")
    escalate.add_argument("task_id")
    escalate.add_argument("--to", required=True, choices=["ASK", "REVIEW", "BLOCK"])
    escalate.add_argument("--reason-code", required=True, choices=sorted(ESCALATION_REASON_CODES))
    escalate.add_argument("--impact", required=True)
    escalate.add_argument("--next-step", required=True)
    escalate.add_argument("--actor", required=True)
    escalate.add_argument("--existing-work", default="preserve_and_reassess")
    resolve = subparsers.add_parser("resolve", help="record evidence for an escalation condition")
    resolve.add_argument("task_id")
    resolve.add_argument("--condition", required=True)
    resolve.add_argument("--evidence-ref", action="append", required=True)
    resolve.add_argument("--reason", required=True)
    resolve.add_argument("--actor", required=True)
    resolve.add_argument("--authorize-downgrade", action="store_true")
    review = subparsers.add_parser("review", help="manage structured staged reviews")
    review_commands = review.add_subparsers(dest="review_command", required=True)
    review_context = review_commands.add_parser(
        "context", help="build a deterministic minimal review context"
    )
    review_context.add_argument("task_id")
    review_context.add_argument("--stage", required=True, choices=["design", "implementation"])
    review_context.add_argument("--output", type=Path)
    review_context.add_argument(
        "--sdk-review-enable-once",
        action="store_true",
        help="explicitly request one supplemental SDK document review after this context",
    )
    review_context.add_argument("--sdk-review-document", action="append")
    review_context.add_argument("--sdk-review-reference-document", action="append")
    review_context.add_argument("--sdk-review-question")
    review_context.add_argument("--sdk-review-output", type=Path)
    review_context.add_argument("--sdk-review-global-instructions-sha256")
    review_record = review_commands.add_parser(
        "record", help="persist an immutable structured review"
    )
    review_record.add_argument("task_id")
    review_record.add_argument("--input", required=True, type=Path)
    review_record.add_argument("--actor", required=True)
    review_resolve = review_commands.add_parser(
        "resolve", help="append a finding-resolution revision"
    )
    review_resolve.add_argument("task_id")
    review_resolve.add_argument("--review", required=True)
    review_resolve.add_argument("--finding", required=True)
    review_resolve.add_argument("--reason", required=True)
    review_resolve.add_argument("--actor", required=True)
    review_show = review_commands.add_parser("show", help="show latest structured reviews")
    review_show.add_argument("task_id")
    review_show.add_argument("--stage", choices=["design", "implementation"])
    review_show.add_argument("--format", choices=["text", "json"], default="text")
    status = subparsers.add_parser("status", help="show a read-only task summary")
    status.add_argument("task_id")
    status.add_argument("--format", choices=["text", "json"], default="text")
    list_parser = subparsers.add_parser("list", help="list governed tasks without mutating files")
    list_filter = list_parser.add_mutually_exclusive_group()
    list_filter.add_argument(
        "--all",
        action="store_true",
        dest="include_merged",
        help="include MERGED tasks in the output",
    )
    list_filter.add_argument(
        "--state",
        action="append",
        dest="states",
        default=[],
        choices=sorted(ALL_STATES),
        help="filter to one or more explicit task states",
    )
    list_parser.add_argument("--format", choices=["text", "json"], default="text")
    advise = subparsers.add_parser("advise", help="show a read-only non-scoring advisory report")
    advise.add_argument("task_id")
    advise.add_argument("--format", choices=["text", "json"], default="text")
    observe = subparsers.add_parser(
        "observe",
        help="apply or read-only evaluate one immutable observation",
        usage=("aiflow observe TASK-ID --input FILE --mode {apply,dry-run,ci} [--actor ACTOR]"),
    )
    observe.add_argument("task_id", nargs="?", metavar="TASK-ID", help="required explicit task ID")
    observe.add_argument(
        "--input", type=Path, metavar="FILE", help="required local UTF-8 observation JSON file"
    )
    observe.add_argument(
        "--mode",
        metavar="{apply,dry-run,ci}",
        help="required; apply writes task audit, dry-run and ci are read-only",
    )
    observe.add_argument(
        "--actor", metavar="ACTOR", help="required for apply; forbidden for dry-run and ci"
    )
    verify = subparsers.add_parser("verify", help="run controlled verification")
    verify.add_argument("task_id")
    verify.add_argument("--actor")
    verify_mode = verify.add_mutually_exclusive_group()
    verify_mode.add_argument("--check", action="append", default=[])
    verify_mode.add_argument("--finalize", action="store_true")
    verify_mode.add_argument("--abandon", action="store_true")
    verify.add_argument("--reason")
    verify.add_argument("--ci", action="store_true")
    verify.add_argument("--ci-run-dir", type=Path)
    verify.add_argument("--output", type=Path)
    verify.add_argument("--node-materials", metavar="SHA256", help="bound Node material selector")
    verify.add_argument(
        "--installed-mutations", metavar="IMUT-ID", help="completed local Node V2 mutation run"
    )
    gate = subparsers.add_parser("gate", help="evaluate the read-only merge gate")
    gate.add_argument("task_id")
    gate.add_argument("--evidence", type=Path)
    gate.add_argument("--format", choices=["text", "json"], default="text")
    validate = subparsers.add_parser("validate", help="validate governed task artifacts")
    validate.add_argument("task_id")
    scope = subparsers.add_parser("scope", help="validate the final task Git scope")
    scope.add_argument("task_id")
    sync = subparsers.add_parser("sync", help="synchronize an explicitly scoped task subject")
    sync.add_argument("task_id")
    sync.add_argument("--actor", required=True)
    initialize = subparsers.add_parser(
        "init", help="preview or apply reviewed repository resources"
    )
    init_commands = initialize.add_subparsers(dest="init_command", required=True)
    for name in ("preview", "apply", "inspect", "migration-plan"):
        command = init_commands.add_parser(name)
        command.add_argument("--target", required=True, type=Path)
        if name != "inspect":
            command.add_argument("--bundle-root", type=Path)
            command.add_argument("--policy-candidate-root", type=Path)
        if name in {"preview", "migration-plan"}:
            command.add_argument("--profile", default="native-python-v1")
        if name == "apply":
            command.add_argument("--preview", required=True, type=Path)
            command.add_argument("--policy-review", required=True, type=Path)
    render_python = init_commands.add_parser("render-python-policy")
    render_python.add_argument("--output-dir", required=True, type=Path)
    render_python.add_argument("--cov-target", required=True)
    render_python.add_argument("--source", required=True, action="append")
    render_python.add_argument("--bundle-root", type=Path)
    install_cmd = init_commands.add_parser("install")
    install_cmd.add_argument("--target", required=True, type=Path)
    install_cmd.add_argument("--profile", default="native-python-v1")
    install_cmd.add_argument("--bundle-root", type=Path)
    install_cmd.add_argument("--policy-candidate-root", type=Path)
    install_cmd.add_argument("--cov-target")
    install_cmd.add_argument("--source", action="append")
    install_cmd.add_argument("--reviewer", default="self-install")
    install_cmd.add_argument("--with-agents", action="store_true")
    install_cmd.add_argument("--with-ci", action="store_true")
    install_cmd.add_argument("--dry-run", action="store_true")
    uninstall_cmd = init_commands.add_parser("uninstall")
    uninstall_cmd.add_argument("--target", required=True, type=Path)
    uninstall_cmd.add_argument("--dry-run", action="store_true")
    history_mode = uninstall_cmd.add_mutually_exclusive_group()
    history_mode.add_argument("--keep-history", action="store_true")
    history_mode.add_argument("--purge-history", action="store_true")
    uninstall_cmd.add_argument("--force", action="store_true")
    upgrade_cmd = init_commands.add_parser("upgrade")
    upgrade_cmd.add_argument("--target", required=True, type=Path)
    upgrade_cmd.add_argument("--profile")
    upgrade_cmd.add_argument("--bundle-root", type=Path)
    upgrade_cmd.add_argument("--policy-candidate-root", type=Path)
    upgrade_cmd.add_argument("--cov-target")
    upgrade_cmd.add_argument("--source", action="append")
    upgrade_cmd.add_argument("--reviewer", default="self-upgrade")
    upgrade_cmd.add_argument("--dry-run", action="store_true")
    upgrade_cmd.add_argument("--force", action="store_true")
    return parser


def _dispatch_initialization(arguments: Namespace) -> int:
    from aiflow import initialization, initialization_manage
    from aiflow.initialization_git import resolve_initialization_root

    name = arguments.init_command
    if name == "inspect":
        result = initialization.inspect_initialization(arguments.target)
    elif name == "render-python-policy":
        result = initialization.render_python_policy(
            arguments.output_dir,
            cov_target=arguments.cov_target,
            sources=arguments.source,
            bundle_root=arguments.bundle_root,
        )
    elif name == "install":
        result = initialization_manage.install_initialization(
            arguments.target,
            profile=arguments.profile,
            bundle_root=arguments.bundle_root,
            policy_directory=arguments.policy_candidate_root,
            cov_target=arguments.cov_target,
            sources=arguments.source,
            reviewer=arguments.reviewer,
            with_agents=arguments.with_agents,
            with_ci=arguments.with_ci,
            dry_run=arguments.dry_run,
        )
    elif name == "uninstall":
        result = initialization_manage.uninstall_initialization(
            arguments.target,
            keep_history=arguments.keep_history,
            purge_history=arguments.purge_history,
            force=arguments.force,
            dry_run=arguments.dry_run,
        )
    elif name == "upgrade":
        result = initialization_manage.upgrade_initialization(
            arguments.target,
            profile=arguments.profile,
            bundle_root=arguments.bundle_root,
            policy_directory=arguments.policy_candidate_root,
            cov_target=arguments.cov_target,
            sources=arguments.source,
            reviewer=arguments.reviewer,
            dry_run=arguments.dry_run,
            force=arguments.force,
        )
    else:
        options = {
            "bundle_root": arguments.bundle_root,
            "policy_directory": arguments.policy_candidate_root,
        }
        if name == "apply":
            root = resolve_initialization_root(arguments.target)
            if any(
                path.resolve().is_relative_to(root)
                for path in (arguments.preview, arguments.policy_review)
            ):
                raise AiflowError(
                    "Initialization inputs must be outside the target worktree",
                    code="INITIALIZATION_INPUT_LOCATION_INVALID",
                )
            result = initialization.apply_initialization(
                arguments.target,
                initialization.read_initialization_json(arguments.preview),
                initialization.read_initialization_json(arguments.policy_review),
                **options,
            )
        elif name == "preview":
            result = initialization.preview_initialization(
                arguments.target, profile=arguments.profile, **options
            )
        else:
            result = initialization.plan_initialization_migration(
                arguments.target, profile=arguments.profile, **options
            )
    _write_line(json.dumps(result, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse repository-free entry points, then dispatch within one repository scope."""
    raw_arguments = list(sys.argv[1:] if argv is None else argv)
    arguments: Namespace | None = None
    try:
        parser = build_parser()
        arguments = parser.parse_args(raw_arguments)
        if arguments.command is None:
            return 0
        if arguments.command == "init":
            return _dispatch_initialization(arguments)
        repository_root = resolve_repository_root(Path.cwd())
        from aiflow.initialization import require_initialization_ready

        require_initialization_ready(repository_root)
        with schema_directory_context(repository_root / SCHEMA_RELATIVE_DIRECTORY):
            return _dispatch(arguments, repository_root)
    except AiflowError as error:
        if arguments is not None and getattr(arguments, "format", None) == "json":
            _write_line(
                json.dumps({"code": error.code, "message": error.message}), stream=sys.stderr
            )
        else:
            _write_line(error.message, stream=sys.stderr)
        return 1


def _require_sdk_context_ready(
    repository_root: Path, task_id: str, context: Mapping[str, Any]
) -> None:
    validate_review_context(context)
    status = summarize_task(repository_root, task_id)
    if (
        status.current_state != "WAITING_FOR_FINAL_REVIEW"
        or status.classification != "fresh"
        or status.evidence != "passed"
        or context.get("review_stage") != "implementation"
        or context.get("task_id") != status.task_id
        or context.get("repository_id") != status.repository_id
        or context.get("base_commit") != status.base_commit
        or context.get("subject_commit") != status.subject_commit
        or build_review_context(repository_root, task_id, "implementation") != context
    ):
        raise AiflowError(
            "Supplemental SDK review requires a current implementation context and passed evidence",
            code="SDK_REVIEW_CONTEXT_NOT_READY",
        )


def _run_sdk_context_supplement(
    arguments: Namespace, repository_root: Path, context: Mapping[str, Any]
) -> int:
    _require_sdk_context_ready(repository_root, arguments.task_id, context)
    changed = set(context["content"]["diff_summary"]["changed_paths"])
    if (
        not all(path.startswith("docs/") for path in arguments.sdk_review_document)
        or not set(arguments.sdk_review_document) <= changed
    ):
        raise AiflowError(
            "Supplemental SDK documents must be changed paths in this context",
            code="SDK_REVIEW_DOCUMENT_NOT_CHANGED",
        )
    try:
        # The ordinary context path does not even import the optional runner module.
        from aiflow.sdk_review import execute_review, prepare_request

        request = prepare_request(
            repository_root,
            context["subject_commit"],
            context["base_commit"],
            arguments.sdk_review_document,
            arguments.sdk_review_reference_document,
            arguments.sdk_review_question,
        )
        _require_sdk_context_ready(repository_root, arguments.task_id, context)
        receipt = execute_review(
            repository_root,
            request,
            arguments.sdk_review_output,
            global_instructions_sha256=arguments.sdk_review_global_instructions_sha256,
            trigger_binding={
                "node": "review_context_implementation",
                "task_id": arguments.task_id,
                "context_sha256": context["context_sha256"],
            },
        )
    except AiflowError:
        raise
    except (Exception, KeyboardInterrupt) as error:
        raise AiflowError(
            "Supplemental SDK review is unavailable; no automatic retry",
            code="SDK_REVIEW_UNAVAILABLE",
        ) from error
    status = receipt.get("status", "unknown")
    _write_line(f"Supplemental SDK review: {status}", stream=sys.stderr)
    return 0 if status == "completed" else 1


def _dispatch(arguments: Namespace, repository_root: Path) -> int:
    """Pass the root to services while explicit file arguments retain invocation cwd."""
    if arguments.command == "start":
        if arguments.recover is not None:
            if arguments.objective is not None or arguments.allow or arguments.forbid_action:
                raise AiflowError(
                    "Recovery cannot be combined with creation arguments",
                    code="START_INPUT_INVALID",
                )
            start_result = recover_task(repository_root, arguments.recover)
        else:
            start_result = start_task(
                repository_root,
                objective=arguments.objective,
                allowed_scope=arguments.allow,
                forbidden_actions=arguments.forbid_action,
                allow_detached=arguments.allow_detached,
            )
        _write_line(start_result.task_id)
        _write_line(str(start_result.task_directory.resolve()))
    elif arguments.command == "facts":
        facts_result = record_risk_facts(
            repository_root,
            arguments.task_id,
            decision_unit_id=arguments.decision_unit,
            input_path=arguments.input,
            actor=arguments.actor,
            dry_run=arguments.dry_run,
        )
        _write_line(json.dumps(facts_result, ensure_ascii=True, sort_keys=True))
    elif arguments.command == "begin":
        transition_result = begin_task(
            repository_root,
            arguments.task_id,
            actor=arguments.actor,
            reason=arguments.reason,
        )
        _write_line(f"{arguments.task_id} {transition_result.task['current_state']}")
    elif arguments.command == "close":
        transition_result = close_task(
            repository_root,
            arguments.task_id,
            result=arguments.result,
            merge_commit=arguments.merge_commit,
            actor=arguments.actor,
        )
        _write_line(f"{arguments.task_id} {transition_result.task['current_state']}")
    elif arguments.command == "classify":
        classification = classify_task(repository_root, arguments.task_id, actor=arguments.actor)
        _write_line(f"{arguments.task_id} {classification['effective_route']}")
    elif arguments.command == "freeze":
        freeze_result = freeze_task(repository_root, arguments.task_id, actor=arguments.actor)
        _write_line(f"{arguments.task_id} {freeze_result.task['current_state']}")
    elif arguments.command == "answer":
        answer_result = answer_task(
            repository_root,
            arguments.task_id,
            options_file=arguments.options_file,
            selected_option_id=arguments.select,
            actor=arguments.actor,
            reason=arguments.reason,
        )
        _write_line(f"{arguments.task_id} {answer_result.task['current_state']}")
        _write_line("ASK option structure was validated; semantic exclusivity was not proven.")
    elif arguments.command == "approve":
        approval_result = approve_task(
            repository_root,
            arguments.task_id,
            approval_type=arguments.type,
            actor=arguments.actor,
            reason=arguments.reason,
            action_file=arguments.action_file,
            authorization_mode=arguments.authorization_mode,
        )
        _write_line(f"{arguments.task_id} {approval_result.task['current_state']}")
    elif arguments.command == "escalate":
        escalation_result = escalate_task(
            repository_root,
            arguments.task_id,
            target_route=arguments.to,
            reason_code=arguments.reason_code,
            impact=arguments.impact,
            next_step=arguments.next_step,
            actor=arguments.actor,
            existing_work_disposition=arguments.existing_work,
        )
        _write_line(f"{arguments.task_id} {escalation_result.task['current_state']}")
    elif arguments.command == "resolve":
        resolution_result = record_resolution(
            repository_root,
            arguments.task_id,
            condition=arguments.condition,
            evidence_refs=arguments.evidence_ref,
            actor=arguments.actor,
            reason=arguments.reason,
            authorize_downgrade=arguments.authorize_downgrade,
        )
        _write_line(f"{arguments.task_id} {resolution_result.task['current_state']}")
    elif arguments.command == "review":
        if arguments.review_command == "context":
            sdk_options = (
                arguments.sdk_review_document,
                arguments.sdk_review_reference_document,
                arguments.sdk_review_question,
                arguments.sdk_review_output,
                arguments.sdk_review_global_instructions_sha256,
            )
            if not arguments.sdk_review_enable_once and any(
                value is not None for value in sdk_options
            ):
                raise AiflowError(
                    "Supplemental SDK options require --sdk-review-enable-once",
                    code="SDK_REVIEW_NOT_ENABLED",
                )
            if arguments.sdk_review_enable_once:
                if arguments.stage != "implementation":
                    raise AiflowError(
                        "Supplemental SDK review is only available after an implementation context",
                        code="SDK_REVIEW_STAGE_INVALID",
                    )
                if (
                    not arguments.sdk_review_document
                    or not arguments.sdk_review_reference_document
                    or not arguments.sdk_review_question
                    or not arguments.sdk_review_question.strip()
                    or arguments.sdk_review_output is None
                ):
                    raise AiflowError(
                        "Supplemental SDK documents, references, question and output are required",
                        code="SDK_REVIEW_INPUT_REQUIRED",
                    )
            context = build_review_context(repository_root, arguments.task_id, arguments.stage)
            if arguments.output is not None:
                atomic_write_json(arguments.output, context)
                _write_line(str(arguments.output.resolve()))
            else:
                _write_line(json.dumps(context, ensure_ascii=True, sort_keys=True))
            if arguments.sdk_review_enable_once:
                return _run_sdk_context_supplement(arguments, repository_root, context)
        elif arguments.review_command == "record":
            record_result = record_review(
                repository_root,
                arguments.task_id,
                input_path=arguments.input,
                actor=arguments.actor,
            )
            _write_line(
                f"{arguments.task_id} {record_result.record['review_id']} "
                f"r{int(record_result.record['revision']):04d}"
            )
        elif arguments.review_command == "resolve":
            finding_result = resolve_review_finding(
                repository_root,
                arguments.task_id,
                review_id=arguments.review,
                finding_id=arguments.finding,
                reason=arguments.reason,
                actor=arguments.actor,
            )
            _write_line(
                f"{arguments.task_id} {finding_result.record['review_id']} "
                f"r{int(finding_result.record['revision']):04d}"
            )
        elif arguments.review_command == "show":
            reviews = list_review_records(repository_root, arguments.task_id, stage=arguments.stage)
            if arguments.format == "json":
                _write_line(
                    json.dumps(
                        {"task_id": arguments.task_id, "reviews": list(reviews)},
                        ensure_ascii=True,
                        sort_keys=True,
                    )
                )
            else:
                for record in reviews:
                    _write_line(
                        f"{record['review_id']} r{int(record['revision']):04d} "
                        f"{record['review_stage']} {record['outcome']}"
                    )
    elif arguments.command == "status":
        summary = summarize_task(repository_root, arguments.task_id)
        _write_line(summary.to_json() if arguments.format == "json" else summary.to_text())
    elif arguments.command == "list":
        task_list = list_tasks(
            repository_root,
            states=arguments.states,
            include_merged=arguments.include_merged,
        )
        _write_line(task_list.to_json() if arguments.format == "json" else task_list.to_text())
    elif arguments.command == "advise":
        report = advise_task(repository_root, arguments.task_id)
        _write_line(
            json.dumps(report, ensure_ascii=True, sort_keys=True)
            if arguments.format == "json"
            else format_advisory_text(report)
        )
    elif arguments.command == "observe":
        if arguments.task_id is None or arguments.input is None or arguments.mode is None:
            raise AiflowError(
                "Observation task, input and mode are required",
                code="OBSERVATION_ADAPTER_INVALID",
            )
        observe_result = run_observation_file(
            repository_root,
            arguments.task_id,
            arguments.input,
            mode=parse_observation_mode(arguments.mode),
            actor=arguments.actor,
        )
        print(
            json.dumps(
                serialize_observation_result(observe_result),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0 if observe_result.decision.execution_allowed else 2
    elif arguments.command == "verify":
        verify_result = verify_task(
            repository_root,
            arguments.task_id,
            actor=arguments.actor,
            check_ids=arguments.check,
            ci=arguments.ci,
            ci_run_dir=arguments.ci_run_dir,
            output=arguments.output,
            finalize=arguments.finalize,
            abandon=arguments.abandon,
            reason=arguments.reason,
            node_materials_sha256=arguments.node_materials,
            **(
                {"node_installed_mutation_run": arguments.installed_mutations}
                if arguments.installed_mutations is not None
                else {}
            ),
        )
        _write_line(
            f"{verify_result.task_id} {verify_result.state or 'CI'} {verify_result.conclusion}"
        )
    elif arguments.command == "gate":
        decision = evaluate_gate(
            repository_root, arguments.task_id, evidence_path=arguments.evidence
        )
        _write_line(decision.to_json() if arguments.format == "json" else decision.to_text())
        return 0 if decision.passed else 2
    elif arguments.command == "validate":
        validate_task_artifacts(repository_root, arguments.task_id)
        _write_line(f"{arguments.task_id} valid")
    elif arguments.command == "scope":
        validate_task_scope(repository_root, arguments.task_id)
        _write_line(f"{arguments.task_id} scope-valid")
    elif arguments.command == "sync":
        assessment = evaluate_and_sync_verification_subject(
            repository_root, arguments.task_id, mode="final", actor=arguments.actor
        )
        _write_line(f"{arguments.task_id} {assessment.subject_commit}")
    return 0
