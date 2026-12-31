"""Sonas client — DDP over a TLS websocket (no public REST API exists).

Sonas is a Meteor 2.16 app; its data rides DDP, not HTTP, so this client speaks
the protocol directly with stdlib only: a hand-rolled websocket, the DDP message
loop, and a minimongo-style document store. The wire protocol, the customised
login, the device-verification step, tenant selection, and the aldeed:tabular
fetch pattern are all documented in ``docs/sonas.md`` (the single source); this
module implements them.

Reads are DDP subscriptions (collect documents until ``ready``); writes are DDP
method calls. Auth caches the Meteor resume token in a durable side file (see
``crude_common.statestore``) and resumes from it, falling back to a full
password+fingerprint login.
"""

from __future__ import annotations

import base64
import math
import os
import re
import secrets
import socket
import ssl
import struct
import sys
import time
import urllib.request
import json as _json
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from crude_common import asof
from crude_common.config import account
from crude_common.paging import walk
from crude_common.statestore import atomic_write, state_path

HOST, PORT, WS_PATH = "app.sonas.events", 443, "/websocket"
ORIGIN = "https://app.sonas.events"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# A date range wide enough to mean "all" for eventsByDateRange (1900..2100),
# expressed as Meteor EJSON dates.
EPOCH_1900_MS = -2208988800000
EPOCH_2100_MS = 4102444800000

# A method call refused for coming too fast is sent again after the wait Sonas
# names, so many times at most, and while its waits come to no more seconds than its
# patience. A wait that would is not begun.
RATE_LIMIT_RETRIES = 5
RATE_LIMIT_PATIENCE = 120.0
RATE_LIMIT_WAIT_UNNAMED = 10.0

# tabular_getInfo answers with at most this many ids, however many are asked for.
TABULAR_PAGE = 100

# The list pages of the web app that crude reads (docs/sonas.md §6.4): the data
# publication of each table, the collection it fills, the fields the table is defined
# with, and the order and the filter its page asks for. The app names the fields in
# every request, and so does crude: a request for every field can bring back what no
# list shows, a user's login data among it.
#
# A row of SuppliersList does not say whether the supplier is deleted, so the list
# keeps to the page's own filter and leaves the deleted out. Services and packages do
# say, and are listed all, as the page lists them with its filter at "All".
Table = namedtuple("Table", "pub collection fields sort selector", defaults=([], {}))
TABLES = {
    "SuppliersList": Table(
        "tabular_genericPub", "suppliers", ["contactData", "tenantId"],
        [["contactData.companyName", "asc"]], {"deleted": {"$ne": True}}),
    "ServiceList": Table("tabular_genericPub", "services", [
        "name", "types", "availableIn", "availableInTypes", "includedInTypes",
        "tenantId", "deleted"], [["name", "asc"]]),
    "DrinksList": Table("tabular_genericPub", "drinks", [
        "type", "name", "description", "measure", "minimum", "price"],
        [["type", "asc"], ["name", "asc"]]),
    "PackageList": Table("tabular_genericPub", "price-lists", [
        "deleted", "name", "type", "availableVenueIds"], [["name", "asc"]]),
    "TemplatesList": Table("tabular_genericPub", "templates", [
        "type", "name", "subject", "venueId"], [["name", "asc"]]),
    "VenueList": Table("tabular_genericPub", "venues", [
        "name", "initials", "address", "capacity", "tenantId", "colours"], [["name", "asc"]]),
    "UserList": Table("usersWithLastLogin", "users", [
        "profile", "permissionData", "emails", "lastLogin", "lastLoginType"],
        [["profile.lastname", "asc"]]),
    # In no order, as `event export` has read it from the start: most enquiries have no
    # date, and a page's order by one that is missing is not the same twice.
    "EventList": Table("eventsComposite", "events", [
        "status", "date", "enquiryData", "heldOnDate", "confirmedDate", "reference", "type",
        "sectionStatus", "packageId", "foodProductMenuId", "currentMain",
        "currentAdditional", "customers", "endDate", "venueId", "labelIds", "config",
        "includedMain", "includedAdditional", "transactionData", "reservedAreaIds", "name",
        "tenantId", "lastCustomerInteractionType", "nextCustomerInteractionType"]),
}

# The tables crude reads that Sonas does not count: the count that comes with their
# ids is of the rows sent so far.
UNCOUNTED = {"EventList", "UserList"}

# Sonas trusts one location per device fingerprint (Meteor's fpIds), and a login
# under a fingerprint it trusts elsewhere is refused and left pending, which then
# refuses that fingerprint's logins from the trusted place too. So no two machines
# may present the same one: each install mints its own (docs/sonas.md §3).
def fingerprint_path() -> Path:
    """Durable side file holding this install's device fingerprint for the account."""
    return state_path("sonas_fingerprint", account())


def device_fingerprint() -> str:
    """This install's device fingerprint, minted on first use and kept.

    It is an identifier, not a secret: 32 random hex digits that stand for this
    machine and nothing else. Losing the file costs one verification email, the
    same as a new machine.
    """
    path = fingerprint_path()
    if path.exists():
        kept = path.read_text().strip()
        if kept:
            return kept
    minted = secrets.token_hex(16)
    atomic_write(path, minted)
    return minted


# ----------------------------------------------------------------------
# Websocket over a TLS socket
# ----------------------------------------------------------------------

def ws_connect(host=HOST, port=PORT, path=WS_PATH):
    raw = socket.create_connection((host, port), timeout=20)
    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\nOrigin: {ORIGIN}\r\n"
        f"User-Agent: {UA}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        resp += sock.recv(4096)
    if b"101" not in resp.split(b"\r\n", 1)[0]:
        raise OSError(f"websocket handshake failed: {resp[:160]!r}")
    return sock


def ws_send(sock, obj):
    data = _json.dumps(obj).encode()
    n, mask = len(data), os.urandom(4)
    hdr = bytes([0x81])
    if n <= 125:      hdr += bytes([0x80 | n])
    elif n <= 0xFFFF: hdr += bytes([0xFE]) + struct.pack(">H", n)
    else:             hdr += bytes([0xFF]) + struct.pack(">Q", n)
    sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def _recvn(sock, n):
    buf = b""
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            raise OSError("websocket connection lost")
        buf += c
    return bytes(buf)


def ws_recv(sock):
    b0, b1 = _recvn(sock, 2)
    op, n = b0 & 0x0F, b1 & 0x7F
    if n == 126:   n = struct.unpack(">H", _recvn(sock, 2))[0]
    elif n == 127: n = struct.unpack(">Q", _recvn(sock, 8))[0]
    mask = _recvn(sock, 4) if (b1 & 0x80) else None
    p = _recvn(sock, n)
    if mask:
        p = bytes(b ^ mask[i % 4] for i, b in enumerate(p))
    if op == 0x8:
        raise OSError("websocket closed by server")
    return p.decode("utf-8", "replace")


# ----------------------------------------------------------------------
# DDP over the websocket. A connection is a plain dict threaded by these
# functions (a struct, not a class — see docs/sonas.md).
# ----------------------------------------------------------------------

def ddp_connect():
    conn = {"sock": ws_connect(), "store": {}, "id": 0, "session": None, "last": None,
            "undeclared": None}
    ws_send(conn["sock"], {"msg": "connect", "version": "1",
                           "support": ["1", "pre2", "pre1"]})
    _pump(conn, lambda: conn["session"] is not None, 15)
    _declare_version(conn)
    return conn


def _index_page() -> str:
    """The web app's index page, which Sonas serves without a session."""
    request = urllib.request.Request(ORIGIN + "/", headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", "replace")


def served_version() -> str:
    """The version of its web app Sonas is serving, as the index page publishes it.

    The page sets ``__meteor_runtime_config__`` from percent-encoded JSON, whose
    ``PUBLIC_SETTINGS`` are the app's public settings (docs/sonas.md §2).
    """
    found = re.search(r'__meteor_runtime_config__\s*=\s*JSON\.parse\('
                      r'decodeURIComponent\("([^"]*)"\)\)', _index_page())
    config = _json.loads(unquote(found.group(1))) if found else {}
    version = (config.get("PUBLIC_SETTINGS") or {}).get("version")
    if not version:
        raise RuntimeError(f"the index page of {HOST} names no version")
    return version


def _declare_version(conn):
    """Tell Sonas which version of its web app this connection speaks for.

    Sonas refuses the app's methods, so every write, from a connection that has
    not named the version it serves. Reads and the login are not held to it, so
    a declaration that fails must not stop them, nor hold them up for long: what
    went wrong is kept in ``conn["undeclared"]``, for the refusal of a write to
    give as its reason.
    """
    try:
        ddp_call(conn, "setClientVersion", [{"version": served_version()}], patience=10)
    except Exception as e:
        conn["undeclared"] = str(e) or type(e).__name__


def _next_id(conn):
    conn["id"] += 1
    return str(conn["id"])


def _dispatch(conn, m):
    t = m.get("msg")
    if t == "connected":
        conn["session"] = m.get("session")
    elif t == "ping":
        ws_send(conn["sock"], {"msg": "pong", "id": m.get("id")})
    elif t == "added":
        conn["store"].setdefault(m["collection"], {})[m["id"]] = m.get("fields", {})
    elif t == "changed":
        d = conn["store"].setdefault(m["collection"], {}).setdefault(m["id"], {})
        d.update(m.get("fields", {}))
        for k in m.get("cleared", []):
            d.pop(k, None)
    elif t == "removed":
        conn["store"].get(m["collection"], {}).pop(m["id"], None)


def _pump(conn, done, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            conn["sock"].settimeout(max(0.5, end - time.time()))
            raw = ws_recv(conn["sock"])
        except socket.timeout:
            if done():
                return
            continue
        try:
            m = _json.loads(raw)
        except ValueError:
            continue
        _dispatch(conn, m)
        conn["last"] = m
        if done():
            return
    if not done():
        raise TimeoutError("DDP pump timed out")


def ddp_call(conn, method, params, timeout=30, patience=RATE_LIMIT_PATIENCE):
    """Call a method and return its result, or raise RuntimeError with the
    server's error object.

    A call refused for coming too fast has not run (docs/sonas.md §2), so it is
    sent again once the wait Sonas names is over. The wait is spent reading the
    socket, which keeps the server's heartbeat answered. No other call is ever sent
    twice: one with no answer may have run.
    """
    for retries_left in range(RATE_LIMIT_RETRIES, -1, -1):
        value, error = _call_once(conn, method, params, timeout)
        if not error:
            return value
        refused = RuntimeError(error)
        if error_code(refused) != "too-many-requests" or not retries_left:
            raise refused
        wait = _rate_limit_wait(error)
        patience -= wait
        if patience < 0:
            raise refused
        if wait > 3:
            print(f"Sonas asks for a pause: {method} goes again in {wait:.0f} s.",
                  file=sys.stderr)
        _drain(conn, wait)


def error_code(e: RuntimeError):
    """The code of the server error a ``ddp_call`` raised, e.g. ``verification-error``."""
    error = e.args[0] if e.args else None
    return error.get("error") if isinstance(error, dict) else None


def _call_once(conn, method, params, timeout) -> tuple:
    """One call: (its result, the server's error object or None)."""
    cid = _next_id(conn)
    out = {}
    ws_send(conn["sock"], {"msg": "method", "method": method, "params": params, "id": cid})

    def got():
        m = conn["last"] or {}
        if m.get("msg") == "result" and m.get("id") == cid:
            out["value"], out["error"] = m.get("result"), m.get("error")
            return True
        return False
    _pump(conn, got, timeout)
    return out.get("value"), out.get("error")


def ddp_sub(conn, name, params, timeout=30):
    sid = _next_id(conn)
    state = {"err": None}
    ws_send(conn["sock"], {"msg": "sub", "id": sid, "name": name, "params": params})

    def done():
        m = conn["last"] or {}
        if m.get("msg") == "ready" and sid in (m.get("subs") or []):
            return True
        if m.get("msg") == "nosub" and m.get("id") == sid:
            state["err"] = m.get("error")
            return True
        return False
    _pump(conn, done, timeout)
    if state["err"]:
        raise RuntimeError(state["err"])
    return sid


def ddp_unsub(conn, sid):
    """Stop a subscription; concurrent tabular subs otherwise contaminate counts."""
    ws_send(conn["sock"], {"msg": "unsub", "id": sid})
    try:
        _pump(conn, lambda: False, 0.4)
    except TimeoutError:
        pass


def _drain(conn, secs):
    """Absorb trailing added/changed updates a publication sends after 'ready'."""
    try:
        _pump(conn, lambda: False, secs)
    except TimeoutError:
        pass


def _rate_limit_wait(error: dict) -> float:
    """Seconds to hold off after a ``too-many-requests`` refusal.

    Meteor's rate limiter names the wait in ``details.timeToReset``, in ms, and
    lifts once more than that has passed; its sentence rounds up to the second.
    """
    details = error.get("details")
    ms = details.get("timeToReset") if isinstance(details, dict) else None
    wait = math.ceil(ms / 1000) if isinstance(ms, (int, float)) else RATE_LIMIT_WAIT_UNNAMED
    return max(wait, 1)


# ----------------------------------------------------------------------
# EJSON date helpers
# ----------------------------------------------------------------------

def _midnight_ms(yyyy_mm_dd: str, tz, days: int = 0) -> int:
    """Epoch ms of midnight on a typed day (plus ``days``) in ``tz``, or in the
    machine's zone when tz is None: a naive datetime's ``.timestamp()`` is
    interpreted as machine-local time."""
    dt = datetime.strptime(yyyy_mm_dd, "%Y-%m-%d") + timedelta(days=days)
    if tz is not None:
        dt = dt.replace(tzinfo=tz)
    return int(dt.timestamp() * 1000)


def to_ejson_date(yyyy_mm_dd: str, tz=None) -> dict:
    """Encode a typed YYYY-MM-DD as an EJSON date at venue-local midnight.

    Sonas stores an event date as venue-local midnight, so a typed date is read in
    the venue's zone, not UTC: ``tz``, the timezone the config names, or the
    machine's when tz is None (the venue's own, for an operator on site).
    """
    return {"$date": _midnight_ms(yyyy_mm_dd, tz)}


def to_ejson_date_end(yyyy_mm_dd: str, tz=None) -> dict:
    """EJSON exclusive upper bound for a date-range filter: venue-local midnight
    of the day after ``yyyy_mm_dd``.

    Sonas's *ByDateRange pubs match ``from <= date < to`` on the event's start
    date, so to include every event on the to-date the upper bound must be the
    next day's local midnight, not the to-date's own midnight.
    """
    return {"$date": _midnight_ms(yyyy_mm_dd, tz, days=1)}


def date_str(value, tz=None) -> str:
    """Render an EJSON date ({"$date": ms}) as YYYY-MM-DD in the venue's zone.

    ``tz`` is the timezone the config names, or None for the machine's (the
    venue's, on site), to match how Sonas stores venue-local dates. Any zone
    west of the venue shows the prior calendar day: a Brisbane (+10) wedding
    stored as local midnight is the previous day in UTC. Pass other values
    through.
    """
    if isinstance(value, dict) and "$date" in value:
        ms = value["$date"]
        return datetime.fromtimestamp(ms / 1000, tz).strftime("%Y-%m-%d")
    return "" if value is None else str(value)


# ----------------------------------------------------------------------
# Session token cache
# ----------------------------------------------------------------------

def token_path() -> Path:
    """Durable side file caching the Meteor resume token, namespaced by account.

    Lives under ``$XDG_STATE_HOME/crude`` (see ``crude_common.statestore``) so a
    reboot does not discard it: losing the resume token forces a password login,
    the one kind Sonas may answer with a verification email (docs/sonas.md §3).
    """
    return state_path("sonas_token", account())


# Enums for human-readable output (see docs/sonas.md for the full tables).
EVENT_STATUS = {
    0: "Enquiry", 1: "Confirmed", 2: "Cancelled", 3: "DateOnHold",
    4: "Exhausted", 5: "ConfirmedPending", 6: "Completed", 7: "Idle",
}
EVENT_TYPE = {
    0: "Wedding", 1: "Blessing", 2: "Corporate", 5: "Party", 10: "RenewalOfVows",
    13: "TwilightWedding", 14: "IntimateWedding", 18: "Engagement", 23: "Elopement",
    32: "Reception", 55: "CeremonyOnly", 58: "WeddingReception",
}


def _of_any_status(selector: dict) -> dict:
    """An ``EventList`` selector that holds the table's own status filter off."""
    return {"status": {"$in": list(EVENT_STATUS)}, **selector}


class SonasClient:
    """One authenticated DDP session against Sonas, scoped to a tenant.

    Construct with the credentials, then call resource methods; the session is
    established lazily on first use (resume token, else password+fingerprint
    login, then selectTenant).
    """

    def __init__(self, user: str, digest: str, fingerprint: str = None,
                 tenant: str = None):
        self.user = user
        self.digest = digest
        self._fingerprint = fingerprint or None   # None: this install's own, minted at login
        self.tenant = tenant or None
        self.conn = None
        self._token = None

    # -- session ------------------------------------------------------

    def _ensure(self):
        if self.conn is not None:
            return
        from crude_sonas.auth import sonas_login, sonas_resume
        self.conn = ddp_connect()
        cache = token_path()
        token = cache.read_text().strip() if cache.exists() else ""
        res = sonas_resume(self.conn, token) if token else None
        if not res:
            res = sonas_login(self.conn, self.user, self.digest,
                              self._fingerprint or device_fingerprint())
            token = res.get("token") or ""
            if token:
                atomic_write(cache, token)
        self._token = token
        tenant = self.tenant or self._discover_tenant()
        ddp_call(self.conn, "selectTenant", [{"docId": tenant, "loginToken": self._token}])
        self.tenant = tenant

    def _discover_tenant(self) -> str:
        me = next(iter(self.conn["store"].get("users", {}).values()), {})
        for route in (me.get("profile") or {}).get("routes") or []:
            if route.get("tenantId"):
                return route["tenantId"]
        raise RuntimeError(
            "Could not determine the tenant id from the user record; "
            "set [sonas] tenant in config.toml.")

    def close(self):
        if self.conn is not None:
            try:
                self.conn["sock"].close()
            except Exception:
                pass
            self.conn = None

    # -- reads --------------------------------------------------------

    def read_pub(self, name: str, params: list, collection: str = None,
                 drain: float = 2.0) -> list:
        """Subscribe to a publication, collect its documents, unsubscribe.

        ``collection`` names the store collection to return; None auto-detects:
        documents that appeared in any collection during the subscription are
        returned with their collection name under ``_collection`` (the discovery
        tool for pubs whose collection is unknown). Docs carry the document id
        under ``_id``. The final unsubscribe matters: Meteor dedupes identical
        name+params subscriptions per connection, so without it a read-after-write
        would return a stale empty set.
        """
        self._ensure()
        store = self.conn["store"]
        if collection:
            store.pop(collection, None)
            before = {}
        else:
            before = {c: set(docs) for c, docs in store.items()}
        sid = ddp_sub(self.conn, name, params, timeout=30)
        _drain(self.conn, drain)
        if collection:
            docs = [dict(doc, _id=i) for i, doc in store.get(collection, {}).items()]
        else:
            docs = []
            for c, d in store.items():
                for i in set(d) - before.get(c, set()):
                    docs.append(dict(d[i], _id=i, _collection=c))
        ddp_unsub(self.conn, sid)
        return docs

    def read_by_id(self, name: str, params: list, collection: str, ids: list) -> tuple:
        """The documents of ``ids`` from a publication that was asked for them, in that
        order; the ids of those the connection held before; and whether the
        publication sent anything.

        The server does not send again what the connection already holds, and that is
        the signed-in user's own document from the login on: a field that came with it
        stays as it came. So the documents are taken from the store once the
        publication is ready, where that one is found whatever the publication did.
        """
        self._ensure()
        store = self.conn["store"].setdefault(collection, {})
        held = {i: dict(store[i]) for i in ids if i in store}
        sid = ddp_sub(self.conn, name, params, timeout=30)
        _drain(self.conn, 2)
        docs = {i: dict(store[i]) for i in ids if i in store}
        ddp_unsub(self.conn, sid)
        return [dict(doc, _id=i) for i, doc in docs.items()], set(held), docs != held

    def read_tabular(self, table: str, *, selector: dict = None, sort: list = None,
                     skip: int = 0, limit: int = 50) -> tuple:
        """The rows of a table in ``TABLES``, the first ``limit`` of them or, with
        None, every one, read as the web app reads them (docs/sonas.md §5): a page
        of ids, then their documents, which carry the table's own fields. The filter
        and the order are those of the table's page unless given.

        Returns ``(rows, info)`` with ``info = {more, count, missing, why_missing}``:
        whether rows may follow these; Sonas's count of the rows, or None for a table
        it does not count; the ids that came with no document; and what the data
        publication did instead of sending one.
        """
        page = TABLES[table]
        selector = page.selector if selector is None else selector
        docs, shortfalls = {}, []

        def read_docs(ids):
            found, shortfall = self._tabular_docs(table, ids, selector)
            docs.update((doc["_id"], doc) for doc in found)
            if shortfall:
                shortfalls.append(shortfall)

        ids, count = self._tabular_ids(
            table, selector, sort=page.sort if sort is None else sort, skip=skip,
            limit=limit, on_page=read_docs)
        rows = [docs[i] for i in ids if i in docs]
        return rows, {"more": len(ids) == limit and (count is None or count > skip + len(ids)),
                      "count": count, "missing": [i for i in ids if i not in docs],
                      "why_missing": shortfalls[0] if shortfalls else None}

    def _tabular_ids(self, table, selector, *, sort=None, skip=0, limit=None,
                     on_page=None) -> tuple:
        """The ids of the rows ``selector`` matches, every one or ``limit`` of them,
        and Sonas's count of the rows, or None for a table it does not count.
        ``on_page`` is called with each page of ids while its subscription stands.

        ``tabular_getInfo`` publishes a page of ids into ``tabular_records``, with a
        count. A short page that reaches the count is the last, where the table is
        one that is counted (docs/sonas.md §5). Otherwise the walk goes on to a page
        that brings nothing. No record at all, or a whole page of ids sent before, means
        the rest cannot be had, and is an error: the ids so far would read as all.
        """
        self._ensure()
        store = self.conn["store"]
        seen, count, ended = set(), None, False

        def fetch(wanted, offset):
            nonlocal count, ended
            if ended:
                return []
            # Past the first page a whole one is asked for, whatever is still wanted: a
            # row added meanwhile shifts the others, and a page of one could then be a
            # row that was sent before.
            asked = wanted if offset == skip else TABULAR_PAGE
            store.pop("tabular_records", None)
            # The trailing 0 is the app's own refresh counter.
            sid = ddp_sub(self.conn, "tabular_getInfo",
                          [table, selector, sort or [], offset, asked, None, 0])
            _drain(self.conn, 1)
            record = next(iter(store.get("tabular_records", {}).values()), None)
            if record is None:
                ddp_unsub(self.conn, sid)
                raise RuntimeError(f"Sonas sent no answer for the rows of {table}"
                                   + (f" past the first {offset}" if offset else ""))
            ids = record.get("ids") or []
            fresh = not seen.issuperset(ids)
            seen.update(ids)
            if fresh and on_page:
                on_page(ids)
            ddp_unsub(self.conn, sid)
            if not fresh and len(ids) == TABULAR_PAGE:
                raise RuntimeError(f"asked for the rows of {table} past the first {offset}, "
                                   "Sonas sent ones it had sent before")
            if table not in UNCOUNTED:
                count = record.get("recordsFiltered")
                ended = (count is not None and len(ids) < asked
                         and offset + len(ids) >= count)
            return ids

        ids = walk(fetch, TABULAR_PAGE, offset=skip, limit=limit)
        return ids, count

    def _tabular_docs(self, table, ids, selector) -> tuple:
        """The rows of ``ids`` from a table's data publication, and None or, when some
        did not come, what it did."""
        pub, collection, fields = TABLES[table][:3]
        try:
            docs, _held, sent = self.read_by_id(
                pub, [table, ids, dict.fromkeys(fields, 1), selector], collection, ids)
        except RuntimeError as e:
            return [], f"{pub} refused the request: {e}"
        rows = [{k: doc[k] for k in ("_id", *fields) if k in doc} for doc in docs if sent]
        if len(rows) == len(ids):
            return rows, None
        return rows, f"{pub} published {len(rows)} of the {len(ids)} asked for"

    def read_record(self, pub: str, record_id: str, collection: str) -> tuple:
        """One document from the publication behind the page that shows it, which takes
        its id, or None when there is none; and whether it is all that publication
        sends. The signed-in user's own document is not: its fields are as the login
        sent them, and are there even if the publication sends nothing."""
        docs, held, _sent = self.read_by_id(pub, [record_id], collection, [record_id])
        return (docs[0] if docs else None), record_id not in held

    def list_events(self, from_: str = None, to: str = None, tz=None) -> list:
        """Events whose date falls in [from, to] (default all time), the days read
        in ``tz`` as ``to_ejson_date`` reads them. Returns docs with the document
        id merged in under ``_id``."""
        frm = to_ejson_date(from_, tz) if from_ else {"$date": EPOCH_1900_MS}
        to_d = to_ejson_date_end(to, tz) if to else {"$date": EPOCH_2100_MS}
        return self.read_pub("eventsByDateRange", [frm, to_d], collection="events")

    def get_event(self, event_id: str) -> dict:
        for ev in self.list_events():
            if ev["_id"] == event_id:
                return ev
        raise RuntimeError(f"event {event_id} not found")

    def read_categories(self) -> list:
        """The tenant's Categories — the option lists behind enquiry source,
        "heard about us", reason-not-booked, and more (docs/sonas.md §6.3).

        Served whole by the ``categories(tenantId)`` publication into the
        ``categories`` collection."""
        self._ensure()
        return self.read_pub("categories", [self.tenant], collection="categories")

    def event_ids_matching(self, selector: dict) -> tuple:
        """Every event id matching ``selector`` (a Mongo query) and how many they are,
        including the date-less enquiries that ``eventsByDateRange`` (and thus
        ``event list``) cannot see.

        Read from the ``EventList`` table, which keeps to booked and cancelled
        events unless the selector names a ``status`` (docs/sonas.md §6.1), so a
        selector that names none is sent with all of them. Read-only: a
        subscription, never a method call.
        """
        ids, _count = self._tabular_ids("EventList", _of_any_status(selector))
        return ids, len(ids)

    def events_matching(self, selector: dict) -> tuple:
        """The events that ``event_ids_matching`` finds, with the fields of the web
        app's event list, and the ids of any that came with no document."""
        rows, info = self.read_tabular("EventList", selector=_of_any_status(selector), limit=None)
        return rows, info["missing"]

    def iter_all_event_ids(self, statuses=range(8)) -> list:
        """Every event id whose status is in ``statuses`` (the export path's
        enumeration)."""
        return self.event_ids_matching({"status": {"$in": list(statuses)}})[0]

    # -- method calls (writes, and the few read-methods) ----------------

    def call(self, method: str, *args):
        """Invoke a DDP method; ``args`` are the DDP params array (typically one
        object argument).

        Refuses while WORLD_AS_OF is set: every Sonas DDP method here is a write
        path (reads are subscriptions), and a bounded run must not mutate the
        live store. The refusal sits before ``_ensure`` so no session is even
        opened for a call that will not run.
        """
        asof.guard_write(f"call Sonas method {method}")
        self._ensure()
        try:
            return ddp_call(self.conn, method, list(args))
        except RuntimeError as e:
            if not str(error_code(e)).endswith(".outdatedClient"):
                raise
            why = self.conn.get("undeclared")
            raise RuntimeError(
                f"Sonas refused {method} as coming from an outdated client"
                + (f"; crude could not declare a version: {why}" if why
                   else ", though crude declared the version Sonas serves")
                + ". See docs/sonas.md §2.") from None
