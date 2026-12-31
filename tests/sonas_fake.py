"""An in-memory stand-in for the Sonas DDP server, for the sonas tests.

It sits behind the client's websocket functions and answers each DDP message the
way docs/sonas.md records the live server answering, where that matters to the
client:

- a method of the app is refused with ``<method>.outdatedClient`` until the
  connection has declared the version the index page names (§2);
- with ``rate`` set to (calls, seconds), a method over that many in the time is
  refused with ``too-many-requests`` before it has run, those that connect
  included, until more than the time has passed;
- ``tabular_getInfo`` publishes the ids and counts of a page, at most 100 ids
  however many are asked for, and ``EventList`` keeps to booked and cancelled
  events unless the selector names a ``status`` (§5);
- the data publication of a table answers the web app's request, and delivers
  nothing to one of another form; a row carries the fields asked for (§5);
- a document the client already holds is not sent again, only the fields it lacks:
  the others keep the value they first came with, as in Meteor's merge of them;
- an event's activity log is sent to 1000 entries at most, which is as many as the
  web app asks for (§6.1).

Waiting for a message that is not coming moves the fake's own clock, so a drain
costs a test no time. Every record is made up.
"""

import json
import socket
from collections import deque
from types import SimpleNamespace
from urllib.parse import quote

# Table -> the collection its rows are in, and the publication of one of them
# (docs/sonas.md §6.4).
TABLES = {
    "EventList": ("events", "eventBasicInfo"),
    "SuppliersList": ("suppliers", "supplier"),
    "ServiceList": ("services", "service"),
    "DrinksList": ("drinks", "drink"),
    "PackageList": ("price-lists", "package"),
    "TemplatesList": ("templates", "emailTemplate"),
    "VenueList": ("venues", "venue"),
    "UserList": ("users", "user"),
}
RECORD_PUBS = {pub: collection for collection, pub in TABLES.values()}

# The tables that do not count their rows: they give the rows sent so far, and one
# more while others follow (§5).
UNCOUNTED = {"EventList", "UserList"}
BOOKED_OR_CANCELLED = [1, 2, 5, 6]


def rows_so_far(sent, found):
    return sent + (sent < found)

TENANT = "TENANT"


def ms(value):
    """The milliseconds of an EJSON date, or None."""
    return value.get("$date") if isinstance(value, dict) else None


def dig(doc, path):
    for part in path.split("."):
        doc = doc.get(part) if isinstance(doc, dict) else None
    return doc


def matches(doc, selector):
    """The part of Mongo's matching the client's selectors use."""
    for path, want in selector.items():
        have = dig(doc, path)
        if not (isinstance(want, dict) and any(k.startswith("$") for k in want)):
            if have != want:
                return False
            continue
        if "$in" in want and have not in want["$in"]:
            return False
        if "$ne" in want and have == want["$ne"]:
            return False
        if "$gte" in want and (ms(have) is None or ms(have) < ms(want["$gte"])):
            return False
        if "$lt" in want and (ms(have) is None or ms(have) >= ms(want["$lt"])):
            return False
    return True


class FakeSonas:
    ID_CAP = 100
    VERSION = "4.65.1"

    def __init__(self):
        self.now = 0.0
        self.rate = None         # (calls, seconds) the rate limiter allows, or no limit
        self.window = [0.0, 0]   # when its current window began, and the calls in it
        self.token_ended = False   # a login that resumes the cached token is refused
        self.fails = {}          # method -> the error it is answered with
        self.silent = set()      # methods that are never answered
        self.dies = set()        # methods at which the connection is lost
        self.late = set()        # publications that send their documents after `ready`
        self.declared = None     # the version the connection has declared
        self.called = []         # (method, params) of every app method that ran
        self.inbox = deque()     # messages the client has yet to read
        self.sent = []           # every message the client sent
        self.timeout = 0.0
        self.uncounted = rows_so_far   # (rows sent, rows found) -> what UNCOUNTED say
        self.published = {}      # sub id -> [(collection, doc id)] it has published
        self.held = {}           # (collection, doc id) -> the fields the client holds
        self.collections = {     # collection -> {doc id: fields}
            name: {} for name in [*RECORD_PUBS.values(), "categories", "activities"]}

    def install(self, monkeypatch):
        """Put the fake behind crude_sonas.client's websocket and clock."""
        from crude_sonas import client

        monkeypatch.setattr(client, "ws_connect", lambda: self)
        monkeypatch.setattr(client, "ws_send", lambda sock, obj: sock.send(obj))
        monkeypatch.setattr(client, "ws_recv", lambda sock: sock.recv())
        monkeypatch.setattr(client, "time", SimpleNamespace(time=lambda: self.now))
        monkeypatch.setattr(client, "_index_page", self.index_page)
        return self

    def index_page(self):
        """The runtime config as Meteor writes it into the page."""
        config = quote(json.dumps({"meteorRelease": "METEOR@2.16",
                                   "PUBLIC_SETTINGS": {"version": self.VERSION}}))
        return ('<!DOCTYPE html><html><head></head><body>\n'
                '  <script type="text/javascript">__meteor_runtime_config__ = '
                f'JSON.parse(decodeURIComponent("{config}"))</script>\n</body></html>')

    # -- the socket the client holds ------------------------------------

    def settimeout(self, seconds):
        self.timeout = seconds

    def close(self):
        pass

    def send(self, obj):
        self.sent.append(obj)
        getattr(self, f"on_{obj['msg']}")(obj)

    def recv(self):
        if self.inbox:
            message = self.inbox.popleft()
            if message is None:
                raise OSError("websocket connection lost")
            return json.dumps(message)
        self.now += self.timeout
        raise socket.timeout

    # -- DDP ------------------------------------------------------------

    def say(self, **message):
        self.inbox.append(message)

    def on_connect(self, _m):
        self.declared, self.published, self.held = None, {}, {}
        self.say(msg="connected", session="SESSION")

    def on_pong(self, _m):
        pass

    def on_method(self, m):
        name, params = m["method"], m["params"]
        if name in self.dies:
            self.inbox.append(None)
            return
        if name in self.silent:
            return
        wait = self.over_the_rate()
        if wait is not None:
            self.say(msg="ping", id="HEARTBEAT")
            self.refuse(m, "too-many-requests",
                        "Error, too many requests. Please slow down. You must wait "
                        f"{wait:.0f} seconds before trying again.",
                        details={"timeToReset": wait * 1000})
            return
        if name in self.fails and "user" not in params[0]:
            self.refuse(m, *self.fails[name])
            return
        if name == "login" and self.token_ended and "resume" in params[0]:
            self.refuse(m, 403, "You've been logged out by the server. Please log in again.")
            return
        handler = getattr(self, f"method_{name}", None)
        if handler is not None:
            self.say(msg="result", id=m["id"], result=handler(*params))
            return
        if self.declared != self.VERSION:
            self.refuse(m, f"{name}.outdatedClient",
                        "Your app version is outdated. Please reload the page to get "
                        "the latest version.")
            return
        self.called.append((name, params))
        self.say(msg="result", id=m["id"])

    def over_the_rate(self):
        """Seconds until the limiter's window ends when this call is over it, else None."""
        if self.rate is None:
            return None
        calls, seconds = self.rate
        if self.now - self.window[0] > seconds:
            self.window = [self.now, 0]
        self.window[1] += 1
        return self.window[0] + seconds - self.now if self.window[1] > calls else None

    def refuse(self, m, error, reason, **more):
        self.say(msg="result", id=m["id"], error={
            "isClientSafe": True, "error": error, "reason": reason, **more})

    def on_sub(self, m):
        name, handler = m["name"], getattr(self, f"pub_{m['name']}", None)
        if name in RECORD_PUBS:
            def handler(doc_id):
                return self.docs(RECORD_PUBS[name], [doc_id])
        if handler is None:
            self.say(msg="nosub", id=m["id"], error={
                "error": 404, "reason": f"Subscription '{name}' not found"})
            return
        docs = handler(*m["params"])
        if name in self.late:
            self.say(msg="ready", subs=[m["id"]])
        for collection, doc_id, fields in docs:
            self.publish(m["id"], collection, doc_id, fields)
        if name not in self.late:
            self.say(msg="ready", subs=[m["id"]])

    def publish(self, sub_id, collection, doc_id, fields):
        self.published.setdefault(sub_id, []).append((collection, doc_id))
        held = self.held.get((collection, doc_id))
        if held is None:
            self.held[collection, doc_id] = dict(fields)
            self.say(msg="added", collection=collection, id=doc_id, fields=fields)
            return
        new = {k: v for k, v in fields.items() if k not in held}
        if new:
            held.update(new)
            self.say(msg="changed", collection=collection, id=doc_id, fields=new)

    def on_unsub(self, m):
        ended = self.published.pop(m["id"], [])
        still = {doc for docs in self.published.values() for doc in docs}
        for collection, doc_id in ended:
            if (collection, doc_id) not in still:
                del self.held[collection, doc_id]
                self.say(msg="removed", collection=collection, id=doc_id)
        self.say(msg="nosub", id=m["id"])

    # -- methods --------------------------------------------------------

    def method_login(self, _arg):
        self.publish("the login", "users", "ME", {
            "profile": {"firstname": "Me", "routes": [{"tenantId": TENANT}]},
            "seenTours": ["sent with the login"]})
        return {"token": "RESUME-TOKEN"}

    def method_selectTenant(self, _arg):
        return None

    def method_setClientVersion(self, arg):
        self.declared = arg["version"]

    # -- publications ---------------------------------------------------

    def docs(self, collection, ids):
        held = self.collections[collection]
        return [(collection, i, held[i]) for i in ids if i in held]

    def pub_categories(self, _tenant):
        return self.docs("categories", list(self.collections["categories"]))

    def pub_eventActivities(self, _event_id, limit):
        return self.docs("activities", list(self.collections["activities"])[-min(limit, 1000):])

    def pub_tabular_genericPub(self, table, *asked):
        return [] if table in ("UserList", "EventList") else self.rows(table, *asked)

    def pub_usersWithLastLogin(self, table, *asked):
        return self.rows(table, *asked)

    def pub_eventsComposite(self, table, *asked):
        return self.rows(table, *asked)

    def rows(self, table, *asked):
        """What the data publication of a table sends, asked (ids, fields, selector)."""
        if len(asked) != 3:
            return []
        ids, fields, selector = asked
        return [(collection, i, {k: v for k, v in doc.items() if k in fields})
                for collection, i, doc in self.docs(TABLES[table][0], ids)
                if matches({**doc, "_id": i}, selector)]

    def pub_tabular_getInfo(self, table, selector, sort, skip, limit, _search, _refresh=0):
        if table == "EventList":
            selector = {"status": {"$in": BOOKED_OR_CANCELLED}, **selector}
        docs = self.collections[TABLES[table][0]]
        found = [i for i, doc in docs.items() if matches({**doc, "_id": i}, selector)]
        for path, _asc in reversed(sort):
            found.sort(key=lambda i: str(dig(docs[i], path) or ""))
        page = found[skip:skip + min(limit, self.ID_CAP)]
        count = len(found)
        if table in UNCOUNTED:
            count = self.uncounted(skip + len(page), count)
        return [("tabular_records", table, {
            "ids": page, "recordsTotal": count, "recordsFiltered": count})]

    # -- what the tests ask afterwards ----------------------------------

    def subs(self, name):
        return [m["params"] for m in self.sent if m["msg"] == "sub" and m["name"] == name]

    def methods(self):
        return [m["method"] for m in self.sent if m["msg"] == "method"]
