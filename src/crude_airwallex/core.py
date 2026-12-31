"""Airwallex core treasury reads: account, balances, financial transactions.

The 'get transaction info' surface, all read-only: the connected account, current
and historical balances, and the financial-transactions ledger with
date/currency/status filters. Timestamp fields are rendered in local time by the
CLI layer (crude_common.localtime), not here, so these methods return the API
records unchanged.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import islice

import typer

from crude_common import asof
from crude_common.localtime import parse_iso_utc
from crude_common.output import note_full_page
from crude_common.paging import every_record
from crude_airwallex.client import PAGE_SIZE, _items

# The longest range of dates that the balance history can be asked for at once.
HISTORY_SPAN = timedelta(days=7)


def _instant(value: str, flag: str) -> datetime:
    at = parse_iso_utc(value)
    if at is None:
        raise typer.BadParameter(f"{flag} takes a date (YYYY-MM-DD) or a time, not {value!r}.")
    return at


class CoreAPI:
    def __init__(self, session):
        self.session = session

    def get_account(self) -> dict:
        """The connected Airwallex account (settings and details)."""
        data = self.session._get("/api/v1/account")
        return data if isinstance(data, dict) else {}

    def list_current_balances(self) -> list:
        """Current balance per held currency."""
        return _items(self.session._get("/api/v1/balances/current"))

    def list_balance_history(self, *, currency=None, from_=None, to=None,
                             all_pages=False, limit=None) -> list:
        """Balance-affecting entries (the ledger behind the balance): a page of them,
        ``limit``, or with ``all_pages`` every one.

        `from_` (inclusive) and `to` (exclusive) are ISO-8601 UTC instants (the CLI
        converts local dates). Under WORLD_AS_OF the upper bound is clamped and entries
        are post-filtered on ``posted_at`` (the ledger's own instant).
        """
        asof.check_window_start(from_)
        whole = every_record(all_pages, limit)
        until, cutoff = _instant(to, "--to") if to else None, asof.world_as_of()
        if cutoff is not None:
            # The end is exclusive and in whole seconds, and the cutoff itself is still in.
            latest = cutoff + timedelta(seconds=1)
            until = min(until or latest, latest)
        entries = self._history({"currency": currency} if currency else {},
                                _instant(from_, "--from") if from_ else None, until)
        if cutoff is not None:
            entries = (entry for entry in entries
                       if (parse_iso_utc(entry.get("posted_at")) or cutoff) <= cutoff)
        items = list(islice(entries, None if whole else PAGE_SIZE if limit is None else limit))
        note_full_page(len(items), PAGE_SIZE, whole, limit)
        return asof.bound_records(items, "posted_at", what="balance entry")

    def _history(self, params, first, until):
        """Yield the entries posted from ``first`` until ``until``, either of them None.

        Airwallex gives a call without dates the last 7 days, unless it asks for its pages
        by bookmark, which gives it the whole history. Between two dates it answers for
        7 days at most, so a longer range is read as several, the latest first.
        """
        path = "/api/v1/balances/history"
        if first is None:
            for entry in self.session.paginate_cursor(path, params=params):
                posted = parse_iso_utc(entry.get("posted_at"))
                if until is None or (posted and posted < until):
                    yield entry
            return
        # A day ahead, so that a clock which is slow leaves nothing out.
        end = until or datetime.now(timezone.utc) + timedelta(days=1)
        while end > first:
            start = max(first, end - HISTORY_SPAN)
            yield from self.session.paginate_cursor(path, params={
                **params, "from_post_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to_post_at": end.strftime("%Y-%m-%dT%H:%M:%SZ")})
            end = start

    def list_financial_transactions(self, *, currency=None, status=None, from_=None,
                                    to=None, all_pages=False, limit=None) -> list:
        """The financial-transactions ledger, filtered and page-paged.

        Under WORLD_AS_OF ``to_created_at`` is clamped server-side; a ledger row
        settled after the cutoff is served in its settled state, flagged.
        """
        asof.check_window_start(from_)
        params = {"currency": currency, "status": status,
                  "from_created_at": from_,
                  "to_created_at": asof.clamp_upper_iso(to)}
        params = {k: v for k, v in params.items() if v is not None}
        items = self.session.paginate("/api/v1/financial_transactions",
                                      params=params or None, all_pages=all_pages, limit=limit)
        return asof.bound_records(items, "createdAt", "settledAt", what="transaction")

    def get_financial_transaction(self, txn_id) -> dict:
        """One financial transaction by id."""
        data = self.session._get(f"/api/v1/financial_transactions/{txn_id}")
        return data if isinstance(data, dict) else {}
