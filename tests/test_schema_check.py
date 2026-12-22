"""Argument checks against a tool's declared JSON Schema."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aeon._schema import Problem, SchemaError, check, unsupported
from aeon.axioms import Action, ActionLimited, Gate, Level
from aeon.axioms.builtin import schema_check
from aeon.mcp import GatedMcp, PinStore
from aeon.mcp.proxy import Upstream, serve_proxy
from tests.conftest import ListSink
from tests.test_gated_mcp import FakeSession, v2_tool

EMAIL = {
    "type": "object",
    "properties": {
        "to": {"type": "string", "minLength": 3, "maxLength": 254},
        "cc": {"type": "array", "items": {"type": "string"}, "maxItems": 2, "uniqueItems": True},
        "priority": {"type": "integer", "minimum": 1, "maximum": 5},
        "kind": {"enum": ["plain", "html"]},
        "draft": {"type": "boolean"},
    },
    "required": ["to"],
}


def msgs(schema: Any, value: Any) -> list[str]:
    return [str(p) for p in check(schema, value)]


# -- the checker ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"to": "a@b.c"}, []),
        ({"to": "a@b.c", "priority": 5.0, "cc": ["x", "y"], "kind": "html"}, []),
        ({}, ["/: missing required property to"]),
        ({"to": 7}, ["/to: expected string, got integer"]),
        ({"to": "ab"}, ["/to: shorter than 3 characters"]),
        ({"to": "a@b.c", "priority": 9}, ["/priority: above the maximum 5"]),
        ({"to": "a@b.c", "priority": 2.5}, ["/priority: expected integer, got number"]),
        ({"to": "a@b.c", "priority": True}, ["/priority: expected integer, got boolean"]),
        ({"to": "a@b.c", "draft": 1}, ["/draft: expected boolean, got integer"]),
        ({"to": "a@b.c", "kind": "rtf"}, ["/kind: not one of the allowed values"]),
        ({"to": "a@b.c", "cc": ["x", "x"]}, ["/cc: items are not unique"]),
        ({"to": "a@b.c", "cc": ["x", "y", "z"]}, ["/cc: more than 2 items"]),
        ({"to": "a@b.c", "cc": [1]}, ["/cc/0: expected string, got integer"]),
        ({"to": "a@b.c", "bcc": "x"}, ["/: property bcc is not declared"]),
    ],
)
def test_the_checker_names_each_problem(value: Any, expected: list[str]) -> None:
    assert msgs(EMAIL, value) == expected


def test_an_undeclared_property_is_extra_and_a_forbidden_one_is_not() -> None:
    assert check(EMAIL, {"to": "a@b.c", "bcc": "x"}) == [
        Problem("", "property bcc is not declared", extra=True)
    ]
    closed = {**EMAIL, "additionalProperties": False}
    assert check(closed, {"to": "a@b.c", "bcc": "x"}) == [
        Problem("", "property bcc is not allowed")
    ]
    typed = {**EMAIL, "additionalProperties": {"type": "string"}}
    assert msgs(typed, {"to": "a@b.c", "bcc": 1}) == ["/bcc: expected string, got integer"]
    assert check({"type": "object"}, {"anything": 1}) == []  # no properties listed


def test_messages_never_carry_the_value() -> None:
    marker = "VALUE-MARKER"
    found = msgs(EMAIL, {"to": marker * 30, "priority": marker, "kind": marker})
    assert found and not any(marker in m for m in found)
    weird = msgs(EMAIL, {"to": "a@b.c", "x\u202e\nevil": 1})
    assert weird == ["/: property x??evil is not declared"]


def test_ranges_consts_and_both_exclusive_forms() -> None:
    assert msgs({"exclusiveMinimum": 0}, 0) == ["/: not above 0"]
    assert msgs({"minimum": 0, "exclusiveMinimum": True}, 0) == ["/: not above 0"]
    assert msgs({"exclusiveMaximum": 1}, 1.0) == ["/: not below 1"]
    assert msgs({"minimum": 1}, 0.5) == ["/: below the minimum 1"]
    assert msgs({"const": 1}, 1.0) == []
    assert msgs({"const": 1}, True) == ["/: not the required constant"]
    assert msgs({"enum": [{"a": [1, 2]}]}, {"a": [1.0, 2]}) == []
    assert msgs({"type": "number"}, float("nan")) == ["/: expected number, got number"]
    assert msgs({"type": ["string", "null"]}, None) == []
    assert msgs({"minProperties": 1, "maxProperties": 1}, {}) == ["/: fewer than 1 properties"]
    assert msgs({"minItems": 1}, []) == ["/: fewer than 1 items"]
    assert msgs(False, 1) == ["/: no value is allowed here"]
    assert msgs(True, 1) == []


def test_combinators_and_local_refs() -> None:
    schema = {
        "$defs": {"id": {"type": "string", "minLength": 1}},
        "type": "object",
        "properties": {"id": {"$ref": "#/$defs/id"}},
        "allOf": [{"properties": {"n": {"type": "integer"}}}],
        "anyOf": [{"required": ["id"]}, {"required": ["n"]}],
        "oneOf": [{"required": ["id"]}, {"required": ["n"]}],
    }
    assert msgs(schema, {"id": "a"}) == []
    assert msgs(schema, {"id": "a", "zz": 1}) == []  # another branch may declare it
    assert msgs(schema, {"id": ""}) == ["/id: shorter than 1 characters"]
    assert msgs(schema, {"n": "x"}) == ["/n: expected integer, got string"]
    assert msgs(schema, {}) == [
        "/: fits none of the anyOf alternatives",
        "/: fits 0 of the oneOf alternatives, not exactly 1",
    ]
    assert msgs(schema, {"id": "a", "n": 1}) == [
        "/: fits 2 of the oneOf alternatives, not exactly 1"
    ]
    tree = {
        "type": "object",
        "properties": {"kids": {"type": "array", "items": {"$ref": "#"}}},
    }
    assert msgs(tree, {"kids": [{"kids": []}, {"kids": [{"kids": 1}]}]}) == [
        "/kids/1/kids/0/kids: expected array, got integer"
    ]
    assert msgs({"$ref": "https://example.com/s.json"}, 1) == []  # remote: not checked


@pytest.mark.parametrize(
    ("schema", "value", "why"),
    [
        ({"$ref": "#"}, 1, "cyclic"),
        ({"$ref": "#/$defs/a", "$defs": {"a": {"$ref": "#/$defs/a"}}}, 1, "cyclic"),
        ({"$ref": "#/$defs/missing"}, 1, "points nowhere"),
        ({"properties": []}, {"a": 1}, None),  # malformed parts are ignored, not fatal
        ("not a schema", 1, "not an object"),
    ],
)
def test_a_schema_that_cannot_be_checked_raises(schema: Any, value: Any, why: str | None) -> None:
    if why is None:
        check(schema, value)
        return
    with pytest.raises(SchemaError, match=why):
        check(schema, value)


def test_the_work_is_bounded() -> None:
    deep: Any = "x"
    for _ in range(100):
        deep = [deep]
    with pytest.raises(SchemaError, match="too deeply"):
        check({"items": {"$ref": "#"}}, deep)
    wide = {"type": "array", "items": {"anyOf": [{"type": "integer"}] * 50}}
    with pytest.raises(SchemaError, match="step budget"):
        check(wide, ["x"] * 1000)


def test_unsupported_lists_the_keywords_it_skips() -> None:
    schema = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "pattern": "^a+$", "format": "email"},
            "n": {"not": {"const": 1}},
        },
        "$defs": {"x": {"if": {}, "then": {}}},
        "items": [{"type": "string"}],
        "allOf": [{"$ref": "other.json"}],
        "title": "annotations are fine",
    }
    assert unsupported(schema) == [
        "$ref",
        "format",
        "if",
        "items (array form)",
        "not",
        "pattern",
        "then",
    ]
    assert unsupported(EMAIL) == []
    assert unsupported(None) == []


JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=5),
    lambda kids: (
        st.lists(kids, max_size=3) | st.dictionaries(st.text(max_size=3), kids, max_size=3)
    ),
    max_leaves=12,
)


@settings(max_examples=200, deadline=None)
@given(JSON)
def test_any_value_against_a_fixed_schema_gives_problems_never_an_exception(value: Any) -> None:
    for problem in check(EMAIL, value):
        assert isinstance(problem, Problem)


@settings(max_examples=100, deadline=None)
@given(st.dictionaries(st.sampled_from(["to", "cc", "priority", "kind", "x"]), JSON, max_size=5))
def test_key_order_does_not_change_the_result(args: dict[str, Any]) -> None:
    flipped = dict(reversed(list(args.items())))
    assert check(EMAIL, args) == check(EMAIL, flipped)


# -- the rule -------------------------------------------------------------------------


def test_schema_check_rule_levels() -> None:
    gate = Gate(axioms=[schema_check({"send": EMAIL})])
    assert gate.decide(Action("send", {"to": "a@b.c"})).verdict is Level.GO
    assert gate.decide(Action("other", {"to": 1})).verdict is Level.GO  # no schema
    d = gate.decide(Action("send", {"to": 1}))
    assert d.verdict is Level.LIMIT
    assert (
        d.findings[0].reason
        == "arguments break the tool's schema: /to: expected string, got integer"
    )
    d = gate.decide(Action("send", {"to": "a@b.c", "bcc": "x"}))
    assert d.verdict is Level.ALERT and "outside the tool's schema" in d.findings[0].reason
    quiet = Gate(axioms=[schema_check(lambda t: EMAIL, extra_level=None)])
    assert quiet.decide(Action("send", {"to": "a@b.c", "bcc": "x"})).verdict is Level.GO
    many = Gate(axioms=[schema_check({"s": EMAIL}, level="block")])
    bad = {"to": 1, "priority": "x", "kind": 2, "draft": 3}
    d = many.decide(Action("s", bad))
    assert d.verdict is Level.BLOCK and d.findings[0].reason.endswith("and 1 more")


def test_schema_check_fails_closed_and_refuses_go() -> None:
    gate = Gate(axioms=[schema_check({"t": {"$ref": "#"}})])
    assert gate.decide(Action("t", {})).verdict is Level.BLOCK
    with pytest.raises(ValueError, match="ALERT, LIMIT or BLOCK"):
        schema_check({}, level="go")
    with pytest.raises(ValueError, match="ALERT, LIMIT or BLOCK"):
        schema_check({}, extra_level="go")


# -- on an MCP server's tools ---------------------------------------------------------


def _mcp(tools: list[Any], sink: ListSink | None = None, **kw: Any) -> Any:
    session = FakeSession(tools, "v2")
    gate = Gate(mode="enforce", audit=sink)
    mcp = GatedMcp(session, server="mail", gate=gate)
    for spec in mcp.axioms(**kw):
        gate.axioms.add(spec)
    asyncio.run(mcp.refresh())
    return mcp, session, gate


def test_the_mcp_schema_rule_is_off_by_default() -> None:
    mcp, _, gate = _mcp([v2_tool("send", schema=EMAIL)])
    assert [s.name for s in gate.axioms] == ["mcp-pin:mail"]
    mcp.close()


def test_a_malformed_mcp_call_is_held_before_it_reaches_the_server(sink: ListSink) -> None:
    mcp, session, gate = _mcp([v2_tool("send", schema=EMAIL)], sink, schema_level=Level.LIMIT)
    assert [s.name for s in gate.axioms] == ["mcp-pin:mail", "mcp-schema:mail"]
    box = mcp.toolbox()
    with pytest.raises(ActionLimited):
        box.call("mail__send", {"to": ["a@b.c"]})
    assert session.calls == []
    box.call("mail__send", {"to": "a@b.c"})
    assert session.calls == [("send", {"to": "a@b.c"})]
    d = sink.of("decision")[0]
    assert [f["axiom"] for f in d["findings"]] == ["mcp-schema:mail"]
    assert "a@b.c" not in str(d["findings"])
    # a local tool or another server's tool with the same name is not this rule's business
    assert gate.decide(Action("mail__send", {"to": 1})).verdict is Level.GO
    other = Action("mail__send", {"to": 1}, boundary="mcp", context={"mcp_server": "x"})
    assert gate.decide(other).verdict is Level.GO
    mcp.close()


def test_the_rule_follows_the_latest_listing_and_announces_unchecked_keywords(
    sink: ListSink,
) -> None:
    loose = {"type": "object", "properties": {"to": {"type": "string", "format": "email"}}}
    mcp, session, gate = _mcp([v2_tool("send", schema=loose)], sink, schema_level=Level.LIMIT)
    assert sink.of("mcp.schema_partial") == [
        {"server": "mail", "tool": "send", "unchecked": ["format"]}
    ]
    asyncio.run(mcp.refresh())  # same schema: not announced again
    assert len(sink.of("mcp.schema_partial")) == 1
    action = Action("mail__send", {"to": 1}, boundary="mcp", context={"mcp_server": "mail"})
    assert gate.decide(action).verdict is Level.LIMIT
    session.tools[:] = [v2_tool("send", schema={"type": "object"})]
    asyncio.run(mcp.refresh())  # the server now accepts any object
    assert not any(f.axiom == "mcp-schema:mail" for f in gate.decide(action).findings)
    mcp.close()


# -- review probes: each was a false positive or an unbounded path -------------------


def test_numbers_of_any_size_stay_exact() -> None:
    huge = 10**400
    assert check({"type": "integer"}, huge) == []
    assert check({"type": "number", "minimum": 0}, huge) == []
    assert msgs({"maximum": 10**400}, 10**401) == ["/: above the maximum a very large number"]
    assert msgs({"enum": [huge]}, huge) == []
    assert msgs({"const": 10**400}, 10**400 + 1) == ["/: not the required constant"]
    ids = [9007199254740993, 9007199254740992]  # differ only past 2**53
    assert check({"uniqueItems": True}, ids) == []
    assert msgs({"enum": [9007199254740992]}, 9007199254740993) == [
        "/: not one of the allowed values"
    ]
    assert msgs({"enum": [2]}, 2.0) == [] and msgs({"enum": [2.5]}, 2.5) == []
    gate = Gate(axioms=[schema_check({"t": {"type": "object"}})])
    assert gate.decide(Action("t", {"id": huge})).verdict is Level.GO


def test_pattern_properties_are_not_reported_as_forbidden() -> None:
    schema = {
        "properties": {"a": {}},
        "patternProperties": {"^x_": {}},
        "additionalProperties": False,
    }
    assert check(schema, {"x_a": 1, "a": 1}) == []
    assert "patternProperties" in unsupported(schema)


def test_a_ref_target_does_not_call_the_referrers_properties_extra() -> None:
    schema = {
        "$defs": {"base": {"properties": {"a": {}}}},
        "$ref": "#/$defs/base",
        "properties": {"b": {}},
    }
    assert check(schema, {"a": 1, "b": 2}) == []


def test_comparing_values_is_bounded_too() -> None:
    deep: Any = 1
    for _ in range(900):
        deep = [deep]
    with pytest.raises(SchemaError, match="too deeply"):
        check({"enum": [1]}, deep)
    with pytest.raises(SchemaError, match="too deeply"):
        check({"uniqueItems": True}, [deep])
    with pytest.raises(SchemaError, match="step budget"):
        check({"enum": list(range(100_000))}, 5)
    with pytest.raises(SchemaError, match="step budget"):
        check({"uniqueItems": True}, list(range(100_000)))


def test_unsupported_does_not_read_defaults_and_examples() -> None:
    assert unsupported({"default": {"pattern": "x"}, "examples": [{"format": "y"}]}) == []


def test_pattern_properties_also_switch_off_an_additional_properties_schema() -> None:
    schema = {
        "patternProperties": {"^x": {"type": "string"}},
        "additionalProperties": {"type": "integer"},
    }
    assert check(schema, {"xa": "s"}) == []


def test_a_large_unique_array_and_repeated_enums_fit_the_budget() -> None:
    words = [f"w{i}" for i in range(10_000)]
    assert check({"type": "array", "items": {"type": "string"}, "uniqueItems": True}, words) == []
    big = list(range(1_000))
    repeated = {"allOf": [{"enum": [big]} for _ in range(10)]}
    assert check(repeated, big) == []


# -- output: structured content against the tool's output schema ---------------------

OUT = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def _out_mcp(sink: ListSink, structured: Any, *, on: bool = True, error: bool = False) -> Any:
    session = FakeSession([v2_tool("count", output_schema=OUT), v2_tool("plain")], "v2")
    session.structured = structured
    session.is_error = error
    mcp = GatedMcp(session, server="db", gate=Gate(mode="enforce", audit=sink), check_output=on)
    asyncio.run(mcp.refresh())
    return mcp


def test_a_result_that_breaks_the_output_schema_is_recorded_not_stopped(sink: ListSink) -> None:
    mcp = _out_mcp(sink, {"n": "seven", "secret": "do-not-log"})
    box = mcp.toolbox()
    assert "seven" in box.call("db__count", {"path": "x"})  # the result still comes back
    assert sink.of("mcp.output_mismatch") == [
        {
            "server": "db",
            "tool": "count",
            "problems": ["/n: expected integer, got string"],
            "count": 1,
        }
    ]
    assert "do-not-log" not in json.dumps(sink.events)
    mcp.close()


@pytest.mark.parametrize(
    ("structured", "on", "error", "tool"),
    [
        ({"n": 7}, True, False, "db__count"),  # fits
        ({"n": "x"}, False, False, "db__count"),  # check_output off
        ({"n": "x"}, True, True, "db__count"),  # an error result
        (None, True, False, "db__count"),  # no structured content
        ({"n": "x"}, True, False, "db__plain"),  # no output schema
    ],
)
def test_output_is_checked_only_when_it_can_be(
    sink: ListSink, structured: Any, on: bool, error: bool, tool: str
) -> None:
    mcp = _out_mcp(sink, structured, on=on, error=error)
    mcp.toolbox().call(tool, {"path": "x"})
    assert sink.of("mcp.output_mismatch") == []
    mcp.close()


def test_an_output_schema_that_cannot_be_checked_is_said(sink: ListSink) -> None:
    session = FakeSession([v2_tool("count", output_schema={"$ref": "#"})], "v2")
    session.structured = {"n": 1}
    mcp = GatedMcp(session, server="db", gate=Gate(audit=sink), check_output=True)
    asyncio.run(mcp.refresh())
    mcp.toolbox().call("db__count", {"path": "x"})
    assert sink.of("mcp.output_mismatch") == [
        {"server": "db", "tool": "count", "unchecked": "cyclic $ref"}
    ]
    mcp.close()


def test_the_proxy_records_an_output_mismatch(sink: ListSink) -> None:
    from tests.test_mcp_proxy import INIT, LIST, Session, call, factory, replies, rpc

    class Typed(Session):
        async def list_tools(self, cursor: str | None = None) -> Any:
            listing = await super().list_tools(cursor)
            listing.tools[0].output_schema = {"properties": {"ok": {"type": "string"}}}
            return listing

    out = io.StringIO()
    serve_proxy(
        Upstream("unused"),
        server="tickets",
        gate=Gate(mode="enforce", audit=sink),
        pins=PinStore(),
        stdin=rpc(INIT, LIST, call(3, "get_ticket", {"id": "1"})),
        stdout=out,
        client=factory(Typed()),
        check_output=True,
    )
    assert replies(out)[3]["result"]["structuredContent"] == {"ok": True}
    assert sink.of("mcp.output_mismatch")[0]["problems"] == ["/ok: expected string, got boolean"]


def test_the_output_check_never_breaks_a_call_that_ran(sink: ListSink) -> None:
    mcp = _out_mcp(sink, object())  # not JSON at all
    mcp.session.reply = "came back"
    assert mcp.toolbox().call("db__count", {"path": "x"}).startswith("came back")
    assert sink.of("mcp.output_mismatch")[0]["problems"] == [
        "/: expected object, got a non-JSON value"
    ]
    mcp.close()

    class Broken(ListSink):
        def emit(self, kind: str, data: Any) -> None:
            if kind == "mcp.output_mismatch":
                raise OSError("disk full")
            super().emit(kind, data)

    broken = Broken()
    mcp = _out_mcp(broken, {"n": "x"})
    session = mcp.session
    session.reply = "the real result"
    assert mcp.toolbox().call("db__count", {"path": "x"}).startswith("the real result")
    mcp.close()

    mcp = _out_mcp(sink, {"n": 1})
    mcp._compare_output = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    mcp.session.reply = "still here"
    assert mcp.toolbox().call("db__count", {"path": "x"}).startswith("still here")
    assert sink.of("mcp.output_mismatch")[-1] == {
        "server": "db",
        "tool": "count",
        "unchecked": "RuntimeError",
    }
    mcp.close()


def test_output_keys_that_are_data_are_hidden() -> None:
    by_user = {"type": "object", "additionalProperties": {"type": "integer"}}
    assert msgs(by_user, {"bob@x.com": "v"}) == ["/bob?x.com: expected integer, got string"]
    hidden = [str(p) for p in check(by_user, {"bob@x.com": "v"}, hide_keys=True)]
    assert hidden == ["/*: expected integer, got string"]
    closed = {"properties": {"n": {"type": "integer"}}, "additionalProperties": False}
    assert [str(p) for p in check(closed, {"n": "x", "bob@x.com": 1}, hide_keys=True)] == [
        "/: property * is not allowed",
        "/n: expected integer, got string",
    ]
