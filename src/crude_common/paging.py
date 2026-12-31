"""Walking a list that comes in pages to its end.

A loop over pages goes wrong in three ways, and all have been met here. Waiting
for a short page never ends on an endpoint that ignores the offset and answers
with its first page every time. Taking any short page for the last one stops
early on a server whose own cap is below the page asked for, and the list then
reads as complete. And a record that comes in while the list is read pushes
another over the edge of a page, where it is met again. The walks below avoid
all three by watching for new records.

What no walk over pages can avoid: a record that goes while the list is read
moves the ones behind it up, and one of them can be missed.
"""

from __future__ import annotations

import hashlib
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
    text = json.dumps(record, sort_keys=True, default=str)
    return ("all", hashlib.blake2b(text.encode(), digest_size=16).digest())


def _unseen(records, seen: set, id_key: str) -> list:
    """The records not met before, which join ``seen``."""
    new = []
    for record in records:
        key = record_key(record, id_key)
        if key not in seen:
            seen.add(key)
            new.append(record)
    return new


def each(fetch, page: int = WALK_PAGE, *, offset: int = 0, limit: int | None = None,
         id_key: str = "id", short_page_ends: bool = False):
    """The records of a list that pages by offset as they come, or ``limit`` of them.

    ``fetch(count, offset)`` returns up to ``count`` records from ``offset`` on.
    The walk ends on a page with nothing new in it, which is an empty one past
    the end, or the same records again from an endpoint that ignores the offset.
    A record met twice is given once.

    ``short_page_ends`` also ends it on a page shorter than was asked for, which
    saves the last request. It is for an API known to fill every page it can.
    """
    seen, given, start = set(), 0, offset
    while limit is None or given < limit:
        # Past the first page a whole one is asked for, whatever is still wanted: a page
        # of one could be a record met before, that a new one has pushed there.
        count = page if limit is None or offset != start else min(page, limit)
        got = fetch(count, offset)
        new = _unseen(got, seen, id_key)
        for record in new if limit is None else new[:limit - given]:
            given += 1
            yield record
        if not new or (short_page_ends and len(got) < count):
            return
        offset += len(got)


def each_page(fetch, *, limit: int | None = None, id_key: str = "id"):
    """The records of pages that each name the next as they come, or ``limit`` of them.

    ``fetch(mark)`` returns a page's records and the mark of the next page, None after
    the last, and is first called with None. An empty page is not taken for the last:
    Google's and Facebook's services can send one and name another after it. The walk
    does end where it would go round for ever, on a mark that was followed before or a
    page that holds only records met before. A record met twice is given once.
    """
    seen, followed, given, mark = set(), set(), 0, None
    while limit is None or given < limit:
        got, mark = fetch(mark)
        new = _unseen(got, seen, id_key)
        for record in new if limit is None else new[:limit - given]:
            given += 1
            yield record
        if mark is None or mark in followed or (got and not new):
            return
        followed.add(mark)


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
