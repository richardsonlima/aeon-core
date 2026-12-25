"""Tests for the MCP client configuration check of ``aeon doctor``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aeon.cli.doctor import _mcp_route
from aeon.cli.main import main

PROXY = ["mcp", "proxy", "--server", "files", "--", "npx", "server-files"]


@pytest.mark.parametrize(
    ("entry", "route"),
    [
        ({"command": "aeon", "args": PROXY}, "proxy"),
        ({"command": "/opt/venv/bin/aeon", "args": ["--config", "a.toml", *PROXY]}, "proxy"),
        ({"command": "C:\\venv\\Scripts\\aeon.exe", "args": PROXY}, "proxy"),
        ({"command": "uv", "args": ["run", "aeon", *PROXY]}, "proxy"),
        ({"command": "python", "args": ["-m", "aeon", *PROXY]}, "proxy"),
        ({"command": "aeon", "args": ["mcp", "proxy", "--mode", "shadow", "--", "x"]}, "shadow"),
        ({"command": "aeon", "args": ["mcp", "proxy", "--mode=shadow", "--", "x"]}, "shadow"),
        ({"command": "aeon", "args": PROXY, "env": {"AEON_MODE": "shadow"}}, "shadow"),
        (
            {
                "command": "aeon",
                "args": ["mcp", "proxy", "--mode", "enforce"],
                "env": {"AEON_MODE": "shadow"},
            },
            "proxy",
        ),
        ({"command": "aeon", "args": [*PROXY, "--mode", "shadow"]}, "proxy"),
        ({"command": "uv", "args": ["run", "aeon", "docs", "mcp"]}, "own"),
        ({"command": "aeon", "args": ["runtime", "mcp"]}, "own"),
        ({"command": "npx", "args": ["server-files"]}, "direct"),
        ({"command": "npx", "args": ["server-files", "--", "aeon", "mcp", "proxy"]}, "direct"),
        ({"command": "npx", "args": ["mcp", "proxy"]}, "direct"),
        ({"command": "aeon"}, "direct"),
        ({"url": "https://mcp.example.com/mcp"}, "direct"),
        ({"url": "http://localhost.evil.example/mcp"}, "direct"),
        ({"url": "http://[bad"}, "direct"),
        ({"url": "http://127.0.0.1:8790/mcp"}, "local"),
        ("text", "direct"),
        (None, "direct"),
    ],
)
def test_route(entry: Any, route: str) -> None:
    assert _mcp_route(entry) == route


def checks(capsys: Any, *argv: str) -> dict[str, dict[str, Any]]:
    assert main(["doctor", "--json", *argv]) == 0
    doc = json.loads(capsys.readouterr().out)
    return {c["name"]: c for c in doc["checks"] if c["name"].startswith("mcp config")}


def test_doctor_names_the_servers_reached_without_the_proxy(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    assert checks(capsys) == {}
    direct = {"command": "npx", "args": ["--key", "sk-live-1"], "env": {"K": "sk-live-2"}}
    config = {
        "files": {"command": "aeon", "args": PROXY},
        "mail\u202e\n": direct,
        "web": {"url": "https://u:sk-live-3@h/mcp", "headers": {"A": "sk-live-4"}},
        "near": {"url": "http://localhost:1/mcp"},
    }
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": config}))
    (tmp_path / ".vscode").mkdir()
    (tmp_path / ".vscode" / "mcp.json").write_text(json.dumps({"servers": {"mail": direct}}))
    extra = tmp_path / "desktop.json"
    extra.write_text(json.dumps({"mcpServers": {"files": config["files"]}}))
    found = checks(capsys, "--mcp-config", str(extra))
    assert "sk-live" not in json.dumps(found)
    main_config = found["mcp config .mcp.json"]
    assert main_config["status"] == "warn"
    assert "4 server(s); 1 through aeon mcp proxy" in main_config["detail"]
    assert "without the gate: mail<U+202E>, web" in main_config["detail"]
    assert "loopback URL, not checked: near" in main_config["detail"]
    assert found["mcp config .vscode/mcp.json"]["status"] == "warn"
    assert found[f"mcp config {extra}"]["status"] == "ok"


@pytest.mark.parametrize("text", ["{", "[]", '{"mcpServers": []}', "[" * 100_000, "{}"])
def test_a_config_that_cannot_be_read_is_a_warning(
    text: str, tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".mcp.json").write_text(text)
    assert checks(capsys)["mcp config .mcp.json"]["status"] == "warn"


def test_editor_style_json_and_a_byte_order_mark_are_read(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".vscode").mkdir()
    text = """{ // servers
      "servers": { /* one */ "web": {"url": "https://h//mcp", "note": "a,]", }, },
    }"""
    (tmp_path / ".vscode" / "mcp.json").write_text("\ufeff" + text, encoding="utf-8")
    (tmp_path / "aeon.toml").write_text("[aeon\n")  # a broken config does not skip the check
    assert main(["doctor", "--json"]) == 1
    found = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert "without the gate: web" in found["mcp config .vscode/mcp.json"]["detail"]


def test_a_name_that_cannot_be_encoded_does_not_hide_the_servers(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {"a\\ud800b": {"command": "x"}}}')
    detail = checks(capsys)["mcp config .mcp.json"]["detail"]
    assert "without the gate: a<U+D800>b" in detail
    assert main(["doctor"]) == 0


def test_a_named_config_that_is_missing_is_a_warning(tmp_path: Path, capsys: Any) -> None:
    missing = str(tmp_path / "none.json")
    assert checks(capsys, "--mcp-config", missing)[f"mcp config {missing}"]["status"] == "warn"
