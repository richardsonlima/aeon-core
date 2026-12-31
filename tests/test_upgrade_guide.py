"""The search in the upgrade guide finds the rules that change, and only those."""

from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).parents[1] / "docs" / "get-started"


def test_the_search_finds_rules_written_with_one_name() -> None:
    commands = []
    for page in ("upgrade.md", "upgrade.pt.md"):
        found = re.search(r'^grep -rnE "(.+)" --include', (DOCS / page).read_text("utf-8"), re.M)
        assert found is not None
        commands.append(found[1].replace('\\"', '"'))
    assert commands[0] == commands[1]
    pattern = re.compile(commands[0])
    for rule in (
        'deny_tools("rm")',
        "allow_tools('read')",
        'require_approval( "pay")',
        'protect_paths("/etc/app/audit.key")',
        'rate_limit(3, 60, tools="search")',
        "deny_arg_pattern('x', args='path')",
        '@axiom(tools="rm")',
    ):
        assert pattern.search(rule), rule
    for rule in ('deny_tools(["rm"])', 'allow_tools({"read"})', 'rate_limit(3, 60, tools=("a",))'):
        assert not pattern.search(rule), rule
