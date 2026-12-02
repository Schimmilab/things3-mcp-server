"""Things 3 MCP server.

Exposes Things 3 (macOS) tasks, lists, areas and projects as MCP tools.
All access goes through AppleScript (`osascript`). The script text is fed
to `osascript -` on stdin, and user-provided values are passed as separate
argv elements read by an `on run argv` handler. User values are never
interpolated into the script text, and because the script comes from stdin
(`-`) osascript stops option parsing there, so a value such as "-e" stays a
literal argument instead of becoming an osascript option or an extra script
line.

Read tools:  list_todos, get_today, get_completed, list_areas,
             list_projects, search_todos
Write tools: create_todo, complete_todo, update_todo
"""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any, Optional

from fastmcp import FastMCP

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("things3-mcp")

mcp = FastMCP("things3")

# Field/record separators used to serialize AppleScript output.
US = "\x1f"  # unit separator — between fields of one record
RS = "\x1e"  # record separator — between records

VALID_STATUS = {"open", "completed", "canceled", "any"}
VALID_SCOPE = {"list", "area", "project", "tag"}
# update_todo(move_to_list=...) must not become a delete path.
_FORBIDDEN_LISTS = {"trash", "papierkorb"}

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

    The script is passed on stdin (`osascript -`), never via `-e`: osascript
    keeps parsing options after `-e <script>`, so an argument starting with
    "-" (e.g. a title "-e") would be read as an option and could append an
    extra AppleScript line. After `-` every following element is a literal
    argv item. Passing `input=` also stops the child from inheriting our
    stdin, which is the MCP stdio channel.

    Returns stdout (trailing newline stripped). Raises ThingsError on failure.
    """
    try:
        proc = subprocess.run(
            ["osascript", "-", *args],
            input=script,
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
        item["tags"] = [t.strip() for t in item["tags"].split(",") if t.strip()]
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


def _shape(
    todos: list[dict[str, Any]],
    tag: str = "",
    include_notes: bool = True,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """Filter/trim a todo list before it goes over the wire.

    Applied in this order: tag filter, limit, notes stripping.

    tag:           comma-separated tag names; a todo matches if it carries ANY
                   of them (case-insensitive). Empty string = no filtering.
    include_notes: False drops the `notes` field entirely. Notes are by far the
                   largest field — on a real 95-todo list they were 72 % of the
                   payload. Fetch them per todo with get_todo() when needed.
    limit:         keep at most N todos (0 = all). Applied AFTER the tag filter,
                   so it never hides matches behind unrelated todos.
    """
    out = todos
    if tag.strip():
        wanted = {t.strip().casefold() for t in tag.split(",") if t.strip()}
        out = [t for t in out if wanted & {x.casefold() for x in t.get("tags", [])}]
    if limit and limit > 0:
        out = out[:limit]
    if not include_notes:
        out = [{k: v for k, v in t.items() if k != "notes"} for t in out]
    return out


# --- Read tools --------------------------------------------------------------

@mcp.tool()
def list_todos(
    scope_type: str,
    scope_name: str,
    status: str = "open",
    tag: str = "",
    include_notes: bool = True,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """List Things 3 to-dos within one scope.

    Args:
        scope_type: One of "list", "area", "project", "tag" (tag = all to-dos carrying that tag, fast; no list scan).
        scope_name: Name of the list/area/project. Built-in lists include
            "Inbox", "Today", "Anytime", "Upcoming", "Someday", "Logbook".
        status: Filter — "open" (default), "completed", "canceled" or "any".
        tag: Only return to-dos carrying ANY of these tags (comma-separated,
            case-insensitive). Empty = no tag filter. Filter here rather than
            client-side: the tag, not the area, is what identifies e.g. a
            purchase decision, and a to-do filed in no area is the normal case.
        include_notes: False drops the `notes` field. Notes dominate the payload
            (72 % of a real 95-to-do list) — leave them out for overviews and
            fetch them per to-do with get_todo() when you actually need them.
        limit: Return at most N to-dos (0 = all). Applied AFTER the tag filter.

    Returns a list of todo objects (id, name, status, tags, due, when,
    project, area, completion, notes).
    """
    return _shape(_query_todos(scope_type, scope_name, status), tag, include_notes, limit)


@mcp.tool()
def get_today(
    tag: str = "",
    include_notes: bool = True,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """List all to-dos currently in the Things 3 "Today" list.

    Args:
        tag: Only return to-dos carrying ANY of these tags (comma-separated,
            case-insensitive). Empty = no tag filter. Filter here rather than
            client-side: the tag, not the area, is what identifies e.g. a
            purchase decision, and a to-do filed in no area is the normal case.
        include_notes: False drops the `notes` field. Notes dominate the payload
            (72 % of a real 95-to-do list) — leave them out for overviews and
            fetch them per to-do with get_todo() when you actually need them.
        limit: Return at most N to-dos (0 = all). Applied AFTER the tag filter.
    """
    raw = _run(_todos_script('to dos of list "Today"'), "Today")
    return _shape(_parse_todos(raw), tag, include_notes, limit)


@mcp.tool()
def get_completed(
    days: int = 30,
    tag: str = "",
    include_notes: bool = True,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """List to-dos completed within the last `days` days (from the Logbook).

    Useful for syncing finished tasks back into other systems. `days`
    defaults to 30.

    Args:
        days: Look back this many days.
        tag: Only return to-dos carrying ANY of these tags (comma-separated,
            case-insensitive). Empty = no tag filter.
        include_notes: False drops the `notes` field — notes dominate the payload.
        limit: Return at most N to-dos (0 = all). Applied AFTER the tag filter.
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
    return _shape(_parse_todos(raw), tag, include_notes, limit)


@mcp.tool()
def search_todos(
    query: str,
    include_completed: bool = False,
    tag: str = "",
    include_notes: bool = True,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """Search to-dos whose name contains `query` (case-insensitive).

    By default only open to-dos are searched; set include_completed=True to
    also search the Logbook.

    Args:
        query: Name substring to search for.
        include_completed: Also search the Logbook.
        tag: Only return to-dos carrying ANY of these tags (comma-separated,
            case-insensitive). Empty = no tag filter.
        include_notes: False drops the `notes` field — notes dominate the payload.
        limit: Return at most N to-dos (0 = all). Applied AFTER the tag filter.
    """
    if not query.strip():
        raise ThingsError("query must not be empty")
    script = (
        "on run argv\n"
        "    set q to item 1 of argv\n"
        "    set inclComp to item 2 of argv\n"
        '    tell application "Things3"\n'
        "        if inclComp is \"1\" then\n"
        "            set theList to ((to dos whose name contains q) & (to dos of list \"Logbook\" whose name contains q))\n"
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
    return _shape(_parse_todos(raw), tag, include_notes, limit)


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


@mcp.tool()
def get_inbox(
    tag: str = "",
    include_notes: bool = True,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """List all to-dos currently in the Things 3 "Inbox" (unfiled tasks).

    Args:
        tag: Only return to-dos carrying ANY of these tags (comma-separated,
            case-insensitive). Empty = no tag filter.
        include_notes: False drops the `notes` field — notes dominate the payload.
        limit: Return at most N to-dos (0 = all). Applied AFTER the tag filter.
    """
    raw = _run(_todos_script('to dos of list "Inbox"'), "Inbox")
    return _shape(_parse_todos(raw), tag, include_notes, limit)


@mcp.tool()
def get_todo(todo_id: str) -> Optional[dict[str, Any]]:
    """Get a single to-do by its Things id. Returns null if it does not exist."""
    if not todo_id.strip():
        raise ThingsError("todo_id must not be empty")
    script = (
        "on run argv\n"
        "    set theId to item 1 of argv\n"
        '    tell application "Things3"\n'
        "        try\n"
        "            set theList to {to do id theId}\n"
        "        on error\n"
        "            return \"\"\n"
        "        end try\n"
        f"{_SERIALIZE}\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
        f"{_ASLIB}"
    )
    todos = _parse_todos(_run(script, todo_id))
    return todos[0] if todos else None


@mcp.tool()
def list_tags() -> list[str]:
    """List all tag names defined in Things 3."""
    script = (
        "on run argv\n"
        '    tell application "Things3"\n'
        "        set RS to (ASCII character 30)\n"
        "        set out to \"\"\n"
        "        repeat with tg in tags\n"
        "            if out is \"\" then\n"
        "                set out to name of tg\n"
        "            else\n"
        "                set out to out & RS & name of tg\n"
        "            end if\n"
        "        end repeat\n"
        "    end tell\n"
        "    return out\n"
        "end run\n"
    )
    raw = _run(script)
    return raw.split(RS) if raw else []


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
        # Container ZUERST validieren, DANN anlegen: schlaegt `exists` erst nach
        # dem `make new to do` fehl, bleibt ein verwaistes To-Do in der Inbox
        # zurueck — ein Tippfehler im Area-Namen wuerde also Muell erzeugen.
        "        if theProject is not \"\" and not (exists project theProject) then error \"Projekt nicht gefunden: \" & theProject\n"
        "        if theArea is not \"\" and not (exists area theArea) then error \"Area nicht gefunden: \" & theArea\n"
        "        set newTodo to make new to do with properties {name:theTitle}\n"
        # ⛔ Zuordnung als PROPERTY, nicht ueber `tell area X / make new to do`.
        #    Things 3 legt ein To-Do, das innerhalb eines `tell area`- oder
        #    `tell project`-Blocks erzeugt wird, trotzdem in der INBOX an — die
        #    Zuordnung geht dabei still verloren, ohne Fehler.
        #    Am 2026-08-24 fuer beide Container gegengeprueft:
        #      tell area    + make new to do -> "(KEINE AREA)"
        #      make new to do + set area of  -> "Kaufentscheidung" ✅
        #      tell project + make new to do -> "(KEIN PROJEKT)"
        #      make new to do + set project  -> "things3-mcp-server" ✅
        #    Folge des Fehlers: Jedes ueber den Skill `kaufentscheidung` (Flow A)
        #    angelegte Item landete ohne Area und war in Things unter
        #    "Kaufentscheidung" unsichtbar. Deshalb musste die Dashboard-Abfrage
        #    am 30.07. auf den TAG umgestellt werden — das war Symptombehandlung.
        "        if theProject is not \"\" then\n"
        "            set project of newTodo to project theProject\n"
        "        else if theArea is not \"\" then\n"
        "            set area of newTodo to area theArea\n"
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


def _set_status(status_kw: str, query: str, todo_id: str, exact: bool) -> list[str]:
    """Set status (completed/canceled) on matching OPEN todos. Returns names."""
    match_op = "is" if exact else "contains"
    script = (
        "on run argv\n"
        "    set theId to item 1 of argv\n"
        "    set q to item 2 of argv\n"
        "    set done to \"\"\n"
        '    tell application "Things3"\n'
        "        if theId is not \"\" then\n"
        "            try\n"
        "                set matched to {to do id theId}\n"
        "            on error\n"
        "                return \"\"\n"
        "            end try\n"
        "        else\n"
        f"            set matched to (to dos whose name {match_op} q and status is open)\n"
        "        end if\n"
        "        repeat with t in matched\n"
        f"            set status of t to {status_kw}\n"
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
    raw = _run(script, todo_id, query, timeout=45)
    return raw.split(RS) if raw else []


def _change_status(
    status_kw: str, query: str, todo_id: str, exact: bool, bulk: bool
) -> list[str]:
    """Shared body of complete_todo/cancel_todo with the substring guard.

    A substring query that hits more than one open to-do is refused unless
    bulk=True: one vague (or injected) query must not silently close a whole
    list. With a single hit the change is applied by that to-do's id, so the
    set that was checked is the set that gets changed.
    """
    if not query.strip() and not todo_id.strip():
        raise ThingsError("provide either query or todo_id")
    if todo_id.strip() or exact or bulk:
        return _set_status(status_kw, query, todo_id, exact)
    matches = _query_open_by_name(query, exact=False)
    if not matches:
        return []
    if len(matches) > 1:
        listing = "; ".join(f"{m['name']} (id {m['id']})" for m in matches)
        raise ThingsError(
            f"query {query!r} matches {len(matches)} open to-dos: {listing}. "
            "Pass todo_id or exact=True to target one, or bulk=True to change all of them."
        )
    return _set_status(status_kw, "", matches[0]["id"], False)


@mcp.tool()
def complete_todo(
    query: str = "", todo_id: str = "", exact: bool = False, bulk: bool = False
) -> dict[str, Any]:
    """Mark open to-do(s) as completed.

    Target by `todo_id` (exact, safest — e.g. an id returned from create_todo)
    or by `query` (name match). With exact=False (default) the query is a
    substring match; if it matches MORE THAN ONE open to-do the call is
    refused with the list of matches, unless bulk=True is passed, which then
    completes all of them. exact=True requires an exact name match.
    Returns the completed task names — check them.
    """
    names = _change_status("completed", query, todo_id, exact, bulk)
    return {"completed": names, "count": len(names)}


@mcp.tool()
def cancel_todo(
    query: str = "", todo_id: str = "", exact: bool = False, bulk: bool = False
) -> dict[str, Any]:
    """Mark open to-do(s) as canceled (reversible — prefer this over deleting).

    Target by `todo_id` or `query` (same matching rules as complete_todo,
    including the multi-match refusal unless bulk=True).
    Useful e.g. for a rejected purchase decision. Returns canceled task names.
    """
    names = _change_status("canceled", query, todo_id, exact, bulk)
    return {"canceled": names, "count": len(names)}


@mcp.tool()
def update_todo(
    query: str = "",
    todo_id: str = "",
    tags: str = "",
    when: str = "",
    deadline: str = "",
    move_to_list: str = "",
    name: str = "",
    notes: str = "",
    append_notes: str = "",
    area: str = "",
    project: str = "",
    exact: bool = False,
) -> dict[str, str]:
    """Update the first matching OPEN to-do (by `todo_id` or name `query`).

    Args:
        query: Name substring (or exact name if exact=True) identifying the task.
        todo_id: Things id — takes precedence over query, matches exactly.
        tags: If set, REPLACES the task's tags (comma-separated). Use add_tags
            to append without dropping existing tags.
        when: Reschedule — "today", "tomorrow", "anytime", "someday" or ISO date.
        deadline: New deadline (due date) as ISO date "YYYY-MM-DD".
            Pass "none" to REMOVE an existing deadline. An empty string
            leaves the deadline untouched — that is not the same thing.
            Removing matters because Things puts a to-do back into Today
            whenever its deadline is due or overdue, regardless of when
            it is scheduled: a stale deadline silently clogs Today.
        move_to_list: Move the task to a built-in list (e.g. "Anytime").
            "Trash" / "Papierkorb" is refused: use cancel_todo instead.
        name: New title. Empty leaves it untouched.
        notes: REPLACES the notes body. ⛔ Use with care — a to-do's notes
            often carry the whole decision history (why it was bought, what
            was ruled out, what to check when ordering). Overwriting them
            silently drops that. Prefer `append_notes` unless you deliberately
            want to rewrite the body.
        append_notes: Appends to the existing notes, separated by a blank
            line. The safe default for adding a finding to an existing task.
            Ignored if `notes` is also set.
        area: Move the task into this Area (must exist). Pass "none" to
            REMOVE the current area. Empty leaves it untouched.
        project: Move the task into this Project (must exist). Takes
            precedence over `area`. Pass "none" to REMOVE the current
            project. Empty leaves it untouched.
        exact: Require an exact name match instead of a substring match.

    Returns {"updated": <task name>} or {"updated": ""} if nothing matched.
    """
    if not query.strip() and not todo_id.strip():
        raise ThingsError("provide either query or todo_id")
    if move_to_list.strip().casefold() in _FORBIDDEN_LISTS:
        raise ThingsError(
            f"move_to_list={move_to_list!r} is not allowed; use cancel_todo to drop a to-do"
        )
    match_op = "is" if exact else "contains"
    script = (
        "on run argv\n"
        "    set theId to item 1 of argv\n"
        "    set q to item 2 of argv\n"
        "    set newTags to item 3 of argv\n"
        "    set newWhen to item 4 of argv\n"
        "    set newDeadline to item 5 of argv\n"
        "    set newList to item 6 of argv\n"
        "    set newName to item 7 of argv\n"
        "    set newNotes to item 8 of argv\n"
        "    set addNotes to item 9 of argv\n"
        "    set newArea to item 10 of argv\n"
        "    set newProject to item 11 of argv\n"
        '    tell application "Things3"\n'
        # Container ZUERST validieren, DANN irgendetwas aendern — sonst
        # ist die halbe Aenderung schon geschrieben, wenn der Area-Name
        # ein Tippfehler war. Gleiche Reihenfolge wie in create_todo.
        "        if newProject is not \"\" and newProject is not \"none\" and not (exists project newProject) then error \"Projekt nicht gefunden: \" & newProject\n"
        "        if newArea is not \"\" and newArea is not \"none\" and not (exists area newArea) then error \"Area nicht gefunden: \" & newArea\n"
        "        if theId is not \"\" then\n"
        "            try\n"
        "                set matched to {to do id theId}\n"
        "            on error\n"
        "                return \"\"\n"
        "            end try\n"
        "        else\n"
        f"            set matched to (to dos whose name {match_op} q and status is open)\n"
        "        end if\n"
        "        if (count of matched) is 0 then return \"\"\n"
        "        set t to item 1 of matched\n"
        "        if newTags is not \"\" then set tag names of t to newTags\n"
        "        if newDeadline is \"none\" then\n"
        "            delete due date of t\n"
        "        else if newDeadline is not \"\" then\n"
        "            set due date of t to my parseISO(newDeadline)\n"
        "        end if\n"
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
        "        if newName is not \"\" then set name of t to newName\n"
        # ⛔ Reihenfolge: `notes` gewinnt gegen `append_notes`. Beides
        #    gleichzeitig zu setzen waere widerspruechlich, und still das eine
        #    zu schlucken waere schlimmer als eine klare Vorrangregel.
        "        if newNotes is not \"\" then\n"
        "            set notes of t to newNotes\n"
        "        else if addNotes is not \"\" then\n"
        "            set notes of t to (notes of t) & return & return & addNotes\n"
        "        end if\n"
        # ⛔ Zuordnung als PROPERTY, nicht ueber `tell area X`. Dieselbe
        #    Falle wie beim Anlegen (create_todo, gegengeprueft 2026-08-24):
        #    innerhalb eines `tell area`-Blocks geht die Zuordnung still
        #    verloren. Zum Aufloesen `delete` — dasselbe Muster wie bei
        #    `delete due date of t` weiter oben; `missing value` wirft hier
        #    "Can't make missing value into type area" (am Ist geprueft).
        "        if newProject is \"none\" then\n"
        "            delete project of t\n"
        "        else if newProject is not \"\" then\n"
        "            set project of t to project newProject\n"
        "        else if newArea is \"none\" then\n"
        "            delete area of t\n"
        "        else if newArea is not \"\" then\n"
        "            set area of t to area newArea\n"
        "        end if\n"
        "        if newList is not \"\" then move t to list newList\n"
        "        return name of t\n"
        "    end tell\n"
        "end run\n"
        f"{_ASLIB}"
    )
    updated = _run(script, todo_id, query, tags, when, deadline, move_to_list,
                   name, notes, append_notes, area, project)
    return {"updated": updated}


def _resolve_todo(query: str, todo_id: str, exact: bool) -> Optional[dict[str, Any]]:
    """Resolve the first matching OPEN todo by id or name. Returns a dict or None."""
    if todo_id:
        return get_todo(todo_id)
    matches = _query_open_by_name(query, exact)
    return matches[0] if matches else None


def _query_open_by_name(query: str, exact: bool) -> list[dict[str, Any]]:
    match_op = "is" if exact else "contains"
    raw = _run(
        _todos_script(f"to dos whose name {match_op} scopeName and status is open"),
        query,
        timeout=45,
    )
    return _parse_todos(raw)


@mcp.tool()
def add_tags(
    tags: str,
    query: str = "",
    todo_id: str = "",
    exact: bool = False,
) -> dict[str, str]:
    """Append tags to the first matching OPEN to-do WITHOUT removing existing ones.

    Unlike update_todo(tags=...) which replaces the whole tag set, this merges
    the given tags into the current ones (duplicates skipped).

    Args:
        tags: Comma-separated tag names to add.
        query: Name substring (or exact name if exact=True).
        todo_id: Things id — takes precedence over query.
        exact: Require an exact name match instead of a substring match.

    Returns {"updated": <task name>} or {"updated": ""} if nothing matched.
    """
    if not tags.strip():
        raise ThingsError("tags must not be empty")
    if not query.strip() and not todo_id.strip():
        raise ThingsError("provide either query or todo_id")
    target = _resolve_todo(query, todo_id, exact)
    if target is None:
        return {"updated": ""}
    existing = target["tags"]
    additions = [t.strip() for t in tags.split(",") if t.strip()]
    merged = existing + [t for t in additions if t not in existing]
    combined = ",".join(merged)
    script = (
        "on run argv\n"
        "    set theId to item 1 of argv\n"
        "    set combined to item 2 of argv\n"
        '    tell application "Things3"\n'
        "        try\n"
        "            set t to to do id theId\n"
        "        on error\n"
        "            return \"\"\n"
        "        end try\n"
        "        set tag names of t to combined\n"
        "        return name of t\n"
        "    end tell\n"
        "end run\n"
    )
    name = _run(script, target["id"], combined)
    return {"updated": name}


def main() -> None:
    """Entry point: run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
