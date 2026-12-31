"""No list verb passes a page off as every record.

Each list here runs over a fake of its API that holds more records than a plain
call shows. The plain call says on stderr that it stopped short, --all reaches
the last record, and a call that names --limit has what it asked for, so neither
of those says anything. The fakes page as their API does; where nothing documents
the server's own cap, the fake has one below the page the walk asks for. The two
Rezdy lists that do not page are in test_rezdy_paging.py. Every record is made up.
"""

import json
import random
import re
import time
from collections import namedtuple
from types import SimpleNamespace

import pytest
import typer

from rezdy_fake import FakeRezdy
from sonas_fake import FakeSonas

UNDOCUMENTED_CAP = 30


def answer(body):
    return SimpleNamespace(status_code=200, ok=True, headers={}, content=b"x", text="",
                           json=lambda: body, raise_for_status=lambda: None)


def cut(rows, start, size):
    """(the page of ``size`` rows from ``start``, where the next one starts or None)."""
    page = rows[start:start + size]
    following = start + (len(page) or size)
    return page, following if following < len(rows) else None


def wire(monkeypatch, cli, client, maker="_make_client"):
    if hasattr(cli, "find_config"):
        monkeypatch.setattr(cli, "find_config", lambda: "config.toml")
        monkeypatch.setattr(cli, "read_config", lambda _p: {})
    monkeypatch.setattr(cli, maker, lambda *_a, **_k: client)
    return cli.app


# ---- the APIs -----------------------------------------------------------------


def atdw(monkeypatch, rows):
    from crude_atdw import cli
    from crude_atdw.client import ATDWClient

    client = ATDWClient("TOKEN")
    loads = json.loads      # the request's own `json` argument shadows the module

    def request(method, _url, params=None, json=None, **_kw):
        asked = loads(params["filter"]) if method == "GET" else json["filter"]
        return answer(cut(rows, asked["skip"], min(asked["limit"], UNDOCUMENTED_CAP))[0])

    monkeypatch.setattr(client.session, "request", request)
    return wire(monkeypatch, cli, client)


def skal(monkeypatch, rows):
    from crude_skal import cli
    from crude_skal.client import SkalClient

    client = SkalClient("SESSION")

    def post(_url, json=None):
        asked = json["params"]["kwargs"]
        assert asked["order"].endswith((", id ASC", ", id DESC"))
        return answer({"result": cut(rows, asked["offset"], asked["limit"])[0]})

    monkeypatch.setattr(client.session, "post", post)
    return wire(monkeypatch, cli, client)


def rezdy(monkeypatch, rows):
    from crude_rezdy import cli
    from crude_rezdy.client import RezdyClient

    fake, client = FakeRezdy(), RezdyClient("KEY")
    fake.products = fake.customers = fake.vouchers = fake.categories = rows
    fake.resources = fake.bookings = rows
    fake.category_products = {"7": rows}
    fake.availability = {"P": [{**row, "startTimeLocal": "2026-05-25 09:00:00",
                                "endTimeLocal": "2026-05-25 10:00:00"} for row in rows]}
    monkeypatch.setattr(client.session, "request", fake.request)
    app = wire(monkeypatch, cli, client)
    monkeypatch.setattr(cli, "read_config", lambda _p: {
        "rezdy": {"api_key": "KEY", "timezone": "Australia/Brisbane"}})
    return app


def deputy(monkeypatch, rows):
    from crude_deputy import cli
    from crude_deputy.client import DeputyClient

    client = DeputyClient("TOKEN", "install", "au")
    monkeypatch.setattr(client.session, "request", lambda _method, _url, json=None, **_kw: answer(
        cut(rows, json["start"], min(json["max"], 500))[0]))
    return wire(monkeypatch, cli, client)


def wise(monkeypatch, rows):
    from crude_wise import cli
    from crude_wise.client import WiseSession

    sess = WiseSession("TOKEN", profile_id=11)

    def request(_method, url, params=None, **_kw):
        if url.endswith("/transfers"):
            return answer(cut(rows, params["offset"], min(params["limit"], UNDOCUMENTED_CAP))[0])
        if url.endswith("/accounts"):
            page, following = cut(rows, params.get("seekPosition", 0), params["size"])
            return answer({"content": page, "seekPositionForNext": following})
        page, following = cut(rows, int(params.get("nextCursor", 0)), params["size"])
        return answer({"activities": page, "cursor": following and str(following)})

    monkeypatch.setattr(sess.session, "request", request)
    return wire(monkeypatch, cli, sess)


def facebook(monkeypatch, rows):
    from crude_facebook import cli
    from crude_facebook.client import FacebookSession

    sess = FacebookSession("TOKEN", page_id="PAGE")
    sess._page = {"id": "PAGE", "access_token": "TOKEN"}

    def request(_method, _url, params=None, **_kw):
        page, following = cut(rows, int(params.get("after", 0)), 25)
        paging = {"cursors": {"after": str(following)}}
        return answer({"data": page, "paging": {**paging, "next": "url"} if following else paging})

    monkeypatch.setattr(sess.session, "request", request)
    return wire(monkeypatch, cli, sess)


def mautic(monkeypatch, rows):
    from crude_mautic import cli
    from crude_mautic.client import MauticSession, list_key

    sess = MauticSession("https://mautic.example.com", "user", "password")
    monkeypatch.setattr(sess.session, "request", lambda _method, url, params=None, **_kw: answer({
        "total": len(rows),
        list_key(url.rsplit("/", 1)[1]): cut(rows, params["start"], params["limit"])[0]}))
    return wire(monkeypatch, cli, sess)


def airwallex(monkeypatch, rows):
    from crude_airwallex import cli
    from crude_airwallex.client import AirwallexClient, AirwallexSession

    sess = AirwallexSession("acct", "id", "key", base="https://airwallex.example.com",
                            token={"token": "TOKEN", "expires_at": time.time() + 9999})

    def request(_method, url, params=None, **_kw):
        if url.endswith("/balances/history"):
            page, following = cut(rows, int(params["page"]), 100)
            return answer({"items": page, "page_after": following and str(following)})
        size = params["page_size"]
        page, following = cut(rows, params["page_num"] * size, size)
        return answer({"items": page, "has_more": following is not None})

    monkeypatch.setattr(sess.session, "request", request)
    return wire(monkeypatch, cli, AirwallexClient(sess))


def clover(monkeypatch, rows):
    from crude_clover import cli
    from crude_clover.client import CloverClient, CloverSession

    sess = CloverSession("TOKEN")
    sess._merchant_id = "MERCHANT"

    def request(_method, _url, params=None, **_kw):
        asked = dict(params)
        return answer({"elements": cut(rows, asked["offset"], asked["limit"])[0]})

    monkeypatch.setattr(sess.session, "request", request)
    return wire(monkeypatch, cli, CloverClient(sess), maker="_client")


def xero(monkeypatch, rows):
    from crude_xero import cli
    from crude_xero.client import XeroClient, XeroSession

    sess = XeroSession("acct", "id", {"access_token": "TOKEN", "expires_at": time.time() + 9999,
                                      "scope": "accounting.journals.read"}, tenant_id="TENANT")

    def request(_method, url, params=None, **_kw):
        asked = params or {}
        number = asked.get("page", 1)
        if url.endswith("/Files"):
            return answer({"TotalCount": len(rows), "Items": cut(
                rows, (number - 1) * asked["pagesize"], asked["pagesize"])[0]})
        if url.endswith("/Employees"):
            return answer({"Status": "OK", "Employees": cut(rows, (number - 1) * 100, 100)[0]})
        if url.endswith("/Journals"):
            numbered = [{**row, "JournalNumber": row["id"] + 1} for row in rows]
            return answer({"Journals": [
                row for row in numbered if row["JournalNumber"] > asked.get("offset", 0)][:100]})
        if "/api.xro/" in url:
            return answer({"Status": "OK", "Contacts": cut(rows, (number - 1) * 100, 100)[0]})
        size = asked.get("pageSize", 10)
        return answer({
            "pagination": {"page": number, "pageSize": size, "itemCount": len(rows),
                           "pageCount": -(-len(rows) // size)},
            "items": cut(rows, (number - 1) * size, size)[0]})

    monkeypatch.setattr(sess.session, "request", request)
    return wire(monkeypatch, cli, XeroClient(sess), maker="_client")


def business_profile(monkeypatch, rows):
    from crude_business_profile import cli
    from crude_business_profile.client import BusinessProfileSession

    sess = BusinessProfileSession({})
    sess.access_token, sess.expires_at = "TOKEN", time.time() + 9999

    def request(_method, _url, params=None, **_kw):
        page, following = cut(rows, int(params.get("pageToken", 0)), params["pageSize"])
        return answer({"reviews": page, "nextPageToken": following and str(following)})

    monkeypatch.setattr(sess.session, "request", request)
    monkeypatch.setattr(cli, "default_location", lambda: None)
    return wire(monkeypatch, cli, sess, maker="_session")


def sonas(monkeypatch, rows, fake=None):
    from crude_sonas import cli

    fake = (fake or FakeSonas()).install(monkeypatch)
    fake.collections["events"] = {"E1": {"status": 0}}
    for name in ("suppliers", "activities"):
        fake.collections[name] = {row["_id"]: row for row in rows}
    monkeypatch.setattr(cli, "find_config", lambda: "config.toml")
    monkeypatch.setattr(cli, "read_config", lambda _p: {
        "sonas": {"username": "a@example.com", "password_hash": "d" * 64}})
    return cli.app


# ---- the lists ----------------------------------------------------------------

# (the API, the verb, the records a plain call shows, a record's id field)
List = namedtuple("List", "api argv page key flag", defaults=("id", "--limit"))

LISTS = [
    List(atdw, "listing list", 20),
    List(atdw, "listing list --scope all", 20),
    List(skal, "member list", 20),
    List(skal, "member list --city Hobart", 20),
    List(skal, "event list", 20),
    List(skal, "benefit list", 50),
    List(rezdy, "product list", 20, "productCode"),
    List(rezdy, "customer list", 20),
    List(rezdy, "booking list", 20),
    List(rezdy, "booking cancellations", 100),
    List(rezdy, "category list", 100),
    List(rezdy, "category products 7", 100, "productCode"),
    List(rezdy, "resource list", 100),
    List(rezdy, "voucher list", 100),
    List(rezdy, "availability list --product P --from 2026-05-25 --to 2026-05-26", 100),
    List(deputy, "employee list", 50, "Id"),
    List(deputy, "roster list", 100, "Id"),
    List(deputy, "area list", 100, "Id"),
    List(deputy, "timesheet list", 100, "Id"),
    List(deputy, "leave list", 100, "Id"),
    List(deputy, "resource list Memo", 50, "Id"),
    List(deputy, "resource query Memo", 500, "Id", "--max"),
    List(wise, "transfer list", 25),
    List(wise, "recipient list", 25),
    List(wise, "activity list", 25),
    List(facebook, "post list", 25),
    List(mautic, "form list", 25),
    List(mautic, "contact list", 25),
    List(mautic, "segment list", 25),
    List(mautic, "campaign list", 25),
    List(mautic, "email list", 25),
    List(airwallex, "transaction list", 100),
    List(airwallex, "balance history", 100),
    List(airwallex, "beneficiary list", 100),
    List(airwallex, "transfer list", 100),
    List(airwallex, "conversion list", 100),
    List(airwallex, "pa payment-intent list", 100),
    List(airwallex, "pa refund list", 100),
    List(airwallex, "pa customer list", 100),
    List(airwallex, "pa payment-consent list", 100),
    List(airwallex, "pa payment-link list", 100),
    List(clover, "items list", 100),
    List(clover, "customers list", 100),
    List(clover, "resource list tax_rates", 100),
    List(xero, "contact list", 100),
    List(xero, "journal list", 100),
    List(xero, "file list", 100),
    List(xero, "pay-employee list", 100),
    List(xero, "asset list", 10),
    List(xero, "project list", 10),
    List(xero, "task list --project P", 10),
    List(xero, "time-entry list --project P", 10),
    List(xero, "project-user list", 10),
    List(xero, "feed-connection list", 10),
    List(xero, "statement list", 10),
    List(business_profile, "review list -l accounts/1/locations/2", 25),
    List(sonas, "supplier list", 50, "_id"),
    List(sonas, "activity list E1", 50, "_id"),
]


def _stamps(newer):
    """Every site's own names for when a record was made and last changed."""
    iso = "2026-11-01T00:00:00Z" if newer else "2026-01-01T00:00:00Z"
    ms = 1_793_491_200_000 if newer else 1_767_225_600_000
    return {
        **dict.fromkeys(["updatedOn", "Created", "Modified", "created", "created_time",
                         "createTime", "updateTime", "dateAdded", "dateModified", "dateCreated",
                         "dateUpdated", "issueDate", "created_at", "updated_at", "createdAt",
                         "settledAt", "posted_at", "createdOn", "UpdatedDateUTC",
                         "CreatedDateUTC", "CreatedDateUtc", "UpdatedDateUtc"], iso),
        **dict.fromkeys(["createdTime", "modifiedTime"], ms)}


@pytest.fixture(params=LISTS, ids=lambda case: f"{case.api.__name__} {case.argv}")
def listing(request, monkeypatch, tmp_path, capsys):
    """A list over ``n`` records: call it with flags for (the ids shown, stderr)."""
    case = request.param
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    def app_over(n, newer=None, kind=list):
        """The app over ``n`` records, ``newer`` the one stamped later than the others."""
        return case.api(monkeypatch, kind({case.key: i, **(_stamps(i == newer) if newer else {})}
                                          for i in range(n)))

    def run(n, *flags, newer=None, kind=list):
        app = app_over(n, newer, kind)
        app([*case.argv.split(), *flags, "--json"], standalone_mode=False)
        out, err = capsys.readouterr()
        return [record[case.key] for record in json.loads(out)], err

    return SimpleNamespace(case=case, run=run, app=app_over)


def test_a_plain_call_says_it_stopped(listing):
    page = listing.case.page
    shown, err = listing.run(2 * page + 10)
    assert len(shown) == page
    assert f"Stopped at {page}; there" in err and "--all" in err


def test_all_reaches_the_last_record(listing):
    n = 2 * listing.case.page + 10
    shown, err = listing.run(n, "--all")
    assert sorted(shown) == list(range(n))
    assert "Stopped" not in err


def test_a_named_limit_is_what_was_asked_for(listing):
    page = listing.case.page
    shown, err = listing.run(2 * page + 10, listing.case.flag, str(page))
    assert len(shown) == page
    assert "Stopped" not in err


def test_a_named_limit_may_be_more_than_the_server_answers_at_once(listing):
    if listing.case.argv == "activity list E1":
        pytest.skip("Sonas lists 1000 entries at most, and says so: tests/test_sonas_ddp.py")
    n = 2 * listing.case.page + 1100     # past every API's page here
    shown, err = listing.run(n, listing.case.flag, str(n - 5))
    assert len(set(shown)) == len(shown) == n - 5
    assert "Stopped" not in err


def test_a_limit_of_0_is_no_limit(listing):
    n = 2 * listing.case.page + 10
    shown, err = listing.run(n, listing.case.flag, "0")
    assert sorted(shown) == list(range(n))
    assert "Stopped" not in err


def test_a_limit_below_0_is_refused(listing):
    from typer.testing import CliRunner

    app = listing.app(5)
    result = CliRunner().invoke(app, [*listing.case.argv.split(), listing.case.flag, "-5", "--json"])
    assert result.exit_code != 0 and f"{listing.case.flag} takes a number" in result.output


def test_a_bound_does_not_hide_that_a_list_stopped(listing, monkeypatch):
    """WORLD_AS_OF drops newer records from a page after it was counted."""
    monkeypatch.setenv("WORLD_AS_OF", "2026-06-01T00:00:00Z")
    page = listing.case.page
    if "availability" in listing.case.argv:
        pytest.skip("a live seat count: the list refuses a bound")
    shown, err = listing.run(2 * page + 10, newer=page - 5)
    assert len(shown) <= page
    assert f"Stopped at {page}; there" in err


class Growing(list):
    """Records that take a new one at the front each time a page is read."""

    def __getitem__(self, at):
        page = list.__getitem__(self, at)
        if isinstance(at, slice) and len(self) < 5000:
            self.insert(0, {**self[-1], **{k: 9000 + len(self) for k in ("id", "Id", "_id", "productCode", "projectId") if k in self[-1]}})
        return page


class Stuck(list):
    """Records whose first page is all there is to be had, however far on one asks."""

    def __getitem__(self, at):
        self.reads = getattr(self, "reads", 0) + 1
        assert self.reads < 60, "the walk does not end"
        return list.__getitem__(self, slice(0, at.stop - at.start) if isinstance(at, slice) else at)


# The stand-ins of these four lists read their records at once, and not a page at a time.
page_by_page = pytest.mark.parametrize("listing", [
    case for case in LISTS
    if not case.argv.startswith(("supplier", "activity", "availability", "journal"))
], indirect=True, ids=lambda case: f"{case.api.__name__} {case.argv}")


@page_by_page
def test_a_record_that_comes_in_meanwhile_is_not_listed_twice(listing):
    n = 2 * listing.case.page + 10
    shown, _err = listing.run(n, "--all", kind=Growing)
    assert len(set(shown)) == len(shown) and set(range(n)) <= set(shown)


class Burst(list):
    """Records to which ``size`` new ones come in at once, at the front, after the second read."""

    def __getitem__(self, at):
        page = list.__getitem__(self, at)
        if isinstance(at, slice):
            self.reads = getattr(self, "reads", 0) + 1
            if self.reads == 2:
                keys = [k for k in ("id", "Id", "_id", "ContactID", "productCode", "projectId") if k in self[-1]]
                self[0:0] = [{**self[-1], **dict.fromkeys(keys, 9000 + i)} for i in range(len(self) // 4)]
        return page


@page_by_page
def test_a_page_of_new_records_at_once_does_not_end_the_walk(listing):
    n = 2400 if listing.case.api is deputy else 450
    shown, err = listing.run(n, "--all", kind=Burst)
    assert set(range(n)) <= set(shown) and len(set(shown)) == len(shown) and not err


def test_all_wins_over_a_limit(listing):
    n = 2 * listing.case.page + 10
    shown, _err = listing.run(n, "--all", listing.case.flag, "3")
    assert sorted(shown) == list(range(n))


@page_by_page
def test_a_server_that_gives_one_page_for_ever_does_not_hold_the_walk(listing):
    shown, _err = listing.run(1500, "--all", kind=Stuck)
    assert 0 < len(shown) < 1500


def test_a_list_shorter_than_a_page_is_whole(listing):
    n = listing.case.page - 1
    shown, err = listing.run(n)
    assert len(shown) == n
    assert "Stopped" not in err


# ---- the walk behind --all ----------------------------------------------------


def _counted(answer_page, most=20):
    """A page reader that fails the test, rather than hang it, if asked without end."""
    asked = []

    def fetch(count, offset):
        asked.append((count, offset))
        assert len(asked) <= most, "the walk does not end"
        return answer_page(count, offset)

    return fetch, asked


def test_a_walk_ends_on_an_endpoint_that_ignores_the_offset():
    from crude_common.paging import walk

    first_page = [{"id": i} for i in range(5)]
    fetch, asked = _counted(lambda _count, _offset: first_page)
    assert walk(fetch, 5) == first_page
    assert asked == [(5, 0), (5, 5), (5, 0)]        # the page before, to see that it is the same


def test_a_walk_ends_on_a_server_that_repeats_its_last_page():
    from crude_common.paging import walk

    rows = [{"id": i} for i in range(12)]
    fetch, asked = _counted(lambda count, offset: rows[min(offset, 10):][:count])
    assert walk(fetch, 5) == rows and len(asked) < 9


def test_a_walk_goes_on_when_a_page_of_new_records_comes_in():
    from crude_common.paging import walk

    rows = [{"id": i} for i in range(12)]

    def fetch(count, offset):
        page = rows[offset:offset + count]
        if offset == 0 and len(rows) == 12:
            rows[0:0] = [{"id": 100 + i} for i in range(10)]
        return page

    assert {r["id"] for r in walk(fetch, 5)} >= set(range(12))


def test_a_walk_goes_on_however_often_new_records_come_in(capsys):
    from crude_common.paging import IDLE_PAGES, walk

    rows, asked = [{"id": i} for i in range(5 * 3 * IDLE_PAGES)], []

    def fetch(count, offset):
        asked.append(offset)
        assert len(asked) < 999, "the walk does not end"
        if len(asked) % 3 == 0 and len(asked) < 6 * IDLE_PAGES:
            rows[0:0] = [{"id": f"new {len(asked)} {i}"} for i in range(count)]
        return rows[offset:offset + count]

    assert set(range(5 * 3 * IDLE_PAGES)) <= {r["id"] for r in walk(fetch, 5)}
    assert capsys.readouterr().err == ""


def test_a_walk_of_named_pages_ends_on_a_server_that_repeats_its_last_page(capsys):
    from crude_common.paging import each_page

    asked = []

    def fetch(mark):
        asked.append(mark)
        assert len(asked) < 9, "the walk does not end"
        return [{"id": min(mark or 0, 2)}], (mark or 0) + 1

    assert [r["id"] for r in each_page(fetch)] == [0, 1, 2]
    assert capsys.readouterr().err == ""


def test_a_walk_that_gets_nowhere_gives_up_and_says_so(capsys):
    from crude_common.paging import IDLE_PAGES, each_page, walk

    def named(mark):
        asked.append(mark)
        assert len(asked) < 99, "the walk does not end"
        return [], len(asked)

    asked = []
    assert list(each_page(named)) == [] and len(asked) == IDLE_PAGES
    assert f"Stopped after {IDLE_PAGES} pages with nothing new" in capsys.readouterr().err

    # A server whose pages are never the same twice and never new.
    fetch, asked = _counted(lambda count, _offset: [{"id": len(asked) % 3 + i} for i in range(count)],
                            most=3 * IDLE_PAGES)
    assert len(walk(fetch, 5)) == 7
    assert "nothing new" in capsys.readouterr().err


def test_a_record_that_changes_while_it_is_read_is_the_same_record():
    from crude_common.paging import walk

    pages = {0: [{"Id": 1, "n": 1}, {"Id": 2, "n": 1}], 2: [{"Id": 2, "n": 2}, {"Id": 3, "n": 2}]}
    assert [r["Id"] for r in walk(lambda _c, o: pages.get(o, []), 2, id_key="Id")] == [1, 2, 3]


def test_a_walk_takes_a_short_page_for_the_last_only_when_told_to():
    from crude_common.paging import walk

    rows = [{"id": i} for i in range(7)]
    capped, asked = _counted(lambda count, offset: rows[offset:offset + min(count, 3)])
    assert walk(capped, 5) == rows
    assert asked == [(5, 0), (5, 3), (5, 6), (5, 7)]

    exact, asked = _counted(lambda count, offset: rows[offset:offset + count])
    assert walk(exact, 5, short_page_ends=True) == rows
    assert asked == [(5, 0), (5, 5)]


def test_a_walk_asks_first_for_no_more_than_its_limit_and_then_for_whole_pages():
    from crude_common.paging import walk

    rows = [{"id": i} for i in range(20)]
    fetch, asked = _counted(lambda count, offset: rows[offset:offset + count])
    assert walk(fetch, 5, offset=2, limit=3) == rows[2:5]
    assert walk(fetch, 5, offset=2, limit=7) == rows[2:9]
    assert asked == [(3, 2), (5, 2), (5, 7)]


def test_a_walk_of_named_pages_ends_where_it_would_go_round():
    from crude_common.paging import each_page

    def walked(pages, **options):
        asked = []

        def fetch(mark):
            asked.append(mark)
            assert len(asked) < 9, "the walk does not end"
            return pages[mark]

        return list(each_page(fetch, **options))

    ring = {None: ([1, 2], "a"), "a": ([], "b"), "b": ([2, 3], "c"), "c": ([], "b")}
    assert walked(ring) == [1, 2, 3]
    assert walked(ring, limit=1) == [1]
    assert walked({None: ([1], "a"), "a": ([1], "b"), "b": ([1], "a")}) == [1]
    assert walked({None: ([], "a"), "a": ([], "a")}) == []


class Gap(list):
    """Records whose second page comes back empty, with a third one named after it."""

    def __getitem__(self, at):
        page = list.__getitem__(self, at)
        return [] if isinstance(at, slice) and at.start == len(page) else page


@pytest.mark.parametrize("api, argv, page", [
    (facebook, "post list", 25), (business_profile, "review list -l accounts/1/locations/2", 50),
], ids=("facebook", "business"))
def test_an_empty_page_is_not_the_last_where_another_is_named(monkeypatch, capsys, api, argv, page):
    app = api(monkeypatch, Gap({"id": i} for i in range(4 * page)))
    shown = [record["id"] for record in _json(capsys, app, *argv.split(), "--all")]
    assert shown == [*range(page), *range(2 * page, 4 * page)]


# ---- what is asked of the server ------------------------------------------------


@pytest.fixture
def a_config(monkeypatch, tmp_path):
    """A config for the commands that read a typed date in its timezone."""
    path = tmp_path / "config" / "crude" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text('timezone = "Australia/Brisbane"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
def asked(monkeypatch, tmp_path, capsys):
    """Run a command line over an API: (what it was asked, as text; the records shown)."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    real = monkeypatch.setattr

    def run(api, argv, rows):
        log = []

        def spying(target, name, value, **kw):
            if name in ("request", "post"):
                inner = value

                def value(*a, **k):
                    log.append(json.dumps([a, k], default=str))
                    return inner(*a, **k)
            real(target, name, value, **kw)

        patch = SimpleNamespace(setattr=spying, setenv=monkeypatch.setenv)
        api(patch, rows)([*argv.split(), "--json"], standalone_mode=False)
        return log, json.loads(capsys.readouterr().out)

    return run


@pytest.mark.parametrize("api, argv", [
    (atdw, "listing list"), (atdw, "listing list --scope all"),
    (skal, "member list"), (skal, "member list --city Hobart"), (skal, "benefit list"),
    (rezdy, "product list"), (rezdy, "customer list"), (rezdy, "booking list"),
    (rezdy, "category list"), (rezdy, "category products 7"), (rezdy, "resource list"),
    (rezdy, "voucher list"),
    (rezdy, "availability list --product P --from 2026-05-25 --to 2026-05-26"),
], ids=lambda v: getattr(v, "__name__", v))
def test_an_offset_is_where_the_list_starts(asked, api, argv):
    def rows():
        return [{"id": i, "productCode": f"P{i}"} for i in range(30)]

    for flags, first, count in (("--offset 7", 7, None), ("--offset 7 --limit 3", 7, 3),
                                ("--offset 7 --all", 0, 30), ("--offset 7 --limit 0", 7, 23)):
        _log, shown = asked(api, f"{argv} {flags}", rows())
        assert shown[0]["id"] == first and (count is None or len(shown) == count), flags


@pytest.mark.parametrize("api, argv, sent", [
    (atdw, "listing list --type tour --city Hobart", ['"listingType": "tour"', '"Hobart"']),
    (skal, "event list", ['"date_begin DESC, id DESC"']),
    (skal, "member list --email a@b.c", ['["work_email", "=", "a@b.c"]']),
    (rezdy, "customer list --search ann", ['"search": "ann"']),
    (rezdy, "voucher list --search V1", ['"search": "V1"']),
    (rezdy, "availability list --product P --from 2026-05-25 --to 2026-05-26 --min-availability 2",
     ['"minAvailability": 2']),
    (deputy, "roster list --from 2026-05-01 --area 3 --employee 4",
     ['"OperationalUnit"', '"Employee"', '"2026-05-01', '"sort": {"Date": "asc"}']),
    (deputy, "resource query Memo --start 7", ['"start": 7']),
    (deputy, "resource query Memo --start 7 --all", ['"start": 0', '"sort": {"Id": "asc"}']),
    (deputy, "resource list Memo --start 7 --all", ['"start": 0', '"sort": {"Id": "asc"}']),
    (deputy, "resource query Memo --sort Title:desc --all", ['"sort": {"Title": "desc"}']),
    (mautic, "contact list --search a@b.c", ['"search": "a@b.c"', '"orderBy": "date_added"']),
    (mautic, "contact list --limit 50", ['"orderBy": "date_added"']),
    (mautic, "contact list --limit 250", ['"orderBy": "id"']),
    (mautic, "contact list --all", ['"orderBy": "id"']),
    (facebook, "post list --scheduled", ["/scheduled_posts"]),
    (xero, "contact list --where Name==1 --order Name", ['"where": "Name==1"', '"order": "Name"']),
    (clover, "items list --filter name=Coffee", ['["filter", "name=Coffee"]']),
    (clover, "resource list tax_rates --filter name=GST", ['["filter", "name=GST"]']),
], ids=lambda v: getattr(v, "__name__", v) if not isinstance(v, list) else "")
def test_filters_and_orders_reach_the_server(asked, api, argv, sent):
    log, _shown = asked(api, argv, [{"id": 1, "Id": 1, "productCode": "P"}])
    escaped = [text.replace('\\"', '"') for text in log]
    assert any(all(part in text for part in sent) for text in escaped), escaped


def test_reviews_can_be_kept_to_those_without_a_reply(asked):
    rows = [{"id": i, **({"reviewReply": {"comment": "Thanks"}} if i % 2 else {})} for i in range(6)]
    _log, shown = asked(business_profile, "review list -l accounts/1/locations/2 --unreplied", rows)
    assert [r["id"] for r in shown] == [0, 2, 4]


def test_every_roster_is_read_by_id_and_shown_by_date(asked):
    rows = [{"Id": i, "Date": f"2026-05-{28 - i % 28:02d}"} for i in range(60)]
    log, shown = asked(deputy, "roster list --all", rows)
    assert '"sort": {"Id": "asc"}' in log[0]
    assert [(r["Date"], r["Id"]) for r in shown] == sorted((r["Date"], r["Id"]) for r in rows)


def test_every_skal_club_is_listed(asked):
    _log, shown = asked(skal, "club list", [{"id": i} for i in range(130)])
    assert len(shown) == 130


@pytest.mark.parametrize("api, argv, sent", [
    (atdw, "listing list --city Hobart", ['"Hobart"']),
    (skal, "member list --city Hobart", ['"Hobart"']),
    (rezdy, "customer list --search ann", ['"search": "ann"']),
    (deputy, "roster list --area 3", ['"OperationalUnit"']),
    (wise, "transfer list --status cancelled", ['"status": "cancelled"']),
    (wise, "recipient list --currency AUD", ['"currency": "AUD"']),
    (wise, "activity list --status COMPLETED", ['"status": "COMPLETED"']),
    (facebook, "post list", ['"fields"']),
    (mautic, "contact list --search a@b.c", ['"search": "a@b.c"', '"orderBy": "id"']),
    (airwallex, "transaction list --currency AUD", ['"currency": "AUD"']),
    (airwallex, "conversion list", ["x-api-version"]),
    (airwallex, "balance history --currency AUD", ['"currency": "AUD"']),
    (airwallex, "balance history --currency AUD --from 2026-05-01", ['"currency": "AUD"', '"from_post_at"']),
    (clover, "items list --filter name=Coffee --expand categories",
     ['["filter", "name=Coffee"]', '["expand", "categories"]']),
    (xero, "contact list --where Name==1 --order Name", ['"where": "Name==1"', '"order": "Name"']),
    (xero, "asset list --status DRAFT", ['"status": "DRAFT"']),
    (business_profile, "review list -l accounts/1/locations/2", ['"orderBy"']),
], ids=lambda v: getattr(v, "__name__", v) if not isinstance(v, list) else "")
def test_filters_are_sent_with_every_page(asked, a_config, api, argv, sent):
    rows = [{"id": i, "Id": i, "productCode": f"P{i}", "firstName": "Ann", "Date": "2026-05-01"}
            for i in range(1200)]
    log, _shown = asked(api, f"{argv} --all", rows)
    assert len(log) > 2
    for text in log:
        assert all(part in text.replace('\\"', '"') for part in sent), text


def test_a_journal_offset_is_where_the_journals_start(asked):
    log, shown = asked(xero, "journal list --offset 50 --all", [{"id": i} for i in range(230)])
    assert '"offset": 50' in log[0] and [r["id"] for r in shown] == list(range(50, 230))


def test_contacts_under_a_cutoff_are_read_by_id(asked, monkeypatch):
    monkeypatch.setenv("WORLD_AS_OF", "2026-06-01T00:00:00Z")
    log, _shown = asked(mautic, "contact list", [{"id": i, "dateAdded": "2026-01-01 00:00:00"} for i in range(150)])
    assert len(log) == 2 and all('"orderBy": "id"' in text for text in log)


# ---- what the lists did apart from the common rules -----------------------------


def _json(capsys, app, *argv):
    app([*argv, "--json"], standalone_mode=False)
    return json.loads(capsys.readouterr().out)


def test_atdw_asks_for_a_limit_at_once_and_for_all_in_an_order_without_ties(monkeypatch, capsys):
    from crude_atdw import cli
    from crude_atdw.client import ATDWClient

    rows, asked = [{"id": i} for i in range(150)], []
    client = ATDWClient("TOKEN")

    def request(_method, _url, json=None, **_kw):
        asked.append((json["filter"]["limit"], json["filter"]["order"]))
        return answer(cut(rows, json["filter"]["skip"], json["filter"]["limit"])[0])

    monkeypatch.setattr(client.session, "request", request)
    app = wire(monkeypatch, cli, client)
    every = ("listing", "list", "--scope", "all")
    assert len(_json(capsys, app, *every)) == 20 and asked == [(20, "slug ASC")]
    asked.clear()
    assert len(_json(capsys, app, *every, "--limit", "120")) == 120
    assert asked == [(120, ["slug ASC", "id ASC"])]
    assert len(_json(capsys, app, *every, "--all")) == 150
    assert len(_json(capsys, app, *every, "--offset", "20")) == 20
    assert {str(order) for _limit, order in asked} == {"['slug ASC', 'id ASC']"}


def test_a_bounded_read_of_several_pages_gives_one_notice(monkeypatch, capsys):
    monkeypatch.setenv("WORLD_AS_OF", "2026-06-01T00:00:00Z")
    app = skal(monkeypatch, [{"id": i, "create_date": "2026-01-01 00:00:00",
                              "write_date": "2026-11-01 00:00:00"} for i in range(250)])
    app(["member", "list", "--all", "--json"], standalone_mode=False)
    notices = [line for line in capsys.readouterr().err.splitlines() if "WORLD_AS_OF" in line]
    assert len(notices) == 1 and "250 mutated" in notices[0]


def test_mautic_goes_by_its_own_total_and_not_by_a_short_page(monkeypatch, capsys):
    from crude_mautic.client import MauticSession

    app, rows = mautic(monkeypatch, []), [{"id": i} for i in range(230)]
    sess = MauticSession("https://mautic.example.com", "user", "password")
    monkeypatch.setattr(sess.session, "request", lambda _method, _url, params=None, **_kw: answer(
        {"total": 230, "forms": cut(rows, params["start"], 30)[0]}))
    monkeypatch.setattr("crude_mautic.cli._make_client", lambda *_a: sess)
    assert len(_json(capsys, app, "form", "list", "--all")) == 230


@pytest.mark.parametrize("argv, noted", [
    ("payments list", True), ("payments list --all", True), ("payments list --limit 50", True),
    ("payments list --limit 30", False),                       # as many as were asked for
    ("refunds list --all", True), ("resource list authorizations", True),
    ("resource list employees/E1/payments", True),
    ("payments list --filter result=SUCCESS", True),
    ("payments list --filter createdTime>=80_days_ago", False),
    ("payments list --filter createdTime>=100_days_ago", True),
    ("payments list --filter createdTime<=100_days_ago", True),
    ("payments list --filter createdTime>=1000 --filter createdTime<=2000", False),
    ("resource list orders --all", True), ("items list --all", False), ("credits list", False),
])
def test_clover_says_that_payments_may_go_back_further(monkeypatch, capsys, argv, noted):
    now = int(time.time() * 1000)
    app = clover(monkeypatch, [{"id": i, "createdTime": now} for i in range(30)])
    app(re.sub(r"(\d+)_days_ago", lambda m: str(now - int(m[1]) * 86_400_000), argv).split(),
        standalone_mode=False)
    err = capsys.readouterr().err
    assert ("90 days of" in err) is noted
    assert "Stopped" not in err


def test_a_full_page_of_payments_says_only_that_it_stopped(monkeypatch, capsys):
    app = clover(monkeypatch, [{"id": i} for i in range(130)])
    app(["payments", "list"], standalone_mode=False)
    err = capsys.readouterr().err
    assert "Stopped at 100" in err and "90 days" not in err


def test_wise_recipients_end_though_the_last_page_leads_back_to_the_first(monkeypatch):
    from crude_wise.client import WiseSession

    sess, asked = WiseSession("TOKEN", profile_id=11), []

    def request(_method, _url, params=None, **_kw):
        asked.append(params.get("seekPosition"))
        assert len(asked) < 9, "the walk does not end"
        page, following = cut([{"id": i} for i in range(30)], params.get("seekPosition", 0), 20)
        return answer({"content": page, "seekPositionForNext": following or 0})

    monkeypatch.setattr(sess.session, "request", request)
    assert len(list(sess.iter_recipients())) == 30


@pytest.mark.parametrize("walk, sent, records, named", [
    ("iter_activities", "nextCursor", "activities", "cursor"),
    ("iter_recipients", "seekPosition", "content", "seekPositionForNext"),
])
def test_wise_lists_end_on_an_empty_page_that_names_another(monkeypatch, walk, sent, records, named):
    from crude_wise.client import WiseSession

    sess, asked = WiseSession("TOKEN", profile_id=11), []

    def request(_method, _url, params=None, **_kw):
        start = int(params.get(sent, 0))
        asked.append(start)
        assert len(asked) < 9, "the walk does not end"
        return answer({records: [{"id": i} for i in range(12)][start:start + params["size"]],
                       named: str(start + params["size"])})

    monkeypatch.setattr(sess.session, "request", request)
    assert len(list(getattr(sess, walk)())) == 12 and len(asked) == 2


def test_clover_says_where_its_ceiling_cut_a_list(monkeypatch, capsys):
    from crude_clover import client

    monkeypatch.setattr(client, "OFFSET_CAP", 300)
    app = clover(monkeypatch, [{"id": i} for i in range(350)])
    app(["items", "list", "--all", "--json"], standalone_mode=False)
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 300 and "stopped at 300 rows" in err


def _wise_statement(monkeypatch, rows):
    from crude_wise import cli
    from crude_wise.client import WiseSession

    sess = WiseSession("TOKEN", profile_id=11)
    monkeypatch.setattr(sess.session, "request", lambda _method, url, params=None, **_kw: answer(
        {"transactions": rows} if "statement" in url
        else [{"id": 1, "currency": "AUD", "type": "STANDARD"}]))
    return wire(monkeypatch, cli, sess)


def _mautic_submissions(monkeypatch, rows):
    from crude_mautic import cli
    from crude_mautic.client import MauticSession

    sess = MauticSession("https://mautic.example.com", "user", "password")
    monkeypatch.setattr(sess.session, "request", lambda _method, url, params=None, **_kw: answer(
        {"form": {"id": 1}} if url.endswith("/forms/1") else {"total": len(rows), "submissions": rows}))
    return wire(monkeypatch, cli, sess)


def _xero_folders(monkeypatch, rows):
    from crude_xero import cli
    from crude_xero.client import XeroClient, XeroSession

    sess = XeroSession("acct", "id", {"access_token": "T", "expires_at": time.time() + 9999},
                       tenant_id="TENANT")
    monkeypatch.setattr(sess.session, "request", lambda *_a, **_kw: answer(rows))
    return wire(monkeypatch, cli, XeroClient(sess), maker="_client")


@pytest.mark.parametrize("api, argv", [
    (_wise_statement, "transaction list --currency AUD --from 2026-09-01"),
    (_mautic_submissions, "form submissions 1"), (_xero_folders, "folder list"),
], ids=("wise", "mautic", "xero"))
def test_a_limit_means_the_same_on_a_list_that_comes_whole(monkeypatch, capsys, a_config, api, argv):
    app = api(monkeypatch, [{"id": i, "date": "2026-10-01T00:00:00Z", "dateSubmitted": "2026-10-01"}
                            for i in range(10)])
    for limit, count in (("3", 3), ("0", 10), ("50", 10)):
        assert len(_json(capsys, app, *argv.split(), "--limit", limit)) == count
    try:
        app([*argv.split(), "--limit", "-3"], standalone_mode=False)
        said = capsys.readouterr().err
    except typer.BadParameter as refusal:
        said = str(refusal)
    assert "takes a number of records" in said


def test_xero_lists_every_file_of_an_object(monkeypatch, capsys):
    from crude_xero import cli
    from crude_xero.client import XeroClient, XeroSession

    rows = [{"FileId": str(i)} for i in range(130)]
    sess = XeroSession("acct", "id", {"access_token": "T", "expires_at": time.time() + 9999},
                       tenant_id="TENANT")
    monkeypatch.setattr(sess.session, "request", lambda _method, _url, params=None, **_kw: answer(
        cut(rows, (params["page"] - 1) * params["pagesize"], params["pagesize"])[0]))
    app = wire(monkeypatch, cli, XeroClient(sess), maker="_client")
    assert len(_json(capsys, app, "association", "object", "OBJECT")) == 130


def test_xero_says_it_stopped_after_a_page_of_the_size_asked_for(monkeypatch, capsys):
    app = xero(monkeypatch, [{"projectId": i} for i in range(250)])
    app(["project", "list", "--page-size", "100"], standalone_mode=False)
    out, err = capsys.readouterr()
    assert "100 project(s) found." in out and "Stopped at 100; there are more" in err


def test_wise_transfers_are_read_no_further_than_they_are_taken(monkeypatch):
    from crude_wise.client import WiseSession

    sess, asked = WiseSession("TOKEN", profile_id=11), []

    def request(_method, _url, params=None, **_kw):
        asked.append(params["offset"])
        return answer(cut([{"id": i} for i in range(300)], params["offset"], params["limit"])[0])

    monkeypatch.setattr(sess.session, "request", request)
    assert next(sess.iter_transfers())["id"] == 0
    assert asked == [0]


def test_deputy_all_ends_when_the_server_ignores_start(monkeypatch, capsys):
    from crude_deputy.client import DeputyClient

    app = deputy(monkeypatch, [])
    client = DeputyClient("TOKEN", "install", "au")
    first_page = [{"Id": i} for i in range(500)]
    fetch, asked = _counted(lambda _count, _offset: first_page)
    monkeypatch.setattr(client.session, "request", lambda _method, _url, json=None, **_kw: answer(
        fetch(json["max"], json["start"])))
    monkeypatch.setattr("crude_deputy.cli._make_client", lambda _c: client)
    assert _json(capsys, app, "employee", "list", "--all") == first_page
    assert len(asked) == 3


def _shuffling_deputy(monkeypatch, rows):
    """Deputy over ``rows``, putting those that tie in an order in another one each time."""
    from crude_deputy.client import DeputyClient

    client, asked, chance = DeputyClient("TOKEN", "install", "au"), [], random.Random(5)

    def request(_method, _url, json=None, **_kw):
        asked.append(json.get("sort"))
        got = chance.sample(rows, len(rows))
        for field, direction in reversed(list((json.get("sort") or {}).items())):
            got.sort(key=lambda r: r.get(field, 0), reverse=direction == "desc")
        return answer(got[json["start"]:][:json["max"]])

    monkeypatch.setattr(client.session, "request", request)
    app = deputy(monkeypatch, [])
    monkeypatch.setattr("crude_deputy.cli._make_client", lambda _c: client)
    return app, asked


@pytest.mark.parametrize("argv, first, count", [
    ("roster list --all", 0, 1500), ("resource query Roster --sort Date:asc --all", 0, 1500),
    ("employee list --limit 1200", 0, 1200), ("resource list Memo --limit 700 --start 100", 100, 700),
])
def test_deputy_records_that_tie_are_not_lost_between_pages(monkeypatch, capsys, argv, first, count):
    app, _asked = _shuffling_deputy(monkeypatch, [
        {"Id": i, "Date": f"2026-05-{1 + i // 200:02d}"} for i in range(1500)])
    assert [r["Id"] for r in _json(capsys, app, *argv.split())] == list(range(first, first + count))


@pytest.mark.parametrize("a_day, noted", [(200, True), (250, False)])
def test_a_deputy_limit_in_an_order_with_ties_says_where_some_may_be_missing(
        monkeypatch, capsys, a_day, noted):
    """Deputy's page is 500, so 200 a day lie across its edge and 250 a day do not. The
    list is not read whole to put it in order: a log can be very long."""
    app, asked = _shuffling_deputy(monkeypatch, [
        {"Id": i, "Date": f"2026-05-{1 + i // a_day:02d}"} for i in range(5000)])
    for argv in ("roster list --limit 1000", "resource query Roster --sort Date:asc --max 1000"):
        asked.clear()
        app([*argv.split(), "--json"], standalone_mode=False)
        out, err = capsys.readouterr()
        dates = [r["Date"] for r in json.loads(out)]
        assert len(dates) == 1000 and dates == sorted(dates) and len(asked) <= 3
        assert ("same Date lie across two pages" in err) is noted


def test_deputy_puts_a_list_of_one_page_in_order_itself(monkeypatch, capsys):
    app, asked = _shuffling_deputy(monkeypatch, [{"Id": i, "Date": "2026-05-01"} for i in range(1500)])
    assert len(_json(capsys, app, "roster", "list")) == 100
    assert len(_json(capsys, app, "roster", "list", "--limit", "500")) == 500
    assert len(_json(capsys, app, "employee", "list")) == 50
    assert asked == [{"Date": "asc"}, {"Date": "asc"}, None]


def test_deputy_records_are_put_in_order_here_as_deputy_would(monkeypatch, capsys):
    names = ["bob", None, "Ann", "cat", "ann"]
    app, asked = _shuffling_deputy(monkeypatch, [{"Id": i, "Name": n} for i, n in enumerate(names)])
    query = ("resource", "query", "Memo", "--all", "--sort")
    assert [r["Id"] for r in _json(capsys, app, *query, "Name:asc")] == [1, 2, 4, 0, 3]
    assert [r["Id"] for r in _json(capsys, app, *query, "Name:desc")] == [3, 0, 2, 4, 1]
    asked.clear()
    assert len(_json(capsys, app, *query, "Nmae:asc")) == 5
    assert asked == [{"Id": "asc"}, {"Nmae": "asc"}]       # for Deputy to sort by, or to refuse


def test_deputy_limit_reaches_past_deputys_page_of_500(monkeypatch, capsys):
    app = deputy(monkeypatch, [{"Id": i} for i in range(1200)])
    assert len(_json(capsys, app, "employee", "list", "--limit", "800")) == 800


def test_mautic_finds_a_form_by_an_alias_past_the_first_page(monkeypatch, capsys):
    app = mautic(monkeypatch, [{"id": i, "alias": f"form_{i}"} for i in range(250)])
    assert _json(capsys, app, "form", "get", "form_249")["id"] == 249


def test_xero_page_fetches_one_page_and_all_wins_over_it(monkeypatch, capsys):
    app = xero(monkeypatch, [{"projectId": i} for i in range(35)])
    ids = [r["projectId"] for r in _json(capsys, app, "project", "list", "--page", "2")]
    assert ids == list(range(10, 20))
    assert len(_json(capsys, app, "project", "list", "--page", "2", "--all")) == 35
    assert len(_json(capsys, app, "project", "list", "--limit", "15")) == 15


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    """120 suppliers; the last, past the server's first page of ids, is the only florist."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    fake = FakeSonas()
    app = sonas(monkeypatch, [
        {"_id": f"S{i:03d}", "contactData": {"companyName": "florist" if i == 119 else "caterer"}}
        for i in range(120)], fake)
    return SimpleNamespace(app=app, fake=fake)


def test_sonas_search_reads_past_the_first_100_rows(catalog, capsys):
    assert [r["_id"] for r in _json(capsys, catalog.app, "supplier", "list", "--search", "Florist")] == ["S119"]


def test_sonas_search_counts_every_match_and_shows_the_limit(catalog, capsys):
    catalog.app(["supplier", "list", "--search", "caterer", "--limit", "5"], standalone_mode=False)
    out = capsys.readouterr().out
    assert "5 supplier(s)." in out and "119 of 120 record(s) match 'caterer'." in out


def test_sonas_limit_reaches_past_the_servers_page_of_100(catalog, capsys):
    assert len(_json(capsys, catalog.app, "supplier", "list", "--limit", "110")) == 110


def test_sonas_list_goes_on_past_a_short_page_while_more_are_counted(catalog, capsys):
    catalog.fake.ID_CAP = 40
    assert len(_json(capsys, catalog.app, "supplier", "list", "--all")) == 120


def test_sonas_event_ids_are_an_error_when_the_server_ignores_skip(catalog):
    from crude_sonas.client import SonasClient

    fake = catalog.fake
    fake.collections["events"] = {f"E{i:03d}": {"status": 0} for i in range(250)}
    honest = fake.pub_tabular_getInfo

    def ignores_skip(table, selector, sort, _skip, *rest):
        assert len(fake.subs("tabular_getInfo")) < 20, "the walk does not end"
        return honest(table, selector, sort, 0, *rest)

    fake.pub_tabular_getInfo = ignores_skip
    with pytest.raises(RuntimeError, match="sent ones it had sent before"):
        SonasClient("a@example.com", "d" * 64).event_ids_matching({})
