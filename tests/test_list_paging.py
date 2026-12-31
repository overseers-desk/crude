"""No list verb passes a page off as every record.

Each list here runs over a fake of its API that holds more records than a plain
call shows. The plain call says on stderr that it stopped short, --all reaches
the last record, and a call that names --limit has what it asked for, so neither
of those says anything. The fakes page as their API does; where nothing documents
the server's own cap, the fake has one below the page the walk asks for. The two
Rezdy lists that do not page are in test_rezdy_paging.py. Every record is made up.
"""

import json
import time
from collections import namedtuple
from types import SimpleNamespace

import pytest

from rezdy_fake import FakeRezdy
from sonas_fake import FakeSonas

UNDOCUMENTED_CAP = 30


def answer(body):
    return SimpleNamespace(status_code=200, ok=True, headers={}, content=b"x", text="",
                           json=lambda: body, raise_for_status=lambda: None)


def cut(rows, start, size):
    """(the page of ``size`` rows from ``start``, where the next one starts or None)."""
    page = rows[start:start + size]
    following = start + len(page)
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

    def request(_method, _url, params=None, **_kw):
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

    sess = XeroSession("acct", "id", {"access_token": "TOKEN", "expires_at": time.time() + 9999},
                       tenant_id="TENANT")

    def request(_method, url, params=None, **_kw):
        asked = params or {}
        number = asked.get("page", 1)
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

    def app_over(n, newer=None):
        """The app over ``n`` records, ``newer`` the one stamped later than the others."""
        return case.api(monkeypatch, [{case.key: i, **(_stamps(i == newer) if newer else {})}
                                      for i in range(n)])

    def run(n, *flags, newer=None):
        app = app_over(n, newer)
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
    assert asked == [(5, 0), (5, 5)]


def test_a_walk_takes_a_short_page_for_the_last_only_when_told_to():
    from crude_common.paging import walk

    rows = [{"id": i} for i in range(7)]
    capped, asked = _counted(lambda count, offset: rows[offset:offset + min(count, 3)])
    assert walk(capped, 5) == rows
    assert asked == [(5, 0), (5, 3), (5, 6), (5, 7)]

    exact, asked = _counted(lambda count, offset: rows[offset:offset + count])
    assert walk(exact, 5, short_page_ends=True) == rows
    assert asked == [(5, 0), (5, 5)]


def test_a_walk_asks_for_no_more_than_its_limit():
    from crude_common.paging import walk

    rows = [{"id": i} for i in range(20)]
    fetch, asked = _counted(lambda count, offset: rows[offset:offset + count])
    assert walk(fetch, 5, offset=2, limit=7) == rows[2:9]
    assert asked == [(5, 2), (2, 7)]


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
    assert len(_json(capsys, app, *every, "--limit", "120")) == 120
    assert asked == [(120, "slug ASC")]
    asked.clear()
    assert len(_json(capsys, app, *every, "--all")) == 150
    assert {order for _limit, order in map(lambda a: (a[0], str(a[1])), asked)} == {
        "['slug ASC', 'id ASC']"}


def test_a_bounded_read_of_several_pages_gives_one_notice(monkeypatch, capsys):
    monkeypatch.setenv("WORLD_AS_OF", "2026-06-01T00:00:00Z")
    app = skal(monkeypatch, [{"id": i, "create_date": "2026-01-01 00:00:00",
                              "write_date": "2026-11-01 00:00:00"} for i in range(250)])
    app(["member", "list", "--all", "--json"], standalone_mode=False)
    notices = [line for line in capsys.readouterr().err.splitlines() if "WORLD_AS_OF" in line]
    assert len(notices) == 1 and "250 mutated" in notices[0]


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
    assert len(asked) == 2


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


# ---- Clover's incremental sync ------------------------------------------------


@pytest.fixture
def clover_orders(monkeypatch, tmp_path):
    """1000 orders, the last modified first, against an offset ceiling of 300."""
    from crude_clover import cli, orders
    from crude_clover.client import CloverClient, CloverSession

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(orders, "OFFSET_CAP", 300)
    held = [{"id": f"O{t}", "modifiedTime": t} for t in range(1000, 0, -1)]
    sess = CloverSession("TOKEN")
    sess._merchant_id = "MERCHANT"
    app = wire(monkeypatch, cli, CloverClient(sess), maker="_client")
    out = tmp_path / "orders.jsonl"

    def request(_method, _url, params=None, **_kw):
        asked = dict(params)
        rows = held
        for name, text in params:
            if name == "filter":
                field, sign, bound = text.partition(">=") if ">=" in text else text.partition("<=")
                rows = [r for r in rows if (r[field] >= int(bound) if sign == ">="
                                            else r[field] <= int(bound))]
        return answer({"elements": cut(rows, asked["offset"], asked["limit"])[0]})

    monkeypatch.setattr(sess.session, "request", request)

    def since(ms):
        app(["orders", "list", "--since", str(ms), "-o", str(out)], standalone_mode=False)
        mark = (tmp_path / "state" / "crude" / "clover_orders_since").read_text()
        return [json.loads(line)["id"] for line in out.read_text().splitlines()], mark

    return since


def test_clover_since_writes_every_order_before_the_mark_moves_past_it(clover_orders):
    ids, mark = clover_orders(1)
    assert sorted(ids) == sorted(f"O{t}" for t in range(1, 1001))
    assert mark == "1000"


def test_clover_since_below_the_ceiling_is_one_read(clover_orders):
    ids, mark = clover_orders(951)
    assert len(ids) == 50 and mark == "1000"
