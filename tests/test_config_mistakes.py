"""A mistake in the configuration file is an error, never a setting without effect."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from aeon.cli.main import main
from aeon.config import Config, ConfigError, load_axiom_file, load_config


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
        ('mode = "enforce"\n[aeon]\naxioms = []\n', "no effect outside [aeon]: mode"),
        ("[aeon]\n[audit]\nprotect_key = true\n", "no effect outside [aeon]: audit"),
        ("protect_key = true\n[aeon]\n", "no effect outside [aeon]: protect_key"),
        ("[aeon]\n[aeon_audit]\nfsync = true\n", "no effect outside [aeon]: aeon_audit"),
        ("[aeon]\nruntime = 5\n", "[aeon.runtime] must be a table"),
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
    with pytest.raises(ConfigError, match="no effect outside"):
        _load(tmp_path, '[aeon]\nmode = "enforce"\n', "pyproject.toml")


def test_files_that_were_right_still_load(tmp_path: Path) -> None:
    flat = _load(tmp_path, 'mode = "enforce"\ninclude_args = true\n[audit]\nfsync = true\n')
    assert (flat.mode, flat.include_args, flat.fsync) == ("enforce", True, True)
    other = _load(tmp_path, '[aeon]\nmode = "enforce"\n[another_tool]\nmode = 1\n[environment]\n')
    assert other.mode == "enforce"
    numbers = _load(tmp_path, "[aeon]\ninclude_args = 1\n[aeon.audit]\nfsync = 0\n")
    assert (numbers.include_args, numbers.fsync) == (True, False)


def test_audit_false_turns_the_log_off(tmp_path: Path) -> None:
    assert not _load(tmp_path, "[aeon]\naudit = false\n").audit_enabled
    assert _load(tmp_path, "[aeon]\naudit = true\n").audit == Config().audit


DENY = "from aeon.axioms.builtin import deny_tools\n"


@pytest.mark.parametrize(
    ("source", "loaded", "says"),
    [
        ('rules = [deny_tools(["a"])]\n', 0, "not loaded"),
        ('rules = {"x": deny_tools(["a"])}\nother = deny_tools(["b"])\n', 1, "not loaded"),
        ('deny_tools(["a"])\n', 0, "no rules found"),
        ('one = deny_tools(["a"])\neach = [one]\n', 1, None),
    ],
)
def test_rules_of_a_file_that_are_not_loaded_are_reported(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    source: str,
    loaded: int,
    says: str | None,
) -> None:
    path = tmp_path / "rules.py"
    path.write_text(DENY + source, "utf-8")
    with caplog.at_level(logging.WARNING, logger="aeon.config"):
        assert len(load_axiom_file(path)) == loaded
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == (says is not None)
    assert says is None or says in messages[0]


def test_the_command_line_shows_the_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "rules.py"
    path.write_text(DENY + 'rules = [deny_tools(["a"])]\n', "utf-8")
    for _ in range(2):  # the handler does not stay behind
        main(["axioms", "list", str(path), "--json"])
        out = capsys.readouterr()
        assert out.err.count("aeon: warning: ") == 1 and "not loaded" in out.err
        assert "warning" not in out.out
