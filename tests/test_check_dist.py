"""Tests for scripts/check_dist.py, the wheel and sdist content check."""

from __future__ import annotations

import importlib.util
import io
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_dist.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_dist", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_dist"] = module
    spec.loader.exec_module(module)
    return module


cd = _load()

VERSION = "1.2.3"
DIST_INFO = f"aeon_core-{VERSION}.dist-info/"
TRACKED = [
    "src/aeon/__init__.py",
    "src/aeon/_version.py",
    "src/aeon/py.typed",
    "controlplane/index.html",
    "docs/claims.json",
    "docs/index.md",
    "tests/test_x.py",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "NOTICE",
    ".github/workflows/ci.yml",
]
INCLUDES = ["src", "controlplane", "tests", "docs", "README.md", "LICENSE", "NOTICE"]
METADATA = f"Metadata-Version: 2.4\nName: aeon-core\nVersion: {VERSION}\n"


def good_wheel() -> list[str]:
    return [
        "aeon/__init__.py",
        "aeon/_version.py",
        "aeon/py.typed",
        "aeon/controlplane/index.html",
        "aeon/_docs/claims.json",
        "aeon/_docs/index.md",
        f"{DIST_INFO}METADATA",
        f"{DIST_INFO}WHEEL",
        f"{DIST_INFO}RECORD",
        f"{DIST_INFO}licenses/LICENSE",
        f"{DIST_INFO}licenses/NOTICE",
    ]


def good_sdist() -> list[str]:
    top = f"aeon_core-{VERSION}/"
    names = [n for n in TRACKED if not n.startswith(".github/")]
    return [top + n for n in [*names, "PKG-INFO"]]


def test_good_wheel_passes() -> None:
    assert cd.check_wheel(good_wheel(), METADATA, TRACKED, VERSION) == []


def test_good_sdist_passes() -> None:
    assert cd.check_sdist(good_sdist(), TRACKED, INCLUDES, VERSION) == []


def test_wheel_missing_tracked_module_fails() -> None:
    names = [n for n in good_wheel() if n != "aeon/__init__.py"]
    assert cd.check_wheel(names, METADATA, TRACKED, VERSION) == ["wheel: missing aeon/__init__.py"]


def test_wheel_missing_bundled_docs_fails() -> None:
    names = [n for n in good_wheel() if n != "aeon/_docs/claims.json"]
    problems = cd.check_wheel(names, METADATA, TRACKED, VERSION)
    assert "wheel: missing aeon/_docs/claims.json" in problems


def test_wheel_untracked_file_fails() -> None:
    names = [*good_wheel(), "aeon/scratch.py"]
    assert cd.check_wheel(names, METADATA, TRACKED, VERSION) == [
        "wheel: unexpected file aeon/scratch.py"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "aeon/__pycache__/x.cpython-312.pyc",
        "aeon/.env",
        "aeon/_docs/.env.local",
        "aeon/.DS_Store",
        "aeon/server.pem",
        "aeon/id_ed25519",
    ],
)
def test_wheel_forbidden_file_fails(name: str) -> None:
    problems = cd.check_wheel([*good_wheel(), name], METADATA, TRACKED, VERSION)
    assert problems == [f"wheel: must not ship {name}"]


def test_wheel_forbidden_file_fails_even_when_tracked() -> None:
    tracked = [*TRACKED, "src/aeon/.env"]
    names = [*good_wheel(), "aeon/.env"]
    assert cd.check_wheel(names, METADATA, tracked, VERSION) == ["wheel: must not ship aeon/.env"]


def test_env_templates_may_ship() -> None:
    assert cd.forbidden(["aeon/.env.example", "x/.env.sample", "aeon/.env.examples"]) == [
        "aeon/.env.examples"
    ]


def test_wheel_without_metadata_fails() -> None:
    problems = cd.check_wheel(good_wheel(), "", TRACKED, VERSION)
    assert problems == [f"wheel: METADATA version None != {VERSION}"]


def test_wheel_wrong_metadata_version_fails() -> None:
    problems = cd.check_wheel(good_wheel(), METADATA.replace(VERSION, "9.9.9"), TRACKED, VERSION)
    assert problems == [f"wheel: METADATA version 9.9.9 != {VERSION}"]


def test_wheel_missing_license_fails() -> None:
    names = [n for n in good_wheel() if not n.endswith("licenses/NOTICE")]
    assert cd.check_wheel(names, METADATA, TRACKED, VERSION) == [
        f"wheel: missing {DIST_INFO}licenses/NOTICE"
    ]


def test_wheel_dist_info_of_other_version_is_unexpected() -> None:
    names = [*good_wheel(), "aeon_core-0.0.1.dist-info/METADATA"]
    problems = cd.check_wheel(names, METADATA, TRACKED, VERSION)
    assert problems == ["wheel: unexpected file aeon_core-0.0.1.dist-info/METADATA"]


def test_sdist_missing_included_file_fails() -> None:
    names = [n for n in good_sdist() if not n.endswith("tests/test_x.py")]
    assert cd.check_sdist(names, TRACKED, INCLUDES, VERSION) == ["sdist: missing tests/test_x.py"]


def test_sdist_untracked_file_fails() -> None:
    names = [*good_sdist(), f"aeon_core-{VERSION}/docs/draft.md"]
    assert cd.check_sdist(names, TRACKED, INCLUDES, VERSION) == [
        "sdist: unexpected file docs/draft.md"
    ]


def test_sdist_forbidden_file_fails() -> None:
    names = [*good_sdist(), f"aeon_core-{VERSION}/src/aeon/__pycache__/a.pyc"]
    assert cd.check_sdist(names, TRACKED, INCLUDES, VERSION) == [
        "sdist: must not ship src/aeon/__pycache__/a.pyc"
    ]


def test_sdist_file_outside_top_directory_fails() -> None:
    names = [*good_sdist(), "other-1.0/README.md"]
    problems = cd.check_sdist(names, TRACKED, INCLUDES, VERSION)
    assert problems == [f"sdist: other-1.0/README.md is outside aeon_core-{VERSION}/"]


def test_sdist_include_matches_whole_path_segments() -> None:
    # "docs" must not pull in "docs-old/x.md"
    tracked = [*TRACKED, "docs-old/x.md"]
    assert cd.check_sdist(good_sdist(), tracked, INCLUDES, VERSION) == []


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_run_reads_archives_and_git(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    for name in TRACKED:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    (root / "src/aeon/_version.py").write_text(f'__version__ = "{VERSION}"\n', encoding="utf-8")
    (root / "pyproject.toml").write_text(
        f"[tool.hatch.build.targets.sdist]\ninclude = {INCLUDES!r}\n".replace("'", '"'),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)

    dist = tmp_path / "dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / f"aeon_core-{VERSION}-py3-none-any.whl", "w") as zf:
        for name in good_wheel():
            zf.writestr(name, METADATA if name.endswith("METADATA") else "x")
    with tarfile.open(dist / f"aeon_core-{VERSION}.tar.gz", "w:gz") as tf:
        for name in good_sdist():
            data = b"x"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    assert cd.run(dist, root) == []
    assert cd.main(["check_dist.py", str(dist), "--root", str(root)]) == 0

    (root / "src/aeon/new.py").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    assert cd.run(dist, root) == ["wheel: missing aeon/new.py", "sdist: missing src/aeon/new.py"]
    assert cd.main(["check_dist.py", str(dist), "--root", str(root)]) == 1


def test_run_needs_exactly_one_archive_of_each_kind(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    problems = cd.run(tmp_path, root)
    assert problems == [
        f"expected one *.whl in {tmp_path}, found 0",
        f"expected one *.tar.gz in {tmp_path}, found 0",
    ]
