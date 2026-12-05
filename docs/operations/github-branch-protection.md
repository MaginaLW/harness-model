# GitHub branch protection checklist

Repository administrators configure these settings on `main` (`ai-quality-gate` cannot modify branch protection itself):

- Require `ai-quality-gate` before merge, require the PR branch to be up to date with `main`, and require conversation resolution.
- Apply rules to administrators; disallow direct pushes, force pushes, and branch deletion (merge commits only — squash and rebase are disabled so commit-bound evidence stays reachable).
- Require zero GitHub reviewer approvals so single-maintainer maintenance is not deadlocked; AI Flow approvals and external-action authorization remain independent requirements in [AGENTS.md](../../AGENTS.md).

## CI workflow routing

The `pull_request` workflow ([ai-quality-gate.yml](../../.github/workflows/ai-quality-gate.yml), [resolve_task.py](../../tools/ci/resolve_task.py), 90m timeout) routes by PR base/head diff:

- **Implementation task / governed change**: attaches PR head branch, runs `Validate contracts` and `Verify and Gate`, and uploads `ai-flow-<TASK-ID>` diagnostics (14-day retention).
- **Authorized historical task deletion**: pure-deletion (`D`-only) paths under `.ai/tasks/TASK-*` are accepted only when a unique active implementation task is selected and its `allowed_scope` explicitly covers every deleted path (rejecting `**`, mixed `D`+`M` touches, unauthorized deletions, and deletions preceding `base_commit`).
- **Authorized historical task restoration**: pure-addition (`A`-only) paths under existing `MERGED` or `APPROVED_FOR_MERGE` anchor directories (with `task.yaml` present at `base` and unmodified) are accepted only when a unique active implementation task is selected and its `allowed_scope` explicitly covers every restored path (rejecting `**`, mixed `A`+`M` touches, `FAILED`/`BLOCKED` retained tasks, explicit `--task` targeting restored tasks, unauthorized restorations, and restorations preceding `base_commit`).
- **Closeout / retained records**: runs `Validate retained task records`.
- **Maintenance mode (`mode: bootstrap_auto`, `status: active` on base `.ai/bootstrap-mode.yaml`)**: always runs `Maintenance quality checks` (85% branch / 90% diff coverage on `src/aiflow` via [check_coverage.py](../../tools/ci/check_coverage.py), `git diff --check`, Ruff lint/format, and `mypy`).

Inspect routing locally with `uv run --locked python tools/ci/resolve_task.py --route --base <BASE-SHA> --head <HEAD-SHA>`. Do not commit a CI run URL back into the governed PR head it verified.
