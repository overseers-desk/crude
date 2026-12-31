"""Orders reads for crude-clover.

The orders endpoint filters by ``createdTime`` or ``modifiedTime`` (UTC epoch
ms) and pages by offset, up to an offset of 10000. A till is open while it is
read: an order that is paid takes a new ``modifiedTime``, and one that leaves a
list between two of its pages moves the others up, so that one falls between
them. Orders are therefore never read in pages. A window of time whose first
page comes back full is read again as two halves, until each fits in one answer.
The windows are disjoint, so no order comes twice. The exception is more than a page
of orders made in one ms and changed in one ms, which nothing tells apart.

By its changelog of July 2023 Clover answers a request for orders with 90 days of
them at most, so no window is wider than that.
"""

from __future__ import annotations

import datetime as dt
import time
from zoneinfo import ZoneInfo

from crude_common import asof
from crude_clover.client import OFFSET_CAP, PAGE, CloverError

# lineItems carry the item FK (for catalog category resolution) plus their
# modifications; payments and refunds ride alongside for flatten's refund rows.
EXPAND = "lineItems.modifications,payments,refunds"

# The widest span that Clover answers whole. A window with no end runs on until the
# server reads the request, by the server's clock, so the windows here are a day less.
NINETY_DAYS_MS = 90 * 86_400_000
SPAN_MS = NINETY_DAYS_MS - 86_400_000

# The start of 2010, the year Clover was founded: no order is older.
CLOVER_FIRST_MS = 1_262_304_000_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def day_windows(date_from: str, date_to: str, tz_name: str):
    """Yield (start_ms, end_ms) per local day across an inclusive date range.

    Each window is one calendar day in ``tz_name``, from 00:00:00.000 to
    23:59:59.999 local, as UTC epoch ms — the bounds the createdTime filter
    compares against. Computed per day via the tz calendar so a DST transition
    does not shift a window.
    """
    tz = ZoneInfo(tz_name)
    day = dt.date.fromisoformat(date_from)
    last = dt.date.fromisoformat(date_to)
    while day <= last:
        start = dt.datetime.combine(day, dt.time(0, 0, 0), tzinfo=tz)
        end = dt.datetime.combine(day, dt.time(23, 59, 59, 999000), tzinfo=tz)
        yield int(start.timestamp() * 1000), int(end.timestamp() * 1000)
        day += dt.timedelta(days=1)


class OrdersAPI:
    def __init__(self, session):
        self.session = session

    def _page(self, bounds, offset=0):
        """A page of the orders whose times lie within ``bounds``, expanded. A bound is
        (field, first ms, last ms), the last None for no end."""
        params = [("limit", PAGE), ("offset", offset), ("expand", EXPAND)]
        for field, first, last in bounds:
            params.append(("filter", f"{field}>={first}"))
            if last is not None:
                params.append(("filter", f"{field}<={last}"))
        return self.session.get(
            f"/v3/merchants/{self.session.merchant_id}/orders", params=params).get("elements", [])

    def _between(self, field, first, last, within=()):
        """Yield every order whose ``field`` time lies in [first, last], or from first on
        with no last, and within the bounds ``within``. The latest windows come first."""
        end = last
        while end is None or end >= first:
            start = max(first, (_now_ms() if end is None else end) - SPAN_MS + 1)
            yield from self._window(field, start, end, within)
            end = start - 1

    def _window(self, field, first, last, within):
        """``_between`` for a window that Clover answers in one request."""
        page = self._page([*within, (field, first, last)])
        if len(page) < PAGE:
            yield from page
            return
        # With no end, the window reaches to the latest time there is to tell apart.
        end = last if last is not None else max(
            first + 1, _now_ms(), *(order.get(field) or 0 for order in page))
        if first < end:
            middle = (first + end) // 2
            yield from self._window(field, middle + 1, last, within)
            yield from self._window(field, first, middle, within)
        elif field != "createdTime":
            # A bulk edit gives more than a page of orders one time of change. They
            # were made at different times, the last of them maybe after now by the
            # clock of this computer.
            yield from self._between("createdTime", CLOVER_FIRST_MS, None,
                                     [*within, (field, first, last)])
        else:
            yield from self._one_instant([*within, (field, first, last)])

    def _one_instant(self, bounds):
        """Yield the orders of one ms, which nothing tells apart, page by page. One that is
        paid meanwhile leaves and moves the others up, so they are read again until a
        reading finds none that was missed."""
        seen, missed = set(), True
        while missed:
            missed = False
            for offset in range(0, OFFSET_CAP, PAGE):
                page = self._page(bounds, offset)
                for order in page:
                    if order.get("id") not in seen:
                        seen.add(order.get("id"))
                        missed = True
                        yield order
                if len(page) < PAGE:
                    break
            else:
                raise CloverError(f"over {OFFSET_CAP} orders share {bounds[-1][0]} "
                                  f"{bounds[-1][1]}, and Clover lists no more of them")

    def get(self, order_id, *, expand=EXPAND):
        """One order by id, expanded."""
        mid = self.session.merchant_id
        params = [("expand", expand)] if expand else None
        return self.session.get(f"/v3/merchants/{mid}/orders/{order_id}", params=params)

    def iter_modified_since(self, since_ms):
        """Yield orders with modifiedTime >= since_ms, expanded. For incremental
        syncs: pulls only what changed, not a whole date range.

        The latest come first. An order that is modified while they are read moves
        to a window that has been read, and is past the latest time yielded: this
        sync leaves it out, and the next, which starts at that time, has it.
        """
        yield from self._between("modifiedTime", max(since_ms, CLOVER_FIRST_MS), None)

    def iter_orders(self, start_ms, end_ms):
        """Yield every order created in [start_ms, end_ms], expanded.

        Under WORLD_AS_OF the window's upper edge is clamped to the bound, so
        the server-side ``createdTime<=`` filter is exact: a window entirely
        after the cutoff yields nothing.
        """
        bound_ms = asof.bound_ms()
        if bound_ms is not None:
            if start_ms > bound_ms:
                return
            end_ms = min(end_ms, bound_ms)
        yield from self._between("createdTime", start_ms, end_ms)
