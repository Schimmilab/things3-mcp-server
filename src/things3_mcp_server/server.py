"""Things 3 MCP server.

Exposes Things 3 (macOS) tasks, lists, areas and projects as MCP tools.
All access goes through AppleScript (`osascript`), invoked with an
`on run argv` handler so that user-provided values are passed as real
arguments — no string interpolation into the script, no injection risk.

Read tools:  list_todos, get_today, get_completed, list_areas,
             list_projects, search_todos
Write tools: create_todo, complete_todo, update_todo
"""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("things3-mcp")

mcp = FastMCP("things3")

# Field/record separators used to serialize AppleScript output.
US = "\x1f"  # unit separator — between fields of one record
RS = "\x1e"  # record separator — between records

VALID_STATUS = {"open", "completed", "canceled", "any"}
VALID_SCOPE = {"list", "area", "project"}

# --- Reusable AppleScript fragments -----------------------------------------

# isoDate: AppleScript date -> "YYYY-MM-DD" (or "" for missing value).
# parseISO: "YYYY-MM-DD" -> AppleScript date at 00:00.
_ASLIB = r'''
on isoDate(d)
    if d is missing value then return ""
    set y to (year of d) as integer
    set m to (month of d) as integer
    set dd to (day of d) as integer
    set mm to text -2 thru -1 of ("0" & (m as string))
    set ddd to text -2 thru -1 of ("0" & (dd as string))
    return (y as string) & "-" & mm & "-" & ddd
end isoDate

on parseISO(s)
    set y to (text 1 thru 4 of s) as integer
    set m to (text 6 thru 7 of s) as integer
    set d to (text 9 thru 10 of s) as integer
    set theDate to current date
    set hours of theDate to 0
    set minutes of theDate to 0
    set seconds of theDate to 0
    set day of theDate to 1
    set year of theDate to y
    set month of theDate to m
    set day of theDate to d
    return theDate
end parseISO
'''

# Serializes a variable `theList` (a list of Things to dos) into `out`.
# Must run INSIDE a `tell application "Things3"` block. 10 fields per record.
_SERIALIZE = r'''
    set US to (ASCII character 31)
    set RS to (ASCII character 30)
    set out to ""
    repeat with t in theList
        set theProj to ""
        try
            set p to project of t
            if p is not missing value then set theProj to name of p
        end try
        set theArea to ""
        try
            set ar to area of t
            if ar is not missing value then set theArea to name of ar
        end try
        set theTags to ""
        try
            set AppleScript's text item delimiters to ","
            set theTags to (tag names of t) as string
            set AppleScript's text item delimiters to ""
        end try
        set theNotes to ""
        try
            set theNotes to notes of t
        end try
        set dueStr to ""
        try
            set dueStr to my isoDate(due date of t)
        end try
        set whenStr to ""
        try
            set whenStr to my isoDate(activation date of t)
        end try
        set compStr to ""
        try
            set compStr to my isoDate(completion date of t)
        end try
        set rec to ((id of t) & US & (name of t) & US & (status of t as string) & US & theTags & US & dueStr & US & whenStr & US & theProj & US & theArea & US & compStr & US & theNotes)
        if out is "" then
            set out to rec
        else
            set out to out & RS & rec
        end if
    end repeat
'''

_TODO_FIELDS = (
    "id", "name", "status", "tags", "due", "when", "project", "area",
    "completion", "notes",
)


# --- osascript plumbing ------------------------------------------------------

class ThingsError(RuntimeError):
    """Raised when an AppleScript call against Things 3 fails."""


def _run(script: str, *args: str, timeout: int = 30) -> str:
    """Run an AppleScript via osascript, passing args to its `on run argv`.

    Returns stdout (trailing newline stripped). Raises ThingsError on failure.
    """
    try:
        proc = subprocess.run(
            ["osascript", "-e", script, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:  # osascript missing (non-macOS)
        raise ThingsError(
            "osascript not found — this MCP server only runs on macOS with Things 3 installed."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ThingsError(
            f"Things 3 did not respond within {timeout}s. Is the app running and responsive?"
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "unknown osascript error"
        raise ThingsError(f"Things 3 / AppleScript error: {err}")
    return proc.stdout.rstrip("\n")


def _parse_todos(raw: str) -> list[dict[str, Any]]:
    """Parse RS/US-delimited todo records into a list of dicts."""
    if not raw:
        return []
    todos: list[dict[str, Any]] = []
    for record in raw.split(RS):
        parts = record.split(US)
        # Pad to expected length in case trailing empty fields were dropped.
        if len(parts) < len(_TODO_FIELDS):
            parts += [""] * (len(_TODO_FIELDS) - len(parts))
        item = dict(zip(_TODO_FIELDS, parts))
        item["tags"] = [t for t in item["tags"].split(",") if t] if item["tags"] else []
        todos.append(item)
    return todos


def _todos_script(query: str) -> str:
    """Wrap a `theList` query into a full serializing script (arg = scopeName)."""
    return (
        "on run argv\n"
        "    set scopeName to item 1 of argv\n"
        '    tell application "Things3"\n'
        f"        set theList to ({query})\n"
        f"{_SERIALIZE}\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
        f"{_ASLIB}"
    )


def _query_todos(scope_type: str, scope_name: str, status: str) -> list[dict[str, Any]]:
    """Read todos for a given scope (list/area/project) and status filter."""
    if scope_type not in VALID_SCOPE:
        raise ThingsError(f"scope_type must be one of {sorted(VALID_SCOPE)}")
    if status not in VALID_STATUS:
        raise ThingsError(f"status must be one of {sorted(VALID_STATUS)}")
    base = f"to dos of {scope_type} scopeName"
    if status != "any":
        base += f" whose status is {status}"
    raw = _run(_todos_script(base), scope_name)
    return _parse_todos(raw)


# --- Read tools --------------------------------------------------------------

@mcp.tool()
def list_todos(
    scope_type: str,
    scope_name: str,
    status: str = "open",
) -> list[dict[str, Any]]:
    """List Things 3 to-dos within one scope.

    Args:
        scope_type: One of "list", "area", "project".
        scope_name: Name of the list/area/project. Built-in lists include
            "Inbox", "Today", "Anytime", "Upcoming", "Someday", "Logbook".
        status: Filter — "open" (default), "completed", "canceled" or "any".

    Returns a list of todo objects (id, name, status, tags, due, when,
    project, area, completion, notes).
    """
    return _query_todos(scope_type, scope_name, status)


@mcp.tool()
def get_today() -> list[dict[str, Any]]:
    """List all to-dos currently in the Things 3 "Today" list."""
    raw = _run(_todos_script('to dos of list "Today"'), "Today")
    return _parse_todos(raw)


@mcp.tool()
def get_completed(days: int = 30) -> list[dict[str, Any]]:
    """List to-dos completed within the last `days` days (from the Logbook).

    Useful for syncing finished tasks back into other systems. `days`
    defaults to 30.
    """
    if days < 1:
        raise ThingsError("days must be >= 1")
    script = (
        "on run argv\n"
        "    set daysNum to (item 1 of argv) as integer\n"
        '    tell application "Things3"\n'
        "        set cutoffDate to (current date) - (daysNum * days)\n"
        "        set theList to (to dos of list \"Logbook\" whose completion date > cutoffDate)\n"
        f"{_SERIALIZE}\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
        f"{_ASLIB}"
    )
    raw = _run(script, str(days), timeout=60)
    return _parse_todos(raw)


@mcp.tool()
def search_todos(query: str, include_completed: bool = False) -> list[dict[str, Any]]:
    """Search to-dos whose name contains `query` (case-insensitive).

    By default only open to-dos are searched; set include_completed=True to
    also search the Logbook.
    """
    if not query.strip():
        raise ThingsError("query must not be empty")
    script = (
        "on run argv\n"
        "    set q to item 1 of argv\n"
        "    set inclComp to item 2 of argv\n"
        '    tell application "Things3"\n'
        "        if inclComp is \"1\" then\n"
        "            set theList to (to dos whose name contains q)\n"
        "        else\n"
        "            set theList to (to dos whose name contains q and status is open)\n"
        "        end if\n"
        f"{_SERIALIZE}\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
        f"{_ASLIB}"
    )
    raw = _run(script, query, "1" if include_completed else "0", timeout=45)
    return _parse_todos(raw)


@mcp.tool()
def list_areas() -> list[dict[str, str]]:
    """List all Things 3 areas (id + name)."""
    script = (
        "on run argv\n"
        '    tell application "Things3"\n'
        "        set US to (ASCII character 31)\n"
        "        set RS to (ASCII character 30)\n"
        "        set out to \"\"\n"
        "        repeat with a in areas\n"
        "            set rec to ((id of a) & US & (name of a))\n"
        "            if out is \"\" then\n"
        "                set out to rec\n"
        "            else\n"
        "                set out to out & RS & rec\n"
        "            end if\n"
        "        end repeat\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
    )
    raw = _run(script)
    if not raw:
        return []
    return [
        {"id": p.split(US)[0], "name": p.split(US)[1] if US in p else ""}
        for p in raw.split(RS)
    ]


@mcp.tool()
def list_projects(area: Optional[str] = None) -> list[dict[str, str]]:
    """List Things 3 projects (id, name, status, area).

    If `area` is given, only projects within that area are returned.
    """
    script = (
        "on run argv\n"
        "    set scopeName to item 1 of argv\n"
        '    tell application "Things3"\n'
        "        if scopeName is \"\" then\n"
        "            set theList to projects\n"
        "        else\n"
        "            set theList to projects of area scopeName\n"
        "        end if\n"
        "        set US to (ASCII character 31)\n"
        "        set RS to (ASCII character 30)\n"
        "        set out to \"\"\n"
        "        repeat with pr in theList\n"
        "            set aName to \"\"\n"
        "            try\n"
        "                set ar to area of pr\n"
        "                if ar is not missing value then set aName to name of ar\n"
        "            end try\n"
        "            set rec to ((id of pr) & US & (name of pr) & US & (status of pr as string) & US & aName)\n"
        "            if out is \"\" then\n"
        "                set out to rec\n"
        "            else\n"
        "                set out to out & RS & rec\n"
        "            end if\n"
        "        end repeat\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
    )
    raw = _run(script, area or "")
    if not raw:
        return []
    projects: list[dict[str, str]] = []
    for record in raw.split(RS):
        parts = record.split(US)
        parts += [""] * (4 - len(parts))
        projects.append(
            {"id": parts[0], "name": parts[1], "status": parts[2], "area": parts[3]}
        )
    return projects


# --- Write tools -------------------------------------------------------------

@mcp.tool()
def create_todo(
    title: str,
    notes: str = "",
    area: str = "",
    project: str = "",
    tags: str = "",
    when: str = "",
    deadline: str = "",
) -> dict[str, str]:
    """Create a new Things 3 to-do.

    Args:
        title: Task title (required).
        notes: Optional notes body.
        area: Area to file the task in (must exist). Ignored if `project` set.
        project: Project to file the task in (must exist). Takes precedence
            over `area`. If neither is given the task lands in the Inbox.
        tags: Comma-separated tag names (e.g. "48h-Liste,Wichtig").
        when: Schedule — "today", "tomorrow", "anytime", "someday" or an ISO
            date "YYYY-MM-DD".
        deadline: Deadline (due date) as ISO date "YYYY-MM-DD".

    Returns {"id": <new todo id>}.
    """
    if not title.strip():
        raise ThingsError("title must not be empty")
    script = (
        "on run argv\n"
        "    set theTitle to item 1 of argv\n"
        "    set theNotes to item 2 of argv\n"
        "    set theArea to item 3 of argv\n"
        "    set theProject to item 4 of argv\n"
        "    set theTags to item 5 of argv\n"
        "    set theWhen to item 6 of argv\n"
        "    set theDeadline to item 7 of argv\n"
        '    tell application "Things3"\n'
        "        if theProject is not \"\" then\n"
        "            if not (exists project theProject) then error \"Projekt nicht gefunden: \" & theProject\n"
        "            tell project theProject\n"
        "                set newTodo to make new to do with properties {name:theTitle}\n"
        "            end tell\n"
        "        else if theArea is not \"\" then\n"
        "            if not (exists area theArea) then error \"Area nicht gefunden: \" & theArea\n"
        "            tell area theArea\n"
        "                set newTodo to make new to do with properties {name:theTitle}\n"
        "            end tell\n"
        "        else\n"
        "            set newTodo to make new to do with properties {name:theTitle}\n"
        "        end if\n"
        "        if theNotes is not \"\" then set notes of newTodo to theNotes\n"
        "        if theTags is not \"\" then set tag names of newTodo to theTags\n"
        "        if theDeadline is not \"\" then set due date of newTodo to my parseISO(theDeadline)\n"
        "        if theWhen is not \"\" then\n"
        "            if theWhen is \"today\" then\n"
        "                schedule newTodo for (current date)\n"
        "            else if theWhen is \"tomorrow\" then\n"
        "                schedule newTodo for ((current date) + (1 * days))\n"
        "            else if theWhen is \"anytime\" then\n"
        "                move newTodo to list \"Anytime\"\n"
        "            else if theWhen is \"someday\" then\n"
        "                move newTodo to list \"Someday\"\n"
        "            else\n"
        "                schedule newTodo for my parseISO(theWhen)\n"
        "            end if\n"
        "        end if\n"
        "        return id of newTodo\n"
        "    end tell\n"
        "end run\n"
        f"{_ASLIB}"
    )
    new_id = _run(script, title, notes, area, project, tags, when, deadline)
    return {"id": new_id}


@mcp.tool()
def complete_todo(query: str) -> dict[str, Any]:
    """Mark open to-dos as completed by name match.

    Completes every OPEN to-do whose name contains `query`. Returns the list
    of completed task names — verify it matched what you intended.
    """
    if not query.strip():
        raise ThingsError("query must not be empty")
    script = (
        "on run argv\n"
        "    set q to item 1 of argv\n"
        "    set done to \"\"\n"
        '    tell application "Things3"\n'
        "        set matched to (to dos whose name contains q and status is open)\n"
        "        repeat with t in matched\n"
        "            set status of t to completed\n"
        "            if done is \"\" then\n"
        "                set done to name of t\n"
        "            else\n"
        "                set done to done & (ASCII character 30) & (name of t)\n"
        "            end if\n"
        "        end repeat\n"
        "    end tell\n"
        "    return done\n"
        "end run\n"
    )
    raw = _run(script, query, timeout=45)
    names = raw.split(RS) if raw else []
    return {"completed": names, "count": len(names)}


@mcp.tool()
def update_todo(
    query: str,
    tags: str = "",
    when: str = "",
    deadline: str = "",
    move_to_list: str = "",
) -> dict[str, str]:
    """Update the first OPEN to-do whose name contains `query`.

    Args:
        query: Name substring identifying the task.
        tags: If set, REPLACES the task's tags (comma-separated).
        when: Reschedule — "today", "tomorrow", "anytime", "someday" or an
            ISO date "YYYY-MM-DD".
        deadline: New deadline (due date) as ISO date "YYYY-MM-DD".
        move_to_list: Move the task to a built-in list (e.g. "Anytime").

    Returns {"updated": <task name>} or {"updated": ""} if nothing matched.
    """
    if not query.strip():
        raise ThingsError("query must not be empty")
    script = (
        "on run argv\n"
        "    set q to item 1 of argv\n"
        "    set newTags to item 2 of argv\n"
        "    set newWhen to item 3 of argv\n"
        "    set newDeadline to item 4 of argv\n"
        "    set newList to item 5 of argv\n"
        '    tell application "Things3"\n'
        "        set matched to (to dos whose name contains q and status is open)\n"
        "        if (count of matched) is 0 then return \"\"\n"
        "        set t to item 1 of matched\n"
        "        if newTags is not \"\" then set tag names of t to newTags\n"
        "        if newDeadline is not \"\" then set due date of t to my parseISO(newDeadline)\n"
        "        if newWhen is not \"\" then\n"
        "            if newWhen is \"today\" then\n"
        "                schedule t for (current date)\n"
        "            else if newWhen is \"tomorrow\" then\n"
        "                schedule t for ((current date) + (1 * days))\n"
        "            else if newWhen is \"anytime\" then\n"
        "                move t to list \"Anytime\"\n"
        "            else if newWhen is \"someday\" then\n"
        "                move t to list \"Someday\"\n"
        "            else\n"
        "                schedule t for my parseISO(newWhen)\n"
        "            end if\n"
        "        end if\n"
        "        if newList is not \"\" then move t to list newList\n"
        "        return name of t\n"
        "    end tell\n"
        "end run\n"
        f"{_ASLIB}"
    )
    name = _run(script, query, tags, when, deadline, move_to_list)
    return {"updated": name}


def main() -> None:
    """Entry point: run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
