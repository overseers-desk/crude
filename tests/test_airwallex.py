"""crude-airwallex transport: header injection, pagination, retries — no network.

The session's requests.Session.request is monkeypatched, so nothing reaches the
network; each test drives one or more fake responses through AirwallexSession.
Mirrors the fake-response style of tests/test_xero.py.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
import typer

from crude_airwallex import auth
from crude_airwallex.client import AirwallexError, AirwallexSession, _items
from crude_airwallex.core import CoreAPI
from crude_common.localtime import parse_iso_utc


class _FakeResp:
    def __init__(self, status=200, body=None, headers=None, content=True):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._body = {} if body is None else body
        self.headers = headers or {}
        self.content = b"x" if content else b""

    def json(self):
        return self._body


def _session(**kw):
    """A session with a non-expired token so _ensure_token never logs in."""
    return AirwallexSession(
        "acct", "cid", "key", base=auth.PROD_BASE,
        token={"token": "TOK", "expires_at": time.time() + 9999}, **kw,
    )


def test_bearer_header_injected_no_on_behalf_of(monkeypatch):
    xs = _session()
    seen = {}

    def fake(method, url, **kw):
        seen.update(headers=kw.get("headers"))
        return _FakeResp(body={"items": []})

    monkeypatch.setattr(xs.session, "request", fake)
    xs._get("/api/v1/financial_transactions")
    assert seen["headers"]["Authorization"] == "Bearer TOK"
    assert "x-on-behalf-of" not in seen["headers"]


def test_on_behalf_of_header_present_when_set(monkeypatch):
    xs = _session(on_behalf_of="acc_123")
    seen = {}

    def fake(method, url, **kw):
        seen.update(headers=kw.get("headers"))
        return _FakeResp(body={})

    monkeypatch.setattr(xs.session, "request", fake)
    xs._get("/x")
    assert seen["headers"]["x-on-behalf-of"] == "acc_123"


def test_items_unwrap():
    assert _items({"items": [1, 2], "has_more": False}) == [1, 2]
    assert _items([1, 2]) == [1, 2]
    assert _items({"foo": "bar"}) == []
    assert _items("nope") == []


def test_paginate_walks_pages_and_stops_on_has_more_false(monkeypatch):
    xs = _session()
    pages = [
        {"items": [{"id": 1}, {"id": 2}], "has_more": True},
        {"items": [{"id": 3}], "has_more": False},
    ]
    seen_pages = []

    def fake(method, url, **kw):
        seen_pages.append(kw["params"]["page_num"])
        return _FakeResp(body=pages[len(seen_pages) - 1])

    monkeypatch.setattr(xs.session, "request", fake)
    out = xs.paginate("/x")
    assert [r["id"] for r in out] == [1, 2, 3]
    assert seen_pages == [0, 1]  # 0-based page_num


def test_paginate_follows_camelcase_hasmore(monkeypatch):
    # /financial_transactions answers {"items": [...], "hasMore": bool}, not has_more.
    xs = _session()
    pages = [
        {"items": [{"id": 1}], "hasMore": True},
        {"items": [{"id": 2}], "hasMore": True},
        {"items": [{"id": 3}], "hasMore": False},
    ]
    seen_pages = []

    def fake(method, url, **kw):
        seen_pages.append(kw["params"]["page_num"])
        return _FakeResp(body=pages[len(seen_pages) - 1])

    monkeypatch.setattr(xs.session, "request", fake)
    out = xs.paginate("/x")
    assert [r["id"] for r in out] == [1, 2, 3]
    assert seen_pages == [0, 1, 2]


def test_paginate_first_page_only_when_not_all_pages(monkeypatch):
    xs = _session()
    calls = {"n": 0}

    def fake(method, url, **kw):
        calls["n"] += 1
        return _FakeResp(body={"items": [{"id": 1}], "has_more": True})

    monkeypatch.setattr(xs.session, "request", fake)
    out = xs.paginate("/x", all_pages=False)
    assert len(out) == 1
    assert calls["n"] == 1


def test_paginate_honours_limit(monkeypatch):
    xs = _session()

    def fake(method, url, **kw):
        return _FakeResp(body={"items": [{"id": 1}, {"id": 2}, {"id": 3}], "has_more": True})

    monkeypatch.setattr(xs.session, "request", fake)
    out = xs.paginate("/x", limit=2)
    assert len(out) == 2


def test_paginate_cursor_asks_for_each_page_by_its_bookmark(monkeypatch):
    xs = _session()
    pages = {0: {"items": [{"id": 1}], "page_after": "cur1"},
             "cur1": {"items": [{"id": 2}], "page_before": "cur0", "page_after": None}}
    asked = []

    def fake(method, url, **kw):
        asked.append(kw["params"])
        return _FakeResp(body=pages[kw["params"]["page"]])

    monkeypatch.setattr(xs.session, "request", fake)
    assert [r["id"] for r in xs.paginate_cursor("/x", params={"currency": "AUD"})] == [1, 2]
    assert asked == [{"currency": "AUD", "page": 0}, {"currency": "AUD", "page": "cur1"}]


# ---- the balance history, by its reference: 7 days at a time between two dates, the last
# 7 without any, and the whole of it to a call without dates that names a page --------------


class _History:
    """GET /balances/history over one entry an hour, the latest first, 100 to a page."""

    KNOWN = {"currency", "from_post_at", "to_post_at", "page", "page_num", "page_size"}

    def __init__(self, monkeypatch, hours):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.entries = [{"posted_at": (self.now - timedelta(hours=h)).isoformat(), "id": h}
                        for h in range(hours)]
        self.asked, session = [], _session()
        monkeypatch.setattr(session.session, "request", self.request)
        self.core = CoreAPI(session)

    def request(self, _method, url, params=None, **_kw):
        assert url.endswith("/api/v1/balances/history") and set(params) <= self.KNOWN, params
        self.asked.append(params)
        first, last = (parse_iso_utc(params.get(k)) for k in ("from_post_at", "to_post_at"))
        if first and last:
            assert last - first <= timedelta(days=7), "time_range_exceed"
        elif "page" not in params:
            first, last = self.now - timedelta(days=7), self.now
        found = [e for e in self.entries if (first is None or parse_iso_utc(e["posted_at"]) >= first)
                 and (last is None or parse_iso_utc(e["posted_at"]) < last)]
        start = int(params.get("page", 0))
        return _FakeResp(body={"items": found[start:start + 100],
                               "page_after": str(start + 100) if start + 100 < len(found) else None})

    def ago(self, **span):
        return (self.now - timedelta(**span)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def ids(self, **query):
        return [entry["id"] for entry in self.core.list_balance_history(**query)]


@pytest.fixture
def history(monkeypatch):
    return _History(monkeypatch, 60 * 24)


def test_the_whole_balance_history_is_more_than_its_last_week(history):
    assert history.ids(all_pages=True) == list(range(60 * 24))


def test_a_range_of_the_balance_history_is_read_a_week_at_a_time(history):
    got = history.ids(from_=history.ago(days=30), to=history.ago(days=10), all_pages=True)
    # The entry of the earlier bound is in, and that of the later one is not.
    assert got == list(range(10 * 24 + 1, 30 * 24 + 1))
    spans = [(p["from_post_at"], p["to_post_at"]) for p in history.asked if p["page"] == 0]
    assert len(spans) == 3 and all(a[0] == b[1] for a, b in zip(spans, spans[1:]))


def test_the_balance_history_from_a_date_reaches_to_now(history):
    assert history.ids(from_=history.ago(days=9), all_pages=True) == list(range(9 * 24 + 1))


def test_the_balance_history_until_a_date_reaches_to_its_start(history):
    assert history.ids(to=history.ago(days=50), all_pages=True) == list(range(50 * 24 + 1, 60 * 24))


def test_the_balance_history_stops_at_a_page_and_says_so(history, capsys):
    assert history.ids() == list(range(100))
    assert "Stopped at 100; there may be more. Pass --all" in capsys.readouterr().err
    assert history.ids(limit=130) == list(range(130))
    assert history.ids(from_=history.ago(days=2)) == list(range(2 * 24 + 1))
    assert capsys.readouterr().err == ""


def test_the_balance_history_stops_at_the_cutoff(history, monkeypatch):
    monkeypatch.setenv("WORLD_AS_OF", history.ago(days=40))
    # What was posted at the cutoff itself is still in.
    assert history.ids(limit=5) == list(range(40 * 24, 40 * 24 + 5))
    assert history.ids(from_=history.ago(days=41), all_pages=True) == list(range(40 * 24, 41 * 24 + 1))
    assert history.ids(to=history.ago(days=59), all_pages=True) == list(range(59 * 24 + 1, 60 * 24))
    with pytest.raises(typer.Exit):
        history.ids(from_=history.ago(days=39))
    # Half a second before an entry: it comes with the others and is not counted with them.
    monkeypatch.setenv("WORLD_AS_OF", (history.now - timedelta(days=40, seconds=0.5)).isoformat())
    assert history.ids(limit=5) == list(range(40 * 24 + 1, 40 * 24 + 6))


@pytest.mark.parametrize("body", [
    {"items": [], "has_more": True}, {"items": [], "page_after": "again"},
])
def test_an_empty_page_is_the_last(monkeypatch, body):
    xs, asked = _session(), []

    def fake(method, url, **kw):
        asked.append(kw["params"])
        assert len(asked) < 5, "the walk does not end"
        return _FakeResp(body=body)

    monkeypatch.setattr(xs.session, "request", fake)
    assert xs.paginate("/x") == [] and list(xs.paginate_cursor("/x")) == []
    assert len(asked) == 2


def test_the_balance_history_refuses_what_is_not_a_date(history):
    with pytest.raises(typer.BadParameter, match="--from takes a date"):
        history.ids(from_="last week")
    assert history.asked == []


def test_401_relogins_once_and_retries_with_new_token(monkeypatch):
    xs = _session()
    responses = [
        _FakeResp(status=401, body={"message": "expired"}),
        _FakeResp(status=200, body={"items": [{"id": 9}]}),
    ]
    seen_auth = []

    def fake(method, url, **kw):
        seen_auth.append(kw["headers"]["Authorization"])
        return responses[len(seen_auth) - 1]

    monkeypatch.setattr(xs.session, "request", fake)
    logins = {"n": 0}

    def fake_login():
        logins["n"] += 1
        xs.token = {"token": "TOK2", "expires_at": time.time() + 9999}

    monkeypatch.setattr(xs, "_login", fake_login)
    data = xs._get("/x")
    assert logins["n"] == 1
    assert _items(data) == [{"id": 9}]
    assert seen_auth == ["Bearer TOK", "Bearer TOK2"]  # retried with the fresh token


def test_429_backs_off_then_retries(monkeypatch):
    xs = _session()
    responses = [
        _FakeResp(status=429, headers={"Retry-After": "1"}),
        _FakeResp(status=200, body={"ok": True}),
    ]
    calls = {"n": 0}

    def fake(method, url, **kw):
        calls["n"] += 1
        return responses[calls["n"] - 1]

    monkeypatch.setattr(xs.session, "request", fake)
    monkeypatch.setattr("crude_common.httpapi.time.sleep", lambda s: None)
    assert xs._get("/x") == {"ok": True}
    assert calls["n"] == 2


def test_error_body_message_is_surfaced(monkeypatch):
    xs = _session()
    monkeypatch.setattr(
        xs.session, "request",
        lambda *a, **k: _FakeResp(status=400, body={"code": "invalid", "message": "bad request"}),
    )
    with pytest.raises(AirwallexError) as exc:
        xs._get("/x")
    assert "bad request" in str(exc.value)
    assert exc.value.status == 400
    assert exc.value.code == "invalid"


def test_write_verbs_use_their_http_method(monkeypatch):
    xs = _session()
    seen = {}

    def fake(method, url, **kw):
        seen.update(method=method, json=kw.get("json"))
        return _FakeResp(body={})

    monkeypatch.setattr(xs.session, "request", fake)
    xs._post("/x", json={"a": 1})
    assert seen["method"] == "POST" and seen["json"] == {"a": 1}
    xs._delete("/x/1")
    assert seen["method"] == "DELETE"
