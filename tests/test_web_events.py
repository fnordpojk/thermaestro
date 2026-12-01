"""Events on their page and over the API: the household's for the household, the house's
workings only for those who may read the settings, each in its reader's language."""

import html
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
from test_web import ADMIN_PASSWORD, FAST, KEY, ORIGIN, form
from test_web_control import login

from thermaestro import clock
from thermaestro.auth import Accounts, AddressLimiter, SetupCode
from thermaestro.core import AuditLog, Values
from thermaestro.core.events import Events, Raise
from thermaestro.planner.watch import COMFORT_MISSED, MINIMUM_BROKEN
from thermaestro.store import Database, SecretStore
from thermaestro.web import Services, create_app

DAY = {
    "day": "2026-10-16",
    "ended": [
        {
            "kind": "bath",
            "name": {"name_label": "Bath"},
            "state": "missed",
            "why": "The hot water was 46.0 °C at its latest, short of 50.0 °C",
            "why_message": "The hot water was %(top)s °C at its latest, short of %(least)s °C",
            "why_args": {"top": 46.0, "least": 50.0},
        }
    ],
    "rooms": [{"name": "Living room", "minutes": 40}],
    "minimums": [],
    "temporary": [{"kind": "guests", "name": {"name_label": "Guests"}, "kwh": 38.2, "cost": 61.4}],
    "kwh": 52.0,
    "cost": 80.25,
    "hot_water": {"kwh": 7.2, "cost": 15.84, "paid": 2.2, "mean": 2.5},
    "currency": "SEK",
    "writes": 12,
    "starts": 7,
}


class Stored:
    """The daily summaries a planner keeps: one."""

    async def recent(self, days: int) -> list[dict[str, Any]]:
        return [DAY]


@asynccontextmanager
async def site(tmp_path: Path) -> AsyncIterator[tuple[Events, httpx.AsyncClient]]:
    async with await Database.open(tmp_path / "t.db") as db:
        audit = AuditLog(tmp_path / "audit")
        events = Events(db)
        accounts = Accounts(db, audit, hasher=FAST, limiter=AddressLimiter(tries=1000))
        services = Services(
            accounts=accounts,
            db=db,
            values=Values(db),
            host=None,
            audit=audit,
            secrets=SecretStore(tmp_path / "secrets.json"),
            setup=SetupCode(tmp_path / "setup-code"),
            planner=cast(Any, SimpleNamespace(events=events, summaries=Stored())),
        )
        await accounts.create_user("admin", ADMIN_PASSWORD, ["Administrators"], by="cli")
        await accounts.create_user("kid", ADMIN_PASSWORD, ["Household"], by="cli")
        app = create_app(services, KEY)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"origin": ORIGIN}
        ) as client:
            yield events, client


async def raised(events: Events) -> None:
    now = clock.time()
    minimum = Raise("minimum.broken", "pump:hp1/dhw", MINIMUM_BROKEN, {"minimum": 42.0})
    await events.raise_("minimum.broken:pump:hp1/dhw", minimum, now=now - 600)
    room = Raise(
        "comfort.missed",
        "room:living",
        COMFORT_MISSED,
        {"room": "Living room", "low": 20.5},
        audience="household",
    )
    await events.moment("comfort.missed:room:living", room, now=now - 300)


async def test_the_household_sees_its_own_events(tmp_path: Path) -> None:
    async with site(tmp_path) as (events, client):
        await raised(events)
        await login(client, "kid")
        found = (await client.get("/api/v1/events")).json()
        assert [e["kind"] for e in found] == ["comfort.missed"]
        assert found[0]["text"] == "Living room has been below its 20.5 °C for over half an hour"
        page = (await client.get("/events")).text
        assert "Living room has been below its 20.5 °C for over half an hour" in page
        assert "minimum" not in page


async def test_an_administrator_sees_the_house_too_in_their_language(tmp_path: Path) -> None:
    async with site(tmp_path) as (events, client):
        await raised(events)
        await login(client, "admin")
        found = (await client.get("/api/v1/events")).json()
        assert [e["kind"] for e in found] == ["minimum.broken", "comfort.missed"]
        assert found[0]["cleared"] is None
        page = (await client.get("/events")).text
        assert "The hot water fell below its minimum temperature of 42.0 °C" in page
        client.cookies.set("lang", "sv")
        swedish = (await client.get("/events")).text
        assert "Varmvattnet föll under sin lägsta temperatur, 42,0 °C" in swedish
        assert "Living room har varit under sina 20,5 °C i mer än en halvtimme" in swedish


async def test_a_failure_cleared_by_hand_from_the_page(tmp_path: Path) -> None:
    async with site(tmp_path) as (events, client):
        await raised(events)
        failed = Raise("failure", "web:/x", "Showing a page failed (error %(id)s)", {"id": "ab"})
        failure = await events.raise_("failure:web:/x", failed)
        assert failure is not None
        minimum = next(e for e in await events.open() if e.kind == "minimum.broken")
        household = await login(client, "kid")
        assert f"/events/{failure.id}/clear" not in (await client.get("/events")).text
        not_theirs = await client.post(f"/api/v1/events/{failure.id}/clear", headers=household)
        assert not_theirs.status_code == 403
        client.cookies.clear()
        headers = await login(client, "admin")
        page = (await client.get("/events")).text
        assert f'action="/events/{failure.id}/clear"' in page
        assert f"/events/{minimum.id}/clear" not in page  # a condition, not a failure
        refused = await client.post(f"/api/v1/events/{minimum.id}/clear", headers=headers)
        assert refused.status_code == 400
        done = await form(client, "/events", f"/events/{failure.id}/clear")
        assert done.status_code == 303
        assert [e.kind for e in await events.open()] == ["minimum.broken"]
        audit = (await client.get("/api/v1/audit")).json()
        entry = next(a for a in audit if a["what"] == "event.clear")
        assert entry["who"] == "user:admin"
        assert entry["details"]["key"] == "failure:web:/x"
        again = await client.post(f"/api/v1/events/{failure.id}/clear", headers=headers)
        assert again.status_code == 400


async def test_the_day_before_summed_up(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, client):
        await login(client, "kid")
        [day] = (await client.get("/api/v1/summaries")).json()
        assert "writes" not in day  # the house's workings, for those who may read settings
        page = (await client.get("/events")).text
        assert "The day before, 2026-10-16" in page
        assert "The pump used 52.0 kWh, costing 80.25 SEK." in page
        assert (
            "Hot water used 7.2 kWh, costing 15.84 SEK: 2.20 SEK a kWh against the day's mean"
            " of 2.50 (\N{MINUS SIGN}12 %)."
        ) in html.unescape(page)
        assert "Bath: missed (The hot water was 46.0 °C at its latest, short of 50.0 °C)" in page
        assert "Guests: 38.2 kWh while it ran, 61.40 SEK" in page
        assert "Living room was below its comfort range for 40 minutes." in page
        assert "settings written" not in page
        client.cookies.clear()
        await login(client, "admin")
        assert "12 settings written, 7 compressor starts." in (await client.get("/events")).text
