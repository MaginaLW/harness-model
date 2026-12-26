"""Unit tests for non-overwriting external Python candidate policy rendering."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from aiflow import cli, codex_permissions, initialization
from aiflow.contracts import schema_directory_context
from aiflow.errors import AiflowError, ContractError
from aiflow.policy import POLICY_FILES, load_policy_bundle
from aiflow.resource_bundle import build_bundle
from aiflow.verification import PYTEST_CHECK_IDS, VerificationContext, parse_verification_plan
from tests._support import run_git

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def policy_render_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("render-bundle")
    manifest, resources = build_bundle(ROOT)
    for rel, data in resources.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def sample_python_repo_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("external-python-seed")
    run_git(root, "init", "--template=", "-b", "main", str(root))
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample-pkg"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (root / "src/sample_pkg").mkdir(parents=True)
    (root / "src/sample_pkg/__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-m", "seed")
    return root


def _rewrite_manifest(bundle: Path) -> None:
    m = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    for e in m["files"]:
        d = (bundle / e["path"]).read_bytes()
        e["size"], e["sha256"] = len(d), hashlib.sha256(d).hexdigest()
    (bundle / "manifest.json").write_text(json.dumps(m), encoding="utf-8")


def _err(
    out: Path, code: str, *, cov: object = "pkg", src: object = None, bundle: Path | None = None
) -> None:
    with pytest.raises(AiflowError) as caught:
        initialization.render_python_policy(
            out, cov_target=cov, sources=["src/pkg"] if src is None else src, bundle_root=bundle
        )  # type: ignore[arg-type]
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("cov_target", "raw_sources", "expected_sources"),
    [
        ("sample_pkg", ["src/sample_pkg"], ["src/sample_pkg"]),
        (
            "pkg.subpkg",
            ("packages/core", "packages/cli", "packages/core"),
            ["packages/core", "packages/cli"],
        ),
    ],
)
def test_render_python_policy_valid_single_multi_and_dedup(
    tmp_path: Path,
    policy_render_bundle: Path,
    cov_target: str,
    raw_sources: list[str] | tuple[str, ...],
    expected_sources: list[str],
) -> None:
    out = tmp_path / "rendered-policy"
    s = initialization.render_python_policy(
        out, cov_target=cov_target, sources=raw_sources, bundle_root=policy_render_bundle
    )
    assert (s["schema_version"], s["kind"], s["policy_version"]) == (
        "1.0",
        "aiflow-rendered-python-policy",
        "2.6.0",
    )
    assert (s["cov_target"], s["sources"]) == (cov_target, expected_sources) and [
        e["path"] for e in s["files"]
    ] == sorted(POLICY_FILES)
    for fn in ("routing.yaml", "permissions.yaml"):
        assert (out / fn).read_bytes() == (policy_render_bundle / "policy" / fn).read_bytes()

    seed_hr = yaml.safe_load(
        (policy_render_bundle / "policy/hard-rules.yaml").read_text(encoding="utf-8")
    )
    seed_gov = next(r for r in seed_hr["rules"] if r["id"] == "HARD-REVIEW-GOVERNANCE-SURFACE")[
        "conditions"
    ][0]["value"]
    raw_hr = (out / "hard-rules.yaml").read_bytes()
    assert b"\r" not in raw_hr
    rendered_hr = yaml.safe_load(raw_hr.decode("utf-8"))
    rendered_gov = next(
        r for r in rendered_hr["rules"] if r["id"] == "HARD-REVIEW-GOVERNANCE-SURFACE"
    )["conditions"][0]["value"]
    assert "src/aiflow/**" not in rendered_gov
    assert rendered_gov == [p for p in seed_gov if p != "src/aiflow/**"]

    raw = (out / "verification-levels.yaml").read_bytes()
    assert b"\r" not in raw
    levels = {lvl["id"]: lvl for lvl in yaml.safe_load(raw.decode("utf-8"))["levels"]}
    tail = [a for x in expected_sources for a in ("--source", x)]
    for lid in ("V1", "V2"):
        by_id = {c["id"]: c for c in levels[lid]["checks"]}
        for cid in PYTEST_CHECK_IDS & set(by_id):
            assert (
                f"--cov={cov_target}" in by_id[cid]["command"]
                and "--cov=aiflow" not in by_id[cid]["command"]
            )
        assert by_id["diff_coverage"]["command"] == [
            "{python}",
            "-m",
            "aiflow.coverage_check",
            "--run-dir",
            "{run_dir}",
            "--base",
            "{base_commit}",
            *tail,
        ]

    with schema_directory_context(policy_render_bundle / "schemas"):
        loaded = load_policy_bundle(tmp_path, policy_directory=out)
        assert loaded.sha256 == s["semantic_sha256"]
        ro_paths = codex_permissions.extract_governed_readonly_paths(loaded)
        assert "src/aiflow" not in ro_paths and ".ai" in ro_paths and ".github" in ro_paths
        ctx = VerificationContext(tmp_path, "TASK-0001", "0" * 40, "0" * 40, "python", "init")
        for lid in ("V0", "V1", "V2"):
            assert parse_verification_plan(
                loaded, ctx, level=lid, tool_available=lambda _: True
            ).valid


def test_render_python_policy_input_and_path_rejections(
    tmp_path: Path, policy_render_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    for bad_cov in ("", "../bad", "pkg\\sub", "--flag", "123bad", 123):
        _err(
            out,
            "INITIALIZATION_PYTHON_COV_TARGET_INVALID",
            cov=bad_cov,
            bundle=policy_render_bundle,
        )
    for bad_src in ([], "src/pkg", [""], ["/abs/src"], ["src/../escape"], ["src with space"]):
        _err(out, "INITIALIZATION_PYTHON_SOURCE_INVALID", src=bad_src, bundle=policy_render_bundle)
    assert not out.exists()

    nested = tmp_path / "nested"
    nested.mkdir()
    _err(nested / ".." / "out", "INITIALIZATION_OUTPUT_PATH_INVALID", bundle=policy_render_bundle)
    edir = tmp_path / "edir"
    edir.mkdir()
    (edir / "keep.txt").write_bytes(b"preserve")
    _err(edir, "INITIALIZATION_OUTPUT_EXISTS", bundle=policy_render_bundle)
    assert (edir / "keep.txt").read_bytes() == b"preserve"
    _err(tmp_path / "missing/out", "INITIALIZATION_PATH_UNAVAILABLE", bundle=policy_render_bundle)
    fp = tmp_path / "fp"
    fp.write_bytes(b"f")
    _err(fp / "out", "INITIALIZATION_PATH_TYPE", bundle=policy_render_bundle)

    rp = tmp_path / "reparse"
    rp.mkdir()
    orig_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda s: (
            SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0x400, st_nlink=1)
            if s == rp
            else orig_lstat(s)
        ),
    )
    _err(rp / "out", "INITIALIZATION_PATH_LINK", bundle=policy_render_bundle)


def test_render_python_policy_bad_bundles_and_write_failures(
    tmp_path: Path, policy_render_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    _err(out, "INITIALIZATION_PATH_UNAVAILABLE", bundle=tmp_path / "missing-bundle")
    cb = tmp_path / "corrupt"
    shutil.copytree(policy_render_bundle, cb)
    (cb / "policy/routing.yaml").write_text("corrupted: true\n", encoding="utf-8")
    _err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=cb)

    mcb = tmp_path / "missing-cov"
    shutil.copytree(policy_render_bundle, mcb)
    vp = mcb / "policy/verification-levels.yaml"
    vd = yaml.safe_load(vp.read_text(encoding="utf-8"))
    vd["levels"][1]["checks"][5]["command"] = ["{python}", "-m", "pytest", "--cov=other"]
    vp.write_text(yaml.safe_dump(vd, sort_keys=False), encoding="utf-8")
    _rewrite_manifest(mcb)
    _err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=mcb)

    bd = tmp_path / "bad-ver"
    shutil.copytree(policy_render_bundle, bd)
    (bd / "policy/verification-levels.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "policy_version": "2.6.0",
                "policy_kind": "verification_levels",
                "levels": "bad",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _rewrite_manifest(bd)
    _err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=bd)

    monkeypatch.setattr(
        initialization, "files", lambda _pkg: SimpleNamespace(joinpath=lambda _n: object())
    )
    _err(out, "INITIALIZATION_BUNDLE_FILESYSTEM_REQUIRED", bundle=None)
    monkeypatch.undo()

    monkeypatch.setattr(
        initialization,
        "parse_verification_plan",
        lambda *_a, **_k: (_ for _ in ()).throw(
            ContractError("f", code="VERIFICATION_POLICY_INVALID")
        ),
    )
    _err(out, "VERIFICATION_POLICY_INVALID", bundle=policy_render_bundle)
    monkeypatch.undo()

    real_mkdir, real_open = os.mkdir, open
    for exc, code in [
        (FileExistsError("race"), "INITIALIZATION_OUTPUT_EXISTS"),
        (PermissionError("denied"), "INITIALIZATION_WRITE_FAILED"),
    ]:
        monkeypatch.setattr(
            initialization.os,
            "mkdir",
            lambda p, *a, e=exc: (
                (_ for _ in ()).throw(e) if Path(p) == out.absolute() else real_mkdir(p, *a)
            ),
        )
        _err(out, code, bundle=policy_render_bundle)
    monkeypatch.undo()
    monkeypatch.setattr(
        "builtins.open",
        lambda f, m="r", *a, **k: (
            (_ for _ in ()).throw(OSError("full"))
            if m == "xb" and Path(f).parent == out.absolute()
            else real_open(f, m, *a, **k)
        ),
    )
    _err(out, "INITIALIZATION_WRITE_FAILED", bundle=policy_render_bundle)


def test_render_python_policy_cli_and_preview_apply_migration_integration(
    tmp_path: Path,
    policy_render_bundle: Path,
    sample_python_repo_seed: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pdir = tmp_path / "outside/rendered-policy"
    pdir.parent.mkdir()
    argv = [
        "init",
        "render-python-policy",
        "--output-dir",
        str(pdir),
        "--cov-target",
        "sample_pkg",
        "--source",
        "src/sample_pkg",
        "--source",
        "src/sample_pkg",
        "--bundle-root",
        str(policy_render_bundle),
    ]
    assert cli.main(argv) == 0 and json.loads(capsys.readouterr().out)["sources"] == [
        "src/sample_pkg"
    ]
    assert cli.main(argv) == 1 and "OUTPUT_EXISTS" in capsys.readouterr().err

    repo = tmp_path / "target-repo"
    shutil.copytree(sample_python_repo_seed, repo)
    prev = initialization.preview_initialization(
        repo, bundle_root=policy_render_bundle, policy_directory=pdir
    )
    review = {
        "schema_version": "1.0",
        "kind": "aiflow-policy-review",
        "preview_sha256": prev["preview_sha256"],
        "repository_id": prev["repository_id"],
        "profile": prev["profile"],
        "policy_version": prev["policy"]["policy_version"],
        "policies": [{"path": e["path"], "sha256": e["sha256"]} for e in prev["policy"]["files"]],
        "reviewer": "independent-reviewer",
        "outcome": "APPROVE",
    }
    assert (
        initialization.apply_initialization(
            repo, prev, review, bundle_root=policy_render_bundle, policy_directory=pdir
        )["phase"]
        == "installed"
    )
    mig = initialization.plan_initialization_migration(
        repo, bundle_root=policy_render_bundle, policy_directory=pdir
    )
    assert mig["read_only"] is True and all(i["status"] == "unchanged" for i in mig["files"])


def test_render_hard_rules_policy_rejects_malformed_and_preserves_aliases(
    tmp_path: Path, policy_render_bundle: Path
) -> None:
    seed_hr_raw = (policy_render_bundle / "policy/hard-rules.yaml").read_bytes()
    base_hr = yaml.safe_load(seed_hr_raw.decode("utf-8"))

    # Direct unit test of parser errors (invalid UTF-8, invalid YAML, recursive merge).
    for bad_raw in (
        b"\xff\xfe",
        b"rules: [unclosed",
        b"a: &loop\n  <<: *loop\n",
        b"- not-a-dict\n",
        b"rules: not-a-list\n",
    ):
        with pytest.raises(AiflowError) as caught:
            initialization._render_hard_rules_policy(bad_raw)
        assert caught.value.code == "INITIALIZATION_BUNDLE_OR_POLICY_INVALID"

    # YAML anchor/alias sharing the path list must not be mutated in place.
    aliased_yaml = (
        "schema_version: '1.0'\n"
        "policy_version: '2.6.0'\n"
        "policy_kind: hard_rules\n"
        "shared: &shared_paths\n"
        "  - .ai/**\n"
        "  - src/aiflow/**\n"
        "rules:\n"
        "  - id: HARD-REVIEW-GOVERNANCE-SURFACE\n"
        "    conditions:\n"
        "      - field: impact_scope\n"
        "        operator: overlaps_paths\n"
        "        value: *shared_paths\n"
    ).encode("utf-8")
    aliased_out = yaml.safe_load(
        initialization._render_hard_rules_policy(aliased_yaml).decode("utf-8")
    )
    assert aliased_out["shared"] == [".ai/**", "src/aiflow/**"]
    assert aliased_out["rules"][0]["conditions"][0]["value"] == [".ai/**"]

    # Mutated bundle cases through render_python_policy must fail closed without writing output.
    def _case(name: str, mutate: object) -> None:
        bdir = tmp_path / f"hr-{name}"
        shutil.copytree(policy_render_bundle, bdir)
        doc = yaml.safe_load(seed_hr_raw.decode("utf-8"))
        assert callable(mutate)
        mutate(doc)
        (bdir / "policy/hard-rules.yaml").write_bytes(
            yaml.safe_dump(doc, sort_keys=False).replace("\r\n", "\n").encode("utf-8")
        )
        _rewrite_manifest(bdir)
        initialization._rb.read_bundle(bdir)
        out = tmp_path / f"out-{name}"
        _err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=bdir)
        assert not out.exists()

    def _gov(doc: dict[str, object]) -> dict[str, object]:
        rules = doc["rules"]
        assert isinstance(rules, list)
        return next(r for r in rules if r["id"] == "HARD-REVIEW-GOVERNANCE-SURFACE")

    _case(
        "missing-rule",
        lambda d: d["rules"].__setitem__(
            slice(None), [r for r in d["rules"] if r["id"] != "HARD-REVIEW-GOVERNANCE-SURFACE"]
        ),
    )
    _case("dup-rule", lambda d: d["rules"].append(dict(_gov(d))))
    _case("bad-conds", lambda d: _gov(d).__setitem__("conditions", "bad"))
    _case("missing-cond", lambda d: _gov(d).__setitem__("conditions", []))
    _case(
        "non-list-val",
        lambda d: _gov(d)["conditions"][0].__setitem__("value", "src/aiflow/**"),  # type: ignore[index]
    )
    _case(
        "non-str-item",
        lambda d: _gov(d)["conditions"][0].__setitem__("value", [123, "src/aiflow/**"]),  # type: ignore[index]
    )
    _case(
        "empty-str-item",
        lambda d: _gov(d)["conditions"][0].__setitem__("value", ["", "src/aiflow/**"]),  # type: ignore[index]
    )
    _case(
        "missing-aiflow",
        lambda d: _gov(d)["conditions"][0].__setitem__("value", [".ai/**"]),  # type: ignore[index]
    )
    _case(
        "dup-aiflow",
        lambda d: _gov(d)["conditions"][0]["value"].append("src/aiflow/**"),  # type: ignore[index]
    )
    _case(
        "empty-after",
        lambda d: _gov(d)["conditions"][0].__setitem__("value", ["src/aiflow/**"]),  # type: ignore[index]
    )
    assert isinstance(base_hr["rules"], list)
