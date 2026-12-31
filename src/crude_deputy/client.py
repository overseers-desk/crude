"""Deputy API client — requests-based, permanent Bearer-token auth.

Deputy's Resource API is uniform across every object, so this client is generic:
one set of operations parameterised by the object name, rather than a hand-written
pair per object. The base URL is built from the install subdomain and geo region;
the token is permanent, so there is no login or refresh.
"""

from __future__ import annotations

from crude_common import asof
from crude_common.httpapi import HttpSession
from crude_common.paging import walk

PAGE_MAX = 500  # Deputy's default and hard cap of records per page.

# Deputy's one answer for an object name it does not know and for one the
# token may not read; said so, since a probe for a guessed name cannot tell
# a missing object from a refused one by this error alone.
UNAUTHORIZED_RESOURCE = "Unauthorized resource requested!"
UNAUTHORIZED_RESOURCE_NOTE = (
    "Deputy answers this both for an object name that does not exist and for "
    "one the token may not read"
)


class DeputyClient(HttpSession):
    def __init__(self, api_token: str, install: str, geo: str):
        super().__init__(f"https://{install}.{geo}.deputy.com/api/v1")
        self.session.headers.update(
            {
                "Authorization": f"Bearer {api_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                # Suppress the response metadata envelope, keeping bodies lean.
                "dp-meta-option": "none",
            }
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _raise(self, r) -> None:
        """Surface Deputy's error shape: a non-2xx status with, usually, a JSON
        body of the form {"error": {"code": ..., "message": ...}}."""
        msg = ""
        try:
            data = r.json()
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                msg = err.get("message", "")
            elif isinstance(data, dict):
                msg = data.get("message", "")
        except ValueError:
            pass
        if msg == UNAUTHORIZED_RESOURCE:
            msg = f"{msg} ({UNAUTHORIZED_RESOURCE_NOTE})"
        raise RuntimeError(f"Deputy API error: {msg or f'HTTP {r.status_code}'}")

    # ------------------------------------------------------------------
    # Non-resource
    # ------------------------------------------------------------------

    def me(self) -> dict:
        """Return the current token owner (GET /me)."""
        return self._get("/me")

    # ------------------------------------------------------------------
    # Generic resource operations
    # ------------------------------------------------------------------

    def get_resource(self, obj: str, id: str) -> dict:
        return self._get(f"/resource/{obj}/{id}")

    def history_resource(self, obj: str, id: str) -> list:
        """The record's change log: one row per field change, with the time,
        the old and new value and who made it. A deleted record has none to
        give, and answers "Object not found" as get does."""
        return self._get(f"/resource/{obj}/{id}/HISTORY")

    @staticmethod
    def _bounded_search(search: dict) -> dict:
        """The caller's search block with the WORLD_AS_OF clause injected.

        Every Deputy object carries a ``Created`` audit field and QUERY takes
        arbitrary clauses, so the bound is enforced server-side: a record
        created after the cutoff never leaves Deputy. The clause key sits
        outside the auto-numbered f1..fn namespace the CLI builds.
        """
        b = asof.world_as_of()
        if b is None:
            return search
        bounded = dict(search or {})
        bounded["_worldAsOf"] = {"field": "Created", "type": "le", "data": b.isoformat()}
        return bounded

    def query_resource(
        self,
        obj: str,
        search: dict = None,
        sort: dict = None,
        join: list = None,
        start: int = 0,
        max_: int = PAGE_MAX,
    ) -> list:
        search = self._bounded_search(search)
        body = {"start": start, "max": max_}
        if search:
            body["search"] = search
        if sort:
            body["sort"] = sort
        if join:
            body["join"] = join
        return self._post(f"/resource/{obj}/QUERY", json=body or {})

    def info_resource(self, obj: str) -> dict:
        return self._get(f"/resource/{obj}/INFO")

    # The write verbs refuse under WORLD_AS_OF (crude_common.asof): Deputy's
    # writes do not pass through writeio.do_write, so the gate lives here.

    def create_resource(self, obj: str, data: dict) -> dict:
        asof.guard_write(f"create {obj}")
        return self._post(f"/resource/{obj}", json=data or {})

    def update_resource(self, obj: str, id: str, data: dict) -> dict:
        asof.guard_write(f"update {obj} {id}")
        return self._post(f"/resource/{obj}/{id}", json=data or {})

    def delete_resource(self, obj: str, id: str) -> dict:
        asof.guard_write(f"delete {obj} {id}")
        return self._delete(f"/resource/{obj}/{id}")

    # ------------------------------------------------------------------
    # Pagination — Deputy caps a page at 500, so walk in windows
    # ------------------------------------------------------------------

    def paginate_query(
        self,
        obj: str,
        search: dict = None,
        sort: dict = None,
        join: list = None,
        page: int = PAGE_MAX,
        start: int = 0,
        limit: int = None,
        on_page=None,
    ) -> list:
        """Every record a query matches from ``start`` on, or ``limit`` of them. Each page
        goes to ``on_page`` as it comes."""
        def fetch(count, offset):
            records = self.query_resource(
                obj, search=search, sort=sort, join=join, start=offset, max_=count)
            if on_page:
                on_page(records)
            return records

        return walk(fetch, page, offset=start, limit=limit, id_key="Id", short_page_ends=True)
