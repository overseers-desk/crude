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
