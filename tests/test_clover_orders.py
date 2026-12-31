"""`crude-clover orders list` against a till that stays open while it is read.

An order that is paid takes a new modifiedTime. One that leaves a list between two
of its pages moves the others up, and one of those falls between the pages: with the
mark for the next sync saved past it, it was never read. The fake here pays orders
and takes new ones between any two requests, and holds Clover to what it answers: a
page of 100, no offset past its ceiling, and no more than 90 days at a time.
"""

import json
import random
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

DAY = 86_400_000
NOW = 1_795_651_200_000      # 2026-11-26T00:00:00Z


class Till:
    """Clover's orders endpoint, and the venue behind it."""

    def __init__(self, orders, sort=("modifiedTime", True), busy=False, behind=0):
        self.orders = {o["id"]: o for o in orders}
        self.now, self.sort, self.busy = NOW, sort, busy
        self.behind = behind        # how far this computer's clock is behind Clover's, in ms
        self.requests, self.fail_at, self.random = 0, None, random.Random(7)

    def request(self, _method, url, params=None, **_kw):
        assert url.endswith("/orders")
        self.requests += 1
        assert self.requests < 5000, "the read does not end"
        if self.requests == self.fail_at:
            return SimpleNamespace(status_code=500, ok=False, headers={}, text="down",
                                   content=b"down", json=lambda: {"message": "down"})
        asked, rows = dict(params), list(self.orders.values())
        bounds = {}
        for text in (value for name, value in params if name == "filter"):
            field, sign = text[:text.index("=") - 1], text[text.index("=") - 1]
            at = int(text[text.index("=") + 1:])
            bounds.setdefault(field, {})[sign] = at
            rows = [r for r in rows if (r[field] >= at if sign == ">" else r[field] <= at)]
        for bound in bounds.values():
            assert min(bound.get("<", self.now), self.now) - bound[">"] < 90 * DAY
        assert asked["limit"] == 100 and asked["offset"] <= 10000
        field, newest_first = self.sort
        rows.sort(key=lambda r: (r[field], r["id"]), reverse=newest_first)
        page = [dict(r) for r in rows[asked["offset"]:asked["offset"] + 100]]
        if self.busy:
            self.trade()
        return SimpleNamespace(status_code=200, ok=True, headers={}, text="", content=b"x",
                               json=lambda: {"elements": page})

    def trade(self):
        """A second goes by: an order is paid, and a new one taken."""
        self.now += 1000
        order = self.orders[self.random.choice(sorted(self.orders))]
        order["modifiedTime"] = self.now - 400
        self.orders[f"N{self.now}"] = {
            "id": f"N{self.now}", "createdTime": self.now, "modifiedTime": self.now}


@pytest.fixture
def clover(monkeypatch, tmp_path):
    """Run `orders list` over a till: (exit code, output, the orders written, the mark)."""
    from crude_clover import cli, orders
    from crude_clover.client import CloverClient, CloverSession

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    mark = tmp_path / "state" / "crude" / "clover_orders_since"
    out = tmp_path / "orders.jsonl"

    def run(till, *args):
        sess = CloverSession("TOKEN")
        sess._merchant_id = "MERCHANT"
        monkeypatch.setattr(sess.session, "request", till.request)
        monkeypatch.setattr(cli, "_client", lambda: CloverClient(sess))
        monkeypatch.setattr(orders, "_now_ms", lambda: till.now - till.behind)
        result = CliRunner().invoke(cli.app, ["orders", "list", *args, "-o", str(out)])
        written = [json.loads(line) for line in out.read_text().splitlines()]
        return result, written, int(mark.read_text()) if mark.exists() else None

    return run


def _orders(n, days=30):
    return [{"id": f"O{i:05d}", "createdTime": NOW - (i + 1) * days * DAY // n,
             "modifiedTime": NOW - (i + 1) * days * DAY // n + 1000} for i in range(n)]


@pytest.mark.parametrize("sort", [
    ("modifiedTime", True), ("modifiedTime", False), ("createdTime", True), ("createdTime", False),
], ids=["last changed first", "first changed first", "newest first", "oldest first"])
def test_no_order_is_lost_between_two_syncs_of_an_open_till(clover, sort):
    till = Till(_orders(1200), sort, busy=True)
    result, first, mark = clover(till, "--since", str(NOW - 31 * DAY))
    assert result.exit_code == 0 and len({o["id"] for o in first}) == len(first)
    till.busy = False       # the shop has closed, and the next sync catches up
    result, second, _ = clover(till, "--since", str(mark))
    latest = {**{o["id"]: o for o in first}, **{o["id"]: o for o in second}}
    assert latest == till.orders


def test_a_sync_covers_every_age_in_spans_clover_answers(clover):
    till = Till([{"id": f"O{year}", "createdTime": NOW - year * 365 * DAY,
                  "modifiedTime": NOW - year * 365 * DAY} for year in range(12)])
    _, written, mark = clover(till, "--since", "0")
    assert len(written) == 12 and mark == NOW


def test_neighbouring_spans_leave_nothing_out_and_give_nothing_twice(clover):
    from crude_clover.orders import SPAN_MS

    at = [NOW - spans * SPAN_MS + ms for spans in (1, 2, 3) for ms in (-1, 0, 1, 2)]
    till = Till([{"id": f"O{t}", "createdTime": t, "modifiedTime": t} for t in at])
    _, written, _ = clover(till, "--since", "0")
    assert sorted(o["createdTime"] for o in written) == sorted(at)


def test_a_clock_that_is_behind_keeps_to_the_90_days_that_clover_answers(clover):
    """A window with no end runs on until Clover reads the request, by Clover's clock."""
    at = [NOW - 90 * DAY + ms for ms in range(-300_000, 300_000, 5_000)]
    till = Till([{"id": f"O{t}", "createdTime": t, "modifiedTime": t} for t in at], behind=300_000)
    _, written, _ = clover(till, "--since", "0")
    assert sorted(o["createdTime"] for o in written) == at


@pytest.mark.parametrize("behind", [0, 300_000])
def test_more_than_a_page_changed_in_one_instant(clover, behind):
    """A bulk edit: the orders differ in when they were made, some of them a moment ago
    and after now by a clock that is behind. Those that were not edited come once too."""
    edited = NOW - 60_000
    till = Till([{"id": f"E{i:03d}", "createdTime": edited - i * 20_000, "modifiedTime": edited}
                 for i in range(650)] + _orders(80, days=1), behind=behind)
    _, written, mark = clover(till, "--since", str(NOW - 2 * DAY))
    assert sorted(o["id"] for o in written) == sorted(till.orders)
    assert mark == max(o["modifiedTime"] for o in till.orders.values())


def test_orders_alike_in_both_times_are_read_again_when_one_of_them_leaves(clover):
    till = Till([{"id": f"O{i:03d}", "createdTime": NOW - DAY, "modifiedTime": NOW - DAY}
                 for i in range(250)])
    answer, paid = till.request, []
    instant = {("filter", f"createdTime>={NOW - DAY}"), ("filter", f"createdTime<={NOW - DAY}")}

    def request(*args, params=None, **kw):
        page = answer(*args, params=params, **kw)
        if instant <= set(params) and len(paid) < 2:        # behind the first page of the instant
            paid.append(page.json()["elements"][0]["id"])
            till.orders[paid[-1]]["modifiedTime"] = NOW
        return page

    till.request = request
    _, written, _ = clover(till, "--since", str(NOW - 2 * DAY))
    ids = [o["id"] for o in written]
    assert len(paid) == 2 and len(set(ids)) == len(ids)
    assert set(till.orders) - set(ids) <= set(paid)         # which the next sync has, as paid


def test_orders_past_the_ceiling_in_one_instant_stop_the_sync(clover, monkeypatch):
    from crude_clover import orders

    monkeypatch.setattr(orders, "OFFSET_CAP", 300)
    till = Till([{"id": f"O{i}", "createdTime": NOW - DAY, "modifiedTime": NOW - DAY}
                 for i in range(350)])
    result, _, mark = clover(till, "--since", str(NOW - 2 * DAY))
    assert result.exit_code == 1 and "over 300 orders share createdTime" in result.output
    assert mark is None         # or the next sync would start past the ones not read


def test_a_sync_that_fails_leaves_the_mark(clover):
    till = Till(_orders(1200))
    _, _, mark = clover(till, "--since", str(NOW - DAY))
    till.orders["LATE"] = {"id": "LATE", "createdTime": NOW + 5000, "modifiedTime": NOW + 5000}
    till.now, till.requests, till.fail_at = NOW + 10_000, 0, 12
    result, written, after = clover(till, "--since", str(NOW - 31 * DAY))
    assert result.exit_code == 1 and "LATE" in {o["id"] for o in written} and after == mark


def test_a_computer_whose_clock_is_behind_still_syncs(clover):
    till = Till([{"id": f"O{i}", "createdTime": NOW - i * 1000, "modifiedTime": NOW - i * 1000}
                 for i in range(250)], behind=600_000)
    _, written, mark = clover(till, "--since", str(NOW - 250_000))
    assert len(written) == 250 and mark == NOW


def test_a_day_that_is_not_over_gives_no_order_twice(clover):
    till = Till([{"id": f"O{i:03d}", "createdTime": NOW + i * 1000, "modifiedTime": NOW + i * 1000}
                 for i in range(250)], ("createdTime", True), busy=True)
    till.now = NOW + 6 * 3_600_000
    result, written, _ = clover(till, "--from", "2026-11-26", "--to", "2026-11-26", "--tz", "UTC")
    ids = [o["id"] for o in written]
    assert result.exit_code == 0 and len(set(ids)) == len(ids)
    assert {f"O{i:03d}" for i in range(250)} <= set(ids)
