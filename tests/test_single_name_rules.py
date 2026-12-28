"""A rule given one name as a plain string means that name, not its letters."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from aeon.axioms import Action, AxiomSpec, Gate, Level, axiom
from aeon.axioms.builtin import (
    allow_tools,
    deny_arg_pattern,
    deny_tools,
    protect_paths,
    provenance_guard,
    rate_limit,
    require_approval,
)
from aeon.mcp import GatedMcp, PinStore
from aeon.mcp.proxy import upstream_env
from aeon.provenance import tracking


def level(spec: AxiomSpec, tool: str, **args: Any) -> Level:
    return Gate([spec], mode="enforce").decide(Action(tool=tool, agent="a", args=args)).verdict


CASES: list[tuple[Callable[[Any], AxiomSpec], str, Level]] = [
    (deny_tools, "pay", Level.BLOCK),
    (require_approval, "pay", Level.LIMIT),
    (lambda n: rate_limit(0, 60, tools=n), "pay", Level.LIMIT),
    (lambda n: deny_arg_pattern("secret", tools=n), "pay", Level.BLOCK),
    (lambda n: deny_arg_pattern("secret", args=n), "note", Level.BLOCK),
]


@pytest.mark.parametrize(("make", "name", "expected"), CASES)
def test_a_string_is_one_name(make: Callable[[Any], AxiomSpec], name: str, expected: Level) -> None:
    for names in (name, [name]):
        assert level(make(names), "pay", note="secret") is expected
        assert level(make(names), name[0], **{name[0]: "secret"}) is Level.GO


def test_allow_tools_with_a_string_allows_that_tool_only() -> None:
    assert level(allow_tools("pay"), "pay") is Level.GO
    assert level(allow_tools("pay"), "p") is Level.BLOCK


@pytest.mark.parametrize("kind", [str, Path])
def test_protect_paths_takes_one_path(tmp_path: Path, kind: Callable[[Path], Any]) -> None:
    key = tmp_path / "audit.key"
    assert level(protect_paths(kind(key)), "cat", path=str(key)) is Level.BLOCK
    assert level(protect_paths(kind(key)), "cat", path="/") is Level.GO


def test_the_axiom_decorator_takes_one_tool() -> None:
    @axiom(tools="pay", on_violation="LIMIT")
    def never(action: Action) -> bool:
        return False

    spec = never.__aeon_axiom__  # type: ignore[attr-defined]
    assert spec.applies_to("pay")
    assert not spec.applies_to("p")


def test_provenance_guard_takes_one_sensitive_tool() -> None:
    with tracking() as ledger:
        ledger.add_untrusted("text from outside", source="web")
        assert level(provenance_guard("pay"), "pay") is Level.LIMIT
        assert level(provenance_guard("pay"), "p") is Level.ALERT


def test_gated_mcp_takes_one_tool_name() -> None:
    session: Any = object()
    mcp = GatedMcp(session, server="files", allow="read", deny="delete", gate=Gate())
    assert mcp.allow == {"read"}
    assert mcp.deny == {"delete"}


def test_the_proxy_keeps_one_named_variable() -> None:
    assert upstream_env("TOKEN", {"TOKEN": "x", "T": "y"}) == {"TOKEN": "x"}


def test_approving_pins_refuses_a_bare_string() -> None:
    with pytest.raises(TypeError, match="not one string"):
        PinStore().approve("files", "ab")
