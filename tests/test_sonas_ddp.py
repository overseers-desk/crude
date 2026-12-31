"""crude-sonas against an in-memory Sonas: what it sends, and what it makes of the answers.

The commands run through a CliRunner over a real SonasClient whose websocket is
the fake in sonas_fake.py, so nothing reaches the network.
"""

import json

import pytest
from typer.testing import CliRunner

from crude_common import config
from crude_sonas import cli
from crude_sonas.client import TABLES, UNCOUNTED
from sonas_fake import FakeSonas, rows_so_far

runner = CliRunner()

NOW_MS = 1_795_651_200_000  # 2026-11-26T00:00:00Z
DAY_MS = 86_400_000
CONFIG = {"timezone": "Australia/Brisbane",
          "sonas": {"username": "a@example.com", "password_hash": "d" * 64}}


@pytest.fixture
def sonas(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    config.set_account(None)
    for module in ("crude_sonas.cli", "crude_common.config"):
        monkeypatch.setattr(f"{module}.find_config", lambda: "config.toml")
        monkeypatch.setattr(f"{module}.read_config", lambda _path: CONFIG)
    return FakeSonas().install(monkeypatch)


def run(*args):
    result = runner.invoke(cli.app, list(args))
    assert result.exit_code == 0, result.output
    return result


def refused(*args):
    result = runner.invoke(cli.app, list(args))
    assert result.exit_code == 1, result.output
    return result.output


# ---- writes: the version Sonas asks for, and its rate limit -------------------


def test_a_connection_declares_the_served_version_before_it_logs_in(sonas):
    run("activity", "verify", "A1")
    assert sonas.methods() == ["setClientVersion", "login", "selectTenant", "eventVerifyActivity"]
    assert sonas.declared == "4.65.1"
    assert sonas.called == [("eventVerifyActivity", [{"activityId": "A1"}])]


def _no_index_page():
    raise OSError("no route to host")


def test_a_read_does_not_need_the_version(sonas, monkeypatch):
    monkeypatch.setattr("crude_sonas.client._index_page", _no_index_page)
    sonas.collections["events"] = {"E1": {"status": 0}}
    assert json.loads(run("activity", "list", "E1", "--json").output) == []


def test_a_refused_write_says_why_no_version_was_declared(sonas, monkeypatch):
    monkeypatch.setattr("crude_sonas.client._index_page", _no_index_page)
    out = refused("activity", "verify", "A1")
    assert "refused eventVerifyActivity as coming from an outdated client" in out
    assert "no route to host" in out
    assert sonas.called == []


def test_an_index_page_without_a_version_is_named_as_the_reason(sonas, monkeypatch):
    monkeypatch.setattr("crude_sonas.client._index_page", lambda: "<html>Just a moment...</html>")
    assert "the index page of app.sonas.events names no version" in refused("activity", "verify", "A1")


def test_a_rate_limited_write_waits_as_long_as_sonas_asks(sonas):
    sonas.rate = (3, 23.0)      # used up by connecting
    out = run("activity", "verify", "A1").output
    assert "Sonas asks for a pause: eventVerifyActivity goes again in 23 s." in out
    assert sonas.called == [("eventVerifyActivity", [{"activityId": "A1"}])]
    assert 23.0 < sonas.now < 26.0
    assert {"msg": "pong", "id": "HEARTBEAT"} in sonas.sent


def test_a_wait_beyond_all_patience_is_not_begun(sonas):
    sonas.rate = (3, 3600.0)
    assert "too-many-requests" in refused("activity", "verify", "A1")
    assert sonas.now < 5 and sonas.methods().count("eventVerifyActivity") == 1


def test_a_read_is_not_held_up_by_a_limit_on_the_declaration(sonas):
    sonas.collections["events"] = {"E1": {"status": 0}}
    honest = sonas.over_the_rate
    sonas.over_the_rate = lambda: 60.0 if sonas.methods()[-1] == "setClientVersion" else honest()
    run("activity", "list", "E1")
    assert sonas.now < 15 and sonas.methods().count("setClientVersion") == 1


@pytest.mark.parametrize("fate", ["silent", "dies"])
def test_a_write_with_no_answer_is_not_sent_again(sonas, fate):
    getattr(sonas, fate).add("eventVerifyActivity")      # it may have run
    refused("activity", "verify", "A1")
    assert sonas.methods().count("eventVerifyActivity") == 1


def test_a_write_stays_refused_when_the_rate_limit_does_not_lift(sonas):
    sonas.over_the_rate = lambda: 2.0 if "eventVerifyActivity" in sonas.methods() else None
    assert "too-many-requests" in refused("activity", "verify", "A1")
    assert sonas.called == []
    assert sonas.methods().count("eventVerifyActivity") == 6


def _cache_a_session():
    from crude_sonas.client import token_path

    token_path().parent.mkdir(parents=True, exist_ok=True)
    token_path().write_text("CACHED-TOKEN")


def _logins(sonas):
    return [m["params"][0] for m in sonas.sent if m.get("method") == "login"]


def test_a_rate_limit_while_connecting_does_not_cost_the_cached_session(sonas):
    # A password login in its place could cost a verification email (docs/sonas.md §3).
    _cache_a_session()
    sonas.rate = (1, 5.0)
    run("activity", "verify", "A1")
    assert len(sonas.called) == 1
    assert _logins(sonas) and all("resume" in login for login in _logins(sonas))


def test_a_rate_limit_that_does_not_lift_is_not_taken_for_a_stale_token(sonas):
    _cache_a_session()
    sonas.rate = (1, 1e9)
    assert "too-many-requests" in refused("activity", "verify", "A1")
    assert all("resume" in login for login in _logins(sonas))


def test_a_server_error_is_not_taken_for_a_stale_token(sonas):
    _cache_a_session()
    sonas.fails["login"] = (500, "Internal server error")
    assert "Internal server error" in refused("activity", "verify", "A1")
    assert ["resume" in login for login in _logins(sonas)] == [True]


def test_a_connection_lost_on_resuming_is_not_taken_for_a_stale_token(sonas):
    _cache_a_session()
    sonas.dies.add("login")
    assert "connection lost" in refused("activity", "verify", "A1")
    assert ["resume" in login for login in _logins(sonas)] == [True]


@pytest.mark.parametrize("said, advice", [
    ("We have sent you an email with a code. Enter it below.", "crude cannot send Sonas a code yet"),
    ("We have sent you an email with a link.", "Open the newest link"),
])
def test_a_login_to_be_verified_says_what_can_be_done(sonas, monkeypatch, said, advice):
    monkeypatch.setattr(sonas, "method_login", None, raising=False)
    sonas.on_method = lambda m, honest=sonas.on_method: (
        sonas.refuse(m, "verification-error", said) if m["method"] == "login" else honest(m))
    out = refused("activity", "verify", "A1")
    assert said in out and advice in out and len(_logins(sonas)) == 1


def test_a_refused_token_is_answered_with_a_password_login(sonas):
    _cache_a_session()
    sonas.token_ended = True
    run("activity", "verify", "A1")
    assert ["resume" in login for login in _logins(sonas)] == [True, False]


def test_set_source_takes_the_source_by_name(sonas):
    sonas.collections["categories"] = {
        "EXPO": {"name": "Wedding Expo", "tag": "enquiry_source"},
        "HEARD": {"name": "Wedding Expo", "tag": "heard_about_us"},
    }
    run("event", "set-source", "E1", "--source", "wedding expo")
    assert sonas.called == [("eventUpdateGeneralSection", [
        {"modifier": {"$set": {"enquiryData.sourceId": "EXPO"}}, "eventId": "E1"}])]


def test_set_source_keeps_to_the_sources_the_venue_still_offers(sonas):
    sonas.collections["categories"] = {
        "OLD": {"name": "Wedding Expo", "tag": "enquiry_source", "status": 3},
        "NEW": {"name": "Wedding Expo", "tag": "enquiry_source", "status": 1},
        "GONE": {"name": "Yellow Pages", "tag": "enquiry_source", "status": 3}}
    run("event", "set-source", "E1", "--source", "wedding expo")
    assert sonas.called[0][1][0]["modifier"] == {"$set": {"enquiryData.sourceId": "NEW"}}
    assert "no enquiry source named 'Yellow Pages'" in refused(
        "event", "set-source", "E1", "--source", "Yellow Pages")
    assert run("event", "leads", "--source", "Yellow Pages").output.startswith("0 lead(s)")


def test_set_source_changes_nothing_for_an_unknown_source(sonas):
    sonas.collections["categories"] = {"EXPO": {"name": "Wedding Expo", "tag": "enquiry_source"}}
    assert "no enquiry source named 'Expo'" in refused("event", "set-source", "E1", "--source", "Expo")
    assert sonas.called == []


# ---- activity list ------------------------------------------------------------


def test_activity_json_says_which_entries_are_verified(sonas):
    sonas.collections["events"] = {"E1": {"status": 0}}
    sonas.collections["activities"] = {
        "A1": {"text": "Enquiry received", "createdAt": {"$date": 1}},
        "A2": {"text": "Called", "createdAt": {"$date": 2},
               "verifiedById": "STAFF", "verifiedDate": {"$date": 3}},
    }
    entries = json.loads(run("activity", "list", "E1", "--json").output)
    assert [(e["_id"], e["verified"]) for e in entries] == [("A1", False), ("A2", True)]


def test_the_activity_log_stops_where_sonas_does_and_says_so(sonas):
    sonas.collections["events"] = {"E1": {"status": 0}}
    sonas.collections["activities"] = {
        f"A{i}": {"text": "x", "createdAt": {"$date": i}} for i in range(1500)}
    for asked in (["--all"], ["--limit", "1200"]):
        out = run("activity", "list", "E1", *asked).output
        assert "Stopped at the newest 1000" in out and "1000 activity(s)." in out
    assert sonas.subs("eventActivities") == [["E1", 1000]] * 2


# ---- event leads: every lead of a source, the enquiries among them ------------


def lead(source, enquired_ms, *, status=0, wedding_ms=None):
    doc = {"status": status,
           "enquiryData": {"sourceId": source, "date": {"$date": enquired_ms}}}
    if wedding_ms is not None:
        doc["date"] = {"$date": wedding_ms}
    return doc


@pytest.fixture
def leads(sonas):
    """250 leads of one source: enquiries with no date yet, bar two booked weddings.

    The two were enquired about a year ago, the others over the last 25 days.
    """
    sonas.collections["categories"] = {
        "EXPO": {"name": "Wedding Expo", "tag": "enquiry_source"},
        "HITCHED": {"name": "Hitched", "tag": "enquiry_source"},
    }
    events = {f"E{i:03d}": lead("EXPO", NOW_MS - (i % 25 + 1) * DAY_MS) for i in range(248)}
    for i in (248, 249):
        events[f"E{i}"] = lead("EXPO", NOW_MS - 365 * DAY_MS, status=1,
                               wedding_ms=NOW_MS + 90 * DAY_MS)
    events["OTHER"] = lead("HITCHED", NOW_MS - DAY_MS)
    sonas.collections["events"] = events
    return sonas


def test_leads_counts_the_enquiries_that_have_no_date(leads):
    assert run("event", "leads", "--source", "Wedding Expo").output.startswith("250 lead(s)")


def test_leads_counts_a_window_of_enquiry_dates(leads):
    out = run("event", "leads", "--source", "Wedding Expo",
              "--from", "2026-10-01", "--to", "2026-11-30").output
    assert out.startswith("248 lead(s)")


def test_leads_keeps_to_the_statuses_asked_for(leads):
    out = run("event", "leads", "--source", "Wedding Expo", "--status", "Confirmed").output
    assert out.startswith("2 lead(s)")


@pytest.mark.parametrize("page", [100, 40])
@pytest.mark.parametrize("uncounted", [
    rows_so_far,
    lambda sent, _found: sent,
    lambda sent, _found: sent + 1,
    lambda _sent, found: found,
    lambda _sent, _found: None,
], ids=["and one", "rows so far", "one more always", "the rows there are", "no count"])
def test_leads_are_all_counted_whatever_the_server_pages_and_counts(leads, uncounted, page):
    leads.uncounted, leads.ID_CAP = uncounted, page
    assert run("event", "leads", "--source", "Wedding Expo").output.startswith("250 lead(s)")


def test_leads_that_cannot_all_be_read_are_not_given_as_a_count(leads):
    honest = leads.pub_tabular_getInfo
    leads.pub_tabular_getInfo = lambda table, selector, sort, _skip, *rest: honest(
        table, selector, sort, 0, *rest)
    out = refused("event", "leads", "--source", "Wedding Expo")
    assert "Sonas sent ones it had sent before" in out and "lead(s)" not in out


def test_leads_lists_every_lead_past_the_first_page(leads):
    payload = json.loads(run("event", "leads", "--source", "Wedding Expo", "--json").output)
    assert payload["count"] == 250
    assert len({row["event_id"] for row in payload["leads"]}) == 250
    # A page of events at a time: one by one they took over ten minutes.
    assert leads.subs("eventBasicInfo") == [] and leads.now < 60


def test_a_lead_the_pages_left_out_is_read_on_its_own(leads):
    leads.collections["events"]["E001"]["customers"] = [
        {"main": True, "firstname": "Ann", "lastname": "Lee"}]
    whole = leads.pub_eventsComposite
    leads.pub_eventsComposite = lambda table, ids, *rest: [
        doc for doc in whole(table, ids, *rest) if doc[1] != "E001"]
    note, _, body = run("event", "leads", "--source", "Wedding Expo", "--json").output.partition("{")
    assert "left 1 of the lead(s) out of its list" in note
    payload = json.loads("{" + body)
    assert payload["count"] == 250 and leads.subs("eventBasicInfo") == [["E001"]]
    row = next(r for r in payload["leads"] if r["event_id"] == "E001")
    assert (row["couple"], row["enquiry_date"], row["status"]) == ("Ann Lee", "2026-11-24", "Enquiry")


# ---- the catalog: asked for as the web app asks, whole one record at a time ----

CATALOG = [(name, table) for name, _help, table, _pub, _columns in cli.CATALOG]

# The filter and the order each page of the web app asks for (docs/sonas.md §6.4). Its
# pages of services and packages open on the active ones, and list all at "All".
ACTIVE = {"deleted": {"$ne": True}}
PAGES = {
    "SuppliersList": (ACTIVE, [["contactData.companyName", "asc"]]),
    "ServiceList": ({}, [["name", "asc"]]),
    "DrinksList": ({}, [["type", "asc"], ["name", "asc"]]),
    "PackageList": ({}, [["name", "asc"]]),
    "TemplatesList": ({}, [["name", "asc"]]),
    "VenueList": ({}, [["name", "asc"]]),
    "UserList": ({}, [["profile.lastname", "asc"]]),
}


def stock(sonas, table, ids):
    """Records of a table: each field its list carries, and one that it does not."""
    collection, fields = TABLES[table].collection, TABLES[table].fields
    sonas.collections[collection] = {
        i: {**{f: f"{f} of {i}" for f in fields}, "body": f"the rest of {i}"} for i in ids}


@pytest.mark.parametrize("resource, table", CATALOG)
def test_a_catalog_list_makes_the_web_apps_request(sonas, resource, table):
    stock(sonas, table, ["R1", "R2"])
    rows = json.loads(run(resource, "list", "--json").output)
    (selector, sort), (pub, _collection, fields) = PAGES[table], TABLES[table][:3]
    first, *more = sonas.subs("tabular_getInfo")
    assert first == [table, selector, sort, 0, 50, None, 0]
    assert len(more) == (table in UNCOUNTED)      # one more, to see that nothing follows
    assert sonas.subs(pub) == [[table, ["R1", "R2"], {f: 1 for f in fields}, selector]]
    assert rows == [{**{f: f"{f} of {i}" for f in fields}, "_id": i} for i in ("R1", "R2")]
    # The documents are asked for while the subscription to their ids stands.
    listed = next(m for m in sonas.sent if m.get("name") == "tabular_getInfo")
    asked = next(m for m in sonas.sent if m.get("name") == pub)
    ended = next(m for m in sonas.sent if m["msg"] == "unsub" and m["id"] == listed["id"])
    assert sonas.sent.index(listed) < sonas.sent.index(asked) < sonas.sent.index(ended)


@pytest.mark.parametrize("resource, table", CATALOG)
def test_get_shows_the_record_whole(sonas, resource, table):
    stock(sonas, table, ["R1", "R2"])
    record = json.loads(run(resource, "get", "R2", "--json").output)
    assert record["_id"] == "R2" and record["body"] == "the rest of R2"
    assert set(TABLES[table].fields) < set(record)


@pytest.mark.parametrize("resource", [name for name, _table in CATALOG] + ["category"])
def test_get_says_when_a_record_is_not_there(sonas, resource):
    out = refused(resource, "get", "R9")
    assert "R9 not found, or not open to this account" in out


@pytest.fixture
def users(sonas):
    """Two users. Sonas sends ME, who is signed in, at the login, and then only what
    that document lacks."""
    sonas.collections["users"] = {
        "U1": {"profile": {"firstname": "Ann"}, "lastLogin": {"$date": 1}},
        "ME": {"profile": {"firstname": "Me", "routes": [{"tenantId": "TENANT"}]},
               "lastLogin": {"$date": 2}, "roleNotes": "the rest"}}
    return sonas


def test_the_user_list_includes_whoever_is_signed_in(users):
    rows = json.loads(run("user", "list", "--json").output)
    assert [r["profile"]["firstname"] for r in rows] == ["Ann", "Me"]
    assert [set(r) for r in rows] == [{"_id", "profile", "lastLogin"}] * 2


def test_get_says_that_the_signed_in_user_may_be_shown_in_part(users):
    users.collections["users"]["ME"]["profile"]["mobile"] = "sent with neither"
    out = run("user", "get", "ME").output
    assert "crude is signed in as this user" in out and "the rest" in out
    assert "signed in" not in run("user", "get", "U1").output


def test_what_came_with_the_login_is_not_taken_for_an_answer(users):
    users.pub_usersWithLastLogin = lambda *_asked: []
    assert "Sonas listed 2 user(s) and delivered 0" in run("user", "list").output


def test_the_categories_come_from_their_own_publication(sonas):
    sonas.collections["categories"] = {
        f"C{i}": {"name": f"Source {i}", "tag": "enquiry_source"} for i in range(60)}
    out = run("category", "list").output
    assert "50 category(s)." in out and "Stopped at 50; there are more. Pass --all" in out
    assert sonas.subs("categories") == [["TENANT"]] and sonas.subs("tabular_getInfo") == []
    assert len(json.loads(run("category", "list", "--all", "--json").output)) == 60
    assert json.loads(run("category", "get", "C7", "--json").output)["name"] == "Source 7"
    assert [r["_id"] for r in json.loads(
        run("category", "list", "--search", "source 7", "--json").output)] == ["C7"]


@pytest.fixture
def suppliers(sonas):
    sonas.collections["suppliers"] = {
        "S1": {"contactData": {"companyName": "Fern Florist"}},
        "S2": {"contactData": {"companyName": "The Band"}}}
    return sonas


def test_a_deleted_supplier_is_not_listed_as_a_current_one(suppliers):
    suppliers.collections["suppliers"]["S0"] = {
        "contactData": {"companyName": "Closed Caterer"}, "deleted": True}
    out = run("supplier", "list").output
    assert "2 supplier(s)." in out and "Closed Caterer" not in out
    assert json.loads(run("supplier", "get", "S0", "--json").output)["deleted"] is True


def test_a_deleted_service_is_listed_as_deleted(sonas):
    sonas.collections["services"] = {"V1": {"name": "Catering", "deleted": True},
                                     "V2": {"name": "Bar"}}
    rows = json.loads(run("service", "list", "--json").output)
    assert [(r["name"], r.get("deleted")) for r in rows] == [("Bar", None), ("Catering", True)]


def _many_suppliers(sonas, n):
    sonas.collections["suppliers"] = {
        f"S{i}": {"contactData": {"companyName": f"Company {i:03d}"}} for i in range(n)}


def test_a_list_that_ends_where_the_page_does_is_not_said_to_go_on(sonas):
    _many_suppliers(sonas, 50)
    assert "Stopped" not in run("supplier", "list").output
    _many_suppliers(sonas, 51)
    assert "Stopped at 50; there are more." in run("supplier", "list").output


def test_documents_that_come_late_are_still_shown(suppliers):
    suppliers.late.add("tabular_genericPub")
    out = run("supplier", "list").output
    assert "Fern Florist" in out and "Warning" not in out


def test_rows_that_sonas_counts_and_does_not_list_are_missed(sonas):
    _many_suppliers(sonas, 250)
    honest = sonas.pub_tabular_getInfo

    def first_page_only(table, selector, sort, skip, *rest):
        [(collection, i, record)] = honest(table, selector, sort, skip, *rest)
        return [(collection, i, {**record, "ids": record["ids"] if not skip else []})]

    sonas.pub_tabular_getInfo = first_page_only
    out = run("supplier", "list", "--all").output
    assert "100 supplier(s)." in out
    assert "Sonas counts 250 supplier(s) and listed 100 of them" in out


def test_no_list_of_ids_is_not_an_empty_list(leads):
    leads.pub_tabular_getInfo = lambda *_asked: []
    for command in (["supplier", "list"], ["event", "leads", "--source", "Wedding Expo"]):
        assert "Sonas sent no answer for the rows of" in refused(*command)


def test_a_supplier_added_during_the_walk_is_no_error(sonas):
    _many_suppliers(sonas, 150)
    honest = sonas.pub_tabular_getInfo

    def growing(table, selector, sort, skip, *rest):
        if skip:
            sonas.collections["suppliers"]["NEW"] = {"contactData": {"companyName": "AAA"}}
        return honest(table, selector, sort, skip, *rest)

    sonas.pub_tabular_getInfo = growing
    rows = json.loads(run("supplier", "list", "--limit", "101", "--json").output)
    assert [r["contactData"]["companyName"] for r in rows] == [f"Company {i:03d}" for i in range(101)]


def test_an_empty_publication_is_told_from_a_refused_one(suppliers):
    suppliers.pub_tabular_genericPub = lambda *_asked: []
    out = run("supplier", "list").output
    assert "Sonas listed 2 supplier(s) and delivered 0" in out
    assert "tabular_genericPub published 0 of the 2 asked for" in out


def test_a_refused_publication_gives_the_servers_reason(suppliers):
    suppliers.pub_tabular_genericPub = None
    out = run("supplier", "list").output
    assert "Sonas listed 2 supplier(s) and delivered 0" in out
    assert "tabular_genericPub refused the request" in out
    assert "Subscription 'tabular_genericPub' not found" in out


def test_a_record_held_back_is_counted_and_the_rest_are_shown(suppliers):
    whole = suppliers.pub_tabular_genericPub
    suppliers.pub_tabular_genericPub = lambda table, ids, *rest: whole(table, ids[:-1], *rest)
    out = run("supplier", "list").output
    assert "Sonas listed 2 supplier(s) and delivered 1" in out
    assert "tabular_genericPub published 1 of the 2 asked for" in out
    assert "Fern Florist" in out and "Stopped at" not in out


def test_booking_a_service_takes_its_options_from_the_whole_record(sonas):
    sonas.collections["services"] = {"S1": {"name": "Catering", "options": [
        {"_id": "O1", "name": "Menu A", "price": 90, "staffOnly": True},
        {"_id": "O2", "name": "Menu B", "price": 120}]}}
    run("service-booking", "add", "E1", "--service", "S1", "--option", "O1:80")
    assert sonas.called == [("eventAddServiceBooking", [{
        "eventId": "E1", "serviceId": "S1", "questions": [],
        "selectedOptions": [{"_id": "O1", "name": "Menu A", "price": 90, "quantity": 80}]}])]
    assert "option O9 not on service S1" in refused(
        "service-booking", "add", "E1", "--service", "S1", "--option", "O9")
    assert "service S9 not found" in refused(
        "service-booking", "add", "E1", "--service", "S9", "--option", "O1")
