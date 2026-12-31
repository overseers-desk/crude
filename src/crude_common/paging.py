"""Walking a list that pages by offset to its end.

A loop over pages goes wrong in two ways, and both have been met here. Waiting
for a short page never ends on an endpoint that ignores the offset and answers
with its first page every time. Taking any short page for the last one stops
early on a server whose own cap is below the page asked for, and the list then
reads as complete. The walk below avoids both by watching for new records.
"""

from __future__ import annotations

import json

import typer

from crude_common import asof
from crude_common.output import note_full_page

# The page --all asks for, where nothing says what the server would allow.
WALK_PAGE = 100


def record_key(record, id_key: str = "id"):
    """What makes a record the same record again: its id, else all of it."""
    if isinstance(record, dict) and record.get(id_key) is not None:
        return ("id", record[id_key])
    return ("all", json.dumps(record, sort_keys=True, default=str))


def each(fetch, page: int = WALK_PAGE, *, offset: int = 0, limit: int | None = None,
         id_key: str = "id", short_page_ends: bool = False):
    """The records of a list that pages by offset as they come, or ``limit`` of them.

    ``fetch(count, offset)`` returns up to ``count`` records from ``offset`` on.
    The walk ends on a page with nothing new in it, which is an empty one past
    the end, or the same records again from an endpoint that ignores the offset.
    A record seen twice is given once.

    ``short_page_ends`` also ends it on a page shorter than was asked for, which
    saves the last request. It is for an API known to fill every page it can.
    """
    seen, given = set(), 0
    while limit is None or given < limit:
        count = page if limit is None else min(page, limit - given)
        got = fetch(count, offset)
        fresh = 0
        for record in got:
            key = record_key(record, id_key)
            if key in seen:
                continue
            seen.add(key)
            fresh += 1
            given += 1
            yield record
            if given == limit:
                return
        if not fresh or (short_page_ends and len(got) < count):
            return
        offset += len(got)


def walk(fetch, page: int = WALK_PAGE, *, offset: int = 0, limit: int | None = None,
         id_key: str = "id", short_page_ends: bool = False) -> list:
    """``each`` as a list, with one WORLD_AS_OF notice for all its pages."""
    with asof.one_notice():
        return list(each(fetch, page, offset=offset, limit=limit, id_key=id_key,
                         short_page_ends=short_page_ends))


def every_record(fetch_all: bool, limit: int | None, flag: str = "--limit") -> bool:
    """Whether a list verb is asked for all there is: by --all, or by a limit of 0.

    Odoo and LoopBack read a limit of 0 as none, so it was the way to every record
    on the sites built on them before their lists had --all. A negative limit is
    refused.
    """
    if limit is not None and limit < 0:
        raise typer.BadParameter(f"{flag} takes a number of records, or 0 for all of them.")
    return fetch_all or limit == 0


def read_list(fetch, page: int, *, fetch_all: bool, limit: int | None,
              offset: int = 0, short_page_ends: bool = False) -> list:
    """The records a list verb shows, from its --all, --limit and --offset.

    ``fetch`` and ``short_page_ends`` are as for ``each``. A plain call reads one
    page and says on stderr when it came back full. --all walks to the end.
    --limit asks for that many at once and walks on if the server sends fewer;
    an API known to fill its pages is asked for WALK_PAGE at a time.
    """
    if every_record(fetch_all, limit):
        return walk(fetch, offset=0 if fetch_all else offset, short_page_ends=short_page_ends)
    if limit is not None:
        return walk(fetch, WALK_PAGE if short_page_ends else limit, offset=offset,
                    limit=limit, short_page_ends=short_page_ends)
    items = fetch(page, offset)
    note_full_page(len(items), page, fetch_all, limit)
    return items
