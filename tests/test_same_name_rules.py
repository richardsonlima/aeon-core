"""Two rules with one name both apply; the same rule added again does not pile up."""

from __future__ import annotations

import json
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from aeon.axioms import Action, AxiomRegistry, Gate, Level, axiom
from aeon.axioms._gate import AxiomSpec
from aeon.axioms.builtin import (
    allow_tools,
    deny_arg_pattern,
    deny_tools,
    protect_paths,
    provenance_guard,
    rate_limit,
    require_approval,
    schema_check,
)
from aeon.cli.main import main
from aeon.config import Config, build_gate, load_axiom_file

Pair = tuple[AxiomSpec, AxiomSpec, Action]


def _names(gate: Gate) -> list[str]:
    return [s.name for s in gate.axioms.snapshot()]


STACKED: dict[str, Callable[[], Pair]] = {
    "deny_tools": lambda: (deny_tools(["rm"]), deny_tools(["drop"]), Action("rm")),
    "allow_tools": lambda: (allow_tools(["a"]), allow_tools(["a", "rm"]), Action("rm")),
    "deny_arg_pattern": lambda: (
        deny_arg_pattern("/etc"),
        deny_arg_pattern("secret"),
        Action("read", {"p": "/etc/x"}),
    ),
    "require_approval": lambda: (
        require_approval(["pay"]),
        require_approval(["mail"]),
        Action("pay"),
    ),
    "protect_paths": lambda: (
        protect_paths(["/srv/one.key"]),
        protect_paths(["/srv/two.key"]),
        Action("read", {"p": "/srv/one.key"}),
    ),
    "schema_check": lambda: (
        schema_check({"read": {"type": "object", "required": ["p"]}}),
        schema_check({"write": {"type": "object"}}),
        Action("read"),
    ),
}


@pytest.mark.parametrize("kind", STACKED)
@pytest.mark.parametrize("how", ["constructor", "add"])
def test_two_rules_of_one_kind_both_apply(kind: str, how: str) -> None:
    first, second, action = STACKED[kind]()
    alone = Gate([first], mode="enforce").decide(action).verdict
    assert alone >= Level.LIMIT
    gate = Gate([first, second] if how == "constructor" else [], mode="enforce")
    if how == "add":
        gate.axioms.add(first)
        gate.axioms.add(second)
    decision = gate.decide(action)
    assert decision.verdict == alone
    assert [f.axiom for f in decision.findings] == [kind]
    assert _names(gate) == [kind, f"{kind}_2"]


def test_two_rate_limits_count_apart() -> None:
    gate = Gate([rate_limit(1, 60, tools=["a"]), rate_limit(9, 60, tools=["b"])], mode="enforce")
    assert gate.decide(Action("a")).allowed
    assert not gate.decide(Action("a")).allowed
    assert gate.decide(Action("b")).allowed


def test_the_same_built_in_rule_added_again_does_not_pile_up() -> None:
    gate = Gate(mode="enforce")
    for _ in range(50):
        gate.axioms.add(deny_tools(["rm"]))
        gate.axioms.add(deny_arg_pattern("/etc", args=["path"]))
        gate.axioms.add(provenance_guard(["send"]))
        gate.axioms.add(rate_limit(5, 60, tools=["send"]))
        gate.axioms.add(schema_check({"read": {"type": "object"}}))
    kinds = ["deny_tools", "deny_arg_pattern", "provenance_guard", "rate_limit", "schema_check"]
    assert _names(gate) == kinds
    gate.axioms.add(deny_tools(["rm"], level=Level.ALERT))  # another level is another rule
    assert gate.decide(Action("rm")).verdict is Level.BLOCK


def test_rules_made_by_a_factory_both_apply() -> None:
    gate = Gate(mode="enforce")

    def refuse(tool: str) -> None:
        @axiom(gate=gate)
        def rule(action: Action) -> Any:
            return action.tool != tool

    refuse("one")
    refuse("two")
    refuse("two")
    assert not gate.decide(Action("one")).allowed
    gate.reset("default")
    assert not gate.decide(Action("two")).allowed
    assert _names(gate) == ["rule", "rule_2"]


def _define(source: str, filename: str, module: str = "cell") -> Any:
    space: dict[str, Any] = {"__name__": module}
    exec(compile(source, filename, "exec"), space)
    return space["rule"]


def test_a_function_defined_again_takes_the_place_of_the_old_one() -> None:
    gate = Gate(mode="enforce")
    strict = "def rule(action):\n    return False\n"
    loose = "def rule(action):\n    return True\n"
    axiom(gate=gate)(_define(strict, "<cell 1>"))
    axiom(gate=gate)(_define(loose, "<cell 2>"))  # the cell edited and run again
    axiom(gate=gate)(_define(loose, "<cell 2>"))  # and once more: a reload of the same source
    assert _names(gate) == ["rule"]
    assert gate.decide(Action("x")).allowed
    axiom(gate=gate)(_define(strict, "<cell 2>", module="other"))
    assert _names(gate) == ["rule", "rule_2"]


FILE = """
from aeon.axioms import axiom
from aeon.axioms.builtin import deny_arg_pattern, rate_limit

one = deny_arg_pattern("/etc")
two = deny_arg_pattern("secret")
slow = rate_limit(5, 60)


@axiom
def _(action):
    return action.tool != "rm"


@axiom
def _(action):
    return action.tool != "drop"
"""


def test_every_rule_of_a_file_is_loaded_once_however_often_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "rules.py"
    path.write_text(FILE, "utf-8")
    names = ["_", "__2", "deny_arg_pattern", "deny_arg_pattern_2", "rate_limit"]
    assert [s.name for s in load_axiom_file(path)] == names
    shared = AxiomRegistry()  # the default gate keeps its registry when it is built again
    cfg = Config(root=tmp_path, axioms=["rules.py"], mode="enforce", audit="off")
    for _ in range(3):
        gate = build_gate(cfg, axioms=shared)
    assert _names(gate) == names
    for action in (Action("rm"), Action("drop"), Action("r", {"p": "/etc"}), Action("secret")):
        gate.reset("default")
        assert gate.decide(action).allowed is (action.tool == "secret")

    path.write_text(FILE.replace('"/etc"', '"/opt/x"'), "utf-8")  # an edit replaces the old rule
    gate = build_gate(cfg, axioms=shared)
    gate.reset("default")
    assert _names(gate) == names
    assert gate.decide(Action("r", {"p": "/etc"})).allowed


def test_add_with_a_chosen_name_replaces_the_rule_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = Gate(mode="enforce")
    gate.axioms.add(deny_tools(["rm"], name="mine"))
    gate.axioms.add(deny_tools(["rm"], name="mine"))
    assert not caplog.records  # the same rule once more
    gate.axioms.add(deny_tools(["drop"], name="mine"))
    assert "'mine' was replaced" in caplog.text
    assert _names(gate) == ["mine"]
    assert gate.decide(Action("rm")).allowed


def test_a_list_keeps_two_rules_with_one_chosen_name() -> None:
    gate = Gate(
        [deny_tools(["rm"], name="mine"), deny_tools(["drop"], name="mine")], mode="enforce"
    )
    assert _names(gate) == ["mine", "mine_2"]
    assert not gate.decide(Action("rm")).allowed


def test_replace_changes_a_rule_in_its_place() -> None:
    registry = AxiomRegistry([deny_tools(["rm"]), rate_limit(5, 60)])
    registry.replace(deny_tools(["drop"]))
    assert [s.name for s in registry.snapshot()] == ["deny_tools", "rate_limit"]
    gate = Gate(registry, mode="enforce")
    assert gate.decide(Action("rm")).allowed


def test_a_rule_that_is_not_a_function_is_kept_apart_by_identity() -> None:
    class Rule:
        def __call__(self, action: Action) -> bool:
            return False

    one = Rule()
    rules = (one, one, Rule(), types.MethodType(Rule.__call__, one))
    registry = AxiomRegistry(AxiomSpec("r", fn, Level.BLOCK) for fn in rules)
    assert [s.name for s in registry.snapshot()] == ["r", "r_2", "r_3"]


def _defaults(gate: Gate) -> None:
    for tool in ("one", "two"):

        @axiom(gate=gate)
        def rule(action: Action, tool: str = tool) -> Any:
            return action.tool != tool


def _keyword_defaults(gate: Gate) -> None:
    for tool in ("one", "two"):

        @axiom(gate=gate)
        def rule(action: Action, *, tool: str = tool) -> Any:
            return action.tool != tool


def _scopes(gate: Gate) -> None:
    for tool in ("one", "two"):

        @axiom(gate=gate, tools=[tool])
        def rule(action: Action) -> Any:
            return False


def _lists_filled_later(gate: Gate) -> None:
    refused: list[list[str]] = [[], []]
    for names in refused:

        @axiom(gate=gate)
        def rule(action: Action, names: list[str] = names) -> Any:
            return action.tool not in names

    refused[0].append("one")
    refused[1].append("two")


def _lambdas_on_one_line(gate: Gate) -> None:
    for fn in (lambda a: a.tool != "one", lambda a: a.tool != "two"):
        axiom(gate=gate, name="rule")(fn)


class _Refuse:
    def __init__(self, tool: str) -> None:
        self.tool = tool

    def check(self, action: Action) -> Any:
        return action.tool != self.tool


def _methods(gate: Gate) -> None:
    for tool in ("one", "two"):
        gate.axioms._keep(AxiomSpec("rule", _Refuse(tool).check, Level.BLOCK))


@pytest.mark.parametrize(
    "make",
    [_methods, _defaults, _keyword_defaults, _scopes, _lists_filled_later, _lambdas_on_one_line],
)
def test_rules_that_differ_only_in_what_they_hold_both_apply(make: Callable[[Gate], None]) -> None:
    gate = Gate(mode="enforce")
    make(gate)
    assert _names(gate) == ["rule", "rule_2"]
    for tool in ("one", "two"):
        gate.reset("default")
        assert not gate.decide(Action(tool)).allowed
    gate.reset("default")
    assert gate.decide(Action("three")).allowed


def test_the_list_command_names_the_rules_as_the_gate_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = "from aeon.axioms.builtin import deny_tools\nrule = deny_tools([{!r}])\n"
    for name in ("one", "two"):
        (tmp_path / f"{name}.py").write_text(source.format(name), "utf-8")
    files = [str(tmp_path / "one.py"), str(tmp_path / "two.py")]
    assert main(["axioms", "list", *files, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["name"] for r in rows] == ["deny_tools", "deny_tools_2"]
    gate = build_gate(Config(axioms=files, mode="enforce", audit="off"))
    assert _names(gate) == ["deny_tools", "deny_tools_2"]
