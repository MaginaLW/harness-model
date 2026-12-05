# Thin local wrappers and Hooks

These adapters call the executable AI Flow core for early feedback; they never replace CLI validation, CI Gate, branch protection, or external-action authorization. Supported high-risk checks and unknown pre-command categories fail closed without executing commands or consuming approvals.

## Verification & Pre-commit

- **Verification**: Run `python -m aiflow verify TASK-ID --actor ACTOR` (optional `--check CHECK-ID` produces provisional evidence that cannot pass Gate). `tools/gauntlet.py` and `--pytest-temp-root` are removed.
- **Pre-commit**: Run `python tools/hooks/pre_commit.py --task TASK-ID` for `IMPLEMENTING` tasks (or omit `--task` when a single non-merged task is unambiguous). It checks task status, changed-path scope, and prerequisites via core services without modifying the index or committing.

## Pre-command & High-Risk Action Boundary

- Run `python tools/hooks/pre_command.py --action ACTION --target TARGET [--task TASK-ID]` before a normalized external action (not required proactively for `push`/`merge` covered by standing authorization in [AGENTS.md](../../AGENTS.md#常设授权)).
- Only Policy-listed `allowed_automatic_actions` (`read`) passes without `--task` or observation; blank targets/inputs exit `1`, unknown categories exit `2`, and forbidden canonical actions (`push`, `merge`, `deploy`, `delete`, `secret_export`, `paid_external_call`) record an observation and always exit `2` (never executing or consuming action approvals).
- **Important**: No code path enforces `push`/`merge` action approvals at runtime (`gate.py` and `status_service.py` skip `approval_type == "action"`); the only code-enforced single-use action is `targeted_mutation_v2` in `src/aiflow/mutation_evidence.py`. Pre-command accepts canonical actions only—not shell strings, pipes, aliases, or redirections—and is neither a general command interceptor nor an OS sandbox.

## `aiflow observe`

```text
aiflow observe TASK-ID --input FILE --mode {apply,dry-run,ci} [--actor ACTOR]
```

| Mode | Required source | Actor rule | Task-directory effect |
| --- | --- | --- | --- |
| `apply` | `cli` | non-empty `--actor` required | may append task-local audit / monotonic escalation |
| `dry-run` | `cli` | `--actor` forbidden | zero writes to task directory |
| `ci` | `ci` | `--actor` forbidden | zero writes to task directory |

Valid observations always emit `execution_allowed=false` and exit `2` (never exit `0` to authorize); contract, input, or binding errors exit `1`. Hook/CLI/CI parity covers decision semantic fields only, not digests, ledger effects, or wording.

## Evidence and Platform Boundary

Hook E2E evidence covers `scope_out_of_bounds` (pre-commit) and the six Policy-forbidden actions (pre-command) on Windows (retaining 4 symlink capability skips); it does not prove Linux/macOS live Hook behavior, uninstalled Hooks, IDE/GUI/remote Git, or system-wide interception.
