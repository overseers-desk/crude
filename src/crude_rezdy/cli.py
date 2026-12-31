"""Typer CLI for the Rezdy Supplier API: crude-rezdy."""

import json
import sys
from datetime import date, datetime, time, timedelta, timezone as _utc
from itertools import islice
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import typer
from rich.console import Console
from rich.table import Table

from crude_common import asof
from crude_common.claude_command import register_claude_command
from crude_common.config import (
    account,
    configured_timezone,
    find_config,
    read_config,
    resolve_account,
    resolve_base_dn,
    s,
)
from crude_common.ldif import LdifSink, PersonMap
from crude_common.localtime import format_local, localize, parse_iso_utc
from crude_common.output import emit_list, emit_record, note_full_page
from crude_common.paging import each, every_record, read_list, walk
from crude_common.writeio import do_write, merge_update, read_data

app = typer.Typer(
    help="crude-rezdy — Rezdy Supplier API (products, availability, bookings, and more).",
    # A traceback must not print frame locals: they hold the config's secrets.
    pretty_exceptions_show_locals=False,
)
product_app = typer.Typer(help="Rezdy products — list, get, create, update, delete, image-add, image-remove, pickups.")
availability_app = typer.Typer(help="Rezdy availability (sessions) — list, create, update, delete, batch.")
booking_app = typer.Typer(help="Rezdy bookings — list, cancellations, get, quote, create, update, cancel.")
customer_app = typer.Typer(help="Rezdy customers — list, get, create, delete.")
extra_app = typer.Typer(help="Rezdy extras (add-ons) — list, get, create, update, delete.")
pickup_app = typer.Typer(help="Rezdy pickup lists — list, get, create, update, delete.")
category_app = typer.Typer(help="Rezdy categories (and their product membership) — list, get, products, add-product, remove-product.")
rate_app = typer.Typer(help="Rezdy rates (and their product membership) — list, get, add-product, remove-product.")
resource_app = typer.Typer(help="Rezdy resources (and their session assignment) — list, sessions, for-session, add-session, remove-session.")
manifest_app = typer.Typer(help="Rezdy manifest / check-in — order-status, order-set, order-remove, session-status, session-set, session-remove.")
voucher_app = typer.Typer(help="Rezdy vouchers (read-only) — list, get.")
company_app = typer.Typer(help="Rezdy company (read-only) — get, find.")
app.add_typer(product_app, name="product")
app.add_typer(availability_app, name="availability")
app.add_typer(booking_app, name="booking")
app.add_typer(customer_app, name="customer")
app.add_typer(extra_app, name="extra")
app.add_typer(pickup_app, name="pickup-list")
app.add_typer(category_app, name="category")
app.add_typer(rate_app, name="rate")
app.add_typer(resource_app, name="resource")
app.add_typer(manifest_app, name="manifest")
app.add_typer(voucher_app, name="voucher")
app.add_typer(company_app, name="company")
console = Console()

register_claude_command(app)


def _parse_timezone(rezdy: dict) -> ZoneInfo:
    """Return the account's timezone as a ZoneInfo, erroring if unset or unknown.

    A timezone is a required field on a rezdy account: every date a user types is
    meant as that account's operational day, so crude needs the zone to read it
    correctly. The requirement is enforced wherever a rezdy client is built, not
    deferred to a particular filter, since date-bearing queries are plentiful and
    a missing zone is a config error regardless of which one is run.
    """
    name = rezdy.get("timezone")
    if not name:
        which = f"[rezdy.{account()}]" if account() else "[rezdy]"
        typer.echo(
            f"Error: {which} must set a timezone (IANA name, e.g. "
            f"\"Australia/Brisbane\"); rezdy reads typed dates as the account's "
            f"operational day.",
            err=True,
        )
        raise typer.Exit(1)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        typer.echo(f"Error: unknown timezone '{name}' in rezdy config.", err=True)
        raise typer.Exit(1)


def _make_client(config: dict):
    from crude_rezdy.client import RezdyClient
    rezdy = resolve_account(config, "rezdy", account())
    api_key = rezdy.get("api_key")
    if not api_key:
        typer.echo("Error: config.toml must contain [rezdy] api_key.", err=True)
        raise typer.Exit(1)
    _parse_timezone(rezdy)  # required field; fail early if missing or unknown
    environment = rezdy.get("environment", "production")
    return RezdyClient(api_key, environment=environment)


def _client():
    """The configured rezdy client for the selected account."""
    return _make_client(read_config(find_config()))


def _account_timezone(config: dict) -> ZoneInfo:
    """The selected rezdy account's timezone: typed dates and times are read in
    it, and times are shown in it."""
    return _parse_timezone(resolve_account(config, "rezdy", account()))


_UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _bound_utc(value: Optional[str], tz: ZoneInfo, *, end: bool,
               flag: str = "--from") -> Optional[str]:
    """Return a typed bound as a UTC ...Z instant, read in the account's zone
    unless it carries Z or an offset.

    Rezdy reads a bare date as midnight UTC, which in Brisbane is 10:00, so the
    typed day sent raw is not the account's day. The ...Z form also compares
    correctly, as a string, against Rezdy's own ...Z stamps.
    """
    if not value:
        return None
    text = value.strip()
    instant = None
    if len(text) == 10:
        try:
            instant = datetime.combine(date.fromisoformat(text),
                                       time(23, 59, 59) if end else time(0, 0), tzinfo=tz)
        except ValueError:
            pass
    elif "T" in text or " " in text:
        instant = parse_iso_utc(text.replace(" ", "T", 1), assume=tz)
    if instant is None:
        typer.echo(f"Error: {flag} '{value}' is neither a date (YYYY-MM-DD) nor an "
                   f"ISO 8601 time.", err=True)
        raise typer.Exit(1)
    return instant.astimezone(_utc.utc).strftime(_UTC_FMT)


def _second_before(instant: Optional[str]) -> Optional[str]:
    """One second before a ...Z instant.

    Rezdy's updatedSince leaves out a booking stamped exactly at its value, so
    asking from a second earlier keeps the typed bound inclusive.
    """
    if not instant:
        return None
    return (parse_iso_utc(instant) - timedelta(seconds=1)).strftime(_UTC_FMT)


# The UTC instants a product, a booking or a voucher carries at its top level.
_STAMPS = ("dateCreated", "dateConfirmed", "datePaid", "dateReconciled", "dateUpdated",
           "issueDate", "expiryDate")


def _show(item, output_json: bool, ldif: Optional[LdifSink] = None) -> None:
    """Print one record: raw for --json and LDIF, otherwise with its timestamps
    in the account's timezone."""
    if not output_json and ldif is None:
        item = localize(item, _STAMPS, tz=_account_timezone(read_config(find_config())))
    emit_record(item, output_json, ldif=ldif)


def _local_day(stamp, tz: ZoneInfo) -> str:
    """The account-local calendar day of a Rezdy UTC stamp, for table columns."""
    instant = parse_iso_utc(stamp)
    return instant.astimezone(tz).strftime("%Y-%m-%d") if instant else s(stamp)[:10]


def _local_bound(value: Optional[str], *, end: bool) -> Optional[str]:
    """A typed local bound in Rezdy's 'YYYY-MM-DD HH:mm:ss' form; a bare date is the whole day."""
    if not value:
        return None
    text = value.strip()
    if len(text) == 10:
        return f"{text} {'23:59:59' if end else '00:00:00'}"
    return text.replace("T", " ", 1)


# ----------------------------------------------------------------------
# Booking-display helpers (for the bespoke booking/cancellation tables)
# ----------------------------------------------------------------------


def _customer_name(booking: dict) -> str:
    customer = booking.get("customer") or {}
    name = " ".join(p for p in (customer.get("firstName"), customer.get("lastName")) if p)
    return name or s(customer.get("email"))


def _refund_count(booking: dict) -> int:
    return sum(
        1 for p in booking.get("payments", [])
        if p.get("amount", 0) < 0 or "REFUND" in p.get("type", "").upper()
    )


def _first_item(booking: dict) -> dict:
    items = booking.get("items") or []
    return items[0] if items else {}


def _read(fetch, page: int, fetch_all: bool, limit: Optional[int], offset: int = 0,
          keep=None) -> list:
    """read_list over Rezdy, which fills a page of 100 whenever it has the records.

    ``keep`` is a condition that Rezdy cannot be given. It is applied as the records
    come, so that ``page``, ``limit`` and ``offset`` count the ones that meet it.
    """
    if keep is None:
        return read_list(fetch, page, fetch_all=fetch_all, limit=limit, offset=offset,
                         short_page_ends=True)
    wanted = None if every_record(fetch_all, limit) else page if limit is None else limit
    first = 0 if fetch_all else offset
    items = list(islice(filter(keep, each(fetch, short_page_ends=True)),
                        first, None if wanted is None else first + wanted))
    note_full_page(len(items), page, fetch_all, limit)
    return items


def _note_a_hundred(items: list, what: str) -> None:
    """Say on stderr that a list of 100 may go on. Rezdy cuts off there the lists it does
    not page, and nothing shows whether this is one of them."""
    if len(items) >= 100:
        typer.echo(f"Note: {len(items)} {what} came back. Rezdy cuts some lists off at 100 "
                   "without a word, so there may be more.", err=True)


def _updated_by(until: Optional[str], since: Optional[str]):
    """The condition that a booking was last updated by ``until``, or None for no such
    bound. Rezdy takes only a lower one. A booking never updated carries no dateUpdated
    and is outside any update window."""
    if not until:
        return None
    if not since:
        typer.echo("Rezdy takes no upper bound on updates, so the bookings are read until "
                   "the list is full, or to the last one. A lower bound makes that shorter.",
                   err=True)
    return lambda booking: bool(booking.get("dateUpdated")) and booking["dateUpdated"] <= until


# ----------------------------------------------------------------------
# Products
# ----------------------------------------------------------------------


@product_app.command("list")
def list_products(
    search: Optional[str] = typer.Option(None, "--search", help="Filter by name, product code, or internal code."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 20)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List products."""
    client = _client()
    try:
        items = _read(
            lambda count, start: client.list_products(search=search, limit=count, offset=start),
            20, fetch_all, limit, offset)
    except Exception as e:
        typer.echo(f"Error fetching products: {e}", err=True)
        raise typer.Exit(1)
    items = asof.current_state(items, "products")
    emit_list(items, [
        ("Code", "productCode"),
        ("Name", "name"),
        ("Type", "productType"),
        ("Price", "advertisedPrice"),
    ], "product", output_json)


@product_app.command("get")
def get_product(
    product_code: str = typer.Argument(..., help="Product code (e.g. 'P12345')."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single product."""
    client = _client()
    try:
        item = client.get_product(product_code)
    except Exception as e:
        typer.echo(f"Error fetching product {product_code}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this product")
    _show(item, output_json)


@product_app.command("create")
def create_product(
    data: Optional[str] = typer.Option(None, "--data", help="Product object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Create a product from a JSON body."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.create_product(body), "create product",
              confirm="Create this product?", yes=yes, output_json=output_json)


@product_app.command("update")
def update_product(
    product_code: str = typer.Argument(..., help="Product code to update."),
    name: Optional[str] = typer.Option(None, "--name", help="Set the product name."),
    terms: Optional[str] = typer.Option(None, "--terms", help="Set the product's terms & conditions."),
    data: Optional[str] = typer.Option(None, "--data", help="Partial JSON overlaying the fetched product."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON overlay from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Update a product (read-merge-write).

    The current product is fetched, the supplied flags and --data overlay it, and
    the merged object is written back, so a single field (e.g. --terms) changes
    without dropping the rest.
    """
    client = _client()
    flags = {"name": name, "terms": terms}
    merge_update(
        lambda: client.get_product(product_code),
        lambda merged: client.update_product(product_code, merged),
        data, file, flags, f"update product {product_code}", yes, output_json,
    )


@product_app.command("delete")
def delete_product(
    product_code: str = typer.Argument(..., help="Product code to delete."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Delete a product."""
    client = _client()
    do_write(lambda: client.delete_product(product_code), f"delete product {product_code}",
              confirm=f"Delete product {product_code}?", yes=yes, output_json=output_json)


@product_app.command("image-add")
def add_product_image(
    product_code: str = typer.Argument(..., help="Product code."),
    data: Optional[str] = typer.Option(None, "--data", help="Image object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Add an image to a product."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.add_product_image(product_code, body),
              f"add image to {product_code}", yes=yes, output_json=output_json)


@product_app.command("image-remove")
def remove_product_image(
    product_code: str = typer.Argument(..., help="Product code."),
    image_id: str = typer.Argument(..., help="Image id to remove."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Remove an image from a product."""
    client = _client()
    do_write(lambda: client.delete_product_image(product_code, image_id),
              f"remove image {image_id} from {product_code}",
              confirm=f"Remove image {image_id} from {product_code}?", yes=yes, output_json=output_json)


@product_app.command("pickups")
def product_pickups(
    product_code: str = typer.Argument(..., help="Product code."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List a product's pickup locations."""
    client = _client()
    try:
        items = client.get_product_pickups(product_code)
    except Exception as e:
        typer.echo(f"Error fetching pickups: {e}", err=True)
        raise typer.Exit(1)
    _note_a_hundred(items, "pickups")
    items = asof.current_state(items, "product pickups")
    emit_list(items, [
        ("Name", "locationName"),
        ("Address", "address"),
        ("Pickup time", "pickupTime"),
    ], "pickup", output_json)




# ----------------------------------------------------------------------
# Availability (sessions)
# ----------------------------------------------------------------------


@availability_app.command("list")
def list_availability(
    product: Optional[List[str]] = typer.Option(None, "--product", help="Product code to check availability for; repeat for several."),
    all_products: bool = typer.Option(False, "--all-products", help="Every product of the account (instead of --product)."),
    from_: str = typer.Option(..., "--from", help="Start of range, local time 'YYYY-MM-DD HH:mm:ss'."),
    to: str = typer.Option(..., "--to", help="End of range, local time 'YYYY-MM-DD HH:mm:ss'."),
    min_availability: Optional[int] = typer.Option(None, "--min-availability", help="Only sessions with at least this many seats."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (per product; default 100)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip (per product)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page of each product (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List availability sessions for one or more products within a date range.

    Several products (--product repeated, or --all-products) are listed as one
    set of sessions, each carrying its productCode.
    """
    if bool(product) == all_products:
        raise typer.BadParameter("give --product (repeat it for several) or --all-products, not both or neither")
    if asof.active():
        # Availability is a live seat count. Rezdy keeps no history of past
        # remaining-seats, so a window reaching at/past the cutoff is
        # unanswerable as of then and refuses; a window fully before it is
        # served, but the counts are still today's inventory, disclosed below.
        bound = asof.world_as_of()
        tz = _account_timezone(read_config(find_config()))
        try:
            end_local = datetime.strptime(to, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        except (TypeError, ValueError):
            end_local = None
        if end_local is None or end_local.astimezone(_utc.utc) > bound:
            asof.refuse("availability is a live seat count; a window at or past "
                        "the cutoff has no as-of answer")
    from crude_rezdy.client import AVAILABILITY_PAGE

    client = _client()
    try:
        codes = list(client.product_names()) if all_products else list(dict.fromkeys(product))
        items, longest = [], 0
        fetch_all = fetch_all or all_products
        wanted = None if every_record(fetch_all, limit) else 100 if limit is None else limit
        for code in codes:
            sessions = walk(
                lambda count, start, code=code: client.list_availability(
                    code, from_, to, min_availability=min_availability,
                    limit=count, offset=start),
                AVAILABILITY_PAGE, offset=0 if fetch_all else offset, limit=wanted,
                short_page_ends=True)
            items.extend(sessions)
            longest = max(longest, len(sessions))
    except Exception as e:
        typer.echo(f"Error fetching availability: {e}", err=True)
        raise typer.Exit(1)
    note_full_page(longest, 100, fetch_all, limit)
    items = asof.current_state(items, "availability (seat counts are live values)")
    if not output_json and len(codes) == 1:
        # Confirm which product the code names, resolving best-effort.
        try:
            label = client.product_names().get(codes[0])
        except Exception:
            label = None
        typer.echo(f"Product: {label} ({codes[0]})" if label else f"Product: {codes[0]}")
    columns = [
        ("Session ID", "id"),
        ("Start", "startTimeLocal"),
        ("End", "endTimeLocal"),
        ("Seats", "seatsAvailable"),
    ]
    if len(codes) > 1:
        columns.insert(0, ("Product", "productCode"))
    emit_list(items, columns, "session", output_json, header_style="bold green")


@availability_app.command("create")
def create_availability(
    data: Optional[str] = typer.Option(None, "--data", help="Session object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Create an availability session from a JSON body."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.create_availability(body), "create session",
              confirm="Create this session?", yes=yes, output_json=output_json)


@availability_app.command("update")
def update_availability(
    product: str = typer.Option(..., "--product", help="Product code the session belongs to."),
    start_local: str = typer.Option(..., "--start-local", help="Session start, local time 'YYYY-MM-DD HH:mm:ss'."),
    data: Optional[str] = typer.Option(None, "--data", help="Full session object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Update an availability session (keyed by product and local start time)."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.update_availability(product, start_local, body),
              f"update session {product} @ {start_local}",
              confirm=f"Update session {product} @ {start_local}?",
              yes=yes, output_json=output_json)


@availability_app.command("delete")
def delete_availability(
    product: str = typer.Option(..., "--product", help="Product code the session belongs to."),
    start_local: str = typer.Option(..., "--start-local", help="Session start, local time 'YYYY-MM-DD HH:mm:ss'."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Delete an availability session (keyed by product and local start time)."""
    client = _client()
    do_write(lambda: client.delete_availability(product, start_local),
              f"delete session {product} @ {start_local}",
              confirm=f"Delete session {product} @ {start_local}?", yes=yes, output_json=output_json)


@availability_app.command("batch")
def batch_availability(
    data: Optional[str] = typer.Option(None, "--data", help="Batch object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Batch-update availability from a JSON body."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.batch_availability(body), "batch availability update",
              confirm="Apply this batch availability update?", yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Bookings
# ----------------------------------------------------------------------


@booking_app.command("list")
def list_bookings(
    status: Optional[str] = typer.Option(None, "--status", help="Filter by order status (e.g. CONFIRMED, CANCELLED)."),
    search: Optional[str] = typer.Option(None, "--search", help="Prefix search on a customer name or a payment/voucher code. Slow: prefer the other filters. An order number is `booking get`; an agent code is --source-channel."),
    product: Optional[List[str]] = typer.Option(None, "--product", help="Filter by product code; repeat for several."),
    from_: Optional[str] = typer.Option(None, "--from", help="Tour starts on or after this day or time (account-local unless it carries an offset)."),
    to: Optional[str] = typer.Option(None, "--to", help="Tour starts on or before this day or time (a bare date covers the whole day)."),
    created_from: Optional[str] = typer.Option(None, "--created-from", help="Created on or after this day or time (account-local unless it carries an offset)."),
    created_to: Optional[str] = typer.Option(None, "--created-to", help="Created on or before this day or time (a bare date covers the whole day)."),
    updated_from: Optional[str] = typer.Option(None, "--updated-from", help="Last updated on or after this day or time; never-updated bookings are left out."),
    updated_to: Optional[str] = typer.Option(None, "--updated-to", help="Last updated on or before this day or time. Rezdy takes no such bound, so bookings are read until enough lie inside it."),
    source_channel: Optional[str] = typer.Option(None, "--source-channel", help="Bookings made by this agent, by the agent code on Rezdy's agents screen."),
    reseller_reference: Optional[str] = typer.Option(None, "--reseller-reference", help="Bookings carrying this reseller reference (the agent's own booking number)."),
    role: Optional[str] = typer.Option(None, "--role", help="Bookings where this account is RESELLER, SUPPLIER, or ALL (default: the role of the account's plan)."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 20)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages automatically (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List bookings.

    Dates are the account's operational day, so --from 2026-05-25 --to 2026-05-25
    lists that day's tours; a time without an offset is account-local as well.
    Use --updated-from / --updated-to to filter by when the booking was last
    modified (e.g. when it was cancelled).
    """
    config = read_config(find_config())
    client = _make_client(config)
    tz = _account_timezone(config)

    if role and role.upper() not in ("RESELLER", "SUPPLIER", "ALL"):
        typer.echo(f"Error: --role must be RESELLER, SUPPLIER or ALL, not '{role}'.", err=True)
        raise typer.Exit(1)
    tour_from = _bound_utc(from_, tz, end=False, flag="--from")
    tour_to = _bound_utc(to, tz, end=True, flag="--to")
    made_from = _bound_utc(created_from, tz, end=False, flag="--created-from")
    made_to = _bound_utc(created_to, tz, end=True, flag="--created-to")
    changed_from = _bound_utc(updated_from, tz, end=False, flag="--updated-from")
    changed_to = _bound_utc(updated_to, tz, end=True, flag="--updated-to")

    # WORLD_AS_OF acts on knowledge time: creation is bounded server-side via
    # maxDateCreated (clamped or injected), the update side is post-filtered.
    # Tour time (--from/--to) is the domain timeline and stays user-controlled:
    # a tour next week booked before the cutoff is legitimately visible.
    asof.check_window_start(made_from, "--created-from")
    kwargs = dict(
        order_status=status,
        search=search,
        product_code=product or None,
        min_tour_start=tour_from,
        max_tour_start=tour_to,
        min_date_created=made_from,
        max_date_created=asof.clamp_upper_iso(made_to),
        # Rezdy applies the lower update bound itself, so every page is in range.
        updated_since=_second_before(changed_from),
        reseller_reference=reseller_reference,
        source_channel=source_channel,
        role=role.upper() if role else None,
    )

    try:
        items = _read(
            lambda count, start: client.list_bookings(limit=count, offset=start, **kwargs),
            20, fetch_all, limit, offset,
            keep=_updated_by(asof.clamp_upper_iso(changed_to) if changed_to else None,
                             changed_from))
    except Exception as e:
        typer.echo(f"Error fetching bookings: {e}", err=True)
        raise typer.Exit(1)

    # Belt and braces on creation, plus the mutated-after-cutoff flag.
    items = asof.bound_records(items, "dateCreated", "dateUpdated", what="booking")

    if output_json:
        typer.echo(json.dumps(items, indent=2))
        return

    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("Order", style="dim")
    table.add_column("Status")
    table.add_column("Customer")
    table.add_column("Product")
    table.add_column("Session")
    table.add_column("Paid/Total", justify="right")
    table.add_column("Updated")

    for item in items:
        first = _first_item(item)
        paid_total = f"{s(item.get('totalPaid'))}/{s(item.get('totalAmount'))} {s(item.get('totalCurrency'))}".strip()
        table.add_row(
            s(item.get("orderNumber")),
            s(item.get("status")),
            _customer_name(item),
            s(first.get("productName", ""))[:35],
            s(first.get("startTimeLocal", ""))[:16],
            paid_total,
            _local_day(item.get("dateUpdated"), tz),
        )

    console.print(table)
    typer.echo(f"\n{len(items)} booking(s) found.")


@booking_app.command("cancellations")
def list_cancellations(
    from_: Optional[str] = typer.Option(None, "--from", help="Cancelled on or after this day or time (account-local unless it carries an offset)."),
    to: Optional[str] = typer.Option(None, "--to", help="Cancelled on or before this day or time (a bare date covers the whole day)."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100; ignored when --all is set)."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch all pages automatically."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List cancelled bookings, filtered by when the cancellation occurred.

    --from and --to filter against the cancellation date (dateUpdated), not the
    session date. --from is applied by Rezdy. --to is applied here as the bookings
    come, so with --to alone every cancellation may be read to find the ones shown.
    """
    config = read_config(find_config())
    client = _make_client(config)
    tz = _account_timezone(config)
    lo = _bound_utc(from_, tz, end=False, flag="--from")
    typed_hi = _bound_utc(to, tz, end=True, flag="--to")
    if lo:
        asof.check_window_start(lo, "--from")

    # A cancellation is dated by when it occurred (dateUpdated); one that
    # occurred after the cutoff had not happened in the bounded world, so the
    # upper filter is clamped to the bound (and applied even with no --to).
    hi = asof.clamp_upper_iso(typed_hi)
    try:
        items = _read(
            lambda count, start: client.list_bookings(
                order_status="CANCELLED", updated_since=_second_before(lo),
                limit=count, offset=start),
            100, fetch_all, limit, keep=_updated_by(hi, lo))
    except Exception as e:
        typer.echo(f"Error fetching cancellations: {e}", err=True)
        raise typer.Exit(1)

    items = asof.bound_records(items, "dateCreated", what="cancellation")

    if output_json:
        typer.echo(json.dumps(items, indent=2))
        return

    table = Table(show_header=True, header_style="bold red")
    table.add_column("Order", style="dim")
    table.add_column("Customer")
    table.add_column("Product")
    table.add_column("Session")
    table.add_column("Cancelled On")
    table.add_column("Paid/Total", justify="right")
    table.add_column("Refunds", justify="right")
    table.add_column("Notes")

    for item in items:
        first = _first_item(item)
        paid_total = f"{s(item.get('totalPaid'))}/{s(item.get('totalAmount'))} {s(item.get('totalCurrency'))}".strip()
        notes = (item.get("internalNotes") or "").strip()
        table.add_row(
            s(item.get("orderNumber")),
            _customer_name(item),
            s(first.get("productName", ""))[:35],
            s(first.get("startTimeLocal", ""))[:16],
            _local_day(item.get("dateUpdated"), tz),
            paid_total,
            str(_refund_count(item)),
            notes[:60],
        )

    console.print(table)
    typer.echo(f"\n{len(items)} cancellation(s) found.")


@booking_app.command("get")
def get_booking(
    order_number: str = typer.Argument(..., help="Order number (e.g. 'R123456')."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single booking."""
    client = _client()
    try:
        item = client.get_booking(order_number)
    except Exception as e:
        typer.echo(f"Error fetching booking {order_number}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.check_record(item, "dateCreated", "dateUpdated", what="booking")
    _show(item, output_json)


@booking_app.command("quote")
def quote_booking(
    data: Optional[str] = typer.Option(None, "--data", help="Booking object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the quote."),
):
    """Quote a booking's price without creating or charging it."""
    client = _client()
    body = read_data(data, file)
    try:
        result = client.quote_booking(body)
    except Exception as e:
        typer.echo(f"Error quoting booking: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(result, indent=2, default=str))


@booking_app.command("create")
def create_booking(
    data: Optional[str] = typer.Option(None, "--data", help="Booking object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    no_notify: bool = typer.Option(False, "--no-notify", help="Suppress Rezdy's customer/supplier emails (asks for confirmation; --yes does not skip it)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Create a booking from a JSON body.

    sendNotifications is true, so Rezdy emails the customer as it normally does.
    --no-notify, or sendNotifications=false in the body, suppresses the emails
    only after a confirmation that defaults to no; --yes does not answer it.
    """
    client = _client()
    body = read_data(data, file)
    suppress = no_notify or not body.get("sendNotifications", True)
    body["sendNotifications"] = not suppress
    if suppress:
        asof.refuse_write_cli("create booking")
        typer.confirm("Notifications are off: Rezdy will NOT email the customer about this booking. "
                      "Create it without emails?", default=False, abort=True)
    do_write(lambda: client.create_booking(body), "create booking",
              confirm="Create this booking? (a real order)", yes=yes, output_json=output_json)


@booking_app.command("update")
def update_booking(
    order_number: str = typer.Argument(..., help="Order number to update."),
    data: Optional[str] = typer.Option(None, "--data", help="Partial JSON (the API accepts status, customer, participants)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Update a booking (status, customer, or participants)."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.update_booking(order_number, body),
              f"update booking {order_number}", confirm=f"Update booking {order_number}?",
              yes=yes, output_json=output_json)


@booking_app.command("cancel")
def cancel_booking(
    order_number: str = typer.Argument(..., help="Order number to cancel."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Cancel a booking."""
    client = _client()
    do_write(lambda: client.cancel_booking(order_number), f"cancel booking {order_number}",
              confirm=f"Cancel booking {order_number}?", yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Customers
# ----------------------------------------------------------------------


# How a Rezdy customer record maps onto inetOrgPerson for LDIF export. Rezdy
# customers carry no creation or modification timestamps of their own (unlike
# bookings), so createdDateTime/modifiedDateTime are left unset.
CUSTOMER_PM = PersonMap(
    attrs={
        "givenName": "firstName",
        "sn": "lastName",
        "mail": "email",
        "telephoneNumber": "phone",
    },
    id_key="id",
)


def _customer_sink(config: dict) -> LdifSink:
    rezdy_cfg = resolve_account(config, "rezdy", account())
    return LdifSink(CUSTOMER_PM, "rezdy",
                    configured_timezone(config, rezdy_cfg), resolve_base_dn(config))


@customer_app.command("list")
def list_customers(
    search: Optional[str] = typer.Option(None, "--search", help="Filter by name or email."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 20)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
    ldif: bool = typer.Option(False, "--ldif", help="Output LDIF (inetOrgPerson) instead of a table."),
):
    """List customers."""
    config = read_config(find_config())
    client = _make_client(config)
    try:
        items = _read(
            lambda count, start: client.list_customers(search=search, limit=count, offset=start),
            20, fetch_all, limit, offset)
    except Exception as e:
        typer.echo(f"Error fetching customers: {e}", err=True)
        raise typer.Exit(1)
    items = asof.current_state(items, "customers")
    emit_list(items, [
        ("ID", "id"),
        ("Name", lambda c: " ".join(p for p in (c.get("firstName"), c.get("lastName")) if p)),
        ("Email", "email"),
        ("Phone", "phone"),
    ], "customer", output_json, ldif=_customer_sink(config) if ldif else None)


@customer_app.command("get")
def get_customer(
    customer_id: str = typer.Argument(..., help="Customer id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
    ldif: bool = typer.Option(False, "--ldif", help="Output LDIF (inetOrgPerson) instead of a table."),
):
    """Show a single customer."""
    config = read_config(find_config())
    client = _make_client(config)
    try:
        item = client.get_customer(customer_id)
    except Exception as e:
        typer.echo(f"Error fetching customer {customer_id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this customer")
    _show(item, output_json, ldif=_customer_sink(config) if ldif else None)


@customer_app.command("create")
def create_customer(
    data: Optional[str] = typer.Option(None, "--data", help="Customer object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Create a customer from a JSON body."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.create_customer(body), "create customer",
              confirm="Create this customer?", yes=yes, output_json=output_json)


@customer_app.command("delete")
def delete_customer(
    customer_id: str = typer.Argument(..., help="Customer id to delete."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Delete a customer."""
    client = _client()
    do_write(lambda: client.delete_customer(customer_id), f"delete customer {customer_id}",
              confirm=f"Delete customer {customer_id}?", yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Extras
# ----------------------------------------------------------------------


@extra_app.command("list")
def list_extras(
    search: Optional[str] = typer.Option(None, "--search", help="Filter by extra name (a prefix, any case); omit for all."),
    fetch_all: bool = typer.Option(False, "--all", help="Reach past Rezdy's 100, which it does not page: each first letter and digit is searched in turn (about 40 requests)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List extras (add-ons).

    Rezdy returns at most 100 extras and cannot page the list. A list that
    reaches 100 is therefore probably cut short; --all searches each first
    letter and digit to reach the rest.
    """
    from crude_rezdy.client import EXTRA_CAP
    client = _client()
    try:
        if fetch_all:
            items, capped = client.all_extras(search=search or "")
        else:
            items, capped = client.list_extras(search=search or ""), []
    except Exception as e:
        typer.echo(f"Error fetching extras: {e}", err=True)
        raise typer.Exit(1)
    if capped:
        typer.echo("Warning: more than 100 extras start with " + ", ".join(repr(c) for c in capped)
                   + "; some are missing.", err=True)
    elif not fetch_all and len(items) >= EXTRA_CAP:
        typer.echo(f"Note: Rezdy lists at most {EXTRA_CAP} extras and has no paging, so this list "
                   "may be cut short; add --all to reach the rest.", err=True)
    elif fetch_all and len(items) >= EXTRA_CAP:
        typer.echo("Note: --all gets past Rezdy's 100 by searching each letter and digit in turn. An "
                   "extra whose name has something else there, such as a space, an accent or a "
                   "sign, may be missing.", err=True)
    items = asof.current_state(items, "extras")
    emit_list(items, [
        ("ID", "id"),
        ("Name", "name"),
        ("Price", "price"),
        ("Type", "extraPriceType"),
    ], "extra", output_json)


@extra_app.command("get")
def get_extra(
    extra_id: str = typer.Argument(..., help="Extra id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single extra."""
    client = _client()
    try:
        item = client.get_extra(extra_id)
    except Exception as e:
        typer.echo(f"Error fetching extra {extra_id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this extra")
    _show(item, output_json)


@extra_app.command("create")
def create_extra(
    data: Optional[str] = typer.Option(None, "--data", help="Extra object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Create an extra from a JSON body."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.create_extra(body), "create extra",
              confirm="Create this extra?", yes=yes, output_json=output_json)


@extra_app.command("update")
def update_extra(
    extra_id: str = typer.Argument(..., help="Extra id to update."),
    name: Optional[str] = typer.Option(None, "--name", help="Set the extra name."),
    data: Optional[str] = typer.Option(None, "--data", help="Partial JSON overlaying the fetched extra."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON overlay from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Update an extra (read-merge-write)."""
    client = _client()
    merge_update(
        lambda: client.get_extra(extra_id),
        lambda merged: client.update_extra(extra_id, merged),
        data, file, {"name": name}, f"update extra {extra_id}", yes, output_json,
    )


@extra_app.command("delete")
def delete_extra(
    extra_id: str = typer.Argument(..., help="Extra id to delete."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Delete an extra."""
    client = _client()
    do_write(lambda: client.delete_extra(extra_id), f"delete extra {extra_id}",
              confirm=f"Delete extra {extra_id}?", yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Pickup lists
# ----------------------------------------------------------------------


@pickup_app.command("list")
def list_pickup_lists(
    search: Optional[str] = typer.Option(None, "--search", help="Filter by pickup-list name; omit for all."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List pickup lists."""
    client = _client()
    try:
        items = client.list_pickup_lists(search=search or "")
    except Exception as e:
        typer.echo(f"Error fetching pickup lists: {e}", err=True)
        raise typer.Exit(1)
    _note_a_hundred(items, "pickup lists")
    items = asof.current_state(items, "pickup lists")
    emit_list(items, [
        ("ID", "id"),
        ("Name", "name"),
        ("Locations", lambda p: len(p.get("pickupLocations") or [])),
    ], "pickup list", output_json)


@pickup_app.command("get")
def get_pickup_list(
    pickup_list_id: str = typer.Argument(..., help="Pickup list id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single pickup list."""
    client = _client()
    try:
        item = client.get_pickup_list(pickup_list_id)
    except Exception as e:
        typer.echo(f"Error fetching pickup list {pickup_list_id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this pickup list")
    _show(item, output_json)


@pickup_app.command("create")
def create_pickup_list(
    data: Optional[str] = typer.Option(None, "--data", help="Pickup list object as JSON (or -f / stdin)."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON body from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Create a pickup list from a JSON body."""
    client = _client()
    body = read_data(data, file)
    do_write(lambda: client.create_pickup_list(body), "create pickup list",
              confirm="Create this pickup list?", yes=yes, output_json=output_json)


@pickup_app.command("update")
def update_pickup_list(
    pickup_list_id: str = typer.Argument(..., help="Pickup list id to update."),
    name: Optional[str] = typer.Option(None, "--name", help="Set the pickup list name."),
    data: Optional[str] = typer.Option(None, "--data", help="Partial JSON overlaying the fetched pickup list."),
    file: Optional[str] = typer.Option(None, "-f", "--file", help="Read the JSON overlay from a file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Update a pickup list (read-merge-write)."""
    client = _client()
    merge_update(
        lambda: client.get_pickup_list(pickup_list_id),
        lambda merged: client.update_pickup_list(pickup_list_id, merged),
        data, file, {"name": name}, f"update pickup list {pickup_list_id}", yes, output_json,
    )


@pickup_app.command("delete")
def delete_pickup_list(
    pickup_list_id: str = typer.Argument(..., help="Pickup list id to delete."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Delete a pickup list."""
    client = _client()
    do_write(lambda: client.delete_pickup_list(pickup_list_id),
              f"delete pickup list {pickup_list_id}",
              confirm=f"Delete pickup list {pickup_list_id}?", yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Categories
# ----------------------------------------------------------------------


@category_app.command("list")
def list_categories(
    search: Optional[str] = typer.Option(None, "--search", help="Match against the category name."),
    visible: Optional[bool] = typer.Option(None, "--visible/--private", help="Only public (--visible) or only private (--private) categories; both when omitted."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List categories."""
    client = _client()
    try:
        items = _read(
            lambda count, start: client.list_categories(
                search=search, visible=visible, limit=count, offset=start),
            100, fetch_all, limit, offset)
    except Exception as e:
        typer.echo(f"Error fetching categories: {e}", err=True)
        raise typer.Exit(1)
    items = asof.current_state(items, "categories")
    emit_list(items, [
        ("ID", "id"),
        ("Name", "name"),
        ("Visible", "visible"),
    ], "category", output_json)


@category_app.command("get")
def get_category(
    category_id: str = typer.Argument(..., help="Category id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single category."""
    client = _client()
    try:
        item = client.get_category(category_id)
    except Exception as e:
        typer.echo(f"Error fetching category {category_id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this category")
    _show(item, output_json)


@category_app.command("products")
def category_products(
    category_id: str = typer.Argument(..., help="Category id."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List the products in a category."""
    client = _client()
    try:
        items = _read(
            lambda count, start: client.list_category_products(
                category_id, limit=count, offset=start),
            100, fetch_all, limit, offset)
    except Exception as e:
        typer.echo(f"Error fetching category products: {e}", err=True)
        raise typer.Exit(1)
    items = asof.current_state(items, "category products")
    emit_list(items, [
        ("Code", "productCode"),
        ("Name", "name"),
        ("Type", "productType"),
    ], "product", output_json)


@category_app.command("add-product")
def category_add_product(
    category_id: str = typer.Argument(..., help="Category id."),
    product_code: str = typer.Argument(..., help="Product code to add."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Add a product to a category."""
    client = _client()
    do_write(lambda: client.add_product_to_category(category_id, product_code),
              f"add {product_code} to category {category_id}", yes=yes, output_json=output_json)


@category_app.command("remove-product")
def category_remove_product(
    category_id: str = typer.Argument(..., help="Category id."),
    product_code: str = typer.Argument(..., help="Product code to remove."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Remove a product from a category."""
    client = _client()
    do_write(lambda: client.remove_product_from_category(category_id, product_code),
              f"remove {product_code} from category {category_id}",
              confirm=f"Remove {product_code} from category {category_id}?",
              yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Rates
# ----------------------------------------------------------------------


@rate_app.command("list")
def list_rates(
    name: Optional[str] = typer.Option(None, "--name", help="Filter by rate name."),
    product: Optional[str] = typer.Option(None, "--product", help="Filter by product code."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List rates (search by name and/or product)."""
    client = _client()
    try:
        items = client.list_rates(rate_name=name, product_code=product)
    except Exception as e:
        typer.echo(f"Error fetching rates: {e}", err=True)
        raise typer.Exit(1)
    _note_a_hundred(items, "rates")
    items = asof.current_state(items, "rates")
    emit_list(items, [
        ("Rate ID", "rateId"),
        ("Name", "name"),
        ("Products", lambda r: len(r.get("productRates") or [])),
    ], "rate", output_json)


@rate_app.command("get")
def get_rate(
    rate_id: str = typer.Argument(..., help="Rate id."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single rate."""
    client = _client()
    try:
        item = client.get_rate(rate_id)
    except Exception as e:
        typer.echo(f"Error fetching rate {rate_id}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this rate")
    _show(item, output_json)


@rate_app.command("add-product")
def rate_add_product(
    rate_id: str = typer.Argument(..., help="Rate id."),
    product_code: str = typer.Argument(..., help="Product code to add."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Add a product to a rate."""
    client = _client()
    do_write(lambda: client.add_product_to_rate(rate_id, product_code),
              f"add {product_code} to rate {rate_id}", yes=yes, output_json=output_json)


@rate_app.command("remove-product")
def rate_remove_product(
    rate_id: str = typer.Argument(..., help="Rate id."),
    product_code: str = typer.Argument(..., help="Product code to remove."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Remove a product from a rate."""
    client = _client()
    do_write(lambda: client.remove_product_from_rate(rate_id, product_code),
              f"remove {product_code} from rate {rate_id}",
              confirm=f"Remove {product_code} from rate {rate_id}?",
              yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Resources
# ----------------------------------------------------------------------


@resource_app.command("list")
def list_resources(
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List resources."""
    client = _client()
    try:
        items = _read(
            lambda count, start: client.list_resources(limit=count, offset=start),
            100, fetch_all, limit, offset)
    except Exception as e:
        typer.echo(f"Error fetching resources: {e}", err=True)
        raise typer.Exit(1)
    items = asof.current_state(items, "resources")
    emit_list(items, [
        ("ID", "id"),
        ("Name", "name"),
        ("Type", "type"),
        ("Seats", "seats"),
    ], "resource", output_json)


@resource_app.command("sessions")
def resource_sessions(
    resource_id: str = typer.Argument(..., help="Resource id."),
    from_: Optional[str] = typer.Option(None, "--from", help="Window start, a local day or time (YYYY-MM-DD or 'YYYY-MM-DD HH:mm:ss')."),
    to: Optional[str] = typer.Option(None, "--to", help="Window end, a local day or time (a bare date runs to the end of that day)."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (100 at most without --all, which is all that Rezdy answers)."),
    offset: int = typer.Option(0, "--offset", help="Ignored by Rezdy on this list; use --all to get past 100."),
    fetch_all: bool = typer.Option(False, "--all", help="Walk the window in date windows (months, halved where one returns 100) and keep each session once. Needs --from and --to; ignores --limit and --offset."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List the sessions assigned to a resource.

    With --from/--to, Rezdy returns the sessions that both start and end inside
    the window, so a session running past --to is left out. Rezdy answers at
    most 100 sessions and does not page this list (--offset has no effect), so
    --all splits the window by date instead.
    """
    client = _client()
    start_local = _local_bound(from_, end=False)
    end_local = _local_bound(to, end=True)
    gaps = []
    if every_record(False, limit):
        limit = None
    if fetch_all:
        if not (start_local and end_local):
            typer.echo("Error: --all needs both --from and --to, the window to walk.", err=True)
            raise typer.Exit(1)
        try:
            window = [datetime.strptime(v, "%Y-%m-%d %H:%M:%S") for v in (start_local, end_local)]
        except ValueError:
            typer.echo("Error: --from and --to must be a date (YYYY-MM-DD) or a time "
                       "(YYYY-MM-DD HH:mm:ss).", err=True)
            raise typer.Exit(1)
        if window[0] > window[1]:
            typer.echo("Error: --from is after --to.", err=True)
            raise typer.Exit(1)
    try:
        if fetch_all:
            items, gaps = client.all_resource_sessions(resource_id, start_local, end_local)
        else:
            items = client.list_resource_sessions(
                resource_id, start_time_local=start_local, end_time_local=end_local,
                limit=limit or 100, offset=offset)
    except Exception as e:
        typer.echo(f"Error fetching resource sessions: {e}", err=True)
        raise typer.Exit(1)
    if not fetch_all:
        if offset:
            typer.echo("Note: Rezdy ignores --offset on this list; add --all to walk past 100.",
                       err=True)
        if len(items) >= 100 and (limit is None or limit > len(items)):
            typer.echo("Note: Rezdy answers at most 100 sessions here, so there may be more; "
                       "narrow the window or add --all.", err=True)
        items = items[:limit]       # Rezdy may answer with more than the limit
    items = asof.current_state(items, "resource sessions")
    emit_list(items, [
        ("Session ID", "id"),
        ("Start", "startTimeLocal"),
        ("End", "endTimeLocal"),
    ], "session", output_json)
    if gaps:
        typer.echo("Error: 100 or more sessions fall in " + "; ".join(f"{a} to {b}" for a, b in gaps)
                   + ", too short to cut further, so sessions are missing from the list above.",
                   err=True)
        raise typer.Exit(1)


@resource_app.command("for-session")
def resource_for_session(
    session: Optional[str] = typer.Option(None, "--session", help="Session id."),
    product: Optional[str] = typer.Option(None, "--product", help="Product code (with --start/--start-local)."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List the resources assigned to a session."""
    client = _client()
    try:
        items = client.list_session_resources(
            session_id=session, product_code=product, start_time=start, start_time_local=start_local
        )
    except Exception as e:
        typer.echo(f"Error fetching session resources: {e}", err=True)
        raise typer.Exit(1)
    _note_a_hundred(items, "resources")
    items = asof.current_state(items, "session resources")
    emit_list(items, [
        ("ID", "id"),
        ("Name", "name"),
        ("Type", "type"),
    ], "resource", output_json)


@resource_app.command("add-session")
def resource_add_session(
    resource_id: str = typer.Argument(..., help="Resource id."),
    session_id: str = typer.Argument(..., help="Session id to assign."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Assign a session to a resource."""
    client = _client()
    do_write(lambda: client.add_session_to_resource(resource_id, session_id),
              f"add session {session_id} to resource {resource_id}",
              yes=yes, output_json=output_json)


@resource_app.command("remove-session")
def resource_remove_session(
    resource_id: str = typer.Argument(..., help="Resource id."),
    session_id: str = typer.Argument(..., help="Session id to remove."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Remove a session from a resource."""
    client = _client()
    do_write(lambda: client.remove_session_from_resource(resource_id, session_id),
              f"remove session {session_id} from resource {resource_id}",
              confirm=f"Remove session {session_id} from resource {resource_id}?",
              yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Manifest (check-in)
# ----------------------------------------------------------------------


@manifest_app.command("order-status")
def order_checkin_status(
    product: str = typer.Option(..., "--product", help="Product code of the session."),
    order: Optional[str] = typer.Option(None, "--order", help="Order number."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show an order-session's check-in status."""
    client = _client()
    try:
        item = client.order_checkin_status(product, order, start, start_local)
    except Exception as e:
        typer.echo(f"Error fetching order check-in: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this check-in state")
    _show(item, output_json)


@manifest_app.command("order-set")
def order_checkin_set(
    product: str = typer.Option(..., "--product", help="Product code of the session."),
    order: Optional[str] = typer.Option(None, "--order", help="Order number."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    checkin: bool = typer.Option(True, "--checkin/--no-checkin", help="Set checked-in (default) or not."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Set an order-session's check-in state."""
    client = _client()
    do_write(lambda: client.set_order_checkin(product, order, start, start_local, checkin),
              "set order check-in", yes=yes, output_json=output_json)


@manifest_app.command("order-remove")
def order_checkin_remove(
    product: str = typer.Option(..., "--product", help="Product code of the session."),
    order: str = typer.Option(..., "--order", help="Order number (required)."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Remove an order-session's check-in record."""
    client = _client()
    do_write(lambda: client.remove_order_checkin(order, product, start, start_local),
              f"remove check-in for order {order}",
              confirm=f"Remove check-in for order {order}?", yes=yes, output_json=output_json)


@manifest_app.command("session-status")
def session_checkin_status(
    product: str = typer.Option(..., "--product", help="Product code of the session."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a session's check-in status."""
    client = _client()
    try:
        item = client.session_checkin_status(product, start, start_local)
    except Exception as e:
        typer.echo(f"Error fetching session check-in: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this check-in state")
    _show(item, output_json)


@manifest_app.command("session-set")
def session_checkin_set(
    product: str = typer.Option(..., "--product", help="Product code of the session."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    checkin: bool = typer.Option(True, "--checkin/--no-checkin", help="Set checked-in (default) or not."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Set a whole session's check-in state."""
    client = _client()
    do_write(lambda: client.set_session_checkin(product, start, start_local, checkin),
              "set session check-in", yes=yes, output_json=output_json)


@manifest_app.command("session-remove")
def session_checkin_remove(
    product: str = typer.Option(..., "--product", help="Product code of the session."),
    start: Optional[str] = typer.Option(None, "--start", help="Session start (UTC ISO 8601)."),
    start_local: Optional[str] = typer.Option(None, "--start-local", help="Session start, local time."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON of the result."),
):
    """Remove a session's check-in record."""
    client = _client()
    do_write(lambda: client.remove_session_checkin(product, start, start_local),
              "remove session check-in",
              confirm="Remove this session's check-in?", yes=yes, output_json=output_json)


# ----------------------------------------------------------------------
# Vouchers (read-only) and company (read-only)
# ----------------------------------------------------------------------


@voucher_app.command("list")
def list_vouchers(
    search: Optional[str] = typer.Option(None, "--search", help="Filter by voucher code; omit for all."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Maximum number of results (default 100)."),
    offset: int = typer.Option(0, "--offset", help="Number of results to skip."),
    fetch_all: bool = typer.Option(False, "--all", help="Fetch every page (ignores --limit and --offset)."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """List vouchers. (Creating vouchers is not in the public API; see docs/rezdy.md.)"""
    client = _client()
    try:
        items = _read(
            lambda count, start: client.list_vouchers(
                search=search or "", limit=count, offset=start),
            100, fetch_all, limit, offset)
    except Exception as e:
        typer.echo(f"Error fetching vouchers: {e}", err=True)
        raise typer.Exit(1)
    items = asof.bound_records(items, "issueDate", what="voucher")
    # --json ignores the columns, so the account's zone is read for the table alone.
    columns = []
    if not output_json:
        tz = _account_timezone(read_config(find_config()))
        columns = [
            ("Code", "code"),
            ("Status", "status"),
            ("Issued", lambda v: format_local(v.get("issueDate"), tz=tz)),
            ("Expiry", lambda v: format_local(v.get("expiryDate"), tz=tz)),
            ("Reference", "internalReference"),
        ]
    emit_list(items, columns, "voucher", output_json)


@voucher_app.command("get")
def get_voucher(
    voucher_code: str = typer.Argument(..., help="Voucher code."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a single voucher by its code."""
    client = _client()
    try:
        item = client.get_voucher(voucher_code)
    except Exception as e:
        typer.echo(f"Error fetching voucher {voucher_code}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.check_record(item, "issueDate", what="voucher")
    _show(item, output_json)


@company_app.command("get")
def get_company(
    alias: str = typer.Argument(..., help="Company alias."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Show a company by its alias."""
    client = _client()
    try:
        item = client.get_company_by_alias(alias)
    except Exception as e:
        typer.echo(f"Error fetching company {alias}: {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this company record")
    _show(item, output_json)


@company_app.command("find")
def find_company(
    name: str = typer.Argument(..., help="Company name."),
    output_json: bool = typer.Option(False, "--json", help="Print raw JSON instead of a table."),
):
    """Find a company by its name."""
    client = _client()
    try:
        item = client.get_company_by_name(name)
    except Exception as e:
        typer.echo(f"Error finding company '{name}': {e}", err=True)
        raise typer.Exit(1)
    item = asof.current_state(item, "this company record")
    _show(item, output_json)


# ----------------------------------------------------------------------
# Export (read-only)
# ----------------------------------------------------------------------


@app.command("export")
def export_account(
    directory: str = typer.Argument(..., help="Directory to write the files into; created if missing."),
    from_: Optional[str] = typer.Option(None, "--from", help="Start of the window of sessions (availability, resource sessions): a local day or time."),
    to: Optional[str] = typer.Option(None, "--to", help="End of the window of sessions: a local day or time (a bare date runs to the end of that day)."),
    only: Optional[List[str]] = typer.Option(None, "--only", help="Export only this part; repeat for several: products, availability, bookings, customers, extras, pickup-lists, categories, rates, resources, vouchers, company."),
    output_json: bool = typer.Option(False, "--json", help="Print the manifest as JSON."),
):
    """Export the whole account, read-only, as JSON files in a directory.

    Writes what each resource's --json prints, walked to the end: products with
    their detail and pickups, availability and resource sessions over the
    --from/--to window, every booking, customers, extras, pickup lists,
    categories with their products, rates, resources, vouchers and the company
    record, with a manifest.json of the window, the counts, and anything that
    could not be read. Only list and get calls are made, paced under Rezdy's
    limit, so a large account takes some minutes. The files hold customers and
    bookings and are readable by their owner alone. Exits 1 if the manifest
    is not complete.
    """
    from crude_rezdy.export import STAGES, WINDOWED, export_account as run_export

    if asof.active():
        asof.refuse("an export reads the account as it stands now, which a bounded replay cannot answer")
    stages = tuple(dict.fromkeys(only)) if only else STAGES
    unknown = [s for s in stages if s not in STAGES]
    if unknown:
        typer.echo(f"Error: --only {', '.join(unknown)}: the parts are {', '.join(STAGES)}.", err=True)
        raise typer.Exit(1)
    start_local, end_local = _local_bound(from_, end=False), _local_bound(to, end=True)
    if any(s in WINDOWED for s in stages):
        if not (start_local and end_local):
            typer.echo("Error: availability and resource sessions need the window: give --from and --to "
                       "(or leave them out with --only).", err=True)
            raise typer.Exit(1)
        try:
            window = [datetime.strptime(v, "%Y-%m-%d %H:%M:%S") for v in (start_local, end_local)]
        except ValueError:
            typer.echo("Error: --from and --to must be a date (YYYY-MM-DD) or a time "
                       "(YYYY-MM-DD HH:mm:ss).", err=True)
            raise typer.Exit(1)
        if window[0] > window[1]:
            typer.echo("Error: --from is after --to.", err=True)
            raise typer.Exit(1)
    config = read_config(find_config())
    client = _make_client(config)
    tz = _account_timezone(config)
    manifest = run_export(
        client, directory, start_local=start_local, end_local=end_local, stages=stages,
        timezone_name=str(tz), progress=lambda message: typer.echo(message, err=True),
    )
    if output_json:
        typer.echo(json.dumps(manifest, indent=2))
    else:
        typer.echo(f"{len(manifest['files'])} file(s) written to {directory}, with manifest.json.")
        for error in manifest["errors"]:
            typer.echo(f"Error: {error['what']}: {error['error']}", err=True)
        for gap in manifest["gaps"]:
            typer.echo(f"Gap: {gap}", err=True)
    if not manifest["complete"]:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
