"""Typer CLI for the Deputy workforce-management API: crude-deputy.

Deputy's Resource API is uniform across every object, so the surface is split in
two: curated sub-apps (employee, roster, area, timesheet, leave) render friendly
columns for the high-value objects, and a generic ``resource <Object> <verb>``
sub-app reaches every object Deputy exposes, including ones added after this code
was written. ``--json`` on any command prints the complete raw structure.
"""

import json
import re
import sys
from datetime import datetime
from typing import List, Optional

import typer
from rich.console import Console
from rich.table import Table

from crude_common import asof
from crude_common.claude_command import register_claude_command
from crude_common.config import (
    account,
    configured_timezone,
    find_config,
    read_config,
    resolve_account,
    resolve_base_dn,
    s,
    site_timezone,
)
from crude_common.ldif import LdifSink, PersonMap
from crude_common.output import emit_list, emit_record, note_full_page
from crude_common.paging import every_record
from crude_deputy.client import PAGE_MAX

app = typer.Typer(
    help="crude-deputy — Deputy rostering, timesheets, leave, employees.",
    # A traceback must not print frame locals: they hold the config's secrets.
    pretty_exceptions_show_locals=False,
)
employee_app = typer.Typer(help="Deputy employees.")
roster_app = typer.Typer(help="Deputy rosters (shifts).")
area_app = typer.Typer(help="Deputy areas (operational units).")
timesheet_app = typer.Typer(help="Deputy timesheets.")
leave_app = typer.Typer(help="Deputy leave.")
resource_app = typer.Typer(help="Any Deputy resource object, generically.")
app.add_typer(employee_app, name="employee")
app.add_typer(roster_app, name="roster")
app.add_typer(area_app, name="area")
app.add_typer(timesheet_app, name="timesheet")
app.add_typer(leave_app, name="leave")
app.add_typer(resource_app, name="resource")
console = Console()

register_claude_command(app)

# Deputy QUERY operators, mapped from the verbs accepted on --where.
_OPERATORS = {"eq", "ne", "gt", "ge", "lt", "le", "lk", "nk", "in", "nn", "is", "ns"}


def _make_client(config: dict):
    from crude_deputy.client import DeputyClient
    deputy = resolve_account(config, "deputy", account())
    token = deputy.get("deputy_api_token")
    install = deputy.get("deputy_install")
    geo = deputy.get("deputy_geo")
    if not (token and install and geo):
        typer.echo(
            "Error: config.toml must contain [deputy] deputy_api_token, "
            "deputy_install, deputy_geo.",
            err=True,
        )
        raise typer.Exit(1)
    return DeputyClient(token, install, geo)


# ----------------------------------------------------------------------
# Rendering helpers
# ----------------------------------------------------------------------


def _clock(value):
    """A shift's start or end, which Deputy stores as Unix seconds, as a time in
    the timezone the config names, or in the machine's when it names none. An
    unset one is blank, and a value that is no number is shown as it is."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    if not value:
        return ""
    return datetime.fromtimestamp(value, site_timezone("deputy")).strftime("%Y-%m-%d %H:%M")


_MIDNIGHT = re.compile(r"(\d{4}-\d{2}-\d{2})T00:00:00[+-]\d{2}:\d{2}")


def _day(value):
    """A business date, which Deputy sends as that day's midnight in the
    install's own timezone, as the day."""
    m = _MIDNIGHT.fullmatch(value) if isinstance(value, str) else None
    return m.group(1) if m else value


def _stamp(value):
    """A change-log stamp, which Deputy sends as ISO-8601 with the install's
    offset, as a clock time in the configured timezone, to the second."""
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    return when.astimezone(site_timezone("deputy")).strftime("%Y-%m-%d %H:%M:%S")


# Fields a table or a record view shows converted, on whatever object carries them.
_SHOWN_AS = {"StartTime": _clock, "EndTime": _clock,
             "Date": _day, "DateStart": _day, "DateEnd": _day,
             "DtChanged": _stamp}


def _show(item, output_json: bool, ldif: Optional[LdifSink] = None) -> None:
    """Print one record: raw for --json and LDIF, converted for the table."""
    if not output_json and ldif is None and isinstance(item, dict):
        item = {k: _SHOWN_AS[k](v) if k in _SHOWN_AS else v for k, v in item.items()}
    emit_record(item, output_json, ldif=ldif)


def _render_rows(rows: list, columns: Optional[List[str]] = None) -> None:
    """Print a list of records as a table.

    Curated callers pass fixed ``columns``. For arbitrary objects the columns are
    derived from the first row: ``Id`` first, then up to six scalar fields in the
    order Deputy returns them. Nested values are dropped from the table; --json
    shows them.
    """
    if not rows:
        return
    if columns is None:
        first = rows[0]
        scalar = [
            k for k, v in first.items()
            if not isinstance(v, (dict, list)) and k != "Id"
        ]
        columns = (["Id"] if "Id" in first else []) + scalar[:6]
    table = Table(show_header=True, header_style="bold magenta")
    for col in columns:
        table.add_column(col, style="dim" if col == "Id" else None)
    for row in rows:
        cells = []
        for col in columns:
            value = row.get(col)
            if col in _SHOWN_AS:
                value = _SHOWN_AS[col](value)
            cell = "(object)" if isinstance(value, dict) else (
                f"{len(value)} item(s)" if isinstance(value, list) else s(value)
            )
            if len(cell) > 60:
                cell = cell[:57] + "..."
            cells.append(cell)
        table.add_row(*cells)
    console.print(table)


# Employee records map onto inetOrgPerson for LDIF export. DisplayName is the
# common name, FirstName/LastName the given/surname; the Created/Modified audit
# fields carry ISO-8601 timestamps with a numeric offset, parsed by the default
# ISO parser.
_EMPLOYEE_PERSON_MAP = PersonMap(
    attrs={
        "cn": "DisplayName",
        "givenName": "FirstName",
        "sn": "LastName",
    },
    id_key="Id",
    created="Created",
    modified="Modified",
)


def _person_sink(config: dict) -> LdifSink:
    """Build the LdifSink for the employee people commands from the config."""
    site_cfg = resolve_account(config, "deputy", account())
    return LdifSink(
        pm=_EMPLOYEE_PERSON_MAP,
        site="deputy",
        tz=configured_timezone(config, site_cfg),
        base_dn=resolve_base_dn(config),
    )


def _emit(items, output_json: bool, columns: Optional[List[str]] = None,
          ldif: Optional[LdifSink] = None) -> None:
    """Render a list result: LDIF, raw JSON, or a table plus a count line."""
    if ldif is not None:
        emit_list(items, [], "row", output_json, ldif=ldif)
        return
    if output_json:
        typer.echo(json.dumps(items, indent=2))
        return
    _render_rows(items, columns=columns)
    typer.echo(f"\n{len(items)} row(s) found.")


# ----------------------------------------------------------------------
# QUERY / write input helpers
# ----------------------------------------------------------------------


def _coerce(value: str):
    """Coerce a --where value: digits to int, true/false to bool, else string."""
    if value.lstrip("-").isdigit():
        return int(value)
    low = value.lower()
    if low in ("true", "false"):
        return low == "true"
    return value


def _parse_where(clauses: List[str]) -> dict:
    """Build a Deputy ``search`` block from repeated "Field op value" tokens.

    Filters are auto-numbered (f1, f2, ...) and AND-combined. For ``in``/``nn``
    the value is comma-split into a list.
    """
    search = {}
    for i, clause in enumerate(clauses, start=1):
        parts = clause.split(None, 2)
        if len(parts) != 3:
            typer.echo(
                f"Error: --where must be 'Field op value', got: {clause!r}", err=True
            )
            raise typer.Exit(1)
        field, op, raw = parts
        if op not in _OPERATORS:
            typer.echo(
                f"Error: unknown operator {op!r}; one of {sorted(_OPERATORS)}.", err=True
            )
            raise typer.Exit(1)
        if op in ("in", "nn"):
            data = [_coerce(v.strip()) for v in raw.split(",")]
        else:
            data = _coerce(raw)
        search[f"f{i}"] = {"field": field, "type": op, "data": data}
    return search


def _parse_sort(sort: Optional[str]) -> Optional[dict]:
    """Build a sort block from "Field:asc|desc" (direction optional, defaults asc)."""
    if not sort:
        return None
    field, _, direction = sort.partition(":")
    return {field: (direction or "asc").lower()}


def _read_data(data: Optional[str], file: Optional[str]) -> dict:
    """Resolve write input: --data inline JSON, then -f file, then stdin."""
    if data is not None:
        raw = data
    elif file is not None:
        with open(file, "r") as f:
            raw = f.read()
    elif not sys.stdin.isatty():
        raw = sys.stdin.read()
    else:
        typer.echo(
            "Error: provide JSON via --data, -f/--file, or stdin.", err=True
        )
        raise typer.Exit(1)
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        typer.echo(f"Error: invalid JSON: {e}", err=True)
        raise typer.Exit(1)
    if not isinstance(parsed, dict):
        typer.echo("Error: JSON body must be an object.", err=True)
        raise typer.Exit(1)
    return parsed


# ----------------------------------------------------------------------
# Top-level: me
# ----------------------------------------------------------------------


@app.command("me")
def me(output_json: bool = typer.Option(False, "--json", help="Print raw JSON.")):
    """Show the current token owner."""
    client = _make_client(read_config(find_config()))
    try:
        item = client.me()
    except Exception as e:
        typer.echo(f"Error fetching current user: {e}", err=True)
        raise typer.Exit(1)
    emit_record(item, output_json)


# ----------------------------------------------------------------------
# Curated sub-apps
# ----------------------------------------------------------------------


# The order that has no ties.
BY_ID = {"Id": "asc"}


def _fetch(client, obj, page, fetch_all, limit, flag="--limit", sort=None, start=0,
           **query) -> list:
    """The records a list verb shows: ``page`` of them, --limit, or with --all every one.

    Records that tie in an order, as the rosters of one day do, need not come in the same
    order on every page, and one could fall between two. So several pages are read by id
    where no order is asked for, and for --all, which are then put in order here. For a
    --limit in some order that would be to read everything, so it is left to Deputy, and a
    tie across the edge of a page is said.
    """
    whole = every_record(fetch_all, limit, flag)
    wanted = None if whole else page if limit is None else limit
    pages = []
    if whole and sort:
        items = client.paginate_query(obj, sort=BY_ID, **query)
        if not items or all(any(field in record for record in items) for field in sort):
            items = _in_order(items, sort)
        else:
            # Not a field that the records carry: for Deputy to sort by, or to refuse.
            items = client.paginate_query(obj, sort=sort, **query)
    else:
        one_page = not whole and wanted <= PAGE_MAX
        items = client.paginate_query(
            obj, limit=wanted, sort=sort if sort or one_page else BY_ID, start=start,
            on_page=pages.append, **query)
    if sort and any(before and after and all(
            before[-1].get(field) == after[0].get(field) for field in sort)
            for before, after in zip(pages, pages[1:])):
        typer.echo(f"Note: records with the same {' and '.join(sort)} lie across two pages, and "
                   "Deputy can leave some of them out there. Pass --all for every record.", err=True)
    note_full_page(len(items), page, fetch_all, limit, flag=flag)
    return items


def _in_order(items: list, sort: dict) -> list:
    """The records in the order of a Deputy sort block, as its database would put them: an
    empty field before any other, and text whatever its case."""
    def rank(value):
        if value is None:
            return (0, 0)
        return (1, value) if isinstance(value, (int, float)) else (2, str(value).casefold())

    for field, direction in reversed(list(sort.items())):
        items = sorted(items, key=lambda record: rank(record.get(field)),
                       reverse=str(direction).lower() == "desc")
    return items


def _curated_list(obj, search, sort, fetch_all, limit, columns, output_json, what,
                  page: int = 100, ldif: bool = False):
    config = read_config(find_config())
    client = _make_client(config)
    try:
        items = _fetch(client, obj, page, fetch_all, limit, search=search, sort=sort)
    except Exception as e:
        typer.echo(f"Error fetching {what}: {e}", err=True)
        raise typer.Exit(1)
    # QUERY already carries the server-side `Created le` bound; this is the
    # belt-and-braces drop plus the Modified>bound flag. The bound acts on the
    # audit fields, never the business Date: a roster dated next week but
    # entered before the cutoff is correctly visible.
    items = asof.bound_records(items, "Created", "Modified", what=what)
    _emit(items, output_json, columns=columns,
          ldif=_person_sink(config) if ldif else None)


def _curated_get(obj, id, output_json, what, ldif: bool = False):
    config = read_config(find_config())
    client = _make_client(config)
    try:
        item = client.get_resource(obj, id)
    except Exception as e:
        typer.echo(f"Error fetching {what} {id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.check_record(item, "Created", "Modified", what=what)
    _show(item, output_json, ldif=_person_sink(config) if ldif else None)


_HISTORY_COLUMNS = ["DtChanged", "Field", "OldValue", "NewValue", "CreatorName"]


def _history_shown(row: dict) -> dict:
    """A change-log row for the table: the old and new value converted as the
    changed field is in a record view. Deputy sends them as strings, so a
    Unix-seconds field is coerced to a number before its clock converter."""
    convert = _SHOWN_AS.get(row.get("Field"))
    if convert is None:
        return row
    shown = dict(row)
    for key in ("OldValue", "NewValue"):
        value = shown.get(key)
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        shown[key] = convert(value)
    return shown


def _curated_history(obj, id, output_json, what):
    client = _make_client(read_config(find_config()))
    try:
        rows = client.history_resource(obj, id)
    except Exception as e:
        typer.echo(f"Error fetching {what} {id} history: {e}", err=True)
        raise typer.Exit(1)
    rows = sorted(rows, key=lambda r: r.get("DtChanged") or "")
    # A change made after the cutoff is a record created after it.
    rows = asof.bound_records(rows, "DtChanged", what="change")
    if not output_json:
        rows = [_history_shown(r) for r in rows]
    _emit(rows, output_json, columns=_HISTORY_COLUMNS)


_HISTORY_HELP = ("Every change to the record: when, which field, old and new value, "
                 "by whom. A deleted record answers 'Object not found' here as on get.")


@employee_app.command("list")
def employee_list(
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 50)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
    ldif: bool = typer.Option(
        False, "--ldif", help="Output LDIF (inetOrgPerson) instead of a table."),
):
    """List employees."""
    _curated_list(
        "Employee", None, None, fetch_all, limit,
        ["Id", "DisplayName", "FirstName", "LastName", "Active"], output_json, "employees",
        page=50, ldif=ldif,
    )


@employee_app.command("get")
def employee_get(
    id: str = typer.Argument(..., help="Employee Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
    ldif: bool = typer.Option(
        False, "--ldif", help="Output LDIF (inetOrgPerson) instead of a table."),
):
    """Show a single employee."""
    _curated_get("Employee", id, output_json, "employee", ldif=ldif)


@employee_app.command("history", help=_HISTORY_HELP)
def employee_history(
    id: str = typer.Argument(..., help="Employee Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    _curated_history("Employee", id, output_json, "employee")


@roster_app.command("list")
def roster_list(
    from_: Optional[str] = typer.Option(None, "--from", help="On or after this date (YYYY-MM-DD)."),
    to: Optional[str] = typer.Option(None, "--to", help="On or before this date (YYYY-MM-DD)."),
    area: Optional[int] = typer.Option(None, "--area", help="OperationalUnit Id to filter by."),
    employee: Optional[int] = typer.Option(None, "--employee", help="Employee Id to filter by."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """List rosters (shifts)."""
    clauses = []
    if from_:
        clauses.append(f"Date ge {from_}")
    if to:
        clauses.append(f"Date le {to}")
    if area is not None:
        clauses.append(f"OperationalUnit eq {area}")
    if employee is not None:
        clauses.append(f"Employee eq {employee}")
    search = _parse_where(clauses) if clauses else None
    _curated_list(
        "Roster", search, {"Date": "asc"}, fetch_all, limit,
        ["Id", "Date", "StartTime", "EndTime", "OperationalUnit", "Employee"],
        output_json, "rosters",
    )


@roster_app.command("get")
def roster_get(
    id: str = typer.Argument(..., help="Roster Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Show a single roster."""
    _curated_get("Roster", id, output_json, "roster")


@roster_app.command("history", help=_HISTORY_HELP)
def roster_history(
    id: str = typer.Argument(..., help="Roster Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    _curated_history("Roster", id, output_json, "roster")


@area_app.command("list")
def area_list(
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """List areas (operational units)."""
    _curated_list(
        "OperationalUnit", None, None, fetch_all, limit,
        ["Id", "OperationalUnitName", "CompanyName", "Active"], output_json, "areas",
    )


@area_app.command("get")
def area_get(
    id: str = typer.Argument(..., help="OperationalUnit Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Show a single area (operational unit)."""
    _curated_get("OperationalUnit", id, output_json, "area")


@area_app.command("history", help=_HISTORY_HELP)
def area_history(
    id: str = typer.Argument(..., help="OperationalUnit Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    _curated_history("OperationalUnit", id, output_json, "area")


@timesheet_app.command("list")
def timesheet_list(
    from_: Optional[str] = typer.Option(None, "--from", help="On or after this date (YYYY-MM-DD)."),
    to: Optional[str] = typer.Option(None, "--to", help="On or before this date (YYYY-MM-DD)."),
    employee: Optional[int] = typer.Option(None, "--employee", help="Employee Id to filter by."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """List timesheets."""
    clauses = []
    if from_:
        clauses.append(f"Date ge {from_}")
    if to:
        clauses.append(f"Date le {to}")
    if employee is not None:
        clauses.append(f"Employee eq {employee}")
    search = _parse_where(clauses) if clauses else None
    _curated_list(
        "Timesheet", search, {"Date": "asc"}, fetch_all, limit,
        ["Id", "Date", "Employee", "StartTime", "EndTime", "TotalTime"],
        output_json, "timesheets",
    )


@timesheet_app.command("get")
def timesheet_get(
    id: str = typer.Argument(..., help="Timesheet Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Show a single timesheet."""
    _curated_get("Timesheet", id, output_json, "timesheet")


@timesheet_app.command("history", help=_HISTORY_HELP)
def timesheet_history(
    id: str = typer.Argument(..., help="Timesheet Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    _curated_history("Timesheet", id, output_json, "timesheet")


@leave_app.command("list")
def leave_list(
    employee: Optional[int] = typer.Option(None, "--employee", help="Employee Id to filter by."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """List leave records."""
    search = _parse_where([f"Employee eq {employee}"]) if employee is not None else None
    _curated_list(
        "Leave", search, None, fetch_all, limit,
        ["Id", "Employee", "DateStart", "DateEnd", "Status", "Comment"],
        output_json, "leave",
    )


@leave_app.command("get")
def leave_get(
    id: str = typer.Argument(..., help="Leave Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Show a single leave record."""
    _curated_get("Leave", id, output_json, "leave")


@leave_app.command("history", help=_HISTORY_HELP)
def leave_history(
    id: str = typer.Argument(..., help="Leave Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    _curated_history("Leave", id, output_json, "leave")


# ----------------------------------------------------------------------
# Generic resource sub-app
# ----------------------------------------------------------------------


@resource_app.command("list")
def resource_list(
    obj: str = typer.Argument(..., help="Deputy object name, e.g. Employee, Roster, Memo."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 50)."),
    start: int = typer.Option(0, "--start", help="Records to skip (ignored with --all)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """List records of any resource object."""
    client = _make_client(read_config(find_config()))
    try:
        # Through QUERY with no clauses: Deputy's plain GET list ignores start
        # and max, so it can neither limit nor page.
        items = _fetch(client, obj, 50, fetch_all, limit, start=0 if fetch_all else start)
    except Exception as e:
        typer.echo(f"Error listing {obj}: {e}", err=True)
        raise typer.Exit(1)
    items = asof.bound_records(items, "Created", "Modified", what=obj)
    _emit(items, output_json)


@resource_app.command("get")
def resource_get(
    obj: str = typer.Argument(..., help="Deputy object name."),
    id: str = typer.Argument(..., help="Record Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Show a single record of any resource object."""
    client = _make_client(read_config(find_config()))
    try:
        item = client.get_resource(obj, id)
    except Exception as e:
        typer.echo(f"Error fetching {obj} {id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.check_record(item, "Created", "Modified", what=obj)
    _show(item, output_json)


@resource_app.command("history", help=_HISTORY_HELP)
def resource_history(
    obj: str = typer.Argument(..., help="Deputy object name."),
    id: str = typer.Argument(..., help="Record Id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    _curated_history(obj, id, output_json, obj)


@resource_app.command("query")
def resource_query(
    obj: str = typer.Argument(..., help="Deputy object name."),
    where: List[str] = typer.Option(
        [], "--where", help="Filter 'Field op value' (repeatable, AND-combined)."
    ),
    sort: Optional[str] = typer.Option(None, "--sort", help="Sort 'Field:asc|desc'."),
    join: List[str] = typer.Option([], "--join", help="Related object to include (repeatable)."),
    json_query: Optional[str] = typer.Option(
        None, "--json-query", help="Full Deputy QUERY body; overrides --where/--sort/--join."
    ),
    start: int = typer.Option(0, "--start", help="Records to skip (ignored with --all)."),
    max_: Optional[int] = typer.Option(None, "--max", help="Maximum number of results (default 500)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Search any resource object with Deputy's QUERY operators."""
    client = _make_client(read_config(find_config()))
    if json_query is not None:
        try:
            body = json.loads(json_query)
        except ValueError as e:
            typer.echo(f"Error: invalid --json-query JSON: {e}", err=True)
            raise typer.Exit(1)
        search = body.get("search")
        sort_block = body.get("sort")
        join_list = body.get("join")
    else:
        search = _parse_where(where) if where else None
        sort_block = _parse_sort(sort)
        join_list = join or None
    try:
        items = _fetch(client, obj, 500, fetch_all, max_, flag="--max", search=search,
                       sort=sort_block, join=join_list, start=0 if fetch_all else start)
    except Exception as e:
        typer.echo(f"Error querying {obj}: {e}", err=True)
        raise typer.Exit(1)
    items = asof.bound_records(items, "Created", "Modified", what=obj)
    _emit(items, output_json)


@resource_app.command("info")
def resource_info(
    obj: str = typer.Argument(..., help="Deputy object name."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Show a resource object's schema (fields, types, joins)."""
    client = _make_client(read_config(find_config()))
    try:
        item = client.info_resource(obj)
    except Exception as e:
        typer.echo(f"Error fetching schema for {obj}: {e}", err=True)
        raise typer.Exit(1)
    emit_record(item, output_json)


@resource_app.command("create")
def resource_create(
    obj: str = typer.Argument(..., help="Deputy object name."),
    data: Optional[str] = typer.Option(None, "--data", help="Inline JSON object."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Path to a JSON file."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Create a record. Body via --data, -f/--file, or stdin."""
    body = _read_data(data, file)
    client = _make_client(read_config(find_config()))
    try:
        item = client.create_resource(obj, body)
    except Exception as e:
        typer.echo(f"Error creating {obj}: {e}", err=True)
        raise typer.Exit(1)
    _show(item, output_json)


@resource_app.command("update")
def resource_update(
    obj: str = typer.Argument(..., help="Deputy object name."),
    id: str = typer.Argument(..., help="Record Id."),
    data: Optional[str] = typer.Option(None, "--data", help="Inline JSON object."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Path to a JSON file."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Update a record. Body via --data, -f/--file, or stdin."""
    body = _read_data(data, file)
    client = _make_client(read_config(find_config()))
    try:
        item = client.update_resource(obj, id, body)
    except Exception as e:
        typer.echo(f"Error updating {obj} {id}: {e}", err=True)
        raise typer.Exit(1)
    _show(item, output_json)


@resource_app.command("delete")
def resource_delete(
    obj: str = typer.Argument(..., help="Deputy object name."),
    id: str = typer.Argument(..., help="Record Id."),
    yes: bool = typer.Option(False, "-y", "--yes", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON."),
):
    """Delete a record. Irreversible; prompts unless --yes is given."""
    if not yes:
        typer.confirm(f"Delete {obj} {id}? This cannot be undone.", abort=True)
    client = _make_client(read_config(find_config()))
    try:
        item = client.delete_resource(obj, id)
    except Exception as e:
        typer.echo(f"Error deleting {obj} {id}: {e}", err=True)
        raise typer.Exit(1)
    if output_json:
        typer.echo(json.dumps(item, indent=2))
        return
    typer.echo(f"Deleted {obj} {id}.")


if __name__ == "__main__":
    app()
