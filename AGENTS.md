# Repository Governance

`.ai/policy/` and `python -m aiflow --help` are authoritative.

## Maintenance & Governed Surface

- **Maintenance mode**: `.ai/bootstrap-mode.yaml` (`active`) enables task-free ordinary edits; do not delete. CI gates (`85%` branch / `90%` diff cov on `src/aiflow`, whitespace, Ruff, format, `mypy`, `main` protection) and append-only ledgers stay enforced.
- **Governed surface** (task required; `python tools/ci/resolve_task.py --route`): `.github/**`, `.ai/**`, `src/aiflow/**`, `tools/{ci,hooks}/**`, `AGENTS.md`, `CLAUDE.md`, `pyproject.toml`, `setup.py`, `MANIFEST.in`, `uv.lock`, `.gitignore`, `.gitattributes`, external actions ([hard-rules.yaml](.ai/policy/hard-rules.yaml)). Separate safe vs governed tasks.

## 常设授权

- **Delivery**: Push verified candidate to `MaginaLW/harness-model` `refs/heads/codex/*` & PR; merge via **merge commit** (auto-merge ok) after checks/Gate pass; delete branch.
- **Approvals**: After independent `APPROVE` (0 critical/high; + `verify` for `code`), record `spec`/local `action`/`code` approvals as `project-owner` citing `"常设授权"`. Never ignore `REQUEST_CHANGES`.
- **Owner-only**: Auth/policy/branch-protection, lowering thresholds, `ASK`, `deploy`, `delete`, `secret_export`, `paid_external_call`, direct `main`/cross-repo push, tags, force-push, history rewrite, deleting `archive/*`, private-material transfer.

## Runtime & Git

- **Runtime gap**: `tools/hooks/pre_command.py`, `gate.py`, `status_service.py` do **not** enforce `push`/`merge` approvals; only `targeted_mutation_v2` (`src/aiflow/mutation_evidence.py`) is single-use code-enforced.
- **Git**: Merge-commit only; merge `main` (never rebase); keep `archive/*` tags.

Start: `python -m aiflow --help` · [Policy](.ai/policy/) · [Templates](.ai/templates/) · [CLI](src/aiflow/cli.py)
