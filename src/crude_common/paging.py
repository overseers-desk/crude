"""Walking a list that pages by offset to its end.

A loop over pages goes wrong in two ways, and both have been met here. Waiting
for a short page never ends on an endpoint that ignores the offset and answers
with its first page every time. Taking any short page for the last one stops
early on a server whose own cap is below the page asked for, and the list then
reads as complete. The walk below avoids both by watching for new records.
"""

from __future__ import annotations

import json

from crude_common.output import note_full_page

# The page --all asks for, where nothing says what the server would allow.
WALK_PAGE = 100


def record_key(record, id_key: str = "id"):
    """What makes a record the same record again: its id, else all of it."""
    if isinstance(record, dict) and record.get(id_key) is not None:
        return ("id", record[id_key])
    return ("all", json.dumps(record, sort_keys=True, default=str))


def walk(fetch, page: int = WALK_PAGE, *, offset: int = 0, limit: int | None = None,
         id_key: str = "id", short_page_ends: bool = False) -> list:
    """Every record of a list that pages by offset, or ``limit`` of them.

    ``fetch(count, offset)`` returns up to ``count`` records from ``offset`` on.
    The walk ends on a page with nothing new in it, which is an empty one past
    the end, or the same records again from an endpoint that ignores the offset.
    A record seen twice is kept once.

    ``short_page_ends`` also ends it on a page shorter than was asked for, which
    saves the last request. It is for an API known to fill every page it can.
    """
    seen, out = set(), []
    while limit is None or len(out) < limit:
        count = page if limit is None else min(page, limit - len(out))
        got = fetch(count, offset)
        fresh = 0
        for record in got:
            key = record_key(record, id_key)
            if key not in seen:
                seen.add(key)
                out.append(record)
                fresh += 1
        if not fresh or (short_page_ends and len(got) < count):
            break
        offset += len(got)
    return out if limit is None else out[:limit]


def read_list(fetch, page: int, *, fetch_all: bool, limit: int | None,
              offset: int = 0, short_page_ends: bool = False) -> list:
    """The records a list verb shows, from its --all, --limit and --offset.

    ``fetch`` and ``short_page_ends`` are as for ``walk``. A plain call reads one
    page and says on stderr when it came back full. --all walks to the end, and
    --limit to that many, which may be more than the server answers at once.
    """
    if fetch_all:
        return walk(fetch, short_page_ends=short_page_ends)
    if limit is not None:
        return walk(fetch, offset=offset, limit=limit, short_page_ends=short_page_ends)
    items = fetch(page, offset)
    note_full_page(len(items), page, fetch_all, limit)
    return items
