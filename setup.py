"""Package only the explicitly selected AI Flow seed resources."""

from __future__ import annotations

import atexit
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from types import ModuleType

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_py import build_py
from setuptools.command.dist_info import dist_info
from setuptools.command.egg_info import egg_info
from setuptools.command.sdist import sdist

_SOURCE_ROOT = Path(__file__).parent.absolute()


def _is_plain_stat(info: os.stat_result, *, directory: bool | None) -> bool:
    reparse = getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
    )
    if stat.S_ISLNK(info.st_mode) or reparse:
        return False
    is_dir = stat.S_ISDIR(info.st_mode)
    if directory is True:
        return is_dir
    is_reg = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    return is_reg if directory is False else (is_dir or is_reg)


def _relative_under(path: Path, root: Path, message: str) -> Path:
    try:
        relative = path.relative_to(root)
    except ValueError as error:
        raise ValueError(f"{message} escapes source root") from error
    if ".." in relative.parts:
        raise ValueError(f"{message} contains a parent traversal")
    return relative


def _guard_metadata_path(path: Path, *, inspect_children: bool = False) -> None:
    """Reject existing links before setuptools creates or updates metadata."""
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise ValueError("metadata output contains a parent traversal")
    for item in reversed((absolute, *absolute.parents)):
        if os.path.lexists(item) and not _is_plain_stat(item.lstat(), directory=True):
            raise ValueError("metadata output path contains a link or invalid directory")
    if inspect_children and absolute.exists():
        for item in absolute.rglob("*"):
            if not _is_plain_stat(item.lstat(), directory=None):
                raise ValueError("metadata output contains a link or invalid file")


def _cleanup_owned_egg_base(path: Path) -> None:
    """Safely remove a self-created build/aiflow-egg-info-* temporary directory."""
    if not os.path.lexists(path):
        return
    if not path.name.startswith("aiflow-egg-info-") or path.parent != _SOURCE_ROOT / "build":
        raise ValueError("refusing to clean up non-owned egg-info path")
    _guard_metadata_path(path, inspect_children=True)
    for item in sorted((path, *path.rglob("*")), key=lambda entry: entry.parts, reverse=True):
        try:
            info = item.lstat()
            if not _is_plain_stat(info, directory=None):
                raise ValueError("refusing to clean up link or non-regular metadata entry")
            os.rmdir(item) if stat.S_ISDIR(info.st_mode) else os.unlink(item)
        except FileNotFoundError:
            continue


class ResourceEggInfo(egg_info):
    def initialize_options(self) -> None:
        super().initialize_options()
        self._owned_egg_base: str | None = None

    def finalize_options(self) -> None:
        if self._owned_egg_base is None:
            build_root = _SOURCE_ROOT / "build"
            _guard_metadata_path(build_root)
            build_root.mkdir(parents=True, exist_ok=True)
            _guard_metadata_path(build_root)
            self._owned_egg_base = tempfile.mkdtemp(prefix="aiflow-egg-info-", dir=build_root)
            atexit.register(_cleanup_owned_egg_base, Path(self._owned_egg_base))
        self.egg_base = self._owned_egg_base
        super().finalize_options()

    def run(self) -> None:
        _guard_metadata_path(_SOURCE_ROOT / "src/aiflow.egg-info", inspect_children=True)
        metadata = Path(self.egg_info)
        _guard_metadata_path(metadata, inspect_children=True)
        if os.path.lexists(metadata / "native_libs.txt"):
            raise ValueError("unexpected legacy metadata file")
        super().run()


class ResourceDistInfo(dist_info):
    def run(self) -> None:
        _guard_metadata_path(self.output_dir)
        if os.path.lexists(self.dist_info_dir):
            raise ValueError("distribution metadata output already exists")
        egg_info_dir = Path(self.egg_info.egg_info)
        kept = self.output_dir / egg_info_dir.name
        if self.keep_egg_info and os.path.lexists(kept):
            raise ValueError("egg metadata output already exists")
        super().run()
        if self.keep_egg_info:
            _guard_metadata_path(egg_info_dir, inspect_children=True)
            _guard_metadata_path(self.output_dir)
            shutil.copytree(egg_info_dir, kept)


class ResourceWheel(bdist_wheel):
    def run(self) -> None:
        staging = Path(self.bdist_dir).absolute()
        _relative_under(staging, _SOURCE_ROOT, "wheel staging path")
        _guard_metadata_path(Path(self.dist_dir))
        wheel = Path(self.dist_dir) / f"{self.wheel_dist_name}-{'-'.join(self.get_tag())}.whl"
        if os.path.lexists(wheel):
            raise ValueError("wheel output already exists")
        _guard_metadata_path(staging.parent)
        if os.path.lexists(staging):
            raise ValueError("wheel staging path already exists")
        staging.parent.mkdir(parents=True, exist_ok=True)
        _guard_metadata_path(staging.parent)
        module = resource_module()
        manifest, files = module.build_bundle(_SOURCE_ROOT)
        digest = hashlib.sha256()
        for path in sorted((_SOURCE_ROOT / "src/aiflow").rglob("*.py")):
            rel = path.relative_to(_SOURCE_ROOT).as_posix()
            content = module._source_file(_SOURCE_ROOT, rel).read_bytes()
            digest.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(content).digest())
        digest.update(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        for name, content in sorted(files.items()):
            digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(content).digest())
        build = self.get_finalized_command("build")
        build.build_lib = str(_SOURCE_ROOT / "build" / ("rb-" + digest.hexdigest()[:24]))
        self.reinitialize_command("build_py")
        staging.mkdir()
        super().run()


def resource_module() -> ModuleType:
    source = _SOURCE_ROOT
    for part, is_dir in (
        (None, True),
        ("src", True),
        ("aiflow", True),
        ("resource_bundle.py", False),
    ):
        source = source if part is None else source / part
        if not _is_plain_stat(source.lstat(), directory=is_dir):
            raise ValueError("resource builder path contains a link or invalid file")
    spec = importlib.util.spec_from_file_location("aiflow_resource_bundle_build", source)
    if spec is None or spec.loader is None:
        raise RuntimeError("resource bundle builder is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ResourceBuild(build_py):
    def copy_file(
        self,
        infile: str,
        outfile: str,
        preserve_mode: bool = True,
        preserve_times: bool = True,
        link: str | None = None,
        level: object = 1,
    ) -> tuple[str, bool]:
        if link is not None:
            raise ValueError("linked build output is not supported")
        source, destination = Path(infile), Path(outfile)
        module = resource_module()
        module._check_path(source, directory=False)
        if os.path.lexists(destination):
            module._check_path(destination, directory=False)
            if destination.read_bytes() != source.read_bytes():
                raise ValueError("existing Python build output differs from source")
            return str(destination), False
        with source.open("rb") as input_stream, destination.open("xb") as output_stream:
            shutil.copyfileobj(input_stream, output_stream)
        if preserve_mode:
            shutil.copymode(source, destination)
        if preserve_times:
            st = source.stat()
            os.utime(destination, ns=(st.st_atime_ns, st.st_mtime_ns))
        return str(destination), True

    def run(self) -> None:
        if self.editable_mode:
            super().run()
            return
        module = resource_module()
        target = (Path(self.build_lib) / "aiflow" / "_bundled_resources").absolute()
        relative_target = _relative_under(target, _SOURCE_ROOT, "bundle build output")

        def check_output() -> None:
            current = _SOURCE_ROOT
            module._check_path(current, directory=True)
            for part in relative_target.parts:
                current = current / part
                if os.path.lexists(current):
                    module._check_path(current, directory=True)

        check_output()
        module._check_path(_SOURCE_ROOT / "src", directory=True)
        package_source = _SOURCE_ROOT / "src/aiflow"
        module._check_path(package_source, directory=True)
        sources = tuple(package_source.rglob("*.py"))
        for source in sources:
            module._source_file(_SOURCE_ROOT, source.relative_to(_SOURCE_ROOT).as_posix())
        package_output = target.parent
        manifest, files = module.build_bundle(_SOURCE_ROOT)
        build_output = package_output.parent
        expected_files = (
            {"aiflow/" + s.relative_to(package_source).as_posix() for s in sources}
            | {"aiflow/_bundled_resources/" + name for name in files}
            | {"aiflow/_bundled_resources/manifest.json"}
        )
        expected_dirs = {
            p.as_posix() for n in expected_files for p in Path(n).parents if p.as_posix() != "."
        }
        if build_output.exists():
            for path in build_output.rglob("*"):
                is_dir = module._check_path(path, directory=None)
                rel = path.relative_to(build_output).as_posix()
                if (is_dir and rel not in expected_dirs) or (
                    not is_dir and rel not in expected_files
                ):
                    raise ValueError("unexpected file in existing Python build output")
            for source in sources:
                dest = package_output / source.relative_to(package_source)
                if os.path.lexists(dest):
                    module._check_path(dest, directory=False)
                    if dest.read_bytes() != source.read_bytes():
                        raise ValueError("existing Python build output differs from source")
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        existing = target.exists()

        def check_existing() -> None:
            if (
                module._read_bundle(target, module.CLI_VERSION) != (manifest, files)
                or (target / "manifest.json").read_bytes() != manifest_bytes
            ):
                raise ValueError("existing bundle build output differs from expected resources")

        if existing:
            check_existing()
        super().run()
        check_output()
        if existing:
            check_existing()
            return
        target.mkdir()
        for directory in ("schemas", "policy", "templates"):
            (target / directory).mkdir()
        for name, data in files.items():
            with (target / name).open("xb") as stream:
                stream.write(data)
        with (target / "manifest.json").open("xb") as stream:
            stream.write(manifest_bytes)


class ResourceSdist(sdist):
    def run(self) -> None:
        suffixes = {
            "bztar": ".tar.bz2",
            "gztar": ".tar.gz",
            "tar": ".tar",
            "xztar": ".tar.xz",
            "zip": ".zip",
            "ztar": ".tar.Z",
        }
        _guard_metadata_path(Path(self.dist_dir))
        for fmt in self.formats:
            if fmt not in suffixes:
                raise ValueError("unsupported source archive format")
            dest = Path(self.dist_dir) / (self.distribution.get_fullname() + suffixes[fmt])
            if os.path.lexists(dest):
                raise ValueError("source archive output already exists")
        super().run()

    def make_release_tree(self, base_dir: str, files: list[str]) -> None:
        if os.path.lexists(base_dir):
            raise ValueError("source distribution staging path already exists")
        module = resource_module()
        module.build_bundle(_SOURCE_ROOT)
        required = {f".ai/{path}" for path in module.RESOURCE_KINDS}
        root_files = {"LICENSE", "README.md", "pyproject.toml", "setup.py", "MANIFEST.in"}
        selected = [
            name
            for name in files
            if (n := name.replace("\\", "/")) in required
            or n in root_files
            or (n.startswith("src/aiflow/") and n.endswith(".py"))
        ]
        selected_names = {name.replace("\\", "/") for name in selected}
        if not required.issubset(selected_names):
            raise ValueError("source distribution omits required seed resources")
        module._source_file(_SOURCE_ROOT, "README.md")
        if "README.md" not in selected_names:
            raise ValueError("source distribution omits README.md")
        for name in selected:
            module._source_file(_SOURCE_ROOT, name.replace("\\", "/"))
        os.mkdir(base_dir)
        super().make_release_tree(base_dir, selected)


def _guard_source_tree() -> None:
    """Check package discovery inputs before setuptools follows directories."""
    source_root = _SOURCE_ROOT / "src"
    _guard_metadata_path(source_root)
    try:
        package_info = (source_root / "aiflow").lstat()
    except OSError as error:
        raise ValueError("package source directory is missing") from error
    if not _is_plain_stat(package_info, directory=True):
        if stat.S_ISLNK(package_info.st_mode) or (
            getattr(package_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise ValueError("package source contains a link or reparse point")
        raise ValueError("package source directory is missing")
    for path in source_root.rglob("*"):
        info = path.lstat()
        reparse = getattr(info, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
        )
        if (
            stat.S_ISLNK(info.st_mode)
            or reparse
            or (path.suffix == ".py" and stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
        ):
            raise ValueError("package source contains a link or reparse point")


_guard_source_tree()
setup(
    cmdclass={
        "build_py": ResourceBuild,
        "bdist_wheel": ResourceWheel,
        "sdist": ResourceSdist,
        "egg_info": ResourceEggInfo,
        "dist_info": ResourceDistInfo,
    }
)
