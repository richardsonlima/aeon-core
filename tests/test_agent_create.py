"""``aeon agent create``: the project it writes has to run and pass its own tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aeon.audit import read
from aeon.cli.main import main
from aeon.cli.scaffold import PROJECT


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "new" / "notes"
    assert main(["agent", "create", str(root)]) == 0
    return root


def python(root: Path, *args: str, stdin: str = "", **env: str) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("AEON_", "COV_", "PYTEST"))}
    return subprocess.run(
        [sys.executable, *args],
        cwd=root,
        env={**clean, "PYTHONIOENCODING": "utf-8", **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        input=stdin,
        timeout=120,
    )


def test_the_new_project_passes_its_own_tests(project: Path) -> None:
    done = python(project, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "4 passed" in done.stdout


def test_its_tests_notice_a_missing_rule(project: Path) -> None:
    rules = project / "aeon_axioms.py"
    body = rules.read_text("utf-8")
    assert 'require_approval(["delete_note"]' in body
    rules.write_text(body.replace('require_approval(["delete_note"]', "require_approval([]"))
    assert python(project, "-m", "pytest", "-q", "-p", "no:cacheprovider").returncode == 1


def test_it_runs_from_another_directory_and_logs_in_the_project(
    project: Path, tmp_path: Path
) -> None:
    code = (
        "import sys; sys.path[:0] = [sys.argv[1]]\n"
        "from agent import make_agent\n"
        "from test_agent import DELETE, scripted\n"
        "agent = make_agent(scripted(DELETE))\n"
        "print(agent.gate.mode.value, agent.run('go').status)\n"
        "agent.gate.audit.close()\n"
    )
    done = python(tmp_path, "-c", code, str(project))
    assert done.stdout.split() == ["shadow", "completed"], done.stderr
    kinds = [r["data"]["verdict"] for r in read(project / ".aeon/audit.jsonl")
             if r["type"] == "decision"]  # fmt: skip
    assert kinds == ["LIMIT"]


def test_without_a_key_it_says_which_one_is_missing(project: Path) -> None:
    done = python(project, "agent.py", "hi", OPENROUTER_API_KEY="")
    assert done.returncode != 0
    assert "OPENROUTER_API_KEY" in done.stderr
    assert "Traceback" not in done.stderr


def test_a_model_without_a_provider_is_a_clean_error(project: Path) -> None:
    done = python(project, "agent.py", "hi", AEON_LLM_MODEL="gpt-4o-mini", OPENROUTER_API_KEY="k")
    assert done.returncode != 0
    assert "provider:model" in done.stderr
    assert "Traceback" not in done.stderr


TWO_DELETES = """
import agent, tools
from test_agent import scripted
calls = [("delete_note", {"name": n}) for n in ("old.txt", "todo.txt")]
made = agent.make_agent(scripted(*calls), mode="enforce")
agent.make_agent = lambda: made
agent.main()
print("left:", sorted(tools.NOTES))
"""


@pytest.mark.parametrize(
    ("stdin", "left"),
    [("y\ny\n", []), ("y\nn\n", ["todo.txt"]), ("", ["old.txt", "todo.txt"])],
    ids=["both approved", "second refused", "no terminal"],
)
def test_the_command_line_asks_for_each_delete(project: Path, stdin: str, left: list[str]) -> None:
    done = python(project, "-c", TWO_DELETES, stdin=stdin)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("approve delete_note") == 2
    assert "None" not in done.stdout
    assert "Done." in done.stdout
    assert f"left: {left}" in done.stdout


def test_existing_files_are_never_half_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text("mine")
    assert main(["agent", "create", str(tmp_path)]) != 0
    assert "README.md" in capsys.readouterr().err
    assert [p.name for p in tmp_path.iterdir()] == ["README.md"]
    assert (tmp_path / "README.md").read_text() == "mine"
    assert main(["agent", "create", str(tmp_path), "--force", "--json"]) == 0
    written = json.loads(capsys.readouterr().out)["written"]
    assert sorted(Path(p).name for p in written) == sorted(PROJECT)


def test_a_file_in_the_way_is_a_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "x").write_text("")
    assert main(["agent", "create", str(tmp_path / "x")]) != 0
    assert "is not a directory" in capsys.readouterr().err


def test_a_path_under_a_file_is_a_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "x").write_text("")
    assert main(["agent", "create", str(tmp_path / "x" / "y")]) != 0
    err = capsys.readouterr().err
    assert "cannot write" in err
    assert "unexpected" not in err


@pytest.mark.parametrize("force", [[], ["--force"]])
def test_a_directory_in_place_of_a_file_stops_before_writing(
    tmp_path: Path, force: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "tools.py").mkdir()
    assert main(["agent", "create", str(tmp_path), *force]) != 0
    assert "not a regular file: tools.py" in capsys.readouterr().err
    assert [p.name for p in tmp_path.iterdir()] == ["tools.py"]


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege on Windows")
@pytest.mark.parametrize("force", [[], ["--force"]])
@pytest.mark.parametrize("exists", [True, False])
def test_nothing_is_written_through_a_link(tmp_path: Path, force: list[str], exists: bool) -> None:
    outside, root = tmp_path / "outside", tmp_path / "root"
    root.mkdir()
    if exists:
        outside.write_text("mine")
    (root / "README.md").symlink_to(outside)
    assert main(["agent", "create", str(root), *force]) != 0
    assert [p.name for p in root.iterdir()] == ["README.md"]
    assert outside.exists() is exists
    if exists:
        assert outside.read_text() == "mine"
