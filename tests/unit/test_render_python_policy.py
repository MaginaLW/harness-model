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

from aiflow import cli, initialization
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
    (root / "src" / "sample_pkg").mkdir(parents=True)
    (root / "src" / "sample_pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "seed",
    )
    return root


def _rewrite_manifest(bundle: Path) -> None:
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        data = (bundle / entry["path"]).read_bytes()
        entry["size"], entry["sha256"] = len(data), hashlib.sha256(data).hexdigest()
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _expect_render_err(
    out: Path, code: str, *, cov: object = "pkg", sources: object = None, bundle: Path | None = None
) -> None:
    with pytest.raises(AiflowError) as caught:
        initialization.render_python_policy(
            out,
            cov_target=cov,
            sources=sources if sources is not None else ["src/pkg"],
            bundle_root=bundle,
        )  # type: ignore[arg-type]
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("cov_target", "raw_sources", "expected_sources"),
    [
        ("sample_pkg", ["src/sample_pkg"], ["src/sample_pkg"]),
        ("src/sample_pkg", ["src/pkg_a", "src/pkg_b", "src/pkg_a"], ["src/pkg_a", "src/pkg_b"]),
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
    summary = initialization.render_python_policy(
        out, cov_target=cov_target, sources=raw_sources, bundle_root=policy_render_bundle
    )
    assert (summary["schema_version"], summary["kind"], summary["policy_version"]) == (
        "1.0",
        "aiflow-rendered-python-policy",
        "2.6.0",
    )
    assert (summary["cov_target"], summary["sources"]) == (cov_target, expected_sources)
    assert [e["path"] for e in summary["files"]] == sorted(POLICY_FILES)
    for fn in ("hard-rules.yaml", "routing.yaml", "permissions.yaml"):
        assert (out / fn).read_bytes() == (policy_render_bundle / "policy" / fn).read_bytes()

    raw = (out / "verification-levels.yaml").read_bytes()
    assert b"\r" not in raw
    levels = {lvl["id"]: lvl for lvl in yaml.safe_load(raw.decode("utf-8"))["levels"]}
    assert list(levels) == ["V0", "V1", "V2"]
    tail = [a for src in expected_sources for a in ("--source", src)]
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
        assert loaded.sha256 == summary["semantic_sha256"]
        ctx = VerificationContext(tmp_path, "TASK-0001", "0" * 40, "0" * 40, "python", "init")
        for lid in ("V0", "V1", "V2"):
            assert parse_verification_plan(
                loaded, ctx, level=lid, tool_available=lambda _: True
            ).valid
    for e in summary["files"]:
        d = (out / e["path"]).read_bytes()
        assert (e["size"], e["sha256"]) == (len(d), hashlib.sha256(d).hexdigest())


@pytest.mark.parametrize(
    "bad_cov",
    ["", "../bad", "src/../bad", "a..b", "/abs/pkg", "pkg/", "pkg\\sub", "--flag", "123bad", 123],
)
def test_render_python_policy_rejects_invalid_cov_target(
    tmp_path: Path, policy_render_bundle: Path, bad_cov: object
) -> None:
    out = tmp_path / "out"
    _expect_render_err(
        out, "INITIALIZATION_PYTHON_COV_TARGET_INVALID", cov=bad_cov, bundle=policy_render_bundle
    )
    assert not out.exists()


@pytest.mark.parametrize(
    "bad_sources",
    [
        [],
        (),
        "src/pkg",
        [""],
        ["/abs/src"],
        ["src/"],
        ["src/../escape"],
        ["src\\pkg"],
        ["src with space"],
        ["src/good", "bad\\source"],
    ],
)
def test_render_python_policy_rejects_invalid_sources(
    tmp_path: Path, policy_render_bundle: Path, bad_sources: object
) -> None:
    out = tmp_path / "out"
    _expect_render_err(
        out,
        "INITIALIZATION_PYTHON_SOURCE_INVALID",
        sources=bad_sources,
        bundle=policy_render_bundle,
    )
    assert not out.exists()


def test_render_python_policy_path_existence_and_link_rejections(
    tmp_path: Path, policy_render_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    _expect_render_err(
        nested / ".." / "out", "INITIALIZATION_OUTPUT_PATH_INVALID", bundle=policy_render_bundle
    )
    assert not (tmp_path / "out").exists()

    edir = tmp_path / "edir"
    edir.mkdir()
    (edir / "keep.txt").write_bytes(b"preserve")
    _expect_render_err(edir, "INITIALIZATION_OUTPUT_EXISTS", bundle=policy_render_bundle)
    assert (edir / "keep.txt").read_bytes() == b"preserve" and not (
        edir / "verification-levels.yaml"
    ).exists()

    efile = tmp_path / "efile"
    efile.write_bytes(b"keep-file")
    _expect_render_err(efile, "INITIALIZATION_OUTPUT_EXISTS", bundle=policy_render_bundle)
    assert efile.read_bytes() == b"keep-file"

    _expect_render_err(
        tmp_path / "missing" / "out", "INITIALIZATION_PATH_UNAVAILABLE", bundle=policy_render_bundle
    )
    fp = tmp_path / "file-parent"
    fp.write_bytes(b"not-a-dir")
    _expect_render_err(fp / "out", "INITIALIZATION_PATH_TYPE", bundle=policy_render_bundle)

    rp = tmp_path / "reparse-parent"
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
    _expect_render_err(rp / "out", "INITIALIZATION_PATH_LINK", bundle=policy_render_bundle)
    assert not (rp / "out").exists()


def test_render_python_policy_rejects_bad_bundles(
    tmp_path: Path, policy_render_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    _expect_render_err(out, "INITIALIZATION_PATH_UNAVAILABLE", bundle=tmp_path / "missing-bundle")

    cb = tmp_path / "corrupt"
    shutil.copytree(policy_render_bundle, cb)
    (cb / "policy" / "routing.yaml").write_text("corrupted: true\n", encoding="utf-8")
    _expect_render_err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=cb)

    mcb = tmp_path / "missing-cov"
    shutil.copytree(policy_render_bundle, mcb)
    vp = mcb / "policy" / "verification-levels.yaml"
    vd = yaml.safe_load(vp.read_text(encoding="utf-8"))
    vd["levels"][1]["checks"][5]["command"] = [
        "{python}",
        "-m",
        "pytest",
        "--cov=other",
        "--cov-branch",
        "--cov-report=xml:{run_dir}/coverage.xml",
    ]
    vp.write_text(yaml.safe_dump(vd, sort_keys=False), encoding="utf-8")
    _rewrite_manifest(mcb)
    _expect_render_err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=mcb)

    for idx, doc in enumerate(
        [
            {
                "schema_version": "1.0",
                "policy_version": "2.6.0",
                "policy_kind": "verification_levels",
                "levels": "bad",
            },
            {
                "schema_version": "1.0",
                "policy_version": "2.6.0",
                "policy_kind": "verification_levels",
                "levels": [{"id": "V0", "checks": "bad"}],
            },
            {
                "schema_version": "1.0",
                "policy_version": "2.6.0",
                "policy_kind": "verification_levels",
                "levels": [{"id": "V0", "checks": ["bad"]}],
            },
        ]
    ):
        bd = tmp_path / f"bad-ver-{idx}"
        shutil.copytree(policy_render_bundle, bd)
        (bd / "policy" / "verification-levels.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
        )
        _rewrite_manifest(bd)
        _expect_render_err(out, "INITIALIZATION_BUNDLE_OR_POLICY_INVALID", bundle=bd)

    monkeypatch.setattr(
        initialization, "files", lambda _pkg: SimpleNamespace(joinpath=lambda _n: object())
    )
    _expect_render_err(out, "INITIALIZATION_BUNDLE_FILESYSTEM_REQUIRED", bundle=None)
    assert not out.exists()


def test_render_python_policy_staging_and_write_failures(
    tmp_path: Path, policy_render_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    monkeypatch.setattr(
        initialization,
        "parse_verification_plan",
        lambda *_a, **_k: (_ for _ in ()).throw(
            ContractError("forced", code="VERIFICATION_POLICY_INVALID")
        ),
    )
    _expect_render_err(out, "VERIFICATION_POLICY_INVALID", bundle=policy_render_bundle)
    assert not out.exists()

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
        _expect_render_err(out, code, bundle=policy_render_bundle)

    monkeypatch.undo()
    monkeypatch.setattr(
        "builtins.open",
        lambda f, mode="r", *a, **k: (
            (_ for _ in ()).throw(OSError("full"))
            if mode == "xb" and Path(f).parent == out.absolute()
            else real_open(f, mode, *a, **k)
        ),
    )
    _expect_render_err(out, "INITIALIZATION_WRITE_FAILED", bundle=policy_render_bundle)


def test_render_python_policy_cli_and_preview_apply_migration_integration(
    tmp_path: Path,
    policy_render_bundle: Path,
    sample_python_repo_seed: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    policy_dir = outside / "rendered-policy"
    argv = [
        "init",
        "render-python-policy",
        "--output-dir",
        str(policy_dir),
        "--cov-target",
        "sample_pkg",
        "--source",
        "src/sample_pkg",
        "--source",
        "src/sample_pkg",
        "--bundle-root",
        str(policy_render_bundle),
    ]
    assert cli.main(argv) == 0
    cap = capsys.readouterr()
    assert cap.err == "" and json.loads(cap.out)["sources"] == ["src/sample_pkg"]

    assert cli.main(argv) == 1
    ecap = capsys.readouterr()
    assert ecap.out == "" and "OUTPUT_EXISTS" in ecap.err and "Traceback" not in ecap.err

    repo = tmp_path / "target-repo"
    shutil.copytree(sample_python_repo_seed, repo)
    preview = initialization.preview_initialization(
        repo, bundle_root=policy_render_bundle, policy_directory=policy_dir
    )
    review = {
        "schema_version": "1.0",
        "kind": "aiflow-policy-review",
        "preview_sha256": preview["preview_sha256"],
        "repository_id": preview["repository_id"],
        "profile": preview["profile"],
        "policy_version": preview["policy"]["policy_version"],
        "policies": [
            {"path": e["path"], "sha256": e["sha256"]} for e in preview["policy"]["files"]
        ],
        "reviewer": "independent-reviewer",
        "outcome": "APPROVE",
    }
    applied = initialization.apply_initialization(
        repo, preview, review, bundle_root=policy_render_bundle, policy_directory=policy_dir
    )
    assert (
        applied["phase"] == "installed"
        and initialization.inspect_initialization(repo)["status"] == "complete"
    )
    mig = initialization.plan_initialization_migration(
        repo, bundle_root=policy_render_bundle, policy_directory=policy_dir
    )
    assert mig["read_only"] is True and all(i["status"] == "unchanged" for i in mig["files"])
