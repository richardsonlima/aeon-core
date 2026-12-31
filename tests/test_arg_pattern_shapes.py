"""The shape of an argument, which the model chooses, does not hide it from a rule."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aeon.axioms import Action, ActionBlocked, Gate, Level
from aeon.axioms.builtin import deny_arg_pattern, protect_paths

RULE = deny_arg_pattern(r"rm\s+-rf")


def nest(value: Any, depth: int) -> Any:
    for _ in range(depth):
        value = [value]
    return value


def level(args: dict[str, Any], rule: Any = RULE) -> Level:
    return Gate([rule]).decide(Action("run", args)).verdict


@pytest.mark.parametrize(
    "value",
    [
        "rm -rf /",
        ["rm -rf /"],
        {"cmd": "rm -rf /"},
        {"rm -rf /": 1},
        ("a", {"b": ["c", "rm -rf /"]}),
        b"rm -rf /",
        Path("rm -rf "),
        nest("rm -rf /", 5000),
    ],
    ids=["str", "list", "value", "key", "mixed", "bytes", "path", "deep"],
)
def test_the_pattern_is_found_in_any_shape(value: Any) -> None:
    assert level({"command": value}) is Level.BLOCK


def test_a_protected_path_is_found_at_any_depth() -> None:
    rule = protect_paths(["/etc/app/audit.key"])
    assert level({"x": nest("cat audit.key", 5000)}, rule) is Level.BLOCK
    assert level({"x": nest("ls", 5000)}, rule) is Level.GO


def test_other_arguments_pass_and_a_cycle_ends() -> None:
    loop: list[Any] = ["ls"]
    loop.append(loop)
    for value in ("ls", ["rm", "-rf"], 5, None, loop, [["a"] * 5000]):
        assert level({"command": value}) is Level.GO


def test_the_argument_filter_covers_what_the_argument_holds() -> None:
    rule = deny_arg_pattern("secret", args=["body"])
    assert level({"body": {"text": ["secret"]}}, rule) is Level.BLOCK
    assert level({"title": ["secret"], "x": {"body": "secret"}}, rule) is Level.GO


def test_a_rule_finds_a_keyword_argument_by_its_name() -> None:
    ran: list[Any] = []

    def run(first: str, **options: Any) -> None:
        ran.append(options)

    gated = Gate([deny_arg_pattern("rm", args=["command"])], mode="enforce").enforce(run)
    gated("x", command="ls")
    with pytest.raises(ActionBlocked):
        gated("x", command="rm -rf /")
    assert ran == [{"command": "ls"}]


def test_the_keyword_arguments_stay_under_the_old_name_too() -> None:
    seen: list[Any] = []

    def run(first: str, **options: Any) -> None: ...

    gate = Gate()
    gate.subscribe(lambda d: seen.append(dict(d.action.args)))
    gate.enforce(run)("x", a=1)
    gate.enforce(run)("x", options=2)
    assert seen[0] == {"a": 1, "first": "x", "options": {"a": 1}}
    assert seen[1] == {"first": "x", "options": {"options": 2}}
