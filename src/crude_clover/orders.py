"""Orders reads for crude-clover.

The orders endpoint filters by ``createdTime`` or ``modifiedTime`` (UTC epoch
ms) and pages by offset, but Clover caps offset at 10000, so a busy range cannot
be read in one pass. ``day_windows`` slices a date range into one window per
venue-local day (small enough that a single window practically never reaches the
cap), and a window that still overflows is split in half by time. Windows are
time-disjoint, so the orders stay unique without deduplication.
"""

from __future__ import annotations

import datetime as dt
import sys
import time
from zoneinfo import ZoneInfo

from crude_common import asof
from crude_clover.client import OFFSET_CAP, PAGE

# lineItems carry the item FK (for catalog category resolution) plus their
# modifications; payments and refunds ride alongside for flatten's refund rows.
EXPAND = "lineItems.modifications,payments,refunds"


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

    def _read(self, *filters):
        """The orders the filters match, expanded: (orders, capped).

        ``capped`` says the read stopped at Clover's offset ceiling, short of the end.
        """
        path = f"/v3/merchants/{self.session.merchant_id}/orders"
        buf, offset = [], 0
        while offset < OFFSET_CAP:
            params = [("limit", PAGE), ("offset", offset), ("expand", EXPAND)]
            params += [("filter", f) for f in filters]
            elems = self.session.get(path, params=params).get("elements", [])
            buf.extend(elems)
            if len(elems) < PAGE:
                return buf, False
            offset += PAGE
        return buf, True

    def _window(self, field, start_ms, end_ms):
        """Yield every order whose ``field`` time lies in [start_ms, end_ms].

        A window that reaches the offset ceiling is discarded and read again as two
        disjoint halves, so an arbitrarily busy one is still read in full.
        """
        buf, capped = self._read(f"{field}>={start_ms}", f"{field}<={end_ms}")
        if not capped:
            yield from buf
            return
        if end_ms - start_ms <= 1:
            print(f"WARNING: over {OFFSET_CAP} orders share {field} {start_ms}; "
                  "results truncated.", file=sys.stderr)
            yield from buf
            return
        mid_ms = (start_ms + end_ms) // 2
        yield from self._window(field, start_ms, mid_ms)
        yield from self._window(field, mid_ms + 1, end_ms)

    def get(self, order_id, *, expand=EXPAND):
        """One order by id, expanded."""
        mid = self.session.merchant_id
        params = [("expand", expand)] if expand else None
        return self.session.get(f"/v3/merchants/{mid}/orders/{order_id}", params=params)

    def iter_modified_since(self, since_ms):
        """Yield orders with modifiedTime >= since_ms, expanded. For incremental
        syncs: pulls only what changed, not a whole date range.

        More of them than one read can hold are read again in windows up to now. An
        order modified after that is past the newest time yielded, so the next sync,
        which starts there, picks it up.
        """
        now_ms = int(time.time() * 1000)
        buf, capped = self._read(f"modifiedTime>={since_ms}")
        yield from self._window("modifiedTime", since_ms, now_ms) if capped else buf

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
        yield from self._window("createdTime", start_ms, end_ms)
