"""Safe loading and semantic hashing for AI Flow Policy documents."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from aiflow.contracts import contract_validation_batch, validate_contract
from aiflow.document_parsing import load_yaml_text
from aiflow.errors import ContractError, PolicyError
from aiflow.storage import canonical_json_bytes, canonical_sha256

POLICY_FILES: Mapping[str, str] = {
    "hard-rules.yaml": "hard_rules",
    "routing.yaml": "routing",
    "verification-levels.yaml": "verification_levels",
    "permissions.yaml": "permissions",
}
NODE_POLICY_VERSION, NODE_PROFILE_ID, NODE_PROFILE_REVISION = "3.1.0", "agent-bridge-node", 1
NODE_V2_POLICY_VERSION, NODE_V2_PROFILE_REVISION = "3.2.0", 2
_N_EXTRAS = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
NODE_V0_CHECKS = tuple(
    {
        "id": i,
        "required": True,
        "timeout_seconds": 30
        if i in {"contract", "scope", "smoke", "diff_whitespace"}
        else (300 if i == "node_build" else 600),
    }
    for i in ("contract", "scope", "smoke", "node_build", "node_check", "diff_whitespace")
)
NODE_V1_CHECKS = NODE_V0_CHECKS + (
    {"id": "ts_coverage", "required": True, "timeout_seconds": 600},
    {"id": "ts_total_lines", "required": True, "timeout_seconds": 30, "threshold": 85},
    {"id": "ts_diff_lines", "required": True, "timeout_seconds": 30, "threshold": 90},
)
NODE_V0_CHECK_IDS = tuple(str(c["id"]) for c in NODE_V0_CHECKS)
NODE_V1_CHECK_IDS = tuple(str(c["id"]) for c in NODE_V1_CHECKS)
NODE_V2_CHECKS = NODE_V1_CHECKS + tuple(
    {"id": cid, "required": True, "timeout_seconds": 30} for cid in _N_EXTRAS
)
NODE_V2_CHECK_IDS = tuple(str(c["id"]) for c in NODE_V2_CHECKS)


@dataclass(frozen=True)
class PolicyBundle:
    """A complete, validated Policy set and its canonical semantic digest."""

    documents: dict[str, dict[str, Any]]
    policy_version: str
    sha256: str


@dataclass(frozen=True)
class ActionPermission:
    """One Policy-derived automatic action permission decision."""

    action: str
    allowed_automatically: bool
    required_approval: str | None = None
    rule_id: str | None = None


class UniqueKeyLoader(yaml.SafeLoader):
    """Reject ambiguous mappings in the permissions Policy, including nested ones."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._checked_mappings: set[yaml.MappingNode] = set()
        self._flattening_mappings: set[yaml.MappingNode] = set()

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        def ctor_err(msg: str, mark: Any) -> yaml.constructor.ConstructorError:
            return yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark, msg, mark
            )

        if node in self._flattening_mappings:
            raise ctor_err("found a recursive merge", node.start_mark)
        if node in self._checked_mappings:
            return
        self._checked_mappings.add(node)
        keys: set[Any] = set()
        merge_key = object()
        for key_node, _ in node.value:
            key = (
                merge_key
                if key_node.tag == "tag:yaml.org,2002:merge"
                else "="
                if key_node.tag == "tag:yaml.org,2002:value"
                else self.construct_object(key_node)
            )
            try:
                dup = key in keys
                keys.add(key)
            except TypeError as error:
                raise ctor_err("found an unhashable key", key_node.start_mark) from error
            if dup:
                raise ctor_err("found a duplicate key", key_node.start_mark)
        self._flattening_mappings.add(node)
        try:
            super().flatten_mapping(node)
        finally:
            self._flattening_mappings.remove(node)


def evaluate_action_permission(bundle: PolicyBundle, action: str) -> ActionPermission:
    """Evaluate one normalized action without performing it or consuming approval."""
    norm = action.strip().casefold()
    _req(bool(norm), "Action category is required", "POLICY_ACTION_INVALID")
    rules = bundle.documents["permissions.yaml"]["rules"]
    matching = [r for r in rules if str(r["action"]).casefold() == norm]
    if matching:
        r = matching[0]
        return ActionPermission(
            norm, r["effect"] != "deny_automatic", str(r["required_approval"]), str(r["id"])
        )
    allowed = bundle.documents["permissions.yaml"].get("allowed_automatic_actions", [])
    if isinstance(allowed, list) and norm in allowed:
        return ActionPermission(norm, True, rule_id="PERMISSION-ALLOW-AUTOMATIC")
    return ActionPermission(norm, False, rule_id="PERMISSION-DEFAULT-DENY")


def _req(cond: bool, message: str, code: str, **details: Any) -> None:
    if not cond:
        raise PolicyError(message, code=code, details=details or None)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _policy_root(repository_root: Path, policy_directory: Path | None) -> Path:
    repo = repository_root.resolve()
    root = (policy_directory if policy_directory is not None else repo / ".ai" / "policy").resolve()
    _req(
        policy_directory is not None or _is_within(root, repo),
        "Policy root escapes the repository",
        "POLICY_PATH_ESCAPE",
    )
    _req(root.is_dir(), "Policy root is missing", "POLICY_ROOT_MISSING")
    return root


def _load_document(
    root: Path, filename: str, expected_kind: str, validate: Callable[[object], list[str]]
) -> dict[str, Any]:
    path = root / filename
    _req(path.exists(), "Required Policy file is missing", "POLICY_FILE_MISSING", filename=filename)
    _req(
        _is_within(path.resolve(), root),
        "Policy file symlink escapes the Policy root",
        "POLICY_PATH_ESCAPE",
        filename=filename,
    )
    try:
        text = path.read_text(encoding="utf-8")
        value = (
            yaml.load(text, Loader=UniqueKeyLoader)
            if filename == "permissions.yaml"
            else load_yaml_text(text)
        )
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise PolicyError(
            "Could not read or parse Policy file",
            code="POLICY_READ_FAILED",
            details={"filename": filename},
        ) from error
    _req(
        isinstance(value, dict),
        "Policy document must be an object",
        "POLICY_SCHEMA_INVALID",
        filename=filename,
    )
    assert isinstance(value, dict)
    ver = value.get("policy_version")
    bad_v3 = (
        isinstance(ver, str)
        and ver.split(".", 1)[0] == "3"
        and ver not in {NODE_POLICY_VERSION, NODE_V2_POLICY_VERSION}
    )
    _req(not bad_v3, "Policy version is unsupported", "POLICY_LEVEL_INVALID")
    errors = validate(value)
    _req(
        not errors,
        "Policy document does not satisfy its Schema",
        "POLICY_SCHEMA_INVALID",
        filename=filename,
        errors=errors,
    )
    _req(
        value.get("policy_kind") == expected_kind,
        "Policy kind does not match its fixed file name",
        "POLICY_KIND_MISMATCH",
        filename=filename,
    )
    return value


def _validate_cross_file(documents: dict[str, dict[str, Any]]) -> str:
    versions = {doc["policy_version"] for doc in documents.values()}
    _req(len(versions) == 1, "Policy versions do not match", "POLICY_VERSION_MISMATCH")
    rules = [
        r
        for doc in documents.values()
        if isinstance((rs := doc.get("rules", [])), list)
        for r in rs
        if isinstance(r, Mapping)
    ]
    default = documents["routing.yaml"]["default_route"]
    ids = [r.get("id") for r in rules] + [default["id"]]
    priorities = [r.get("priority") for r in rules] + [default["priority"]]
    _req(
        len(ids) == len(set(ids)),
        "Policy rule IDs must be globally unique",
        "POLICY_RULE_ID_DUPLICATE",
    )
    _req(
        len(priorities) == len(set(priorities)),
        "Policy priorities must be globally unique",
        "POLICY_RULE_PRIORITY_DUPLICATE",
    )
    safety = [
        int(r["priority"])
        for fn in ("hard-rules.yaml", "routing.yaml")
        for r in documents[fn].get("rules", [])
    ]
    _req(
        default.get("id") == "ROUTE-DEFAULT-REVIEW" and default.get("route") == "REVIEW",
        "Default REVIEW rule is invalid",
        "POLICY_DEFAULT_REVIEW_INVALID",
    )
    _req(
        not safety or int(default["priority"]) < min(safety),
        "Default REVIEW rule must follow explicit safety rules",
        "POLICY_DEFAULT_REVIEW_ORDER_INVALID",
    )
    perms = documents["permissions.yaml"]
    forbidden, perm_rules = set(perms["forbidden_automatic_actions"]), perms["rules"]
    perm_actions, allowed = (
        {r["action"] for r in perm_rules},
        perms.get("allowed_automatic_actions", []),
    )
    perm_ok = (
        isinstance(allowed, list)
        and forbidden == perm_actions
        and len(perm_actions) == len(perm_rules)
        and not forbidden.intersection(allowed)
    )
    _req(
        perm_ok,
        "Every forbidden action must have exactly one permission rule",
        "POLICY_PERMISSION_REFERENCE_INVALID",
    )
    levels = documents["verification-levels.yaml"]["levels"]
    level_ids = [lvl["id"] for lvl in levels]
    version = str(next(iter(versions)))
    major = version.split(".", maxsplit=1)[0]
    if is_node_policy_candidate(documents):
        _req(
            version in {NODE_POLICY_VERSION, NODE_V2_POLICY_VERSION},
            "Node Policy version is invalid",
            "POLICY_LEVEL_INVALID",
        )
        node_v2 = version == NODE_V2_POLICY_VERSION
        _req(
            not node_v2 or level_ids == ["V0", "V1", "V2"],
            "Node V2 levels are invalid",
            "POLICY_LEVEL_INVALID",
        )
        expected: dict[str, Any] = {
            "schema_version": "1.0",
            "policy_version": version,
            "policy_kind": "verification_levels",
            "profile": {
                "id": NODE_PROFILE_ID,
                "revision": NODE_V2_PROFILE_REVISION if node_v2 else NODE_PROFILE_REVISION,
            },
            "levels": [
                {"id": "V0", "checks": list(NODE_V0_CHECKS)},
                {"id": "V1", "checks": list(NODE_V1_CHECKS)},
            ],
        }
        node_doc = documents["verification-levels.yaml"]
        if node_v2:
            expected["levels"].append({"id": "V2"})
            node_doc = {
                **node_doc,
                "levels": [*levels[:2], {k: v for k, v in levels[2].items() if k != "checks"}],
            }
        # Canonical bytes preserve integer types: 1, true and 1.0 are distinct.
        node_ok = (
            all(type(p) is int for p in priorities)
            and all(
                "profile" not in doc
                for name, doc in documents.items()
                if name != "verification-levels.yaml"
            )
            and _canonical(node_doc) == _canonical(expected)
        )
        _req(node_ok, "Node Policy contract is invalid", "POLICY_LEVEL_INVALID")
        if node_v2:
            node_v2_checks = levels[2]["checks"]
            node_v2_extras = (
                "acceptance",
                "integration",
                "targeted_mutation",
                "independent_verifier",
            )
            if (
                _canonical(node_v2_checks[: len(NODE_V1_CHECKS)])
                != _canonical(list(NODE_V1_CHECKS))
                or tuple(check["id"] for check in node_v2_checks[len(NODE_V1_CHECKS) :])
                != node_v2_extras
                or any(
                    check["required"] is not True for check in node_v2_checks[len(NODE_V1_CHECKS) :]
                )
            ):
                raise PolicyError(
                    "Node V2 must retain V1 and its required extras",
                    code="POLICY_CHECK_REFERENCE_INVALID",
                )
            decls = {c["id"]: c for c in NODE_V2_CHECKS[len(NODE_V1_CHECKS) :]}
            _req(
                all(
                    _canonical(c) == _canonical(decls.get(c["id"]))
                    for c in node_v2_checks[len(NODE_V1_CHECKS) :]
                ),
                "Node V2 declarations are invalid",
                "POLICY_LEVEL_INVALID",
            )
        return version

    _req(major in {"1", "2"}, "Policy version is unsupported", "POLICY_LEVEL_INVALID")
    _req(
        level_ids == (["V0", "V1"] if major == "1" else ["V0", "V1", "V2"]),
        "Policy verification levels are missing, duplicated, unknown, or unordered",
        "POLICY_LEVEL_INVALID",
    )
    by_level = {lvl["id"]: lvl for lvl in levels}
    check_sets: dict[str, set[str]] = {}
    for lid, lvl in by_level.items():
        cids = [c["id"] for c in lvl["checks"]]
        _req(
            len(cids) == len(set(cids)),
            "Verification checks must be unique within a level",
            "POLICY_CHECK_DUPLICATE",
        )
        check_sets[lid] = set(cids)
    _req(
        check_sets["V0"].issubset(check_sets["V1"]),
        "V1 must include every V0 check",
        "POLICY_CHECK_REFERENCE_INVALID",
    )
    v0_checks, v1_checks = by_level["V0"]["checks"], by_level["V1"]["checks"]
    _req(
        v1_checks[: len(v0_checks)] == v0_checks,
        "V1 must retain the complete V0 check prefix",
        "POLICY_CHECK_REFERENCE_INVALID",
    )
    if major == "2":
        v2_checks = by_level["V2"]["checks"]
        extras = ("acceptance", "integration", "targeted_mutation", "independent_verifier")
        if (
            v2_checks[: len(v1_checks)] != v1_checks
            or tuple(check["id"] for check in v2_checks[len(v1_checks) :]) != extras
            or any(check["required"] is not True for check in v2_checks[len(v1_checks) :])
        ):
            raise PolicyError(
                "V2 must retain V1 and add the required checks in fixed order",
                code="POLICY_CHECK_REFERENCE_INVALID",
            )
    return version


def _canonical(value: object) -> bytes:
    return canonical_json_bytes(value, allow_nan=False)


def _digest(documents: Mapping[str, Mapping[str, Any]]) -> str:
    return canonical_sha256({fn: documents[fn] for fn in POLICY_FILES})


def is_node_policy_candidate(documents: Mapping[str, Mapping[str, Any]]) -> bool:
    """Recognize Node-shaped inputs for rejection, without trusting their contract."""
    return any(
        "profile" in d or str(d.get("policy_version", "")).split(".", 1)[0] == "3"
        for d in documents.values()
    )


def is_node_policy(bundle: PolicyBundle) -> bool:
    """Accept only a complete, validated, digest-matched closed Node bundle."""
    if bundle.policy_version not in {NODE_POLICY_VERSION, NODE_V2_POLICY_VERSION} or set(
        bundle.documents
    ) != set(POLICY_FILES):
        return False
    try:
        return (
            not any(validate_contract("policy", d) for d in bundle.documents.values())
            and _validate_cross_file(bundle.documents) == bundle.policy_version
            and _digest(bundle.documents) == bundle.sha256
        )
    except (PolicyError, OSError, KeyError, TypeError, ValueError, RecursionError):
        return False


def load_trusted_policy(repository_root: Path) -> tuple[PolicyBundle, bool]:
    """Load the active Policy bundle and reject untrusted Node-shaped inputs."""
    policy = load_policy_bundle(repository_root)
    node_policy = is_node_policy_candidate(policy.documents)
    if node_policy and not is_node_policy(policy):
        raise ContractError("Node Policy cannot be trusted", code="POLICY_NODE_INVALID")
    return policy, node_policy


def load_policy_bundle(
    repository_root: Path, *, policy_directory: Path | None = None
) -> PolicyBundle:
    """Load the four fixed Policy files and reject unsafe or contradictory input."""
    if policy_directory is None:
        from aiflow.initialization import require_initialization_ready

        require_initialization_ready(repository_root)
    root = _policy_root(repository_root, policy_directory)
    stems = {Path(fn).stem.casefold() for fn in POLICY_FILES}
    try:
        for entry in root.iterdir():
            conflict = (
                entry.is_file()
                and entry.name not in POLICY_FILES
                and entry.stem.casefold() in stems
            )
            _req(
                not conflict,
                "Policy directory contains a conflicting file name",
                "POLICY_FILE_CONFLICT",
                filename=entry.name,
            )
    except OSError as error:
        raise PolicyError(
            "Could not inspect Policy directory", code="POLICY_READ_FAILED"
        ) from error
    with contract_validation_batch("policy", len(POLICY_FILES)) as validate:
        docs = {fn: _load_document(root, fn, kind, validate) for fn, kind in POLICY_FILES.items()}
        ver = _validate_cross_file(docs)
    return PolicyBundle(documents=docs, policy_version=ver, sha256=_digest(docs))
