"""Specification completeness and canonicalization tests."""

from __future__ import annotations

import pytest

from aiflow.errors import ContractError
from aiflow.specification import (
    assess_specification,
    normalize_specification,
    validate_specification,
)


def complete_specification() -> str:
    return (
        "# Task Specification\n\n## 目标\n\n实现可测试的冻结服务。\n\n"
        "## 范围\n\n仅修改 `src/aiflow`。\n\n## 非目标\n\n不实现远端发布。\n\n"
        "## 验收条件\n\n- `pytest` 通过。\n\n## 禁止动作\n\n不得推送远端。\n\n"
        "## 错误行为\n\n非法输入返回稳定错误码。\n\n## 回滚\n\n恢复该任务的可逆文件。\n"
    )


def test_normalization_summary_and_validation_redaction() -> None:
    spec = complete_specification()
    crlf = spec.replace("\n", "\r\n").rstrip("\r\n")
    assert (
        normalize_specification(crlf) == spec
        and assess_specification(crlf).sha256 == assess_specification(spec).sha256
    )

    res = assess_specification(spec)
    assert (
        res.valid
        and res.issues == ()
        and res.summary
        == {
            "goal": "present",
            "scope": "present",
            "acceptance": "present",
            "forbidden_actions": "present",
            "error_behavior": "present",
            "rollback": "present",
        }
    )

    with pytest.raises(ContractError) as err:
        validate_specification("## 目标\n\nTBD\n")
    assert err.value.code == "SPECIFICATION_INVALID" and "TBD" not in err.value.message


@pytest.mark.parametrize(
    ("content", "code", "section"),
    [
        ("## 目标\n\n有效\n", "SPEC_SECTION_MISSING", "scope"),
        (
            complete_specification().replace("实现可测试的冻结服务。", ""),
            "SPEC_SECTION_EMPTY",
            "goal",
        ),
        (complete_specification() + "\nTBD\n", "SPEC_PLACEHOLDER_FORBIDDEN", None),
        (
            complete_specification().replace("`pytest` 通过。", "按需处理"),
            "SPEC_UNEXECUTABLE_LANGUAGE",
            None,
        ),
        (
            complete_specification().replace("- `pytest` 通过。", "- [ ]"),
            "SPEC_ACCEPTANCE_EMPTY_CHECKBOX",
            None,
        ),
    ],
)
def test_assessment_reports_stable_non_sensitive_issues(
    content: str, code: str, section: str | None
) -> None:
    res = assess_specification(content)
    assert not res.valid and (code, section) in {(i.code, i.section) for i in res.issues}
