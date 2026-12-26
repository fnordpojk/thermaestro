"""Control over the API: asking for intents and ending them, presets, setup's answers about
the house, the settings' modes, and the plan."""

import asyncio
import html
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from settingfake import SettingDevice
from test_core_executor import OFFSET, Rig, rig, until
from test_web import ADMIN_PASSWORD, FAST, KEY, ORIGIN, csrf_of, form

from thermaestro.auth import Accounts, AddressLimiter, SetupCode
from thermaestro.cap import Message, Send
from thermaestro.cap.messages import Describe, Described, Write
from thermaestro.cap.model import (
    Ack,
    Envelope,
    Identity,
    Node,
    Presence,
    Promises,
    RatedPoint,
    Rating,
)
from thermaestro.core import AuditLog, Values
from thermaestro.core.events import Events, Raise
from thermaestro.intents import Capabilities, Intents, Preset, kinds
from thermaestro.intents.resolve import PRIORITY_ORDER
from thermaestro.nibe.maps import load
from thermaestro.planner.watch import PERIODIC_OFF
from thermaestro.store import Control, Home, NibePiReview, Rated, SecretStore
from thermaestro.web import Services, create_app

CS = "dev:hp1"
MODE = "dev:hp1/mode"


@asynccontextmanager
async def site(
    tmp_path: Path, device: SettingDevice | None = None
) -> AsyncIterator[tuple[Rig, Services, httpx.AsyncClient]]:
    async with rig(tmp_path, device=device) as r:
        audit = AuditLog(tmp_path / "web-audit")
        accounts = Accounts(r.db, audit, hasher=FAST, limiter=AddressLimiter(tries=1000))
        caps = Capabilities(systems=frozenset({CS}), tanks=frozenset({CS}))
        services = Services(
            accounts=accounts,
            db=r.db,
            values=Values(r.db),
            host=r.host,
            audit=audit,
            secrets=SecretStore(tmp_path / "secrets.json"),
            setup=SetupCode(tmp_path / "setup-code"),
            intents=Intents(r.db, audit, capabilities=lambda: caps),
            executor=r.executor,
        )
        await accounts.create_user("admin", ADMIN_PASSWORD, ["Administrators"], by="cli")
        await accounts.create_user("kid", ADMIN_PASSWORD, ["Household"], by="cli")
        app = create_app(services, KEY)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"origin": ORIGIN}
        ) as client:
            yield r, services, client


async def login(client: httpx.AsyncClient, name: str) -> dict[str, str]:
    """Log in; the headers an API call from that session needs."""
    page = await client.get("/login")
    answer = await client.post(
        "/login", data={"csrf": csrf_of(page.text), "name": name, "password": ADMIN_PASSWORD}
    )
    assert answer.status_code == 303, answer.text
    return {"x-csrf-token": csrf_of((await client.get("/account")).text)}


async def test_asking_for_an_intent_and_ending_it(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        headers = await login(client, "admin")
        asked = await client.post(
            "/api/v1/intents",
            json={"kind": "warmer", "scope": CS, "offset": 1, "until": "2099-01-01T00:00:00Z"},
            headers=headers,
        )
        assert asked.status_code == 201, asked.text
        answer = asked.json()
        assert answer["accepted"]
        assert answer["intent"]["principal"] == "user:admin"
        assert answer["messages"][0].startswith("Warmer, please (+1 °C): until 2099-01-01")
        listed = (await client.get("/api/v1/intents")).json()
        assert [i["id"] for i in listed] == [answer["intent"]["id"]]
        ended = await client.delete(f"/api/v1/intents/{answer['intent']['id']}", headers=headers)
        assert ended.json()["state"] == "finished"
        assert (await client.get("/api/v1/intents")).json() == []


async def test_a_request_takes_only_its_own_fields(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        headers = await login(client, "admin")
        wrong = await client.post(
            "/api/v1/intents",
            json={"kind": "warmer", "scope": CS, "offset": 1, "at_least": 50},
            headers=headers,
        )
        assert wrong.status_code == 400
        assert wrong.json()["error"] == "warmer doesn't take at_least"
        missing = await client.post("/api/v1/intents", json={"kind": "bath"}, headers=headers)
        assert missing.json()["error"] == "bath needs at_least, by"


async def test_the_household_makes_temporary_requests_but_doesnt_set_the_priority_order(
    tmp_path: Path,
) -> None:
    async with site(tmp_path) as (_, _, client):
        headers = await login(client, "kid")
        warmer = await client.post(
            "/api/v1/intents", json={"kind": "warmer", "scope": CS, "offset": -1}, headers=headers
        )
        assert warmer.status_code == 201
        order = await client.post(
            "/api/v1/intents", json={"kind": "priority_order", "price": True}, headers=headers
        )
        assert order.status_code == 403
        assert "intent." in order.json()["error"]
        settings = await client.put(
            f"/api/v1/settings/{OFFSET}/mode", json={"mode": "control"}, headers=headers
        )
        assert settings.status_code == 403


async def test_presets(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        headers = await login(client, "admin")
        put = await client.put(
            "/api/v1/presets/day",
            json={"name": "Day", "scope": CS, "low": 20.5, "high": 22},
            headers=headers,
        )
        assert put.json()["id"] == "day"
        assert [lv["id"] for lv in (await client.get("/api/v1/presets")).json()] == ["day"]
        comfort_range = {
            "kind": "comfort_range",
            "scope": CS,
            "pattern": [{"preset": "day", "days": [0, 1, 2, 3, 4]}],
        }
        assert (await client.post("/api/v1/intents", json=comfort_range, headers=headers)).json()[
            "accepted"
        ]
        in_use = await client.delete("/api/v1/presets/day", headers=headers)
        assert in_use.status_code == 400
        assert "is used by" in in_use.json()["error"]
        bounds = (await client.get("/api/v1/intents/in-force")).json()["bounds"]
        assert all(b["target"] == "room_temp" for b in bounds)


async def test_setup_answers_about_the_house(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        headers = await login(client, "admin")
        body = {"emitters": {CS: "slab"}, "house": "average", "water": "well", "holidays": "SE"}
        put = await client.put("/api/v1/home", json=body, headers=headers)
        assert put.status_code == 200, put.text
        assert (await client.get("/api/v1/home")).json()["emitters"] == {CS: "slab"}
        bad = await client.put("/api/v1/home", json={"water": "lake"}, headers=headers)
        assert bad.status_code == 400


class Documented(SettingDevice):
    """A pump with a hot-water tank and a compressor; its plugin documents only the
    compressor."""

    async def handle(self, request: Message, send: Send) -> None:
        async def more(message: Message) -> None:
            if isinstance(message, Described):
                nodes = (
                    Node(path="hp1/dhw", kind="dhw_tank", presence=Presence(how="configured")),
                    Node(
                        path="hp1/compressor",
                        kind="compressor",
                        presence=Presence(how="configured"),
                        rating=Rating(
                            heating=(RatedPoint(source_c=0, supply_c=35, cop=4.5),),
                            basis="its manual",
                        ),
                    ),
                )
                message = message.model_copy(update={"nodes": message.nodes + nodes})
            await send(message)

        await super().handle(request, more if isinstance(request, Describe) else send)


async def test_what_the_documentation_says(tmp_path: Path) -> None:
    async with site(tmp_path, device=Documented()) as (r, _, client):
        headers = await login(client, "admin")
        page = (await client.get("/setup/house")).text
        assert 'name="liters:dev:hp1/dhw"' in page  # its plugin gives no volume: asked
        assert 'name="cop:dev:hp1/compressor"' not in page  # documented: shown
        assert "From its manual" in page
        done = await form(client, "/setup/house", "/config/rated", **{"liters:dev:hp1/dhw": "178"})
        assert done.status_code == 303, done.text
        rated = await r.db.get(Rated)
        assert rated is not None
        assert rated.liters == {"dev:hp1/dhw": 178.0}
        body = {"cop": {"dev:hp1/compressor": {"cop": 4.2, "source_c": 0, "supply_c": 35}}}
        put = await client.put("/api/v1/rated", json=body, headers=headers)
        assert put.status_code == 200, put.text
        got = (await client.get("/api/v1/rated")).json()
        assert got["cop"]["dev:hp1/compressor"]["cop"] == 4.2
        assert got["liters"] == {}  # a PUT replaces what was there
        bad = await client.put(
            "/api/v1/rated", json={"cop": {"dev:hp1/compressor": {"cop": 0.5}}}, headers=headers
        )
        assert bad.status_code == 400


async def test_a_setting_off_in_shadow_and_in_control(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        settings = {lv["setting"]: lv for lv in (await client.get("/api/v1/settings")).json()}
        assert settings[OFFSET]["mode"] == "off"
        assert settings[MODE]["competing"] == [{"name": "the schedule", "confirmed_off": False}]
        shadow = await client.put(
            f"/api/v1/settings/{OFFSET}/mode", json={"mode": "shadow"}, headers=headers
        )
        assert shadow.status_code == 200, shadow.text
        assert (await r.db.get(Control) or Control()).settings == {OFFSET: "shadow"}
        unknown = await client.put(
            f"/api/v1/settings/{MODE}/confirmed-off", json={"features": ["nope"]}, headers=headers
        )
        assert unknown.status_code == 400
        confirmed = await client.put(
            f"/api/v1/settings/{MODE}/confirmed-off",
            json={"features": ["the schedule"]},
            headers=headers,
        )
        assert confirmed.status_code == 200
        settings = {lv["setting"]: lv for lv in (await client.get("/api/v1/settings")).json()}
        assert settings[MODE]["competing"] == [{"name": "the schedule", "confirmed_off": True}]
        bad = await client.put(
            f"/api/v1/settings/{OFFSET}/mode", json={"mode": "on"}, headers=headers
        )
        assert bad.status_code == 400
        missing = await client.put(
            "/api/v1/settings/dev:hp1/nothing/mode", json={"mode": "shadow"}, headers=headers
        )
        assert missing.status_code == 404


async def test_a_baseline_and_a_persons_write(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        put = await client.put(
            f"/api/v1/settings/{OFFSET}/baseline", json={"value": 2}, headers=headers
        )
        assert put.status_code == 200, put.text
        settings = {lv["setting"]: lv for lv in (await client.get("/api/v1/settings")).json()}
        assert settings[OFFSET]["baseline"] == 2
        assert settings[MODE]["choices"] == ["eco", "normal"]
        bad = await client.put(
            f"/api/v1/settings/{OFFSET}/baseline", json={"value": 99}, headers=headers
        )
        assert (bad.status_code, bad.json()["error"]) == (400, "99 is above 10")
        wrote = await client.post(
            "/api/v1/devices/dev/write",
            json={"point": "hp1/x.fake.start", "value": 50},
            headers=headers,
        )
        assert wrote.json() == {"outcome": "verified", "detail": None}
        assert f'action="/settings/{OFFSET}/baseline"' in (await client.get("/setup/control")).text
        done = await form(client, "/setup/control", f"/settings/{OFFSET}/baseline", value="-1")
        assert done.status_code == 303
        assert r.executor.claims[OFFSET].baseline == -1
        await form(client, "/", "/logout")
        household = await login(client, "kid")
        refused = await client.post(
            "/api/v1/devices/dev/write",
            json={"point": "hp1/x.fake.start", "value": 40},
            headers=household,
        )
        assert refused.status_code == 403
        assert r.device.registers["x.fake.start"] == 50


@pytest.mark.parametrize("path", ["/api/v1/plan", "/api/v1/intents", "/api/v1/presets"])
async def test_a_viewer_sees_nothing_of_control(tmp_path: Path, path: str) -> None:
    async with site(tmp_path) as (_, services, client):
        await services.accounts.create_user("guest", ADMIN_PASSWORD, ["Viewers"], by="cli")
        await login(client, "guest")
        assert (await client.get(path)).status_code == 403


async def test_the_plan_before_the_planner_runs(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        await login(client, "admin")
        assert (await client.get("/api/v1/plan")).json() == {
            "planner": "rules",
            "optimizer": {"running": False},
            "ahead": [],
            "house_kw": None,
            "limit_kw": None,
            "limit_why": None,
            "order": [],
            "at": None,
            "decisions": [],
            "notices": [],
        }


async def test_choosing_which_planner_drives(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        assert (await client.get("/api/v1/control/planner")).json() == {
            "planner": "rules",
            "optimizer": {"running": False},
        }
        done = await client.put(
            "/api/v1/control/planner", json={"planner": "optimizer"}, headers=headers
        )
        assert done.status_code == 200, done.text
        assert (await r.db.get(Control) or Control()).planner == "optimizer"
        bad = await client.put("/api/v1/control/planner", json={"planner": "dice"}, headers=headers)
        assert (bad.status_code, bad.json()["error"]) == (400, "a planner is rules or optimizer")
        page = (await client.get("/setup/control")).text
        assert 'action="/config/planner"' in page
        back = await form(client, "/setup/control", "/config/planner", planner="rules")
        assert back.status_code == 303
        assert (await r.db.get(Control) or Control()).planner == "rules"
        assert (await client.get("/api/v1/plan/ahead")).json() == {"at": None}
        alongside = (await client.get("/api/v1/plan/alongside")).json()
        assert (alongside["asked"], alongside["changes"], alongside["came_out"]) == ({}, {}, {})
        await form(client, "/", "/logout")
        household = await login(client, "kid")
        refused = await client.put(
            "/api/v1/control/planner", json={"planner": "optimizer"}, headers=household
        )
        assert refused.status_code == 403
        assert 'action="/config/planner"' not in (await client.get("/setup/control")).text


@pytest.mark.parametrize("first", ["mode", "planner"])
async def test_a_setting_off_and_the_planner_chosen_at_once_are_both_kept(
    tmp_path: Path, first: str
) -> None:
    """A setting switched Off and the optimizer chosen at the same moment: neither change
    undoes the other, whichever comes first, so the setting doesn't go back to Active."""
    async with site(tmp_path) as (r, _, client):
        await r.db.put(Control(settings={OFFSET: "control"}))
        headers = await login(client, "admin")
        calls = {
            "mode": lambda: client.put(
                f"/api/v1/settings/{OFFSET}/mode", json={"mode": "off"}, headers=headers
            ),
            "planner": lambda: client.put(
                "/api/v1/control/planner", json={"planner": "optimizer"}, headers=headers
            ),
        }
        order = [first, *(k for k in calls if k != first)]
        answers = await asyncio.gather(*(calls[k]() for k in order))
        assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
        control = await r.db.get(Control) or Control()
        assert (control.settings, control.planner) == ({}, "optimizer")


class _NotPlannedYet:
    """A planner whose optimizer runs but hasn't planned a slot yet, as just after a start:
    no round, no situation, no notices."""

    optimizer = object()
    optimized = None
    situation = None
    plan = None
    chosen = "rules"
    notices = ()


async def test_the_control_page_before_the_optimizer_has_planned_a_slot(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, services, client):
        services.planner = cast(Any, _NotPlannedYet())
        await login(client, "admin")
        page = await client.get("/setup/control")
        assert page.status_code == 200, page.text
        assert "planned a slot yet" in page.text
        assert (await client.get("/api/v1/control/planner")).json()["optimizer"] == {
            "running": True,
            "price_left_out": [],
            "ok": None,
            "why": None,
            "covered": [],
            "notes": [],
            "stages": {},
            "widened": [],
            "cost": None,
            "seconds": None,
        }


async def test_the_plan_ahead_and_the_planners_side_by_side(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        await login(client, "admin")
        t = datetime(2026, 1, 12, 10, tzinfo=UTC).timestamp()
        body = {"ok": True, "t0": t, "price": [0.5, None], "estimated": [False, True]}

        def keep(tx: Any) -> None:
            tx.execute(
                "INSERT INTO plans (t, driving, body) VALUES (?, 0, ?)", (t, json.dumps(body))
            )
            for planner, driving, value in (("rules", 1, 1), ("optimizer", 0, 2)):
                tx.execute(
                    "INSERT INTO planned (t, planner, driving, setting, op, params, rank, why)"
                    " VALUES (?, ?, ?, ?, 'set', ?, 7, ?)",
                    (t, planner, driving, OFFSET, json.dumps({"value": value}), f"{planner} says"),
                )

        await r.db.run(keep)
        ahead = (await client.get("/api/v1/plan/ahead")).json()
        assert (ahead["t0"], ahead["price"], ahead["driving"]) == (t, [0.5, None], False)
        alongside = (await client.get("/api/v1/plan/alongside?days=3000")).json()
        assert alongside["days"] == 30  # at most a month back
        assert alongside["asked"][OFFSET]["rules"] == {
            "op": "set",
            "params": {"value": 1},
            "rank": 7,
            "why": "rules says",
            "why_text": "rules says",  # a row stored with its English text only
            "driving": True,
        }
        assert alongside["asked"][OFFSET]["optimizer"]["params"] == {"value": 2}
        page = (await client.get("/plan")).text
        assert "Alongside the rules" in page
        assert "optimizer says" in page


# --- the pages ----------------------------------------------------------------------------


async def test_the_control_page_switches_a_setting(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        await login(client, "admin")
        page = (await client.get("/setup/control")).text
        assert "the schedule is off" in page
        assert f'action="/settings/{OFFSET}/mode"' in page
        assert "alarm" not in page.lower()  # one only a person starts, not one to hand over
        done = await form(client, "/setup/control", f"/settings/{OFFSET}/mode", mode="shadow")
        assert done.status_code == 303
        assert (await r.db.get(Control) or Control()).settings == {OFFSET: "shadow"}
        confirmed = await form(
            client, "/setup/control", f"/settings/{MODE}/confirmed-off", features="the schedule"
        )
        assert confirmed.status_code == 303
        assert (await r.db.get(Control) or Control()).confirmed_off == {MODE: ("the schedule",)}
        refused = await form(client, "/setup/control", f"/settings/{OFFSET}/mode", mode="on")
        assert refused.status_code == 400
        assert "a controlled setting is off, shadow, control" in refused.text


async def test_the_control_page_says_which_settings_the_gateway_puts_back(tmp_path: Path) -> None:
    device = SettingDevice()
    device.transport = Promises(fate="exact", ack=Ack(means="accepted"), failsafe="supported")
    async with site(tmp_path, device) as (_, _, client):
        await login(client, "admin")
        page = (await client.get("/setup/control")).text
        assert page.count("gateway restores this to its original value") == 7  # and the block
        rows = {
            lv["setting"]: lv["failsafe"] for lv in (await client.get("/api/v1/settings")).json()
        }
        assert rows[OFFSET] is True  # a setting
        assert rows["dev:hp1/block"] is True  # a block
        assert rows["dev:hp1/boost"] is False  # a trigger ends by itself


async def test_a_setting_its_route_offers_for_shadow_only(tmp_path: Path) -> None:
    """The page says why, and doesn't offer Active; asked anyway, Active is refused, and
    Shadow is taken."""
    device = SettingDevice()
    why = "this route only reads"
    device.settings = tuple(
        s.model_copy(update={"shadow_only": why}) if s.path == "hp1/offset" else s
        for s in device.settings
    )
    async with site(tmp_path, device) as (r, _, client):
        headers = await login(client, "admin")
        page = (await client.get("/setup/control")).text
        assert page.count(f"Shadow only, not Active: {why}.") == 1
        assert page.count('value="control" disabled') == 1
        rows = {lv["setting"]: lv for lv in (await client.get("/api/v1/settings")).json()}
        assert (rows[OFFSET]["shadow_only"], rows[MODE]["shadow_only"]) == (why, None)
        active = await client.put(
            f"/api/v1/settings/{OFFSET}/mode", json={"mode": "control"}, headers=headers
        )
        assert active.status_code == 400
        assert why in active.json()["error"]
        shadow = await client.put(
            f"/api/v1/settings/{OFFSET}/mode", json={"mode": "shadow"}, headers=headers
        )
        assert shadow.status_code == 200
        assert (await r.db.get(Control) or Control()).settings == {OFFSET: "shadow"}


async def test_a_setting_no_plugin_describes_can_still_be_switched_off(tmp_path: Path) -> None:
    """Active, changed, and its plugin gone, or not describing it: it stays on the page, only
    Off is taken, and it is restored once the plugin is back."""
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        await r.db.put(Control(settings={OFFSET: "control"}))
        assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")).outcome in (
            "verified",
            "delivered",
        )
        instance = r.host.instances["dev"]
        await r.host.stop()
        instance.described = None
        r.host.instances.pop("dev")
        rows = {lv["setting"]: lv for lv in (await client.get("/api/v1/settings")).json()}
        assert list(rows) == [OFFSET]
        row = rows[OFFSET]
        assert (row["described"], row["mode"], row["standing"]) == (False, "control", "changed")
        page = (await client.get("/setup/control")).text
        assert "it can only be switched Off" in page
        assert page.count('value="shadow" disabled') == 1
        path = f"/api/v1/settings/{OFFSET}/mode"
        refused = await client.put(path, json={"mode": "shadow"}, headers=headers)
        assert refused.status_code == 400
        assert (await r.db.get(Control) or Control()).settings == {OFFSET: "control"}
        nothing = await client.put(
            "/api/v1/settings/dev:hp1/nothing/mode", json={"mode": "off"}, headers=headers
        )
        assert nothing.status_code == 404
        done = await client.put(path, json={"mode": "off"}, headers=headers)
        assert done.status_code == 200, done.text
        assert (await r.db.get(Control) or Control()).settings.get(OFFSET, "off") == "off"
        assert r.device.registers["x.fake.offset"] == 2  # its device can't be reached yet
        page = (await client.get("/setup/control")).text
        assert "not restored to -4" in page
        assert (await client.get("/plan")).status_code == 200


async def test_the_control_page_says_how_a_setting_stands(tmp_path: Path) -> None:
    """Restored only once it is; until then that it will be, and what the pump reads."""
    async with site(tmp_path) as (r, _, client):
        await login(client, "admin")
        await r.db.put(Control(settings={OFFSET: "control"}))
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await until(lambda: r.executor.reads(OFFSET) == 2)  # the device's own reading is in
        page = (await client.get("/setup/control")).text
        assert "will be restored to -4" in page
        assert "last read as 2" in page
        r.device.refused.add("hp1/offset")
        await r.executor.restore("no prices", [OFFSET])
        page = (await client.get("/setup/control")).text
        assert "not restored to -4" in page
        assert "as it was found, or restored" not in page
        r.device.refused.clear()
        await r.executor.restore("no prices", [OFFSET])
        await until(lambda: r.executor.reads(OFFSET) == -4)
        page = (await client.get("/setup/control")).text
        assert "as it was found, or restored" in page
        assert "last read as -4" in page


async def test_keeping_a_change_names_the_change(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        await r.db.put(Control(settings={OFFSET: "control"}))
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        path = f"/api/v1/settings/{OFFSET}/accept-drift"
        stale = await client.post(path, json={"change": "a:0"}, headers=headers)
        assert stale.status_code == 400
        assert r.executor.claims[OFFSET].changed  # still to be restored
        await asyncio.sleep(0.1)
        await r.device.someone_writes("x.fake.offset", 0, tell=False)
        async with asyncio.timeout(5):
            while r.executor.claims[OFFSET].drift is None:
                await asyncio.sleep(0.02)
        await until(lambda: r.executor.reads(OFFSET) == 0)
        change = r.executor.change(OFFSET) or ""
        page = (await client.get("/setup/control")).text
        assert f'name="change" value="{html.escape(change)}"' in page
        done = await form(
            client, "/setup/control", f"/settings/{OFFSET}/accept-drift", change=change
        )
        assert done.status_code == 303, done.text
        assert OFFSET not in r.executor.claims


async def test_a_change_from_a_page_left_open_isnt_kept(tmp_path: Path) -> None:
    """The offset moved on after the page was loaded, or was changed again to the same value
    after an earlier change was kept: neither is the change that was shown."""
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        await r.db.put(Control.model_validate({"settings": {OFFSET: "control"}, "min_hold_s": 0}))
        path = f"/api/v1/settings/{OFFSET}/accept-drift"

        async def shown(value: int) -> dict[str, object]:
            async with asyncio.timeout(5):
                while True:
                    rows = (await client.get("/api/v1/settings", headers=headers)).json()
                    [row] = [s for s in rows if s["setting"] == OFFSET]
                    if row["drift"] is not None and row["reads"] == value:
                        return {"drift": row["drift"], "change": row.get("change")}
                    await asyncio.sleep(0.02)

        async def changed_to(value: int) -> dict[str, object]:
            await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
            await asyncio.sleep(0.1)
            await r.device.someone_writes("x.fake.offset", value, tell=False)
            return await shown(value)

        first = await changed_to(0)
        await r.device.someone_writes("x.fake.offset", 5, tell=False)
        await shown(5)
        moved = await client.post(path, json=first, headers=headers)
        assert moved.status_code == 400, moved.text
        await r.device.someone_writes("x.fake.offset", 0, tell=False)
        kept = await client.post(path, json=await shown(0), headers=headers)
        assert kept.status_code == 200, kept.text
        again = await changed_to(0)
        stale = await client.post(path, json=first, headers=headers)
        assert stale.status_code == 400, stale.text
        assert (await client.post(path, json=again, headers=headers)).status_code == 200


async def test_the_household_sees_the_settings_but_cant_switch_them(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        await login(client, "kid")
        page = await client.get("/setup/control")
        assert page.status_code in (200, 403)
        if page.status_code == 200:
            assert f'action="/settings/{OFFSET}/mode"' not in page.text


async def test_the_house_questions(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        await login(client, "admin")
        page = (await client.get("/setup/house")).text
        assert 'name="past_deadline"' in page
        done = await form(
            client,
            "/setup/house",
            "/config/home",
            house="well_insulated",
            water="well",
            holidays="se",
            holidays_as="6",
            past_deadline="stop",
        )
        assert done.status_code == 303, done.text
        home = await r.db.get(Home)
        assert home is not None
        assert (home.house, home.water, home.holidays, home.holidays_as) == (
            "well_insulated",
            "well",
            "SE",
            6,
        )
        assert home.past_deadline == "stop"


# --- the Intents page and the overview -----------------------------------------------------


async def test_asking_from_the_intents_page(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, services, client):
        await login(client, "admin")
        assert services.intents is not None
        assert (await client.get("/intents")).status_code == 200
        preset = await form(
            client, "/intents", "/presets/new", name="Day time", scope=CS, low="20,5", high="22"
        )
        assert preset.status_code == 303
        assert set(await services.intents.presets()) == {"day-time"}
        comfort_range = await form(
            client,
            "/intents",
            "/intents",
            kind="comfort_range",
            scope=CS,
            **{"p0.preset": "day-time", "p0.days": "0", "p0.start": "06:00", "p0.end": "22:00"},
        )
        assert comfort_range.status_code == 200, comfort_range.text
        assert "Asked for." in comfort_range.text
        warmer = await form(client, "/intents", "/intents", kind="warmer", scope=CS, offset="1")
        assert warmer.status_code == 200
        assert "Warmer, please (+1 °C): until the next change" in warmer.text
        cooler = await form(client, "/intents", "/intents", kind="warmer", scope=CS, offset="-1")
        assert "Cooler, please (-1 °C): until the next change" in cooler.text
        listed = (await client.get("/intents")).text
        assert "<summary>Cooler, please (-1 °C)" in listed
        assert "Warmer, please (-1 °C)" not in listed
        kinds = {i.kind: i for i in await services.intents.all()}
        assert set(kinds) == {"comfort_range", "warmer"}
        assert kinds["comfort_range"].expectations[0].contexts[0].days == (0,)
        ended = await form(client, "/intents", f"/intents/{kinds['warmer'].id}/end", next="/")
        assert ended.status_code == 303
        assert ended.headers["location"] == "/"
        bad = await form(client, "/intents", "/intents", kind="warmer", scope=CS, offset="x")
        assert bad.status_code == 400
        assert "offset is a number" in bad.text


async def test_what_was_asked_for_folds_out(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, services, client):
        assert services.intents is not None
        await login(client, "admin")
        await form(
            client, "/intents", "/presets/new", name="Day time", scope=CS, low="20,5", high="22"
        )
        await form(
            client,
            "/intents",
            "/intents",
            kind="comfort_range",
            scope=CS,
            **{"p0.preset": "day-time", "p0.days": "0", "p0.start": "06:00", "p0.end": "22:00"},
        )
        ranks = ["comfort_low", "must_deadlines", "should_deadlines", "comfort_high", "power_peak"]
        await form(
            client,
            "/intents",
            "/intents",
            kind="priority_order",
            price="on",
            **{f"rank{n}": key for n, key in enumerate(ranks, 1)},
        )
        page = (await client.get("/intents")).text
        assert page.count('class="intent"') == 2
        comfort_range = (
            "<li>Day time: rooms 20.5\N{EN DASH}22.0 °C: Monday, 6:00"  # the clock's own
        )
        assert comfort_range in page
        assert "<li>Should be met; may yield.</li>" in page
        assert "<li>Shift by price: on</li>" in page
        assert "<li>Rooms not below their comfort range</li>" in page
        # The five rows given, then the pools and price, which an order lacking them puts last.
        assert "price comes last: it decides only what everything else leaves open" in page
        order = next(i for i in await services.intents.all() if i.kind == "priority_order")
        assert order.parameters["order"] == [*ranks, "pools", "price"]


async def test_changing_what_was_asked_for(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, services, client):
        headers = await login(client, "admin")
        assert services.intents is not None
        await form(
            client, "/intents", "/presets/new", name="Day time", scope=CS, low="20,5", high="22"
        )
        day = {"p0.preset": "day-time", "p0.start": "06:00", "p0.end": "22:00"}
        await form(client, "/intents", "/intents", kind="comfort_range", scope=CS, **day)
        await form(client, "/intents", "/intents", kind="warmer", scope=CS, offset="1")
        found = {i.kind: i for i in await services.intents.all()}
        comfort_range, warmer = found["comfort_range"], found["warmer"]
        page = (await client.get("/intents")).text
        assert f'action="/intents/{comfort_range.id}/edit"' in page
        assert 'name="p0.start" value="06:00"' in page  # filled in with what it holds
        # A step added in the spare row.
        saturday = {"p1.preset": "day-time", "p1.days": "5", "p1.start": "08:00", "p1.end": "23:00"}
        changed = await form(
            client, "/intents", f"/intents/{comfort_range.id}/edit", scope=CS, **day, **saturday
        )
        assert changed.status_code == 200, changed.text
        assert "Asked for." in changed.text
        stored = await services.intents.get(comfort_range.id)
        assert (stored.id, len(stored.expectations)) == (comfort_range.id, 2)
        # Over the API: the whole request, its kind left out.
        put = await client.put(
            f"/api/v1/intents/{warmer.id}", json={"scope": CS, "offset": -1}, headers=headers
        )
        assert put.status_code == 200, put.text
        assert put.json()["accepted"]
        assert (await services.intents.get(warmer.id)).parameters == {"offset": -1.0}
        # A preset changed in place: every intent naming it follows.
        assert 'action="/presets/day-time"' in page
        moved = await form(
            client, "/intents", "/presets/day-time", name="Day", scope=CS, low="21", high="22,5"
        )
        assert moved.status_code == 303
        preset = (await services.intents.presets())["day-time"]
        assert (preset.name, preset.low, preset.high) == ("Day", 21, 22.5)


async def test_every_kind_can_be_changed_on_the_page(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, services, client):
        await login(client, "admin")
        intents = services.intents
        assert intents is not None
        admin = frozenset({"*"})
        for preset in (
            Preset(id="day", name="Day", scope=CS, low=20.5, high=22.0),
            Preset(id="more", name="More", scope=CS, top=55.0),
        ):
            await intents.put_preset(preset, who="admin", granted=admin)
        now = datetime.now(UTC)
        who: dict[str, Any] = {"principal": "user:admin", "created": now}
        soon = now + timedelta(hours=20)
        asked = [
            kinds.comfort_range(CS, [("day", ((0,), time(6), time(22)))], **who),
            kinds.hot_water_by(CS, [("more", (5,), time(7)), (52.0, (), time(19))], **who),
            kinds.hot_water_minimum(CS, 40.0, **who),
            kinds.priority_order(order=PRIORITY_ORDER, price=True, **who),
            kinds.auxiliary_policy("limit", kw=3.0, **who),
            kinds.quiet_hours([((), time(22), time(7))], **who),
            kinds.warmer(CS, 1.0, until=soon, **who),
            kinds.bath(CS, 52, soon, **who),
            kinds.guests(soon, {CS: "day"}, hot_water="more", **who),
            kinds.control_paused(soon, **who),
            kinds.fireplace(CS, **who),
            kinds.boost_now(CS, **who),
        ]
        for intent in asked:
            assert (await intents.create(intent, granted=admin)).accepted, intent.kind
        page = await client.get("/intents")
        assert page.status_code == 200
        stored = await intents.all()
        assert {i.kind for i in stored} >= {"hot_water_by", "priority_order", "guests", "bath"}
        for intent in stored:
            assert f'action="/intents/{intent.id}/edit"' in page.text, intent.kind


async def test_shadow_beside_the_pump(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        await r.executor.set_mode(OFFSET, "shadow", who="admin")
        assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")).outcome == (
            "shadowed"
        )
        page = await client.get("/shadow")
        assert page.status_code == 200
        assert "set to 2" in page.text
        assert "shadow-chart" in page.text
        logged = (await client.get("/api/v1/shadow?days=1", headers=headers)).json()
        assert [(x["setting"], x["params"]) for x in logged] == [(OFFSET, {"value": 2})]
        assert logged[0]["found"]["hp1/x.fake.offset"]["value"] == -4
        exported = await client.get(f"/api/v1/shadow.csv?setting={OFFSET}", headers=headers)
        assert exported.headers["content-type"].startswith("text/csv")
        lines = exported.text.splitlines()
        assert lines[0] == "time,setting,asked,value,the device showed,why"
        assert f"{OFFSET},set,2,hp1/x.fake.offset=-4" in lines[1]
        series = (
            await client.get(f"/api/v1/shadow/series?setting={OFFSET}&days=1", headers=headers)
        ).json()
        assert series["point"] == "hp1/x.fake.offset"
        assert [s["value"] for s in series["shadow"]] == [2]
        assert (await client.get("/shadow?day=nonsense")).status_code == 200  # said, not raised


async def test_now_says_how_far_price_may_move_the_target(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, services, client):
        await login(client, "admin")
        assert services.intents is not None
        await form(client, "/intents", "/presets/new", name="Narrow", scope=CS, low="19", high="19")
        await form(
            client,
            "/intents",
            "/intents",
            kind="comfort_range",
            scope=CS,
            **{"p0.preset": "narrow"},
        )
        await form(client, "/intents", "/intents", kind="priority_order", price="on")
        page = (await client.get("/intents")).text
        assert "the comfort range is a single temperature, so price" in page
        await form(
            client, "/intents", "/presets/narrow", name="Narrow", scope=CS, low="19", high="19,5"
        )
        page = (await client.get("/intents")).text
        assert "price may move the target up to 0.25 °C either way" in page  # to the edges
        await form(
            client, "/intents", "/presets/narrow", name="Narrow", scope=CS, low="19", high="21"
        )
        page = (await client.get("/intents")).text
        assert "price may move the target up to 1" in page


async def test_coming_from_nibepi(tmp_path: Path) -> None:
    from nibepi_configs import BROKER_PASSWORD, line_ours

    from thermaestro.store import Mqtt, Room, Sensor

    async with site(tmp_path) as (_, services, client):
        headers = await login(client, "admin")
        page = (await client.get("/setup/nibepi")).text
        assert 'enctype="multipart/form-data"' in page
        upload = {"config": ("config.json", json.dumps(line_ours()), "application/json")}
        read = await client.post("/setup/nibepi", data={"csrf": csrf_of(page)}, files=upload)
        assert read.status_code == 303, read.text
        location = read.headers["location"]
        draft = (await client.get(location)).text
        assert "the MQTT broker at localhost:1883" in draft
        assert BROKER_PASSWORD not in draft
        token = location.split("draft=")[1].split("#")[0]
        chosen = ["location:", "mqtt:", "room:living-room", "sensor:living-room", "sensor:hall"]
        made = await client.post(
            f"/setup/nibepi/{token}/confirm",
            data={"csrf": csrf_of(draft), "items": chosen, "timezone": "Europe/Stockholm"},
        )
        assert made.status_code == 200, made.text
        assert "Made:" in made.text
        mqtt = await services.db.get(Mqtt)
        assert mqtt is not None
        assert (mqtt.host, mqtt.password) == ("localhost", "mqtt.password")
        secret = await services.secrets.get("mqtt.password")
        assert secret is not None
        assert secret.get_secret_value() == BROKER_PASSWORD
        rooms = await services.db.all(Room)
        assert [r.name for r in rooms.values()] == ["Living room"]
        sensors = {s.name: s for s in (await services.db.all(Sensor)).values()}
        assert sensors["Living room"].room == next(iter(rooms))
        assert sensors["Hall"].room is None
        assert "Office" not in sensors  # not ticked
        stored = await services.db.get(NibePiReview)  # for the review of the pump's settings
        assert stored is not None
        assert (stored.pump, stored.offsets, stored.stopped) == ("pump", {1: -1.0}, None)
        gone = await client.post(
            f"/setup/nibepi/{token}/confirm", data={"csrf": csrf_of(draft), "items": chosen}
        )
        assert "that draft is gone" in gone.text
        # Over the API: the draft, with secrets by name only.
        answer = await client.post(
            "/api/v1/import/nibepi", json={"config": json.dumps(line_ours())}, headers=headers
        )
        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert body["secrets"] == ["mqtt.password"]
        assert BROKER_PASSWORD not in answer.text
        assert {"key": "pump:pump", "optional": False}.items() <= next(
            i for i in body["items"] if i["kind"] == "pump"
        ).items()
        refused = await client.post("/api/v1/import/nibepi", json={"config": "{}"}, headers=headers)
        assert refused.status_code == 400


F1245 = load("bus").model("F1245")


class NibeLike(SettingDevice):
    """The fake, saying it is a Nibe F1245 on the bus, with a few of its registers, kept raw
    and read in their units."""

    def __init__(self) -> None:
        super().__init__()
        # The hot-water period 0 min; heating stop 17.0 °C and word order 0, as from the
        # factory; the auxiliary heater's stop 6.0 °C, not its 5.0.
        self.registers.update(
            {"x.nibe.47134": 0, "x.nibe.47375": 170, "x.nibe.48852": 0, "x.nibe.47376": 60}
        )

    async def write(self, request: Write, send: Send) -> None:
        factor = F1245.register(int(request.point.rpartition(".")[2])).factor
        await super().write(request.model_copy(update={"value": request.value * factor}), send)

    async def handle(self, request: Message, send: Send) -> None:
        if not isinstance(request, Describe):
            await super().handle(request, send)
            return

        async def as_nibe(message: Message) -> None:
            if isinstance(message, Described):
                identity = Identity(vendor="Nibe", model="F1245", map="nibe-bus-F1245")
                unit = message.nodes[0].model_copy(update={"identity": identity})
                message = message.model_copy(update={"nodes": (unit, *message.nodes[1:])})
            await send(message)

        await super().handle(request, as_nibe)

    def envelope(self, point: str) -> Envelope:
        found = super().envelope(point)
        name = point.rpartition("/")[2]
        if not name.startswith("x.nibe.") or not isinstance(found.value, int | float):
            return found
        raw = round(found.value)
        factor = F1245.register(int(name[7:])).factor
        return found.model_copy(update={"raw": raw, "value": raw / factor if factor > 1 else raw})


async def test_the_review_of_the_pumps_settings(tmp_path: Path) -> None:
    async with site(tmp_path, NibeLike()) as (r, _, client):
        headers = await login(client, "admin")
        await r.db.put(NibePiReview(pump="dev", before={47134: 30}))
        page = (await client.get("/setup/nibepi")).text
        assert "NibePi is stopped" in page
        early = await client.post("/api/v1/import/nibepi/review/read", json={}, headers=headers)
        assert early.status_code == 400
        assert "first say that NibePi is stopped" in early.json()["error"]
        stopped = await form(client, "/setup/nibepi", "/setup/nibepi/stopped")
        assert stopped.status_code == 303
        await form(client, "/setup/nibepi", "/setup/nibepi/read")

        async def reviewed() -> dict[str, Any]:
            answer = await client.get("/api/v1/import/nibepi/review")
            body: dict[str, Any] = answer.json()
            return body

        async with asyncio.timeout(10):
            while not (await reviewed())["reading"]["finished"]:
                await asyncio.sleep(0.05)
        rows = {row["register"]: row for row in (await reviewed())["rows"]}
        period = rows[47134]
        assert (period["now"]["value"], period["default"], period["before"]) == (0, 60, 30)
        assert period["recommended"]
        assert rows[47375]["differs"] is False  # 17.0 °C, as from the factory
        assert 48132 not in rows  # the one-time increase isn't on
        assert rows[48852]["writable"] is False
        page = (await client.get("/setup/nibepi")).text
        assert 'id="register-47134"' in page
        assert "Set to before NibePi" in page
        done = await form(
            client, "/setup/nibepi", "/setup/nibepi/write", register="47134", value="30"
        )
        assert done.status_code == 303, done.text
        assert r.device.registers["x.nibe.47134"] == 30
        rows = {row["register"]: row for row in (await reviewed())["rows"]}
        assert rows[47134]["now"]["value"] == 30
        unknown = await client.post(
            "/api/v1/import/nibepi/review/write",
            json={"register": 1, "value": 1},
            headers=headers,
        )
        assert unknown.status_code == 400
        # Every setting beside its default: only those read and differing are listed.
        everything = await client.post(
            "/api/v1/import/nibepi/review/read", json={"everything": True}, headers=headers
        )
        assert everything.status_code == 200
        async with asyncio.timeout(20):
            while not (await reviewed())["compared"]["finished"]:
                await asyncio.sleep(0.05)
        compared = (await reviewed())["compared"]
        assert [row["register"] for row in compared["rows"]] == [47376]
        assert compared["rows"][0]["now"]["value"] == 6.0
        assert compared["unread"] == compared["total"] - 1  # the fake has no others


async def test_the_overview_asks_for_a_while(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with site(tmp_path) as (_, services, client):
        await login(client, "kid")
        page = await client.get("/")
        assert page.status_code == 200
        # Nothing to control yet (the pump not read, or none): nothing to ask for.
        assert "Make a temporary request" not in page.text
        assert 'value="fireplace"' not in page.text
        scopes = {"systems": [(CS, "Radiators")], "tanks": [], "pools": [], "rooms": []}
        monkeypatch.setattr(services, "intent_scopes", lambda caller: scopes)
        page = await client.get("/")
        assert "Make a temporary request" in page.text
        assert 'value="fireplace"' in page.text
        assert "Warmer" in page.text
        assert 'value="boost_now"' not in page.text  # no tank
        assert 'value="control_paused"' not in page.text  # the household has no right to it


async def test_saying_what_you_want(tmp_path: Path) -> None:
    """What is typed is answered in the conversation with a form to check; asking from it
    answers there too, and has the page show what applies at once."""
    chat = {"hx-request": "true"}
    async with site(tmp_path) as (_, services, client):
        headers = await login(client, "kid")
        token = csrf_of((await client.get("/")).text)
        said = await client.post("/ask", data={"csrf": token, "text": "bad kl 19.30"}, headers=chat)
        assert said.status_code == 200
        assert '<p class="said">bad kl 19.30</p>' in said.text
        assert 'name="kind" value="bath"' in said.text
        assert 'T19:30"' in said.text
        assert "<html" not in said.text  # lines of the conversation, not a page
        quiet = await client.post(
            "/ask", data={"csrf": token, "text": "away", "quiet": "1"}, headers=chat
        )
        assert 'class="said"' not in quiet.text  # a button's, not something said
        assert 'name="kind" value="away"' in quiet.text
        puzzled = await client.post(
            "/ask", data={"csrf": token, "text": "vad blir det för väder"}, headers=chat
        )
        assert "I didn't understand that" in puzzled.text
        read = await client.post(
            "/api/v1/intents/understand", json={"text": "extra varmvatten"}, headers=headers
        )
        assert (read.json()["kind"], read.json()["missing"]) == ("boost_now", [])
        asked = await client.post(
            "/intents", data={"csrf": token, "kind": "fireplace"}, headers=chat
        )
        assert "Asked for." in asked.text, asked.text
        assert asked.headers["hx-trigger"] == "page-changed"
        assert "<html" not in asked.text
        assert services.intents is not None
        assert [i.kind for i in await services.intents.all()] == ["fireplace"]
        refused = await client.post(
            "/intents", data={"csrf": token, "kind": "warmer", "offset": "x"}, headers=chat
        )
        assert "offset is a number" in refused.text
        assert "hx-trigger" not in refused.headers
        # Without scripts, the answer is a page of its own.
        page = await client.post("/ask", data={"csrf": token, "text": "a bath at 19:30"})
        assert "<h1>Make a temporary request</h1>" in page.text


async def test_the_plan_page_shows_what_was_asked(tmp_path: Path) -> None:
    async with site(tmp_path) as (r, _, client):
        headers = await login(client, "admin")
        await client.put(
            f"/api/v1/settings/{OFFSET}/mode", json={"mode": "shadow"}, headers=headers
        )
        result = await r.executor.act(
            OFFSET, "set", {"value": 2}, who="planner", why="cheap hours: warming"
        )
        assert result.outcome == "shadowed"
        changes = (await client.get("/api/v1/plan/changes")).json()
        assert [(c["setting"], c["outcome"], c["why"]) for c in changes] == [
            (OFFSET, "shadowed", "cheap hours: warming")
        ]
        page = await client.get("/plan")
        assert page.status_code == 200
        assert "shadow: nothing was changed" in page.text
        assert "cheap hours: warming" in page.text


class _PeriodicOff(_NotPlannedYet):
    def __init__(self, events: Events) -> None:
        self.events = events


async def test_the_plan_page_says_why_hot_water_isnt_blocked(tmp_path: Path) -> None:
    """The pump's periodic increase off: no block is asked for, and its row says why."""
    async with site(tmp_path) as (r, services, client):
        events = Events(r.db)
        off = Raise("periodic.unsafe", "dev:hp1", PERIODIC_OFF, {})
        await events.raise_("periodic.unsafe:dev:hp1", off)
        services.planner = cast(Any, _PeriodicOff(events))
        await login(client, "admin")
        page = await client.get("/plan")
        assert page.status_code == 200, page.text
        assert "The pump's periodic hot-water increase is off" in html.unescape(page.text)
        client.cookies.clear()
        await login(client, "kid")
        assert "periodic" not in (await client.get("/plan")).text  # the house's workings


async def test_the_household_sees_the_plan(tmp_path: Path) -> None:
    async with site(tmp_path) as (_, _, client):
        await login(client, "kid")
        assert (await client.get("/plan")).status_code == 200
