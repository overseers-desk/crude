"""Walking a list that comes in pages to its end.

A loop over pages goes wrong in four ways, and all have been met here:

- Waiting for a short page never ends on an endpoint that ignores the offset and
  answers with its first page every time.
- Taking any short page for the last one stops early on a server whose own cap is
  below the page asked for, and the list then reads as complete.
- A record that comes in while the list is read pushes another over the edge of a
  page, where it is met again.
- When a whole page of them comes in, the next page holds only records met before,
  and to end there loses all that follow.

The walks below give a record once, and tell the last case from the first by
reading the page before again: where the server does not move, it is still the same.

What no walk over pages can avoid: a record that goes while the list is read
moves the ones behind it up, and one of them can be missed.
"""

from __future__ import annotations

import hashlib
import json

import typer

from crude_common import asof
from crude_common.output import note_full_page, note_idle

# The page --all asks for, where nothing says what the server would allow.
WALK_PAGE = 100

# So many pages in a row with nothing new in them, and a walk gives up.
IDLE_PAGES = 20


def record_key(record, id_key: str = "id"):
    """What makes a record the same record again: its id, else all of it."""
    if isinstance(record, dict) and record.get(id_key) is not None:
        return ("id", record[id_key])
    text = json.dumps(record, sort_keys=True, default=str)
    return ("all", hashlib.blake2b(text.encode(), digest_size=16).digest())


class _Pages:
    """The records of a walk so far: which were met, and whether it still gets anywhere."""

    def __init__(self, id_key: str, limit: int | None):
        self.id_key, self.limit = id_key, limit
        self.seen, self.given, self.idle = set(), 0, 0

    def wants_more(self) -> bool:
        return self.limit is None or self.given < self.limit

    def new_of(self, got) -> list:
        """The records of a page that were not met before, up to the limit."""
        new = []
        for record in got:
            key = record_key(record, self.id_key)
            if key not in self.seen:
                self.seen.add(key)
                new.append(record)
        self.idle = 0 if new else self.idle + 1
        new = new if self.limit is None else new[:self.limit - self.given]
        self.given += len(new)
        return new

    def stands_still(self, got, page_before) -> bool:
        """Whether to end at a page with nothing new in it: the server gives the page
        before in its place, or there have been too many of them, which is said."""
        if not self.idle:
            return False
        if got and self._keys(page_before()) == self._keys(got):
            return True
        if self.idle >= IDLE_PAGES:
            note_idle(self.idle)
            return True
        return False

    def _keys(self, records) -> list:
        return [record_key(record, self.id_key) for record in records]


def each(fetch, page: int = WALK_PAGE, *, offset: int = 0, limit: int | None = None,
         id_key: str = "id", short_page_ends: bool = False):
    """The records of a list that pages by offset as they come, or ``limit`` of them.

    ``fetch(count, offset)`` returns up to ``count`` records from ``offset`` on. The walk
    ends on an empty page, which is past the end, and where the server does not move with
    the offset. ``short_page_ends`` also ends it on a page shorter than was asked for,
    which saves the last request. It is for an API known to fill every page it can.
    """
    pages, start, before = _Pages(id_key, limit), offset, offset
    while pages.wants_more():
        # Past the first page a whole one is asked for, whatever is still wanted: a page
        # of one could be a record met before, that a new one has pushed there.
        count = page if limit is None or offset != start else min(page, limit)
        got = fetch(count, offset)
        yield from pages.new_of(got)
        if not got or (short_page_ends and len(got) < count):
            return
        if pages.stands_still(got, lambda at=(count, before): fetch(*at)):
            return
        before, offset = offset, offset + len(got)


def each_page(fetch, *, limit: int | None = None, id_key: str = "id"):
    """The records of pages that each name the next as they come, or ``limit`` of them.

    ``fetch(mark)`` returns a page's records and the mark of the next page, None after the
    last, and is first called with None. An empty page is not taken for the last, since
    Google's and Facebook's services can name another after one. The walk does end where
    the server does not move with the mark, or names one that was followed before.
    """
    pages, followed, mark, before = _Pages(id_key, limit), set(), None, None
    while pages.wants_more():
        asked, (got, mark) = mark, fetch(mark)
        yield from pages.new_of(got)
        if mark is None or mark in followed:
            return
        if pages.stands_still(got, lambda at=before: fetch(at)[0]):
            return
        followed.add(mark)
        before = asked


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
