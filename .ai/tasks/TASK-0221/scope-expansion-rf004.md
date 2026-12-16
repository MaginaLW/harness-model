# Scope Expansion Evidence — REV-0001 RF-004

Independent design review `REV-0001` (`RF-004`, high severity) identified that `src/aiflow/observation_service.py` (`_current_facts`) calls `load_task_record()` instead of `read_task_record_strict()`, which allows `aiflow observe --mode dry-run` and `--mode ci` to replace `task.yaml` or append `state_recovered` when a pending `task.yaml.next` exists.

To enforce the strict zero-write contract for read-only observation evaluation (`evaluate_observation`), `TASK-0221` expands `allowed_scope` and `decision_units[0].impact_scope` to include:

- `src/aiflow/observation_service.py`
- `tests/unit/test_observation_service.py`

No Owner-only paths, Policy files, or decision schemas are added.
