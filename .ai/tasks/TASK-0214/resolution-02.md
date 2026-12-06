# Escalation Resolution Round 2 (`spec_changed`)

Full V1 `aiflow verify` on commit `42c0f829` passed 1,215/1,217 executed tests, `diff_coverage` at 98% (`cli.py` 100%, `status_service.py` 100%, `advisory_service.py` 97.3%), `mypy`, `ruff check`, and `ruff format --check`, catching 2 test-only failures:

1. `tests/unit/test_task_list.py:121`: asserted exact unpadded spacing `"- TASK-0001 [MERGED] (codex/sample) Goal TASK-0001"` from pre-polish `TaskListReport.to_text()`. Updated to match aligned state-column padding `"- TASK-0001 [MERGED]       (codex/sample) Goal TASK-0001"`.
2. `tests/integration/test_showcase_demo.py:70`: invoked `run_demo.py --fast --no-color` with `encoding="utf-8"` without setting `PYTHONUTF8=1` in child `env`, causing Windows GBK stdout bytes (`0xa1 0xa4` for `·`) inside `aiflow verify`'s sanitized environment to raise `UnicodeDecodeError`. Updated to pass `env={**os.environ, "PYTHONUTF8": "1"}` explicitly.

Added both test files to `TASK-0214` `allowed_scope`, `decision_units[0].impact_scope`, and `spec.md` (11 scoped files total).
