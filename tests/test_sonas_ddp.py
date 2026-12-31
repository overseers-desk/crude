"""crude-sonas against an in-memory Sonas: what it sends, and what it makes of the answers.

The commands run through a CliRunner over a real SonasClient whose websocket is
the fake in sonas_fake.py, so nothing reaches the network.
"""

import json

import pytest
from typer.testing import CliRunner

from crude_common import config
from crude_sonas import cli
from sonas_fake import NOW_MS, FakeSonas

runner = CliRunner()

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
    sonas.rate = (3, 7.0)      # used up by connecting
    run("activity", "verify", "A1")
    assert sonas.called == [("eventVerifyActivity", [{"activityId": "A1"}])]
    assert sonas.now > 7.0
    assert {"msg": "pong", "id": "HEARTBEAT"} in sonas.sent


def test_a_write_stays_refused_when_the_rate_limit_does_not_lift(sonas):
    sonas.rate = (3, 1e9)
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


# ---- event leads: every lead of a source, not only the upcoming ones ----------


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


def test_leads_lists_every_lead_past_the_first_page(leads):
    payload = json.loads(run("event", "leads", "--source", "Wedding Expo", "--json").output)
    assert payload["count"] == 250
    assert len({row["event_id"] for row in payload["leads"]}) == 250


# ---- catalog tables that count records and deliver none -----------------------


@pytest.fixture
def suppliers(sonas):
    sonas.collections["suppliers"] = {"S1": {"description": "florist"}, "S2": {"description": "band"}}
    return sonas


def test_an_empty_publication_is_told_from_a_refused_one(suppliers):
    suppliers.pub_tabular_genericPub = lambda *_params: []
    out = run("supplier", "list").output
    assert "SuppliersList listed 2 record(s) and delivered 0" in out
    assert "tabular_genericPub accepted the request and published nothing" in out


def test_a_refused_publication_gives_the_servers_reason(suppliers):
    suppliers.pub_tabular_genericPub = None
    out = run("supplier", "list").output
    assert "tabular_genericPub refused every form of the request" in out
    assert "Subscription 'tabular_genericPub' not found" in out


def test_a_record_held_back_is_counted_and_the_rest_are_shown(suppliers):
    whole = suppliers.pub_tabular_genericPub
    suppliers.pub_tabular_genericPub = lambda table, ids, *rest: whole(table, ids[:-1], *rest)
    out = run("supplier", "list").output
    assert "SuppliersList listed 2 record(s) and delivered 1" in out
    assert "tabular_genericPub published 1 of the 2 asked for" in out
    assert "florist" in out and "Stopped at" not in out


def test_get_does_not_call_an_undelivered_record_missing(suppliers):
    assert "supplier S9 not found" in refused("supplier", "get", "S9")
    suppliers.pub_tabular_genericPub = lambda *_params: []
    out = refused("supplier", "get", "S1")
    assert "has supplier S1 and did not deliver it" in out and "not found" not in out
