"""A mistake in the configuration file is an error, never a setting without effect."""

from __future__ import annotations

from pathlib import Path

import pytest

from aeon.config import Config, ConfigError, load_config


@pytest.fixture(autouse=True)
def _no_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AEON_MODE", "AEON_AUDIT", "AEON_AUDIT_KEY_FILE", "AEON_AXIOMS"):
        monkeypatch.delenv(name, raising=False)


def _load(tmp_path: Path, text: str, name: str = "aeon.toml") -> Config:
    path = tmp_path / name
    path.write_text(text, "utf-8")
    return load_config(path)


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("[aeon.audit]\nprotectkey = true\n", "unknown keys in [aeon.audit]: protectkey"),
        ("[aeon.audit]\ninclude_args = true\n", "unknown keys in [aeon.audit]: include_args"),
        ('[aeon.chaos]\nmax_blast = "dev"\n', "unknown keys in [aeon.chaos]: max_blast"),
        ('mode = "enforce"\n[aeon]\naxioms = []\n', "move into [aeon]"),
        ("[aeon]\n[audit]\nprotect_key = true\n", "move into [aeon]"),
        ('[aeon]\ninclude_args = "false"\n', "include_args must be true or false"),
        ('[aeon.audit]\nprotect_key = "no"\n', "protect_key must be true or false"),
        ("[aeon]\naudit = 5\n", "[aeon.audit] must be a table"),
        ("[aeon]\nbudget = 5\n", "[aeon.budget] must be a table"),
        ('[aeon]\nchaos = "dev"\n', "[aeon.chaos] must be a table"),
    ],
)
def test_a_mistake_is_refused_and_names_the_file(tmp_path: Path, text: str, says: str) -> None:
    with pytest.raises(ConfigError) as error:
        _load(tmp_path, text)
    assert says in str(error.value)
    assert "aeon.toml" in str(error.value)


def test_pyproject_is_checked_the_same_way(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="protectkey"):
        _load(tmp_path, "[tool.aeon.audit]\nprotectkey = true\n", "pyproject.toml")


def test_files_that_were_right_still_load(tmp_path: Path) -> None:
    flat = _load(tmp_path, 'mode = "enforce"\ninclude_args = true\n[audit]\nfsync = true\n')
    assert (flat.mode, flat.include_args, flat.fsync) == ("enforce", True, True)
    other = _load(tmp_path, '[aeon]\nmode = "enforce"\n[another_tool]\nmode = 1\n')
    assert other.mode == "enforce"
    numbers = _load(tmp_path, "[aeon]\ninclude_args = 1\n[aeon.audit]\nfsync = 0\n")
    assert (numbers.include_args, numbers.fsync) == (True, False)


def test_audit_false_turns_the_log_off(tmp_path: Path) -> None:
    assert not _load(tmp_path, "[aeon]\naudit = false\n").audit_enabled
