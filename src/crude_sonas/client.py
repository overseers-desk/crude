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
import os
import re
import secrets
import socket
import ssl
import struct
import time
import urllib.request
import json as _json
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
# names, bounded so that one call cannot hang the command.
RATE_LIMIT_RETRIES = 5
RATE_LIMIT_WAIT_CAP = 60.0
RATE_LIMIT_WAIT_UNNAMED = 10.0

# tabular_getInfo answers with at most this many ids, however many are asked for.
TABULAR_PAGE = 100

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
    a declaration that fails must not stop them: what went wrong is kept in
    ``conn["undeclared"]``, for the refusal of a write to give as its reason.
    """
    try:
        ddp_call(conn, "setClientVersion", [{"version": served_version()}])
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


def ddp_call(conn, method, params, timeout=30):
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
    if out.get("error"):
        raise RuntimeError(out["error"])
    return out.get("value")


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

    Meteor's rate limiter names the wait in ``details.timeToReset``, in ms.
    """
    details = error.get("details")
    ms = details.get("timeToReset") if isinstance(details, dict) else None
    wait = ms / 1000 if isinstance(ms, (int, float)) else RATE_LIMIT_WAIT_UNNAMED
    return min(wait, RATE_LIMIT_WAIT_CAP)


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

    def read_tabular(self, table: str, *, data_pub: str, selector: dict = None,
                     sort: list = None, skip: int = 0, limit: int = 50,
                     search: str = "", proj: dict = None, collection: str = None):
        """The rows of an aldeed:tabular table (docs/sonas.md §5), the first
        ``limit`` of them or, with None, every one. Returns ``(rows, info)`` with
        ``info = {recordsTotal, recordsFiltered, undelivered}``; ``undelivered``
        says what the data pub did when it was asked for rows and sent none.
        """
        info = {"recordsTotal": None, "recordsFiltered": None}

        def fetch(count, offset):
            found = info["recordsFiltered"]
            if found is not None and offset >= found:
                return []
            page, counts = self._tabular_page(
                table, data_pub, selector or {}, sort or [], offset, count, search,
                proj or {}, collection)
            info.update(counts)
            return page

        return walk(fetch, TABULAR_PAGE, offset=skip, limit=limit, id_key="_id"), info

    def _tabular_page(self, table, data_pub, selector, sort, skip, limit, search,
                      proj, collection):
        """One page of the two-step: ``tabular_getInfo`` publishes ids and counts
        into ``tabular_records``, and the table's data pub delivers the documents.
        Data-pub signatures vary per table, so the known arg orders are tried
        until documents arrive.
        """
        self._ensure()
        store = self.conn["store"]
        store.pop("tabular_records", None)
        sid = ddp_sub(self.conn, "tabular_getInfo",
                      [table, selector, sort, skip, limit, search])
        _drain(self.conn, 1)
        rec = next(iter(store.get("tabular_records", {}).values()), {})
        ids = rec.get("ids") or []
        info = {"recordsTotal": rec.get("recordsTotal"),
                "recordsFiltered": rec.get("recordsFiltered"),
                "undelivered": None}
        rows = []
        if ids:
            refusal, accepted = None, False
            for params in ([table, ids, proj], [ids, proj], [table, ids], [ids]):
                try:
                    rows = self.read_pub(data_pub, params, collection=collection)
                except RuntimeError as e:
                    refusal = refusal or e
                    continue
                accepted = True
                if rows:
                    break
            if not rows:
                info["undelivered"] = (
                    f"{data_pub} accepted the request and published nothing" if accepted
                    else f"{data_pub} refused every form of the request: {refusal}")
        ddp_unsub(self.conn, sid)
        return rows, info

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

        Served by the ``categories(tenantId)`` publication into the
        ``categories`` collection. The ``CategoriesList`` aldeed:tabular table's
        generic data pub does not deliver these docs, so this pub is the read
        path for category names and ids."""
        self._ensure()
        return self.read_pub("categories", [self.tenant], collection="categories")

    def event_ids_matching(self, selector: dict) -> tuple:
        """Every event id matching ``selector`` (a Mongo query), plus the
        server's ``recordsFiltered`` count — including the date-less enquiries
        that ``eventsByDateRange`` (and thus ``event list``) cannot see.

        Drives the ``EventList`` aldeed:tabular table's first step,
        ``tabular_getInfo``, so the published ``tabular_records`` doc carries the
        ids of every matching event and the filtered count. The table keeps to
        upcoming events unless the selector names a ``status`` (docs/sonas.md
        §6.1), so a selector that names none is sent with all of them. Pages by
        that count until all ids are collected. Read-only: a subscription, never
        a method call.

        Returns ``(ids, records_filtered)``; ``records_filtered`` is the server's
        count for ``selector`` (``len(ids)`` when the server sends none).
        """
        self._ensure()
        store = self.conn["store"]
        selector = {"status": {"$in": list(EVENT_STATUS)}, **selector}
        ids: list = []
        seen: set = set()
        records_filtered = None
        # The server caps a page at TABULAR_PAGE ids regardless of the requested
        # size, so advance ``skip`` by the batch actually returned and stop only
        # when ``recordsFiltered`` is reached or a batch brings no new id: past the
        # end, or from a server that ignored ``skip`` and would repeat itself for
        # ever. Breaking on "batch smaller than requested" would stop one page
        # early whenever the true total exceeds the server cap.
        skip = 0
        while True:
            store.pop("tabular_records", None)
            sid = ddp_sub(self.conn, "tabular_getInfo",
                          ["EventList", selector, [], skip, 200, ""])
            _drain(self.conn, 1)
            rec = next(iter(store.get("tabular_records", {}).values()), {})
            ddp_unsub(self.conn, sid)
            batch = rec.get("ids") or []
            total = rec.get("recordsFiltered")
            if total is not None:
                records_filtered = total
            fresh = [i for i in batch if i not in seen]
            if not fresh:
                break
            seen.update(fresh)
            ids.extend(fresh)
            skip += len(batch)
            if total is not None and len(ids) >= total:
                break
        return ids, records_filtered if records_filtered is not None else len(ids)

    def iter_all_event_ids(self, statuses=range(8)) -> list:
        """Every event id whose status is in ``statuses`` (the export path's
        enumeration). A thin wrapper over ``event_ids_matching`` with a
        ``{status: {$in: [...]}}`` selector."""
        ids, _ = self.event_ids_matching({"status": {"$in": list(statuses)}})
        return ids

    # -- method calls (writes, and the few read-methods) ----------------

    def call(self, method: str, *args):
        """Invoke a DDP method; ``args`` are the DDP params array (typically one
        object argument).

        A call refused for coming too fast has not run, so it is sent again once
        the wait is over; the wait is spent reading the socket, which keeps the
        server's heartbeat answered.

        Refuses while WORLD_AS_OF is set: every Sonas DDP method here is a write
        path (reads are subscriptions), and a bounded run must not mutate the
        live store. The refusal sits before ``_ensure`` so no session is even
        opened for a call that will not run.
        """
        asof.guard_write(f"call Sonas method {method}")
        self._ensure()
        for retries_left in range(RATE_LIMIT_RETRIES, -1, -1):
            try:
                return ddp_call(self.conn, method, list(args))
            except RuntimeError as e:
                error = e.args[0] if e.args and isinstance(e.args[0], dict) else {}
                code = str(error.get("error"))
                if code == "too-many-requests" and retries_left:
                    _drain(self.conn, _rate_limit_wait(error))
                    continue
                if code.endswith(".outdatedClient"):
                    why = self.conn.get("undeclared")
                    raise RuntimeError(
                        f"Sonas refused {method} as coming from an outdated client"
                        + (f"; crude could not declare a version: {why}" if why
                           else ", though crude declared the version Sonas serves")
                        + ". See docs/sonas.md §2.") from None
                raise
