# Escalation Resolution (`spec_changed`)

- Escalated on `spec_changed` because `tests/integration/test_showcase_dashboard.py` unconditionally asserted `F1["status"] == "PASS"` (`zero_inflight_tasks == True`), which is inherently false on any open governed PR branch before post-merge `aiflow close`.
- Kept `examples/showcase/evaluate_readiness.py` `F1` (`zero_inflight_tasks`) strictly unweakened so freeze eligibility still requires zero active in-flight tasks on `main`.
- Added `tests/integration/test_showcase_dashboard.py` to `TASK-0214` `allowed_scope`, `decision_units[0].impact_scope`, and `spec.md` (9 scoped files total), asserting `F2..F7` are `PASS`, all 8 static `F1` engine checks are `True`, and `F1["status"] == ("PASS" if F1["details"]["zero_inflight_tasks"] else "GAP")`.
