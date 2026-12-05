# Repository Governance

Executable `.ai/policy/` and `python -m aiflow --help` are authoritative; do not duplicate Policy tables here.

## Maintenance Mode & Governed Surface

- **Maintenance mode**: `.ai/bootstrap-mode.yaml` (`active`) relaxes only mandatory task creation; removing it requires explicit project-owner decision. Never relax: full tests, `85%` total/branch coverage & `90%` diff coverage (`src/aiflow`), `git diff --check`, Ruff, format, `mypy`, `main` branch protection, required checks, or append-only task ledgers.
- **Governed surface** (AI Flow task required; check with `python tools/ci/resolve_task.py --route`): `.github/**`, `.ai/**`, `src/aiflow/**`, `tools/{ci,hooks}/**`, `AGENTS.md`, `CLAUDE.md`, `pyproject.toml`, `setup.py`, `MANIFEST.in`, `uv.lock`, `.gitignore`, `.gitattributes`, and external/irreversible actions ([hard-rules.yaml](.ai/policy/hard-rules.yaml)). Routine push/PR/merge covered by Standing Authorization need not create a separate task solely for delivery externality; governed-surface changes still require AI Flow and truthful side-effect facts. Keep safe (docs/tests) and governed changes in separate tasks/PRs.

## 常设授权

Modifying or revoking this section requires explicit project-owner decision; Agents must never expand their own authority.

- **Delivery**: Within owner-authorized objective and risk bounds, push a verified **single current candidate** to `MaginaLW/harness-model` `refs/heads/codex/*` (no other refs/tags) and open a PR; once applicable independent review, verification, Gate, current PR head required checks pass and target-repo rules allow, merge via **merge commit** (auto-merge ok) and delete the merged branch. **CI failure blocks merge.** Re-check repo, ref, version, conditions, and task bans every time; submit closeout in a subsequent PR.
- **Delegated approvals**: Record via `project-owner` citing `"常设授权"` (actor label never proves personal owner review); existing/unknown task bans, user limits, target-repo rules, and higher tool permissions remain binding:
  - `spec`: valid facts, classification, frozen spec, independent design `APPROVE` (0 open critical/high), no owner-only items; authorizes scoped implementation only (not external actions or merge).
  - local `action`: specific local action within frozen spec, independent `APPROVE` (0 open critical/high), valid target/bindings, no unauthorized external side effects, no owner-only items; approval never makes Hooks execute commands.
  - `code`: current-version independent implementation `APPROVE` (0 open critical/high), passing applicable `verify`, no owner-only items; Gate determines merge readiness.
- **Owner-only (escalate)**: Authorization files (this section, `.ai/policy/hard-rules.yaml`, `.ai/policy/permissions.yaml`, branch protection, repository settings); weakening CI gates or lowering thresholds; `ASK` choices; `deploy`, `delete`, `secret_export`, `paid_external_call`; direct `main`/cross-repo push, tags, force-push, history rewrite; deleting `archive/*` tags or unarchived work; unauthorized external transfer of private material (including scope, recipient, and access permissions).

## AI Flow Non-Bypass, Runtime Gap & Git

- **Non-bypass & escalation**: Never bypass task state, allowed scope, required approvals, or verification gates, nor self-lower route or verification level. Escalate/reclassify on scope, risk, dependency, permission, spec, or Policy changes. On `REQUEST_CHANGES`, retain findings and continue fixing + independent re-review within authorized scope; never ignore findings or lower severity. Pause and report if changing objective, accepting unresolved risk, weakening gates, exceeding authorization, or blocked on a decision.
- **Runtime gap**: `tools/hooks/pre_command.py`, `src/aiflow/gate.py`, and `src/aiflow/status_service.py` do **not** enforce `push`/`merge` approvals (`pre_command.py` only logs and rejects; never authorizes); only `targeted_mutation_v2` (`src/aiflow/mutation_evidence.py`) is single-use code-enforced.
- **Git**: Merge-commit only (no squash/rebase); sync branches by merging `main` (never rebase); preserve `archive/*` tags.

Start: `python -m aiflow --help` · [Policy](.ai/policy/) · [Templates](.ai/templates/) · [CLI](src/aiflow/cli.py)
