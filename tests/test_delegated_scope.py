"""Tests for delegated scope: a delegate can only keep or narrow what its delegator may do."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import sys
import threading
from collections.abc import Iterator, Sequence
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from aeon.axioms import (
    Action,
    AxiomSpec,
    Decision,
    Envelope,
    Gate,
    Level,
    Mode,
    Scope,
    current_envelope,
    delegated,
)

TOOLS = ("read", "write", "delete", "search", "send", "pay")

PROFILE = settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.differing_executors],
)

names = st.frozensets(st.sampled_from(TOOLS))
modes = st.none() | st.sampled_from(Mode)
scopes = st.builds(
    Scope,
    tools=st.none() | names,
    deny=names,
    max_depth=st.none() | st.integers(0, 5),
    max_calls=st.none() | st.integers(0, 4),
    mode=modes,
)
# scopes whose only limits are the tool lists: they never run out
plain_scopes = st.builds(Scope, tools=st.none() | names, deny=names, mode=modes)
stacks = st.lists(scopes, min_size=1, max_size=5)
axiom_specs = st.lists(
    st.tuples(st.sampled_from(TOOLS), st.sampled_from([Level.ALERT, Level.LIMIT, Level.BLOCK])),
    max_size=4,
)


def _gate(mode: Mode, rules: Sequence[tuple[str, Level]] = (), approve: bool = False) -> Gate:
    specs = [
        AxiomSpec(f"rule{i}", (lambda a, t=tool: a.tool != t), level)  # type: ignore[misc]
        for i, (tool, level) in enumerate(rules)
    ]
    return Gate(specs, mode=mode, approver=(lambda d: True) if approve else None)


def _decide(stack: Sequence[Scope], gate: Gate, action: Action) -> Decision:
    with contextlib.ExitStack() as opened:
        for i, scope in enumerate(stack):
            opened.enter_context(delegated(scope, agent=f"level{i}"))
        return gate.decide(action)


def _axioms(decision: Decision) -> set[str]:
    return {f.axiom for f in decision.findings}


# -- Scope: values and algebra -----------------------------------------------------------


def test_scope_defaults_validation_and_canonical_form() -> None:
    assert Scope().permits("anything")
    assert Scope(tools=frozenset({"a"})).permits("a") and not Scope(tools=frozenset()).permits("a")
    assert not Scope(tools=frozenset({"a"}), deny=frozenset({"a"})).permits("a")
    assert Scope(tools={"a"}, deny=["b"]).deny == frozenset({"b"})  # type: ignore[arg-type]
    assert Scope(mode="enforce").mode is Mode.ENFORCE  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_depth"):
        Scope(max_depth=-1)
    with pytest.raises(ValueError, match="max_calls"):
        Scope(max_calls=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="not a string"):
        Scope(tools="read")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="not a string"):
        Scope(deny="read")  # type: ignore[arg-type]
    with pytest.raises(AttributeError):
        Scope().max_calls = 3  # type: ignore[misc]
    assert Scope(
        tools=frozenset({"b", "a"}), deny=frozenset({"d", "c"}), max_calls=2
    ).to_dict() == {
        "tools": ["a", "b"],
        "deny": ["c", "d"],
        "max_depth": None,
        "max_calls": 2,
        "mode": None,
    }
    assert Scope(mode=Mode.ENFORCE).to_dict()["mode"] == "enforce"


@PROFILE
@given(a=scopes, b=scopes)
def test_p1_narrow_is_the_intersection(a: Scope, b: Scope) -> None:
    n = a.narrow(b)
    for tool in TOOLS:
        assert n.permits(tool) == (a.permits(tool) and b.permits(tool))
    for field in ("max_depth", "max_calls"):
        got, left, right = getattr(n, field), getattr(a, field), getattr(b, field)
        known = [v for v in (left, right) if v is not None]
        assert got == (min(known) if known else None)
    if Mode.ENFORCE in (a.mode, b.mode):
        assert n.mode is Mode.ENFORCE
    assert n.deny == a.deny | b.deny


@PROFILE
@given(parent=scopes, request=scopes)
def test_p2_narrow_never_widens(parent: Scope, request: Scope) -> None:
    n = parent.narrow(request)
    assert n.is_within(parent) and n.is_within(request)
    assert n.to_dict() == request.narrow(parent).to_dict()  # commutative
    # the adversarial request: no allow-list, no deny, the weakest mode
    adversary = Scope(tools=None, deny=frozenset(), mode=Mode.SHADOW)
    same = parent.narrow(adversary)
    assert all(same.permits(t) == parent.permits(t) for t in TOOLS)
    assert (same.max_depth, same.max_calls) == (parent.max_depth, parent.max_calls)
    assert same.is_within(parent)


@PROFILE
@given(a=scopes, b=scopes, c=scopes)
def test_p7_is_within_is_a_partial_order(a: Scope, b: Scope, c: Scope) -> None:
    assert a.is_within(a)
    if a.is_within(b) and b.is_within(c):
        assert a.is_within(c)
    if a.is_within(b) and b.is_within(a):  # equal in what they permit and in their limits
        assert all(a.permits(t) == b.permits(t) for t in TOOLS)
        assert (a.max_depth, a.max_calls, a.mode) == (b.max_depth, b.max_calls, b.mode)
    if a.is_within(b):  # what a scope permits, a wider one permits too
        assert all(b.permits(t) for t in TOOLS if a.permits(t))


@PROFILE
@given(tools=names, deny=names)
def test_to_dict_is_canonical_and_json_stable(tools: frozenset[str], deny: frozenset[str]) -> None:
    one = Scope(tools=tools, deny=deny).to_dict()
    other = Scope(tools=frozenset(reversed(sorted(tools))), deny=frozenset(sorted(deny))).to_dict()
    assert one == other
    assert json.dumps(one) == json.dumps(other)
    assert one["tools"] == sorted(tools) and one["deny"] == sorted(deny)


# -- the envelope --------------------------------------------------------------------------


def test_envelope_is_read_only_and_follows_the_blocks() -> None:
    assert current_envelope() is None
    outer, inner = Scope(tools=frozenset({"a", "b"})), Scope(tools=frozenset({"b", "c"}))
    with delegated(outer, agent="x") as env:
        assert isinstance(env, Envelope) and env.depth == 1 and env.frames == (outer,)
        with delegated(inner, agent="y") as env2:
            assert env2.depth == 2 and env2.frames == (outer, inner)
            assert env2.effective().tools == frozenset({"b"})
            assert current_envelope() == env2
        assert current_envelope() == env
    assert current_envelope() is None
    with pytest.raises(AttributeError):
        env.frames = ()  # type: ignore[misc]


def test_a_delegate_cannot_leave_with_an_error_inside_the_block() -> None:
    with pytest.raises(RuntimeError, match="boom"), delegated(Scope(), agent="x"):
        raise RuntimeError("boom")
    assert current_envelope() is None


# -- the gate: scope findings ----------------------------------------------------------------


def test_scope_blocks_a_tool_outside_it_and_names_the_axiom() -> None:
    gate = Gate(mode="enforce")
    with delegated(Scope(tools=frozenset({"read"})), agent="w"):
        ok = gate.decide(Action("read", agent="w"))
        bad = gate.decide(Action("pay", agent="w"))
    assert ok.allowed and not ok.findings
    assert not bad.allowed and bad.verdict is Level.BLOCK and _axioms(bad) == {"scope"}
    assert "'pay'" in bad.findings[0].reason and "'w'" in bad.findings[0].reason
    assert gate.decide(Action("pay", agent="w")).allowed is False  # Safe State until reset
    assert gate.safe_state("w") is not None
    assert gate.reset("w")
    assert gate.decide(Action("pay", agent="w")).allowed  # outside the scope again


def test_scope_in_shadow_is_only_recorded() -> None:
    gate = Gate(mode="shadow")
    with delegated(Scope(deny=frozenset({"pay"})), agent="w"):
        d = gate.decide(Action("pay", agent="w"))
    assert d.verdict is Level.BLOCK and d.allowed and not d.enforced
    assert gate.safe_state("w") is None


def test_scope_is_checked_by_every_gate_in_the_context() -> None:
    first, second = Gate(mode="enforce"), Gate(mode="enforce")
    with delegated(Scope(tools=frozenset({"read"})), agent="w"):
        assert not first.decide(Action("pay")).allowed
        assert not second.decide(Action("pay")).allowed


@PROFILE
@given(stack=stacks, rules=axiom_specs, tool=st.sampled_from(TOOLS), mode=st.sampled_from(Mode))
def test_p3_a_level_never_lowers_the_verdict(
    stack: list[Scope], rules: list[tuple[str, Level]], tool: str, mode: Mode
) -> None:
    action = Action(tool)
    for cut in range(len(stack)):
        below = _decide(stack[:cut], _gate(mode, rules), action)
        above = _decide(stack[: cut + 1], _gate(mode, rules), action)
        assert above.verdict >= below.verdict


@PROFILE
@given(
    stack=stacks,
    rules=axiom_specs,
    tool=st.sampled_from(TOOLS),
    approve=st.booleans(),
    approved=st.booleans(),
)
def test_allowed_in_enforce_implies_allowed_without_the_extra_level(
    stack: list[Scope], rules: list[tuple[str, Level]], tool: str, approve: bool, approved: bool
) -> None:
    action = Action(tool, approved=approved)
    for cut in range(len(stack)):
        with_level = _decide(stack[: cut + 1], _gate(Mode.ENFORCE, rules, approve), action)
        without = _decide(stack[:cut], _gate(Mode.ENFORCE, rules, approve), action)
        if with_level.allowed:
            assert without.allowed


@PROFILE
@given(
    stack=st.lists(plain_scopes, min_size=1, max_size=5),
    where=st.integers(0, 4),
    tool=st.sampled_from(TOOLS),
    approved=st.booleans(),
    approve=st.booleans(),
)
def test_p4_a_deny_at_any_level_blocks_whatever_the_approval(
    stack: list[Scope], where: int, tool: str, approved: bool, approve: bool
) -> None:
    where %= len(stack)
    stack[where] = Scope(tools=stack[where].tools, deny=stack[where].deny | {tool})
    d = _decide(stack, _gate(Mode.ENFORCE, approve=approve), Action(tool, approved=approved))
    assert not d.allowed and d.verdict is Level.BLOCK and "scope" in _axioms(d)


@PROFILE
@given(
    depth=st.integers(1, 5),
    limit=st.integers(0, 5),
    where=st.integers(0, 4),
    tool=st.sampled_from(TOOLS),
)
def test_p5_beyond_max_depth_everything_is_blocked(
    depth: int, limit: int, where: int, tool: str
) -> None:
    stack = [Scope() for _ in range(depth)]
    stack[where % depth] = Scope(max_depth=limit)
    d = _decide(stack, _gate(Mode.ENFORCE), Action(tool))
    assert ("scope-depth" in _axioms(d)) == (depth > limit)
    assert d.allowed == (depth <= limit)


@PROFILE
@given(limits=st.lists(st.integers(0, 6), min_size=1, max_size=4), calls=st.integers(0, 10))
def test_p6_decisions_never_exceed_max_calls_at_any_level(limits: list[int], calls: int) -> None:
    gate = _gate(Mode.ENFORCE)
    allowed = 0
    with contextlib.ExitStack() as opened:
        for i, limit in enumerate(limits):
            opened.enter_context(delegated(Scope(max_calls=limit), agent=f"l{i}"))
        for _ in range(calls):
            allowed += gate.decide(Action("read")).allowed
            gate.reset()
    assert allowed == min(calls, min(limits))


def test_max_calls_counts_blocked_calls_and_the_overflow_is_a_block() -> None:
    gate = Gate(mode="enforce")
    seen: list[Decision] = []
    with delegated(Scope(tools=frozenset({"read"}), max_calls=2), agent="w"):
        for tool in ("pay", "read", "read"):  # the blocked call spends one of the two
            seen.append(gate.decide(Action(tool, agent="w")))
            gate.reset("w")
    assert [d.allowed for d in seen] == [False, True, False]
    assert _axioms(seen[2]) == {"scope-calls"} and seen[2].verdict is Level.BLOCK


def test_two_gates_deciding_the_same_action_count_it_once() -> None:
    one, two = Gate(mode="enforce"), Gate(mode="enforce")
    action = Action("read")
    with delegated(Scope(max_calls=1), agent="w"):
        assert one.decide(action).allowed
        assert two.decide(action).allowed  # the same action id: same position, same answer
        assert not one.decide(Action("read")).allowed  # a new action is the second call


def test_max_depth_zero_allows_no_delegation_at_all() -> None:
    gate = Gate(mode="enforce")
    assert gate.decide(Action("read")).allowed
    with delegated(Scope(max_depth=0), agent="w"):
        d = gate.decide(Action("read"))
    assert not d.allowed and _axioms(d) == {"scope-depth"}


def test_scope_findings_ignore_approval_and_the_approver() -> None:
    gate = Gate(mode="enforce", approver=lambda d: True)
    with delegated(Scope(deny=frozenset({"pay"})), agent="w"):
        assert not gate.decide(Action("pay", approved=True)).allowed


# -- effective mode and kill-switch ------------------------------------------------------------


def test_the_effective_mode_is_the_strictest_of_the_gate_and_the_scopes() -> None:
    shadow = Gate(mode="shadow")
    with delegated(Scope(deny=frozenset({"pay"}), mode=Mode.ENFORCE), agent="w"):
        d = shadow.decide(Action("pay"))
    assert d.mode is Mode.ENFORCE and d.enforced and not d.allowed
    assert shadow.decide(Action("pay")).mode is Mode.SHADOW  # outside the block: unchanged

    with delegated(Scope(mode=Mode.SHADOW), agent="w"):  # a scope never relaxes a gate
        assert Gate(mode="enforce").decide(Action("read")).mode is Mode.ENFORCE

    # the delegating gate's mode travels with delegated(); a later set_mode is seen live
    parent = Gate(mode="shadow")
    with delegated(Scope(deny=frozenset({"pay"})), agent="w", gate=parent):
        assert shadow.decide(Action("pay")).allowed
        parent.set_mode("enforce")
        assert not shadow.decide(Action("pay")).allowed


def test_a_kill_switch_anywhere_in_the_stack_stops_the_delegate() -> None:
    parent, own = Gate(mode="shadow"), Gate(mode="shadow")
    with delegated(Scope(), agent="w", gate=parent):
        assert own.decide(Action("read")).allowed
        parent.engage_kill_switch("stop")
        d = own.decide(Action("read"))
        assert not d.allowed and d.enforced and _axioms(d) == {"kill-switch"}
        parent.release_kill_switch()
        assert own.decide(Action("read")).allowed
    parent.engage_kill_switch("stop")
    assert own.decide(Action("read")).allowed  # outside the block nothing reaches it


def test_the_deciding_gates_own_kill_switch_is_reported_once() -> None:
    gate = Gate(mode="shadow")
    gate.engage_kill_switch("stop")
    with delegated(Scope(), agent="w", gate=gate):
        d = gate.decide(Action("read"))
    assert [f.axiom for f in d.findings] == ["kill-switch"]


def test_a_gate_error_inside_a_scope_still_fails_closed() -> None:
    gate = Gate(mode="enforce")

    def boom(_: Action) -> bool:
        raise RuntimeError("axiom bug")

    gate.axioms.add(AxiomSpec("boom", boom, Level.BLOCK))
    with delegated(Scope(), agent="w"):
        assert not gate.decide(Action("read")).allowed


# -- where the context does and does not reach ----------------------------------------------


def test_a_thread_that_does_not_copy_the_context_sees_no_scope() -> None:
    if getattr(sys.flags, "thread_inherit_context", 0):
        pytest.skip("this interpreter copies the context into new threads")
    gate = Gate(mode="enforce")
    seen: dict[str, Any] = {}

    def work() -> None:
        seen["envelope"] = current_envelope()
        seen["allowed"] = gate.decide(Action("pay")).allowed

    with delegated(Scope(deny=frozenset({"pay"})), agent="w"):
        t = threading.Thread(target=work)
        t.start()
        t.join()
    assert seen == {"envelope": None, "allowed": True}  # a documented limit


def test_to_thread_and_create_task_keep_the_scope() -> None:
    gate = Gate(mode="enforce")

    async def main() -> tuple[bool, bool, bool]:
        before = asyncio.create_task(asyncio.sleep(0))  # created outside the scope
        with delegated(Scope(deny=frozenset({"pay"})), agent="w"):
            in_thread = await asyncio.to_thread(lambda: gate.decide(Action("pay")).allowed)
            in_task = await asyncio.create_task(_allowed(gate))
        await before
        gate.reset()  # the blocked calls left the agent in Safe State
        return in_thread, in_task, gate.decide(Action("pay")).allowed

    async def _allowed(g: Gate) -> bool:
        return g.decide(Action("pay")).allowed

    in_thread, in_task, outside = asyncio.run(main())
    assert (in_thread, in_task, outside) == (False, False, True)


def test_two_tasks_do_not_share_a_scope() -> None:
    gate = Gate(mode="enforce")

    async def delegate(deny: str) -> list[bool]:
        with delegated(Scope(deny=frozenset({deny})), agent=deny):
            await asyncio.sleep(0)
            return [gate.decide(Action(t)).allowed for t in ("read", "pay")]

    async def main() -> list[list[bool]]:
        return list(await asyncio.gather(delegate("read"), delegate("pay")))

    results = asyncio.run(main())
    assert results[0][0] is False and results[1][1] is False
    assert current_envelope() is None


def test_a_generator_cannot_hold_a_scope_open_across_a_yield() -> None:
    def leaky() -> Iterator[int]:
        with delegated(Scope(), agent="w"):
            yield 1

    with pytest.raises(RuntimeError, match="generator"):
        next(leaky())
    assert current_envelope() is None

    async def aleaky() -> Any:
        with delegated(Scope(), agent="w"):
            yield 1

    async def drive() -> None:
        async for _ in aleaky():
            pass

    with pytest.raises(RuntimeError, match="generator"):
        asyncio.run(drive())
    assert current_envelope() is None


def test_a_scope_closed_in_another_context_is_an_error() -> None:
    cm = delegated(Scope(), agent="w")
    cm.__enter__()
    try:
        with pytest.raises(RuntimeError, match="different context"):
            contextvars.copy_context().run(cm.__exit__, None, None, None)
    finally:
        cm.__exit__(None, None, None)
        from aeon.axioms import _scope

        _scope._STACK.set(())  # the failed close left the level pushed


# -- a stack machine ---------------------------------------------------------------------------


class EnvelopeMachine(RuleBasedStateMachine):
    """Push and pop scopes at random; the gate must agree with a plain model of the stack."""

    @initialize()
    def start(self) -> None:
        self.open: list[contextlib.AbstractContextManager[Envelope]] = []
        self.model: list[Scope] = []

    @rule(scope=plain_scopes)
    def push(self, scope: Scope) -> None:
        cm = delegated(scope, agent=f"level{len(self.model)}")
        cm.__enter__()
        self.open.append(cm)
        self.model.append(scope)

    @precondition(lambda self: bool(self.model))
    @rule()
    def pop(self) -> None:
        self.open.pop().__exit__(None, None, None)
        self.model.pop()

    @rule(tool=st.sampled_from(TOOLS), approved=st.booleans())
    def decide(self, tool: str, approved: bool) -> None:
        d = Gate(mode="enforce", approver=lambda _: True).decide(Action(tool, approved=approved))
        forbidden = any(not s.permits(tool) for s in self.model)
        assert d.allowed == (not forbidden)
        if forbidden:
            assert "scope" in _axioms(d)

    @invariant()
    def envelope_matches_the_model(self) -> None:
        env = current_envelope()
        if not self.model:
            assert env is None
        else:
            assert env is not None and list(env.frames) == self.model
            assert env.depth == len(self.model)

    def teardown(self) -> None:
        while self.open:
            self.open.pop().__exit__(None, None, None)
        assert current_envelope() is None


def test_stack_state_machine_agrees_with_the_model() -> None:
    run_state_machine_as_test(
        EnvelopeMachine,
        settings=settings(
            max_examples=40,
            stateful_step_count=25,
            deadline=None,
            suppress_health_check=list(HealthCheck),
        ),
    )


def test_a_kill_switch_from_the_stack_does_not_leave_the_agent_in_safe_state() -> None:
    parent, own = Gate(mode="shadow"), Gate(mode="enforce")
    with delegated(Scope(), agent="w", gate=parent):
        parent.engage_kill_switch("stop")
        d = own.decide(Action("read", agent="w"))
        assert not d.allowed and not d.safe_state and own.safe_state("w") is None
        parent.release_kill_switch()
        assert own.decide(Action("read", agent="w")).allowed  # no reset needed


def test_the_counter_keeps_only_as_many_ids_as_the_limit() -> None:
    from aeon.axioms._scope import _Counter

    counter = _Counter()
    positions = [counter.ordinal(f"a{i}", 3) for i in range(50)]
    assert positions == list(range(1, 51)) and len(counter._seen) == 3
    assert counter.ordinal("a0", 3) == 1  # an id already counted keeps its place


def test_closing_in_another_context_does_not_mask_the_error_leaving_the_block() -> None:
    import contextvars

    from aeon.axioms import _scope

    cm = delegated(Scope(), agent="w")
    cm.__enter__()
    try:
        err = KeyError("original")
        # the close fails in this context, but the error leaving the block is not replaced:
        # __exit__ reports it as not handled, so the caller's own raise carries on
        handled = contextvars.copy_context().run(cm.__exit__, KeyError, err, None)
        assert handled is False
    finally:
        _scope._STACK.set(())


def test_closing_in_another_context_inside_an_except_block_still_raises() -> None:
    import contextvars

    cm = delegated(Scope(), agent="x")
    contextvars.copy_context().run(cm.__enter__)
    try:
        raise KeyError("handled around the block")
    except KeyError:
        with pytest.raises(RuntimeError, match="different context"):
            cm.__exit__(None, None, None)
