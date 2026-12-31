"""An in-memory stand-in for the Sonas DDP server, for the sonas tests.

It sits behind the client's websocket functions and answers each DDP message the
way docs/sonas.md records the live server answering, where that matters to the
client:

- ``tabular_getInfo`` publishes the ids and counts of a page, at most 100 ids
  however many are asked for (§6.1), and ``EventList`` keeps to upcoming events
  unless the selector names a ``status`` (§5).

Waiting for a message that is not coming moves the fake's own clock, so a drain
costs a test no time. Every record is made up.
"""

import json
import socket
from collections import deque
from types import SimpleNamespace

TENANT = "TENANT"
NOW_MS = 1_795_651_200_000  # 2026-11-26T00:00:00Z, the fake's today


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
        if "$gte" in want and (ms(have) is None or ms(have) < ms(want["$gte"])):
            return False
        if "$lt" in want and (ms(have) is None or ms(have) >= ms(want["$lt"])):
            return False
    return True


class FakeSonas:
    ID_CAP = 100

    def __init__(self):
        self.now = 0.0
        self.inbox = deque()     # messages the client has yet to read
        self.sent = []           # every message the client sent
        self.timeout = 0.0
        self.published = {}      # sub id -> [(collection, doc id)] to remove on unsub
        self.collections = {     # collection -> {doc id: fields}
            "events": {},
            "categories": {},
        }

    def install(self, monkeypatch):
        """Put the fake behind crude_sonas.client's websocket and clock."""
        from crude_sonas import client

        monkeypatch.setattr(client, "ws_connect", lambda: self)
        monkeypatch.setattr(client, "ws_send", lambda sock, obj: sock.send(obj))
        monkeypatch.setattr(client, "ws_recv", lambda sock: sock.recv())
        monkeypatch.setattr(client, "time", SimpleNamespace(time=lambda: self.now))
        return self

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
            return json.dumps(self.inbox.popleft())
        self.now += self.timeout
        raise socket.timeout

    # -- DDP ------------------------------------------------------------

    def say(self, **message):
        self.inbox.append(message)

    def on_connect(self, _m):
        self.say(msg="connected", session="SESSION")

    def on_pong(self, _m):
        pass

    def on_method(self, m):
        result = getattr(self, f"method_{m['method']}")(*m["params"])
        self.say(msg="result", id=m["id"], result=result)

    def on_sub(self, m):
        handler = getattr(self, f"pub_{m['name']}", None)
        if handler is None:
            self.say(msg="nosub", id=m["id"], error={
                "error": 404, "reason": f"Subscription '{m['name']}' not found"})
            return
        self.published[m["id"]] = []
        for collection, doc_id, fields in handler(*m["params"]):
            self.published[m["id"]].append((collection, doc_id))
            self.say(msg="added", collection=collection, id=doc_id, fields=fields)
        self.say(msg="ready", subs=[m["id"]])

    def on_unsub(self, m):
        for collection, doc_id in self.published.pop(m["id"], []):
            self.say(msg="removed", collection=collection, id=doc_id)
        self.say(msg="nosub", id=m["id"])

    # -- methods --------------------------------------------------------

    def method_login(self, _arg):
        self.say(msg="added", collection="users", id="ME", fields={
            "profile": {"routes": [{"tenantId": TENANT}]}})
        return {"token": "RESUME-TOKEN"}

    def method_selectTenant(self, _arg):
        return None

    # -- publications ---------------------------------------------------

    def docs(self, collection, ids):
        held = self.collections[collection]
        return [(collection, i, held[i]) for i in ids if i in held]

    def pub_categories(self, _tenant):
        return self.docs("categories", list(self.collections["categories"]))

    def pub_eventBasicInfo(self, event_id):
        return self.docs("events", [event_id])

    def pub_tabular_getInfo(self, table, selector, _sort, skip, limit, _search):
        if table != "EventList":
            raise AssertionError(f"the fake does not serve the table {table}")
        found = [i for i, doc in self.collections["events"].items() if matches(doc, selector)]
        if "status" not in selector:
            found = [i for i in found
                     if (ms(self.collections["events"][i].get("date")) or 0) >= NOW_MS]
        page = found[skip:skip + min(limit, self.ID_CAP)]
        return [("tabular_records", table, {
            "ids": page, "recordsTotal": len(found), "recordsFiltered": len(found)})]

    # -- what the tests ask afterwards ----------------------------------

    def subs(self, name):
        return [m["params"] for m in self.sent if m["msg"] == "sub" and m["name"] == name]
