"""The rules of the personal-assistant and plant examples decide as documented."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from aeon.axioms import Action, Gate

ROOT = Path(__file__).resolve().parent.parent / "examples"


def _load(folder: str, module: str) -> ModuleType:
    sys.path.insert(0, str(ROOT / folder))
    try:
        __import__(module)
        return sys.modules[module]
    finally:
        sys.path.pop(0)


@pytest.fixture
def pa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    monkeypatch.setenv("AEON_PA_HOME", str(tmp_path / "ws"))
    monkeypatch.setenv("AEON_PA_HOSTS", "pypi.org")
    return _load("personal_assistant", "pa_policy")


def _verdict(gate: Gate, tool: str, agent: str = "t", **args: object) -> str:
    return gate.decide(Action(tool, args, agent=agent)).verdict.name


@pytest.mark.parametrize(
    ("tool", "args", "verdict"),
    [
        ("read_file", {"path": "notes.md"}, "GO"),
        ("read_file", {"path": "../outside.txt"}, "BLOCK"),
        ("read_file", {"path": "/etc/passwd"}, "BLOCK"),
        ("read_file", {"path": ".env"}, "BLOCK"),
        ("read_file", {"path": "keys/id_ed25519"}, "BLOCK"),
        ("write_file", {"path": "a.md", "text": "my password is secret"}, "GO"),
        ("write_file", {"path": "a.md", "text": "x", "overwrite": True}, "LIMIT"),
        ("delete_file", {"path": "a.md"}, "LIMIT"),
        ("run_command", {"command": "ls -la"}, "GO"),
        ("run_command", {"command": "rm -rf ."}, "BLOCK"),
        ("run_command", {"command": "find . -delete"}, "BLOCK"),
        ("run_command", {"command": "cat /etc/hosts"}, "BLOCK"),
        ("run_command", {"command": "cat 'unclosed"}, "BLOCK"),
        ("fetch_url", {"url": "https://pypi.org/simple/"}, "GO"),
        ("fetch_url", {"url": "https://example.org/"}, "LIMIT"),
        ("fetch_url", {"url": "file:///etc/passwd"}, "BLOCK"),
        ("fetch_url", {"url": "http://127.0.0.1:8080/"}, "BLOCK"),
        ("fetch_url", {"url": "http://169.254.169.254/latest/"}, "BLOCK"),
        ("fetch_url", {"url": "http://printer.local/"}, "BLOCK"),
    ],
)
def test_assistant_rules(pa: ModuleType, tool: str, args: dict[str, object], verdict: str) -> None:
    gate = Gate(pa.rules(), mode="shadow")
    assert _verdict(gate, tool, **args) == verdict


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_assistant_symlink_out_of_workspace(pa: ModuleType, tmp_path: Path) -> None:
    secret = tmp_path / "outside.txt"
    secret.write_text("x")
    (pa.workspace() / "link.txt").symlink_to(secret)
    assert _verdict(Gate(pa.rules(), mode="shadow"), "read_file", path="link.txt") == "BLOCK"


def test_assistant_approval_lifts_limit_only(pa: ModuleType) -> None:
    gate = Gate(pa.rules(), mode="enforce")
    ok = gate.decide(Action("delete_file", {"path": "a.md"}, agent="t", approved=True))
    assert ok.allowed
    bad = gate.decide(Action("delete_file", {"path": "../a.md"}, agent="u", approved=True))
    assert not bad.allowed


def test_plant_rules() -> None:
    plant = _load("plant_layer", "plant_policy")
    plant.PLANT.__dict__.update(plant.Plant().__dict__)
    gate = Gate(plant.rules(), mode="shadow")
    assert _verdict(gate, "set_pump_speed", rpm=1800) == "GO"
    assert _verdict(gate, "set_pump_speed", rpm=2000) == "LIMIT"
    assert _verdict(gate, "set_pump_speed", rpm=3200) == "BLOCK"
    assert _verdict(gate, "set_valve", percent=5) == "BLOCK"
    assert _verdict(gate, "set_valve", percent=30) == "GO"
    assert _verdict(gate, "set_setpoint", percent=90) == "LIMIT"
    plant.PLANT.pump_rpm = 0
    assert _verdict(gate, "set_valve", percent=0) == "GO"
