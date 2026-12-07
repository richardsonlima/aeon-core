#!/usr/bin/env python3
"""Check that the built wheel and sdist ship what the package needs, and nothing else.

Usage: check_dist.py [DIST_DIR] [--root REPO_ROOT]

DIST_DIR defaults to ``dist``. The expected contents come from ``git ls-files``
in REPO_ROOT (default: the current directory), so a file that is not tracked
(a local ``.env``, a stray cache, a scratch result) fails the check instead of
being published. Exits 1 and lists every problem found.

Wheel rules: one wheel; version in the file name and METADATA matches
``src/aeon/_version.py``; every tracked file under ``src/aeon/``,
``controlplane/`` and ``docs/`` is present (as ``aeon/``, ``aeon/controlplane/``
and ``aeon/_docs/``); LICENSE and NOTICE are in the dist-info; no other file.

Sdist rules: one sdist under ``aeon_core-<version>/``; every tracked file in
the ``[tool.hatch.build.targets.sdist] include`` list is present; no file
outside the tracked set except the generated ``PKG-INFO``.

Both: no bytecode, caches, OS litter, environment files (templates such as
``.env.example`` are allowed) or key material. Only names are compared, not
file contents.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

if sys.version_info >= (3, 11):
    import tomllib
else:  # the package depends on tomli on 3.10
    import tomli as tomllib

DIST_NAME = "aeon_core"
WHEEL_MAPPING = (
    ("src/aeon/", "aeon/"),
    ("controlplane/", "aeon/controlplane/"),
    ("docs/", "aeon/_docs/"),
)
REQUIRED_IN_WHEEL = ("aeon/py.typed", "aeon/_version.py", "aeon/_docs/claims.json")
LICENSE_FILES = ("LICENSE", "NOTICE")
# Files hatch writes into the sdist that are not in git.
SDIST_GENERATED = frozenset({"PKG-INFO"})
_FORBIDDEN = re.compile(
    r"(^|/)(__pycache__|\.git|\.venv|\.mypy_cache|\.pytest_cache|\.ruff_cache)/"
    r"|\.py[co]$"
    r"|(^|/)\.DS_Store$"
    r"|(^|/)\.env(\.(?!example$|sample$)[^/]*)?$"
    r"|\.(pem|key|p12|pfx)$"
    r"|(^|/)id_(rsa|ed25519|ecdsa)$"
)


def forbidden(names: Iterable[str]) -> list[str]:
    """Return the names that must never ship (bytecode, caches, secrets, litter)."""
    return sorted(n for n in names if _FORBIDDEN.search(n))


def read_version(root: Path) -> str:
    """Read ``__version__`` from ``src/aeon/_version.py``."""
    text = (root / "src" / "aeon" / "_version.py").read_text(encoding="utf-8")
    match = re.search(r"""__version__\s*=\s*["']([^"']+)["']""", text)
    if match is None:
        raise ValueError("no __version__ in src/aeon/_version.py")
    return match.group(1)


def sdist_includes(root: Path) -> list[str]:
    """Return the sdist ``include`` list from ``pyproject.toml``."""
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    includes: list[str] = data["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    return includes


def tracked_files(root: Path) -> list[str]:
    """Return the files git tracks in ``root``, as POSIX paths."""
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git is not on PATH")
    out = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [git, "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return [name for name in out.split("\0") if name and (root / name).is_file()]


def _metadata_version(metadata: str) -> str | None:
    match = re.search(r"^Version:\s*(\S+)\s*$", metadata, re.MULTILINE)
    return match.group(1) if match else None


def expected_wheel_files(tracked: Iterable[str]) -> set[str]:
    """Map tracked repository files to the paths they must have in the wheel."""
    expected: set[str] = set()
    for name in tracked:
        for prefix, target in WHEEL_MAPPING:
            if name.startswith(prefix):
                expected.add(target + name[len(prefix) :])
                break
    return expected


def check_wheel(
    names: Iterable[str], metadata: str, tracked: Iterable[str], version: str
) -> list[str]:
    """Return the problems in a wheel listing, empty when it is correct.

    Args:
        names: Every entry in the wheel archive.
        metadata: The text of the wheel's ``METADATA`` file.
        tracked: Files git tracks in the repository.
        version: The version the wheel must carry.
    """
    files = {n for n in names if not n.endswith("/")}
    dist_info = f"{DIST_NAME}-{version}.dist-info/"
    problems = [f"wheel: must not ship {n}" for n in forbidden(files)]
    meta_version = _metadata_version(metadata)
    if meta_version != version:
        problems.append(f"wheel: METADATA version {meta_version} != {version}")
    expected = expected_wheel_files(tracked)
    problems += [f"wheel: missing {n}" for n in sorted(expected - files)]
    problems += [f"wheel: missing {n}" for n in REQUIRED_IN_WHEEL if n not in files]
    problems += [
        f"wheel: missing {dist_info}licenses/{lic}"
        for lic in LICENSE_FILES
        if f"{dist_info}licenses/{lic}" not in files
    ]
    unexpected = {n for n in files - expected if not n.startswith(dist_info)}
    unexpected -= set(forbidden(files))
    problems += [f"wheel: unexpected file {n}" for n in sorted(unexpected)]
    return problems


def check_sdist(
    names: Iterable[str], tracked: Iterable[str], includes: Iterable[str], version: str
) -> list[str]:
    """Return the problems in an sdist listing, empty when it is correct.

    Args:
        names: Every regular file in the sdist archive, with the top directory.
        tracked: Files git tracks in the repository.
        includes: The sdist ``include`` list from ``pyproject.toml``.
        version: The version the sdist must carry.
    """
    top = f"{DIST_NAME}-{version}/"
    files: set[str] = set()
    problems: list[str] = []
    for name in names:
        if not name.startswith(top):
            problems.append(f"sdist: {name} is outside {top}")
            continue
        files.add(name[len(top) :])
    problems += [f"sdist: must not ship {n}" for n in forbidden(files)]
    tracked_set = set(tracked)
    include_list = list(includes)

    def included(name: str) -> bool:
        path = PurePosixPath(name)
        return any(
            path == PurePosixPath(i) or PurePosixPath(i) in path.parents for i in include_list
        )

    expected = {n for n in tracked_set if included(n)}
    problems += [f"sdist: missing {n}" for n in sorted(expected - files)]
    allowed = tracked_set | SDIST_GENERATED
    unexpected = files - allowed - set(forbidden(files))
    problems += [f"sdist: unexpected file {n}" for n in sorted(unexpected)]
    return problems


def _one(dist: Path, pattern: str, problems: list[str]) -> Path | None:
    found = sorted(dist.glob(pattern))
    if len(found) != 1:
        problems.append(f"expected one {pattern} in {dist}, found {len(found)}")
        return None
    return found[0]


def run(dist: Path, root: Path) -> list[str]:
    """Check the wheel and sdist in ``dist`` against the repository at ``root``."""
    version = read_version(root)
    tracked = tracked_files(root)
    problems: list[str] = []
    wheel = _one(dist, "*.whl", problems)
    if wheel is not None:
        if not wheel.name.startswith(f"{DIST_NAME}-{version}-"):
            problems.append(f"wheel: file name {wheel.name} does not carry {version}")
        with zipfile.ZipFile(wheel) as zf:
            names = zf.namelist()
            meta_name = f"{DIST_NAME}-{version}.dist-info/METADATA"
            metadata = zf.read(meta_name).decode("utf-8") if meta_name in names else ""
        problems += check_wheel(names, metadata, tracked, version)
    sdist = _one(dist, "*.tar.gz", problems)
    if sdist is not None:
        with tarfile.open(sdist) as tf:
            names = [m.name for m in tf.getmembers() if m.isfile()]
        problems += check_sdist(names, tracked, sdist_includes(root), version)
    return problems


def main(argv: list[str]) -> int:
    args = argv[1:]
    root = Path(".")
    if "--root" in args:
        i = args.index("--root")
        if i + 1 >= len(args):
            print(__doc__, file=sys.stderr)
            return 2
        root = Path(args[i + 1])
        del args[i : i + 2]
    if len(args) > 1:
        print(__doc__, file=sys.stderr)
        return 2
    dist = Path(args[0]) if args else Path("dist")
    problems = run(dist, root)
    for problem in problems:
        print(f"check_dist: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"check_dist: wheel and sdist in {dist} match the tracked files")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
