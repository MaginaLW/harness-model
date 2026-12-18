# Scope Expansion Resolution — TASK-0228 (Option A)

## Observed Verification Result on Commit `31be6d89`

- Full V1 `aiflow verify TASK-0228 --actor implementer` ran against local commit `31be6d89b7ad84d75e2ceca4b3e5f9e7f637071b` on branch `codex/task-b1-git-scope-path-hardening`.
- `contract`, `scope`, `ruff_check`, `ruff_format_check`, `smoke`, `mypy` (67 source files, 0 issues), and `diff_coverage` (97% across 609 changed lines, 93% total coverage) all passed.
- Full pytest passed **1,331/1,332** tests (`12 skipped`) with exactly **1 failure** outside the original 10-file `allowed_scope`:
  - `tests/unit/test_verify_closeout.py::test_verify_ci_evidence_plan_checks_and_policy_blockers` (Case A, line 1207).

## Root Cause

- Frozen `spec.md` lines 37–38 (approved in `REV-0006`) require `scope.resolve_repository_path` to map Python 3.11 `Path.resolve()` symlink-loop `RuntimeError` to `ContractError(..., code="SCOPE_PATH_ESCAPE")`, and `scope.assess_scope` to record `SCOPE_PATH_ESCAPE` paths in `out_of_scope` and `unsafe_paths`.
- Under that hardened contract, `closeout_check.verify_implementation_range` still fails closed with `ValueError` and CLI exit code `1`, reporting `"TASK-0001: committed PR paths exceed allowed scope: src/mod.py"` instead of the previous unmapped `"Symlink loop"` string.
- Cases B, C, and D in `tests/unit/test_verify_closeout.py` still assert `"Symlink loop"` and already pass.

## Approved Resolution (Test-Only Scope Addition)

- Preserve commit `31be6d89` and all 4 production modules (`src/aiflow/scope.py`, `src/aiflow/git_context.py`, `src/aiflow/review_service.py`, `src/aiflow/verifier_service.py`) unchanged.
- Expand `TASK-0228` `allowed_scope` and `DU-001` `impact_scope` from 10 to 11 files by adding ONLY the pure test file `tests/unit/test_verify_closeout.py`.
- Update ONLY Case A line 1207 in `tests/unit/test_verify_closeout.py` to match `"committed PR paths exceed allowed scope: src/mod\\.py"` while preserving CLI exit code `1` and Cases B/C/D.
- Reclassify, refreeze, obtain incremental independent design review `REV-0007` and Standing Authorization `spec` approval, commit the single-line test alignment locally, and re-run full V1 `aiflow verify`.
