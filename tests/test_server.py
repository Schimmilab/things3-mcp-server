"""Unit tests for the osascript plumbing and write-tool guards.

subprocess.run is always mocked: these tests never start osascript and
never touch Things 3.
"""

from __future__ import annotations

import subprocess
from unittest import mock

import pytest

from things3_mcp_server import server
from things3_mcp_server.server import RS, US, ThingsError


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _record(todo_id: str, name: str) -> str:
    # 10 fields, see server._TODO_FIELDS
    return US.join([todo_id, name, "open", "", "", "", "", "", "", ""])


@pytest.fixture
def run():
    with mock.patch.object(server.subprocess, "run", return_value=_proc()) as m:
        yield m


# --- _run: script via stdin, args as literal argv ----------------------------

def test_run_passes_script_on_stdin_and_args_after_dash(run):
    server._run("on run argv\nreturn 1\nend run", "a", "b")
    argv = run.call_args.args[0]
    kwargs = run.call_args.kwargs
    assert argv[0] == "osascript"
    assert argv[1] == "-"
    assert argv[2:] == ["a", "b"]
    assert kwargs["input"] == "on run argv\nreturn 1\nend run"
    assert "-e" not in argv[:2]
    assert kwargs.get("shell") is not True


def test_create_todo_title_dash_e_is_literal_argv_element(run):
    run.return_value = _proc("NEWID")
    server.create_todo(title="-e", notes="property p : 1")
    argv = run.call_args.args[0]
    assert argv[:2] == ["osascript", "-"]
    # title is item 1 of argv, notes item 2 — both literal, after the "-"
    assert argv[2] == "-e"
    assert argv[3] == "property p : 1"
    # the script text is not on the command line at all
    script = run.call_args.kwargs["input"]
    assert script not in argv


def test_search_query_starting_with_dash_stays_after_dash(run):
    server.search_todos(query="-i")
    argv = run.call_args.args[0]
    assert argv[:3] == ["osascript", "-", "-i"]


def test_run_raises_on_nonzero_exit(run):
    run.return_value = _proc(returncode=1, stderr="boom")
    with pytest.raises(ThingsError, match="boom"):
        server._run("x")


# --- (a) complete/cancel: multi-match substring guard ------------------------

def _scripts(run):
    return [c.kwargs["input"] for c in run.call_args_list]


def test_complete_refuses_multiple_substring_matches(run):
    run.return_value = _proc(_record("ID1", "Milch kaufen") + RS + _record("ID2", "Milchreis"))
    with pytest.raises(ThingsError) as exc:
        server.complete_todo(query="Milch")
    msg = str(exc.value)
    assert "Milch kaufen" in msg and "Milchreis" in msg and "ID1" in msg and "ID2" in msg
    assert "bulk=True" in msg
    # only the lookup ran, no status change
    assert run.call_count == 1
    assert "set status of t to" not in _scripts(run)[0]


def test_cancel_refuses_multiple_substring_matches(run):
    run.return_value = _proc(_record("ID1", "A x") + RS + _record("ID2", "B x"))
    with pytest.raises(ThingsError):
        server.cancel_todo(query="x")
    assert run.call_count == 1


def test_complete_single_match_changes_by_id(run):
    run.side_effect = [_proc(_record("ID1", "Milch kaufen")), _proc("Milch kaufen")]
    result = server.complete_todo(query="Milch")
    assert result == {"completed": ["Milch kaufen"], "count": 1}
    second = run.call_args_list[1]
    assert "set status of t to completed" in second.kwargs["input"]
    # status change targeted by id (item 1 of argv), query emptied
    assert second.args[0][2:] == ["ID1", ""]


def test_complete_no_match_returns_empty(run):
    run.return_value = _proc("")
    assert server.complete_todo(query="nix") == {"completed": [], "count": 0}
    assert run.call_count == 1


def test_complete_bulk_true_changes_all_without_lookup(run):
    run.return_value = _proc("A x" + RS + "B x")
    result = server.complete_todo(query="x", bulk=True)
    assert result["count"] == 2
    assert run.call_count == 1
    assert "whose name contains q" in run.call_args.kwargs["input"]


def test_cancel_by_todo_id_skips_guard(run):
    run.return_value = _proc("Task")
    assert server.cancel_todo(todo_id="ID9") == {"canceled": ["Task"], "count": 1}
    assert run.call_count == 1
    assert "set status of t to canceled" in run.call_args.kwargs["input"]


def test_exact_skips_guard(run):
    run.return_value = _proc("Task")
    server.complete_todo(query="Task", exact=True)
    assert run.call_count == 1
    assert "whose name is q" in run.call_args.kwargs["input"]


def test_complete_requires_query_or_id(run):
    with pytest.raises(ThingsError):
        server.complete_todo()
    run.assert_not_called()


# --- (b) update_todo: no move to Trash ---------------------------------------

@pytest.mark.parametrize("name", ["Trash", "trash", " TRASH ", "Papierkorb", "papierkorb"])
def test_update_refuses_trash(run, name):
    with pytest.raises(ThingsError, match="cancel_todo"):
        server.update_todo(todo_id="ID1", move_to_list=name)
    run.assert_not_called()


def test_update_allows_regular_list(run):
    run.return_value = _proc("Task")
    assert server.update_todo(todo_id="ID1", move_to_list="Anytime") == {"updated": "Task"}
    assert run.call_args.args[0][:2] == ["osascript", "-"]
