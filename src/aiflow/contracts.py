"""Load and validate AI Flow machine contracts."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]
from referencing import Registry, Resource

from aiflow.errors import ContractError

JsonObject = dict[str, Any]
SCHEMA_RELATIVE_DIRECTORY = Path(".ai") / "schemas"
_SCHEMA_DIRECTORY: ContextVar[Path | None] = ContextVar("schema_directory", default=None)
SCHEMA_FILES = {
    n: f"{n}.schema.json"
    for n in (
        "approval ask-options classification decision-unit event evidence mutation-evidence "
        "mutation-manifest observation observation-decision policy review-context review-record "
        "task verifier-context"
    ).split()
}


class ContractValidationError(ContractError):
    """Raised when a value does not satisfy a named machine contract."""

    def __init__(self, contract_name: str, errors: list[str]) -> None:
        self.contract_name, self.errors = contract_name, errors
        super().__init__(
            f"Invalid {contract_name} contract: {'; '.join(errors)}",
            code="CONTRACT_VALIDATION_FAILED",
            details={"contract_name": contract_name, "errors": errors},
        )


@contextmanager
def schema_directory_context(directory: Path) -> Iterator[None]:
    """Bind contract resources for one call and restore the previous context on exit."""
    token = _SCHEMA_DIRECTORY.set(directory)
    try:
        yield
    finally:
        _SCHEMA_DIRECTORY.reset(token)


def _effective_dir(schema_directory: Path | None) -> Path:
    return (
        schema_directory
        if schema_directory is not None
        else (_SCHEMA_DIRECTORY.get() or SCHEMA_RELATIVE_DIRECTORY)
    )


def load_schema(contract_name: str, schema_directory: Path | None = None) -> JsonObject:
    """Load a known contract schema without accepting arbitrary paths."""
    try:
        filename = SCHEMA_FILES[contract_name]
    except KeyError as error:
        raise KeyError(f"Unknown contract: {contract_name}") from error
    value = json.loads((_effective_dir(schema_directory) / filename).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"Schema {contract_name} must contain a JSON object")
    return value


@lru_cache(maxsize=8)
def _schema_registry(contents: tuple[bytes | None, ...]) -> Registry[Any]:
    resources = [
        (schema["$id"], Resource.from_contents(schema))
        for raw in contents
        if raw is not None
        and isinstance((schema := json.loads(raw.decode("utf-8"))), dict)
        and isinstance(schema.get("$id"), str)
    ]
    return Registry().with_resources(resources)


@lru_cache(maxsize=32)
def _compiled_validator(
    contract_name: str, root: bytes, contents: tuple[bytes | None, ...]
) -> Draft202012Validator:
    schema = json.loads(root.decode("utf-8"))
    if not isinstance(schema, dict):
        raise TypeError(f"Schema {contract_name} must contain a JSON object")
    return Draft202012Validator(
        schema, format_checker=FormatChecker(), registry=_schema_registry(contents)
    )


def _pointer(parts: Sequence[object]) -> str:
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _validator_errors(validator: Draft202012Validator, value: object) -> list[str]:
    errors: list[str] = []
    for err in validator.iter_errors(value):
        base = list(err.absolute_path)
        if err.validator == "required":
            if isinstance(err.instance, Mapping) and isinstance(err.validator_value, list):
                errors.extend(
                    f"{_pointer([*base, n])}: required property is missing"
                    for n in sorted(
                        str(x) for x in err.validator_value if str(x) not in err.instance
                    )
                )
            else:
                errors.append(f"{_pointer(base)}: required property is missing")
        elif err.validator == "additionalProperties":
            if isinstance(err.instance, Mapping) and isinstance(err.schema, Mapping):
                props = err.schema.get("properties", {})
                known = set(props) if isinstance(props, Mapping) else set()
                errors.extend(
                    f"{_pointer([*base, n])}: unexpected property"
                    for n in sorted(str(x) for x in err.instance if x not in known)
                )
            else:
                errors.append(f"{_pointer(base)}: unexpected property")
        else:
            errors.append(f"{_pointer(base)}: contract constraint failed ({err.validator})")
    return errors


def _schema_contents(directory: Path) -> dict[str, bytes | None]:
    return {
        n: (p.read_bytes() if (p := directory / fn).is_file() else None)
        for n, fn in SCHEMA_FILES.items()
    }


def _validator_from_contents(
    contract_name: str, directory: Path, contents: dict[str, bytes | None]
) -> Draft202012Validator:
    root = contents.get(contract_name)
    if root is None:
        load_schema(contract_name, directory)
        raise FileNotFoundError(directory / SCHEMA_FILES[contract_name])
    return _compiled_validator(contract_name, root, tuple(contents.values()))


@contextmanager
def contract_validation_batch(
    contract_name: str, count: int
) -> Iterator[Callable[[object], list[str]]]:
    """Validate a no-write batch against fresh resources, checking them before return."""
    active = True
    if count < 2:

        def validate_single(value: object) -> list[str]:
            if not active:
                raise ContractError("Validation batch is closed", code="CONTRACT_BATCH_CLOSED")
            return validate_contract(contract_name, value)

        try:
            yield validate_single
        finally:
            active = False
        return
    if contract_name not in SCHEMA_FILES:
        raise KeyError(contract_name)
    directory = _effective_dir(None)
    contents: dict[str, bytes | None] | None = None
    validator: Draft202012Validator | None = None

    def validate(value: object) -> list[str]:
        nonlocal contents, validator
        if not active:
            raise ContractError("Validation batch is closed", code="CONTRACT_BATCH_CLOSED")
        if validator is None:
            contents = _schema_contents(directory)
            validator = _validator_from_contents(contract_name, directory, contents)
        return sorted(
            set(_validator_errors(validator, value) + _cross_field_errors(contract_name, value))
        )

    try:
        yield validate
        if contents is not None and _schema_contents(directory) != contents:
            raise ContractError(
                "Contract resources changed during validation", code="CONTRACT_RESOURCES_CHANGED"
            )
    finally:
        active = False


def _cross_field_errors(contract_name: str, value: object) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    errors: list[str] = []
    if contract_name == "ask-options" and isinstance((opts := value.get("options")), list):
        if sum(1 for o in opts if isinstance(o, Mapping) and o.get("recommended") is True) > 1:
            errors.append("/options: at most one option may be recommended")
    if contract_name == "evidence":
        mode = value.get("mode")
        if mode == "ci" and "attestation_head" not in value:
            errors.append("/attestation_head: required for CI evidence")
        if mode == "ci" and value.get("attestation_governance_only") is not True:
            errors.append(
                "/attestation_governance_only: CI evidence requires governance-only attestation"
            )
        if mode == "local" and (
            "attestation_head" in value or "attestation_governance_only" in value
        ):
            errors.append("/mode: local evidence cannot claim CI attestation")
        checks = value.get("checks")
        if value.get("conclusion") == "passed" and isinstance(checks, list):
            req = [c for c in checks if isinstance(c, Mapping) and c.get("required") is True]
            if (
                not checks
                or not req
                or any(
                    isinstance(c, Mapping)
                    and c.get("required") is True
                    and c.get("status") != "passed"
                    for c in checks
                )
            ):
                errors.append("/conclusion: passed evidence contains an incomplete required check")
    return errors


def _validate_contract_with_schema_directory(
    contract_name: str, value: object, schema_directory: Path
) -> list[str]:
    validator = _validator_from_contents(
        contract_name, schema_directory, _schema_contents(schema_directory)
    )
    return sorted(
        set(_validator_errors(validator, value) + _cross_field_errors(contract_name, value))
    )


def validate_contract(contract_name: str, value: object) -> list[str]:
    """Return stable, JSON Pointer-addressed validation errors."""
    return _validate_contract_with_schema_directory(contract_name, value, _effective_dir(None))


def require_valid_contract_with_schema_directory(
    contract_name: str, value: object, schema_directory: Path
) -> None:
    if errors := _validate_contract_with_schema_directory(contract_name, value, schema_directory):
        raise ContractValidationError(contract_name, errors)


_require_valid_contract_with_schema_directory = require_valid_contract_with_schema_directory


def require_valid_contract(contract_name: str, value: object) -> None:
    """Raise a domain exception when a value violates the fixed local contract."""
    if errors := validate_contract(contract_name, value):
        raise ContractValidationError(contract_name, errors)


def validate_task_event_consistency(
    task: Mapping[str, object], events: Sequence[Mapping[str, object]]
) -> list[str]:
    """Verify that a materialized task matches the last recorded event."""
    return (
        ["/current_state: does not match the last event to_state"]
        if events and task.get("current_state") != events[-1].get("to_state")
        else []
    )
