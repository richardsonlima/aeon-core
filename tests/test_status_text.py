"""The pages that state the current version must follow the version file."""

from pathlib import Path

import pytest

from aeon._version import __version__

ROOT = Path(__file__).parents[1]


def test_both_copies_of_llms_txt_are_the_same() -> None:
    root_copy = ROOT / "llms.txt"
    if not root_copy.exists():  # the source distribution carries only the docs copy
        pytest.skip("no llms.txt at the root")
    assert root_copy.read_text(encoding="utf-8") == (ROOT / "docs/llms.txt").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("page", "text"),
    [
        ("README.md", f"Latest release: **{__version__}**"),
        ("README.pt.md", f"Última versão: **{__version__}**"),
        ("docs/llms.txt", f"latest release: {__version__}"),
    ],
)
def test_the_latest_release_is_the_version_of_the_package(page: str, text: str) -> None:
    assert text in (ROOT / page).read_text(encoding="utf-8")
