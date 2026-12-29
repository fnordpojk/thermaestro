import asyncio
import contextlib
import json
import math
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from settingfake import SettingDevice

import thermaestro.core.executor as executor_module
from thermaestro.cap import Closed, Message, Send
from thermaestro.cap.messages import Describe, FailsafeTriggered, Op
from thermaestro.cap.model import Ack, Envelope, Promises, Value
from thermaestro.core import AuditLog, Executor, Key, PluginHost, State, Values
from thermaestro.core.events import Events
from thermaestro.core.executor import TAKEN, Delivery, _not_before, _Unrestored, left_changed
from thermaestro.store import Control, Database, Plugin, SecretStore, SettingMode

OFFSET = "dev:hp1/offset"
BLOCK = "dev:hp1/block"


@dataclass
class Rig:
    db: Database
    host: PluginHost
    executor: Executor
    device: SettingDevice
    clock: list[float]
    """Seconds added to the real time: moves the executor's day and holds on."""
    audit: Path


async def until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.02)


@asynccontextmanager
async def rig(
    tmp_path: Path,
    modes: dict[str, SettingMode] | None = None,
    device: SettingDevice | None = None,
    act_timeout_s: float = 60.0,
    watchdog_s: float = 0.3,
    **control: object,
) -> AsyncIterator[Rig]:
    device = device or SettingDevice()
    async with await Database.open(tmp_path / "t.db") as db:
        await db.put(Plugin(plugin="settingfake"), "dev")
        await db.put(Control.model_validate({"settings": modes or {}, **control}))
        audit = AuditLog(tmp_path / "audit")
        values = Values(db)
        host = PluginHost(
            db=db,
            secrets=SecretStore(tmp_path / "secrets.json"),
            values=values,
            audit=audit,
            factories={"settingfake": lambda c: device},
            backoff_s=(0.01, 0.05),
            timeout_s=2.0,
        )
        offset = [0.0]
        executor = Executor(
            db,
            host,
            values,
            audit,
            clock=lambda: time.time() + offset[0],
            verify_s=0.5,
            act_timeout_s=act_timeout_s,
            watchdog_s=watchdog_s,
            poll_s=0.05,
        )
        await executor.listen()  # as Thermaestro starts: before its plugins
        await host.start()
        await until(lambda: host.instances["dev"].state is State.UP)
        await until(lambda: Key("dev", "hp1/x.fake.offset") in values.latest)
        await executor.start()
        try:
            yield Rig(db, host, executor, device, offset, tmp_path / "audit" / "audit.jsonl")
        finally:
            await executor.stop()
            await host.stop()


def acts(db_path: Path) -> list[tuple[str, str, str, str]]:
    with closing(sqlite3.connect(db_path)) as raw:
        rows = raw.execute("SELECT setting, op, params, outcome FROM acts ORDER BY id")
        return list(rows)


def audited(r: Rig) -> list[dict[str, object]]:
    return [json.loads(line) for line in r.audit.read_text().splitlines()]


async def test_a_setting_is_off_until_the_household_turns_it_on(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert (result.outcome, result.detail) == ("refused", "this controlled setting is off")
        assert r.device.acts == []
        assert r.executor.claims == {}


async def test_what_the_device_showed_is_kept_with_each_change(tmp_path: Path) -> None:
    """In Shadow as in Active: to compare what was asked with what the device had."""
    async with rig(tmp_path, {OFFSET: "shadow", BLOCK: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(BLOCK, "activate", who="planner")
        with closing(sqlite3.connect(tmp_path / "t.db")) as raw:
            found = {
                setting: json.loads(f)
                for setting, f in raw.execute(
                    "SELECT setting, found FROM acts JOIN act_found ON act_found.act = acts.id"
                )
            }
        assert {p: v["value"] for p, v in found[OFFSET].items()} == {"hp1/x.fake.offset": -4}
        assert set(found[BLOCK]) == {"hp1/x.fake.start"}


async def test_what_was_found_doesnt_say_what_the_setting_wrote(tmp_path: Path) -> None:
    """It is what could be read of the setting's registers and of the point it is checked by: the
    same for one that writes another register, that one, or both, where the other isn't read."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        setting = r.executor.setting(OFFSET)
        assert setting is not None
        assert setting.verify.point == "hp1/x.fake.offset"
        kept = [
            r.executor._found(OFFSET, setting.model_copy(update={"touches": touches}))
            for touches in (
                ("x.fake.unread",),
                ("x.fake.offset",),
                ("x.fake.unread", "x.fake.offset"),
            )
        ]
        assert [list(found) for found in kept] == [["hp1/x.fake.offset"]] * 3
        assert kept[0] == kept[1] == kept[2]


async def test_a_change_is_claimed_sent_and_read_back(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner", why="cheap")
        assert result.outcome == "verified"
        assert r.device.registers["x.fake.offset"] == 2
        claim = r.executor.claims[OFFSET]
        assert (claim.baseline, claim.last, claim.mode) == (-4, 2, "control")
        assert acts(tmp_path / "t.db") == [(OFFSET, "set", '{"value": 2}', "verified")]
        entries = [e for e in audited(r) if str(e["what"]).startswith("setting.")]
        assert [e["what"] for e in entries] == ["setting.claim", "setting.act"]
        assert entries[1]["who"] == "planner"
        assert entries[1]["why"] == "cheap"
        # The same again changes nothing and isn't sent.
        again = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert again.outcome == "unchanged"
        assert len(r.device.acts) == 1


async def test_shadow_decides_as_control_and_sends_nothing(tmp_path: Path) -> None:
    requests: list[tuple[str, Op, dict[str, Value]]] = [
        (OFFSET, "set", {"value": 2}),
        (OFFSET, "set", {"value": 3}),  # held: changed less than 15 min ago
        (BLOCK, "activate", {}),
        (BLOCK, "activate", {}),  # already activated
        (OFFSET, "set", {"value": 11}),  # out of range
        (BLOCK, "release", {}),
    ]
    decided: dict[str, list[tuple[str, str, str]]] = {}
    modes: tuple[SettingMode, ...] = ("control", "shadow")
    for mode in modes:
        path = tmp_path / mode
        path.mkdir()
        async with rig(path, {OFFSET: mode, BLOCK: mode}) as r:
            for ref, op, params in requests:
                await r.executor.act(ref, op, params, who="planner")
            decided[mode] = [
                (setting, op, p)
                for setting, op, p, outcome in acts(path / "t.db")
                if outcome not in ("refused",)
            ]
            if mode == "shadow":
                assert r.device.acts == []
                assert r.device.registers["x.fake.offset"] == -4
                assert {o for *_, o in acts(path / "t.db")} == {"shadowed", "refused"}
    assert decided["control"] == decided["shadow"]
    assert len(decided["control"]) == 3


async def test_values_outside_what_the_setting_takes_are_refused(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control", "dev:hp1/mode": "control"}) as r:
        await r.executor.confirm_off("dev:hp1/mode", ["the schedule"], who="anna")
        high = await r.executor.act(OFFSET, "set", {"value": 11}, who="planner")
        assert (high.outcome, high.detail) == ("refused", "11 is above 10")
        half = await r.executor.act(OFFSET, "set", {"value": 1.5}, who="planner")
        assert half.detail == "1.5 isn't in steps of 1"
        word = await r.executor.act("dev:hp1/mode", "set", {"value": "lux"}, who="planner")
        assert word.detail == "'lux' isn't one of eco, normal"
        named = await r.executor.act("dev:hp1/mode", "set", {"value": "eco"}, who="planner")
        assert named.outcome == "verified"  # the device's 0 reads back as eco
        assert r.device.registers["x.fake.mode"] == 0
        assert len(r.device.acts) == 1


async def test_what_isnt_known_well_enough_isnt_used(tmp_path: Path) -> None:
    modes: dict[str, SettingMode] = {"dev:hp1/untested": "control", "dev:hp1/mode": "control"}
    async with rig(tmp_path, modes) as r:
        untested = await r.executor.act("dev:hp1/untested", "set", {"value": 3}, who="planner")
        assert untested.detail == (
            "whether this setting works isn't known well enough to use it unattended"
        )
        competing = await r.executor.act("dev:hp1/mode", "set", {"value": "eco"}, who="planner")
        assert competing.detail == "the schedule may be on: confirm it's switched off"
        await r.executor.confirm_off("dev:hp1/mode", ["the schedule"], who="anna")
        confirmed = await r.executor.act("dev:hp1/mode", "set", {"value": "eco"}, who="planner")
        assert confirmed.outcome == "verified"
        assert [a.setting for a in r.device.acts] == ["hp1/mode"]


async def test_a_precondition_must_hold(tmp_path: Path) -> None:
    async with rig(tmp_path, {"dev:hp1/curve": "control"}) as r:
        await r.device.someone_writes("x.fake.room_control", 1, tell=False)
        await until(lambda: r.host.values.latest[Key("dev", "hp1/x.fake.room_control")].value == 1)
        refused = await r.executor.act("dev:hp1/curve", "set", {"value": 9}, who="planner")
        assert refused.detail == "hp1/x.fake.room_control == 0 doesn't hold"
        # What the planner is notified of, so it doesn't ask in vain and says why.
        assert r.executor.unmet("dev:hp1/curve") == ("hp1/x.fake.room_control == 0",)
        await r.device.someone_writes("x.fake.room_control", 0, tell=False)
        await until(lambda: r.host.values.latest[Key("dev", "hp1/x.fake.room_control")].value == 0)
        assert r.executor.unmet("dev:hp1/curve") == ()
        done = await r.executor.act("dev:hp1/curve", "set", {"value": 9}, who="planner")
        assert done.outcome == "verified"
        del r.host.values.latest[Key("dev", "hp1/x.fake.room_control")]
        assert r.executor.unmet("dev:hp1/curve") == ()  # unread: not known to fail


async def test_two_settings_that_change_the_same_thing(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control", "dev:hp1/twin": "control"}) as r:
        assert (await r.executor.act(OFFSET, "set", {"value": 1}, who="planner")).outcome == (
            "verified"
        )
        twin = await r.executor.act("dev:hp1/twin", "set", {"value": 3}, who="planner")
        assert (
            twin.detail == "it changes the same as hp1/offset, which Thermaestro already controls"
        )


async def test_accepted_but_not_retained(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        r.device.not_retained.add("hp1/offset")
        result = await r.executor.act(OFFSET, "set", {"value": 3}, who="planner")
        assert (result.outcome, result.detail) == ("not_retained", "accepted, but it reads -4")
        assert r.executor.claims[OFFSET].last is None  # still as found
        r.device.not_retained.clear()
        r.device.refused.add("hp1/offset")
        refused = await r.executor.act(OFFSET, "set", {"value": 3}, who="planner")
        assert refused.outcome == "device_refused"


async def test_a_setting_holds_for_a_slot(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 1}, who="planner")
        soon = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert soon.detail == "changed less than 15 min ago"
        r.clock[0] += 900 - 30  # the next slot, a little short of it
        later = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert later.outcome == "verified"


async def test_protection_doesnt_wait_for_the_households_shortest_time(tmp_path: Path) -> None:
    """A charge asked for a protection minimum two minutes after a boost that hasn't charged
    yet: the household's 15 minutes don't hold it back, as they do any other change."""
    boost = "dev:hp1/boost"
    async with rig(tmp_path, {boost: "control"}) as r:
        first = await r.executor.act(boost, "start", who="planner")
        assert first.outcome != "refused", first.detail
        r.clock[0] += 120
        soon = await r.executor.act(boost, "start", who="planner")
        assert soon.detail == "changed less than 15 min ago"
        protected = await r.executor.act(boost, "start", who="planner", protecting=True)
        assert protected.outcome != "refused", protected.detail
        assert [a.op for a in r.device.acts] == ["start", "start"]


async def test_the_runaway_guard(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, guard=3, min_hold_s=0) as r:
        for value in (1, 2, 3):
            assert (await r.executor.act(OFFSET, "set", {"value": value}, who="p")).outcome == (
                "verified"
            )
        stopped = await r.executor.act(OFFSET, "set", {"value": 4}, who="p")
        assert stopped.detail == "stopped by the runaway guard: 3 writes in a day"
        assert await r.executor.budget("dev") == (3, 50)
        assert any(e["outcome"] == "refused" for e in audited(r) if e["what"] == "setting.act")
        r.clock[0] += 86_401
        again = await r.executor.act(OFFSET, "set", {"value": 4}, who="p")
        assert again.outcome == "verified"


async def test_the_runaway_guard_never_stops_a_way_back(tmp_path: Path) -> None:
    """Released or set to its baseline, a setting is as found: the guard counts the changes
    away from that, and a setting at its limit is still restored."""
    modes: dict[str, SettingMode] = {OFFSET: "control", BLOCK: "control"}
    async with rig(tmp_path, modes, guard=3, min_hold_s=0) as r:
        for op in ("activate", "release", "activate"):
            done = await r.executor.act(BLOCK, op, who="p")
            assert done.outcome in ("verified", "awaiting_effect"), done.detail
        released = await r.executor.act(BLOCK, "release", who="p")
        assert released.outcome != "refused", released.detail
        activated = await r.executor.act(BLOCK, "activate", who="p")
        assert activated.detail == "stopped by the runaway guard: 3 writes in a day"
        for value in (1, 2, 3):
            await r.executor.act(OFFSET, "set", {"value": value}, who="p")
        back = await r.executor.act(OFFSET, "set", {"value": -4}, who="p")  # its baseline
        assert back.outcome == "verified"


async def test_restore_puts_everything_back(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control", BLOCK: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        activated = await r.executor.act(BLOCK, "activate", who="planner")
        assert activated.outcome == "awaiting_effect"
        assert activated.detail is not None
        assert r.device.registers["x.fake.start"] == 25
        results = await r.executor.restore("Thermaestro is stopping")
        assert {ref: res.outcome for ref, res in results.items()} == {
            OFFSET: "verified",
            BLOCK: "verified",  # read since: no longer in place
        }
        assert results[BLOCK].detail is None  # what activating does isn't said of a release
        assert r.device.registers["x.fake.offset"] == -4
        assert r.device.active == set()
        assert not any(c.changed for c in r.executor.claims.values())
        restore = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore[-1]["why"] == "Thermaestro is stopping"
        assert restore[-1]["outcome"] == "ok"


def covered() -> SettingDevice:
    device = SettingDevice()
    device.transport = Promises(fate="exact", ack=Ack(means="accepted"), failsafe="supported")
    return device


async def test_a_stop_leaves_a_hold_the_failsafe_covers_activated(tmp_path: Path) -> None:
    device = covered()
    async with rig(tmp_path, {OFFSET: "control", BLOCK: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(BLOCK, "activate", who="planner")
        r.executor.manages({BLOCK})
        results = await r.executor.stopping("Thermaestro is stopping")
        assert set(results) == {OFFSET}
        assert device.registers["x.fake.offset"] == -4  # a setting is restored as before
        assert device.active == {"hp1/block"}
        assert r.executor.claims[BLOCK].active
        [left] = [e for e in audited(r) if e["what"] == "setting.left"]
        assert left["why"] == "Thermaestro is stopping"
        assert left["details"] == {"settings": [BLOCK], "to": "failsafe"}


@pytest.mark.parametrize(("device", "managed"), [(SettingDevice, {BLOCK}), (covered, set())])
async def test_a_stop_releases_a_hold_left_to_no_one(
    tmp_path: Path, device: Callable[[], SettingDevice], managed: set[str]
) -> None:
    """No fail-safe timeout covers it, or the planner doesn't manage it (one offered only to be
    released, say): restored as Thermaestro stops."""
    async with rig(tmp_path, {BLOCK: "control"}, device()) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.executor.manages(managed)
        results = await r.executor.stopping("Thermaestro is stopping")
        assert [(ref, res.outcome) for ref, res in results.items()] == [(BLOCK, "verified")]
        assert r.device.active == set()
        assert not any(e["what"] == "setting.left" for e in audited(r))


async def beating(r: Rig, seconds: float, managed: frozenset[str] = frozenset({BLOCK})) -> None:
    """The planner sending its heartbeat, saying which blocks it manages, for longer than the
    watchdog's period."""
    async with asyncio.timeout(seconds + 1):
        for _ in range(round(seconds / 0.05)):
            r.executor.manages(managed)
            r.executor.heartbeat()
            await asyncio.sleep(0.05)


def restored(r: Rig) -> bool:
    """Whether a restore is recorded: the device releases a block before the audit log
    says so."""
    return any(e["what"] == "setting.restore" for e in audited(r))


async def left_under_the_failsafe(tmp_path: Path, device: SettingDevice) -> None:
    """The block activated, the planner managing it, and Thermaestro stopped: left activated."""
    async with rig(tmp_path, {BLOCK: "control"}, device) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.executor.manages({BLOCK})
        await r.executor.stopping("Thermaestro is stopping")
    assert device.active == {"hp1/block"}


async def test_a_hold_left_under_the_failsafe_is_the_planners_after_a_restart(
    tmp_path: Path,
) -> None:
    device = covered()
    await left_under_the_failsafe(tmp_path, device)
    async with rig(tmp_path, {BLOCK: "control"}, device) as r:
        await beating(r, 0.8)
        assert device.active == {"hp1/block"}
        assert r.executor.claims[BLOCK].active
        assert not any(e["what"] == "setting.restore" for e in audited(r))
        assert [a.op for a in device.acts] == ["activate"]  # nothing sent since


async def test_a_block_left_under_the_failsafe_no_planner_takes_control_of_is_restored(
    tmp_path: Path,
) -> None:
    device = covered()
    await left_under_the_failsafe(tmp_path, device)
    async with rig(tmp_path, {BLOCK: "control"}, device) as r:
        await until(lambda: device.active == set() and restored(r))
        [restore] = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore["why"] == "the planner didn't take control of a block left active"
        assert not r.executor.claims[BLOCK].active


async def test_a_block_left_under_the_failsafe_the_planner_doesnt_manage_is_restored(
    tmp_path: Path,
) -> None:
    """The planner sends its heartbeat, managing other blocks: this one isn't its to keep, so
    it is restored at once, without waiting for the watchdog."""
    device = covered()
    await left_under_the_failsafe(tmp_path, device)
    # The watchdog's period far off: only a heartbeat without it can restore it now.
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=60.0) as r:
        await asyncio.sleep(0.3)
        assert device.active == {"hp1/block"}  # waiting for the planner
        r.executor.manages({"dev:hp1/other_block"})
        r.executor.heartbeat()
        await until(lambda: device.active == set() and restored(r))
        [restore] = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore["why"] == "the planner doesn't manage a block left active"
        assert not r.executor.claims[BLOCK].active


@pytest.mark.parametrize("names", [False, True], ids=["without", "naming"])
async def test_a_heartbeat_from_before_the_plugin_came_up_doesnt_restore_a_block(
    tmp_path: Path, names: bool
) -> None:
    """The planner sends its heartbeat from a look taken before the pump's plugin came up, so it
    couldn't see the block's tank: the block waits for a look taken since. One naming it
    keeps it; one without it restores it."""
    device = covered()
    await left_under_the_failsafe(tmp_path, device)
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=60.0) as r:
        r.executor.manages(set(), observed=0.0)  # looked before anything was up
        r.executor.heartbeat()
        await asyncio.sleep(0.3)
        assert device.active == {"hp1/block"}
        assert not any(e["what"] == "setting.restore" for e in audited(r))
        r.executor.manages({BLOCK} if names else set())  # a look now
        r.executor.heartbeat()
        if names:
            await asyncio.sleep(0.3)
            assert device.active == {"hp1/block"}
            assert [a.op for a in device.acts] == ["activate"]
        else:
            await until(lambda: device.active == set() and restored(r))
            [restore] = [e for e in audited(r) if e["what"] == "setting.restore"]
            assert restore["why"] == "the planner doesn't manage a block left active"


async def test_a_look_taken_once_the_plugin_is_up_counts_before_the_hold_is_looked_at(
    tmp_path: Path,
) -> None:
    """The plugin comes up, the planner looks without the block, and only then is the block
    left activated looked at: the look came after the plugin was up, so the block is restored
    at once, not after the watchdog's period."""
    device = covered()
    await left_under_the_failsafe(tmp_path, device)
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=60.0) as r:
        up = r.host.instances["dev"].up_since
        assert up is not None
        assert up <= time.time()
        r.executor.manages(set())  # before the block's first look
        r.executor.heartbeat()
        await until(lambda: device.active == set() and restored(r))
        [restore] = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore["why"] == "the planner doesn't manage a block left active"


async def test_a_release_whose_fate_isnt_known_leaves_the_block_to_restore(
    tmp_path: Path,
) -> None:
    """The plugin says it doesn't know what became of a release, and the device still has
    the block: it may be activated, so it is still Thermaestro's to restore."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        activated = await r.executor.act(BLOCK, "activate", who="planner")
        assert activated.accepted is not None  # when the device took it
        r.device.unknowing.add("hp1/block")
        released = await r.executor.act(BLOCK, "release", who="planner")
        assert (released.outcome, released.detail) == ("timeout", "no answer came")
        assert released.accepted is None
        assert r.device.active == {"hp1/block"}
        assert r.executor.claims[BLOCK].active
        assert not r.executor.all_restored([BLOCK])
        r.device.unknowing.clear()
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[BLOCK].outcome == "verified"  # read since: it is gone
        assert r.device.active == set()
        assert [a.op for a in r.device.acts] == ["activate", "release", "release"]


def lapses(r: Rig) -> list[tuple[object, object]]:
    rows = [e for e in audited(r) if e["what"] == "setting.lapsed"]
    return [(e["outcome"], e["details"]["believed"]) for e in rows]  # type: ignore[index]


async def test_a_block_whose_activation_didnt_take_is_found_at_once(tmp_path: Path) -> None:
    """Its fate isn't known and the device didn't take it: read at once, it isn't taken as
    active, recorded and raised, so the planner activates it again."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        events = r.executor.events = Events(r.db)
        r.device.unknowing.add("hp1/block")
        lost = await r.executor.act(BLOCK, "activate", who="planner")
        assert lost.outcome == "timeout"
        assert not r.executor.claims[BLOCK].active
        assert lapses(r) == [("released", "activated")]
        [raised] = await events.since(0, "setting.lapsed:")
        assert (raised.key, raised.args) == (f"setting.lapsed:{BLOCK}", {"setting": BLOCK})
        assert raised.message == executor_module.LAPSED[False]
        r.device.unknowing.clear()
        r.clock[0] += 900  # past the shortest time between two changes, from the lost one
        again = await r.executor.act(BLOCK, "activate", who="planner")
        assert again.outcome == "awaiting_effect"
        assert r.device.active == {"hp1/block"}
        assert r.executor.claims[BLOCK].active


async def test_a_write_whose_fate_wasnt_known_and_took_is_settled_quietly(
    tmp_path: Path,
) -> None:
    """Its fate isn't known, and the device has it: nothing to record but the write."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        r.device.unknown_after_apply.add("hp1/block")
        took = await r.executor.act(BLOCK, "activate", who="planner")
        assert took.outcome == "timeout"
        assert r.executor.claims[BLOCK].active
        released = await r.executor.act(BLOCK, "release", who="planner")
        assert released.outcome == "timeout"
        assert not r.executor.claims[BLOCK].active
        assert r.device.active == set()
        assert lapses(r) == []


@pytest.mark.parametrize("undone", ["not_kept", "undone"])
async def test_a_block_not_in_place_before_a_round_is_released_in_the_claim(
    tmp_path: Path, undone: str
) -> None:
    """Accepted and not kept, or undone later at the device with no write anyone sees:
    the check before the planner's round finds it, so the planner activates it again."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        if undone == "not_kept":
            r.device.not_retained.add("hp1/block")
        await r.executor.act(BLOCK, "activate", who="planner")
        if undone == "undone":
            r.device.active.discard("hp1/block")
        assert r.executor.claims[BLOCK].active
        await r.executor.confirm_blocks()
        assert not r.executor.claims[BLOCK].active
        assert lapses(r) == [("released", "activated")]
        await r.executor.confirm_blocks()
        assert len(lapses(r)) == 1  # as the device has it now: nothing more


async def test_a_block_still_in_place_after_its_release_is_active_in_the_claim(
    tmp_path: Path,
) -> None:
    """The release was accepted and not kept: read since, the block is still in place, so it
    isn't taken as released, and the planner releases it again. Once it is gone, verified."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.device.not_retained.add("hp1/block")
        kept = await r.executor.act(BLOCK, "release", who="planner")
        assert (kept.outcome, kept.detail) == (
            "not_retained",
            "accepted, but the block is still in place",
        )
        assert r.executor.claims[BLOCK].active
        await r.executor.confirm_blocks()
        assert lapses(r) == []  # as Thermaestro has it
        r.device.not_retained.clear()
        released = await r.executor.act(BLOCK, "release", who="planner")
        assert released.outcome == "verified"
        assert r.device.active == set()
        assert not r.executor.claims[BLOCK].active


@pytest.mark.parametrize("mode", ["shadow", "off"])
async def test_a_release_not_kept_out_of_active_stays_to_restore(
    tmp_path: Path, mode: SettingMode
) -> None:
    """Taken out of Active, the block's release accepted and not kept: a reading since says
    it is still in place, so it isn't taken as restored, nor left so because nothing checks
    a block out of Active. It is tried again until the device has it released."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.device.not_retained.add("hp1/block")
        await r.executor.set_mode(BLOCK, mode, who="anna")
        assert r.device.active == {"hp1/block"}
        assert r.executor.claims[BLOCK].active
        assert not r.executor.all_restored([BLOCK])
        [restore] = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore["details"] == {BLOCK: "not_retained"}
        r.device.not_retained.clear()
        await until(lambda: r.device.active == set() and r.executor.all_restored([BLOCK]))
        assert [a.op for a in r.device.acts] == ["activate", "release", "release"]


async def test_a_block_is_checked_by_a_reading_since_its_last_write(tmp_path: Path) -> None:
    """One taken since the write came back serves, so a round adds nothing to what the plugin
    reads anyway; one from before it can't say what the write left. After a restart, with
    no write in this run, one taken since the start."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        r.clock[0] += 300  # began a while before the write
        r.device.delay_s = 1.0  # sent, then a second before it comes back
        sent = time.time() + r.clock[0]
        await r.executor.act(BLOCK, "activate", who="planner")
        back = time.time() + r.clock[0]
        r.device.delay_s = 0.0
        r.clock[0] += 600
        await r.executor.confirm_blocks()
        assert sent + 0.99 <= r.device.read_after[-1].timestamp() <= back + 0.01
    async with rig(tmp_path, {BLOCK: "control"}, r.device) as again:
        started = time.time()
        again.clock[0] += 600
        await again.executor.confirm_blocks()
        # The executor began as the rig came up, a moment before.
        assert again.device.read_after[-1].timestamp() == pytest.approx(started, abs=5)
        assert again.executor.claims[BLOCK].active


@pytest.mark.parametrize("waiting", ["pending", "drift"])
async def test_a_block_is_left_to_what_already_decides_it(tmp_path: Path, waiting: str) -> None:
    """A change whose fate is still being found, or a block released to the household for a
    change Thermaestro didn't make: what the device reads doesn't decide it here."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.device.active.discard("hp1/block")
        claim = r.executor.claims[BLOCK]
        if waiting == "pending":
            claim.pending = {"op": "activate", "params": {}}
            claim.outstanding.append(Delivery("activate", {}))  # it may still come
        else:
            claim.drift = "someone else changed it"
        await r.executor.confirm_blocks()
        assert claim.active
        assert lapses(r) == []


async def test_a_block_is_checked_only_in_active_and_with_a_fresh_reading(
    tmp_path: Path,
) -> None:
    """In Shadow nothing was written, so there is nothing to check; a reading from before
    the check says nothing of the device now, and changes nothing."""
    async with rig(tmp_path, {BLOCK: "shadow"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        before = len(r.device.read_after)
        await r.executor.confirm_blocks()
        assert len(r.device.read_after) == before
        assert r.executor.claims[BLOCK].active
    (tmp_path / "b").mkdir()
    async with rig(tmp_path / "b", {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.device.active.discard("hp1/block")
        r.device.stale["x.fake.held"] = False  # as read an hour ago
        await r.executor.confirm_blocks()
        assert r.executor.claims[BLOCK].active
        assert lapses(r) == []


@pytest.mark.parametrize("reads", ["as_found", "elsewhere"])
async def test_over_a_route_that_cant_tell_nothing_read_ends_what_is_to_restore(
    tmp_path: Path, reads: str
) -> None:
    """Changed over a route that could tell; then the route is one that can't say what became
    of a request (plain NibeGW), whose replies may be put to the wrong request. Whatever the
    device reads there, as found or as someone else left it, ends nothing: not the block's
    check before a round, nor a reading of the offset pushed or asked for after the restart.
    Both stay to restore, refused there, until a route that can tell reads them again."""
    modes: dict[str, SettingMode] = {BLOCK: "control", OFFSET: "control"}
    async with rig(tmp_path, modes) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
    device = r.device
    device.transport = Promises(fate="best_effort", ack=Ack(means="accepted"))
    device.refused = {"hp1/block", "hp1/offset"}  # as such a route refuses every change
    device.active.discard("hp1/block")
    device.registers["x.fake.offset"] = -4 if reads == "as_found" else 7
    async with rig(tmp_path, modes, device) as r:
        assert not r.executor.checkable(BLOCK)
        await r.executor.confirm_blocks()

        # The restart's restores, each tried and refused, not waiting for a reading.
        def tried() -> set[tuple[str, str]]:
            return {(a.setting, a.op) for a in device.acts[2:]}

        await until(lambda: tried() >= {("hp1/block", "release"), ("hp1/offset", "set")})
        await asyncio.sleep(0.3)  # and readings pushed meanwhile
        block, offset = r.executor.claims[BLOCK], r.executor.claims[OFFSET]
        assert (block.active, block.drift) == (True, None)
        assert (offset.last, offset.drift) == (2, None)
        assert not r.executor.all_restored([BLOCK, OFFSET])
        assert lapses(r) == []
    device.transport = Promises(fate="exact", ack=Ack(means="accepted"))
    device.refused.clear()
    async with rig(tmp_path, modes, device, act_timeout_s=1.0) as r:
        # Read again, as anywhere: the block released; the offset as found is restored, or
        # released as someone else's change, by whichever reading comes first.
        await until(lambda: not r.executor.claims[BLOCK].active)
        offset = r.executor.claims[OFFSET]
        await until(lambda: offset.drift is not None or not offset.changed)
        value = -4 if reads == "as_found" else 7
        assert (reads == "as_found" and not offset.changed) or f"reads {value}" in str(offset.drift)


async def test_a_change_over_a_route_that_cant_tell_isnt_checked_by_a_reading(
    tmp_path: Path,
) -> None:
    """Should such a route take a change at all, no reading there says it took: its fate
    stays unknown, and what to restore with it."""
    device = SettingDevice()
    device.transport = Promises(fate="best_effort", ack=Ack(means="accepted"))
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert (result.outcome, result.detail) == (
            "timeout",
            "its route can't say what became of a change",
        )
        assert r.executor.claims[OFFSET].pending is not None
        assert not r.executor.all_restored([OFFSET])


async def test_a_change_in_flight_waits_over_a_route_that_cant_tell(tmp_path: Path) -> None:
    """A change whose fate isn't known, left by a run over a route that could tell: a restart
    over one that can't (plain NibeGW) keeps it in flight, as what was set before it, and
    doesn't take it as taken. A route that can tell then reads which it is, and restores."""
    modes: dict[str, SettingMode] = {OFFSET: "control"}
    async with rig(tmp_path, modes, act_timeout_s=0.3) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.device.quiet = True  # no reading comes to say what became of the next
        r.device.stalled.add("hp1/offset")  # not taken, and never answered
        r.clock[0] += 3600  # past the shortest time between two changes
        lost = await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")
        assert lost.outcome == "timeout"
        claim = r.executor.claims[OFFSET]
        assert (claim.last, claim.pending) == (2, {"op": "set", "params": {"value": 5}})
    device = r.device
    device.quiet = False
    device.stalled.clear()
    device.transport = Promises(fate="best_effort", ack=Ack(means="accepted"))
    device.refused = {"hp1/offset"}  # as such a route refuses every change
    async with rig(tmp_path, modes, device) as r:
        await until(lambda: any(e["what"] == "setting.restore" for e in audited(r)))
        await asyncio.sleep(0.3)  # and readings pushed meanwhile
        claim = r.executor.claims[OFFSET]
        assert (claim.last, claim.pending, claim.drift) == (
            2,
            {"op": "set", "params": {"value": 5}},
            None,
        )
        assert not r.executor.all_restored([OFFSET])
    device.transport = Promises(fate="exact", ack=Ack(means="accepted"))
    device.refused.clear()
    # Once what was in flight at the restart can't land any more.
    async with rig(tmp_path, modes, device, act_timeout_s=0.3) as r:
        claim = r.executor.claims[OFFSET]
        await until(lambda: not claim.changed)
        assert (claim.drift, claim.pending) == (None, None)
        assert device.registers["x.fake.offset"] == -4


async def test_over_a_route_that_cant_tell_no_write_it_sees_ends_what_is_to_restore(
    tmp_path: Path,
) -> None:
    """A write of another client's, as such a route shows it, may be one from before the
    change, or Thermaestro's own, come in late: it ends nothing, as no reading does there."""
    modes: dict[str, SettingMode] = {BLOCK: "control", OFFSET: "control"}
    async with rig(tmp_path, modes) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
    device = r.device
    device.transport = Promises(fate="best_effort", ack=Ack(means="accepted"))
    device.refused = {"hp1/block", "hp1/offset"}
    async with rig(tmp_path, modes, device) as r:
        await device.someone_writes("x.fake.start", 44, tell=True)
        await device.someone_writes("x.fake.offset", 2, tell=True)
        await asyncio.sleep(0.3)
        block, offset = r.executor.claims[BLOCK], r.executor.claims[OFFSET]
        assert (block.active, block.drift) == (True, None)
        assert (offset.last, offset.drift) == (2, None)
        assert not r.executor.all_restored([BLOCK, OFFSET])


async def test_leaving_control_restores_the_setting(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.set_mode(OFFSET, "shadow", who="anna")
        assert r.device.registers["x.fake.offset"] == -4
        shadowed = await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")
        assert shadowed.outcome == "shadowed"
        assert r.device.registers["x.fake.offset"] == -4


async def test_a_change_someone_else_made_lets_go_of_the_setting(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await asyncio.sleep(0.1)
        await r.device.someone_writes("x.fake.offset", 0, tell=False)  # the pump's menu
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert r.executor.claims[OFFSET].drift == "it reads 0, not 2 as set"
        refused = await r.executor.act(OFFSET, "set", {"value": 1}, who="planner")
        assert (
            refused.detail
            == "released after a change Thermaestro didn't make: it reads 0, not 2 as set"
        )
        assert await r.executor.restore("Thermaestro is stopping") == {}
        assert r.device.registers["x.fake.offset"] == 0  # never written over
        await until(lambda: any(e["what"] == "setting.drift" for e in audited(r)))
        await until(lambda: r.executor.reads(OFFSET) == 0)
        shown = r.executor.change(OFFSET) or ""
        kept = await r.executor.accept_drift(OFFSET, shown, who="anna")
        assert kept is None
        r.clock[0] += 901
        taken = await r.executor.act(OFFSET, "set", {"value": 1}, who="planner")
        assert taken.outcome == "verified"
        assert r.executor.claims[OFFSET].baseline == 0  # taken over from how it is now


async def test_a_setting_is_sent_with_its_baseline(tmp_path: Path) -> None:
    """For a fail-safe timeout in the route: what it would restore."""
    async with rig(tmp_path, {OFFSET: "control", BLOCK: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(BLOCK, "activate", who="planner")
        assert [(a.op, a.baseline) for a in r.device.acts] == [("set", -4), ("activate", None)]


def triggered(
    outcome: str, found: Value | None = None, put: Value | list[Value] | None = None
) -> FailsafeTriggered:
    report = {"t": datetime.now(UTC), "setting": "hp1/offset", "outcome": outcome, "found": found}
    if put is not None:
        report["put"] = put
    return FailsafeTriggered.model_validate(report)


async def test_a_gateways_restore_isnt_taken_for_someone_elses(tmp_path: Path) -> None:
    """While Thermaestro was offline, the gateway put the offset back. Its reading came
    before the report and released the setting; the report takes that back."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await asyncio.sleep(0.1)
        await r.device.someone_writes("x.fake.offset", -4, tell=False)  # the gateway
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        r.executor._on_event("dev", triggered("restored"))
        await until(lambda: r.executor.claims[OFFSET].drift is None)
        assert not r.executor.claims[OFFSET].changed
        await until(
            lambda: any(
                e["what"] == "setting.failsafe" and e["outcome"] == "restored" for e in audited(r)
            )
        )
        r.clock[0] += 901
        again = await r.executor.act(OFFSET, "set", {"value": 1}, who="planner")
        assert again.outcome == "verified"


async def test_a_gateways_restore_reported_before_its_reading(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.executor._on_event("dev", triggered("restored"))
        await until(lambda: not r.executor.claims[OFFSET].changed)
        await r.device.someone_writes("x.fake.offset", -4, tell=False)
        await asyncio.sleep(0.3)
        assert r.executor.claims[OFFSET].drift is None


@pytest.mark.parametrize("first", ["report", "reading"])
async def test_a_refused_baseline_the_gateway_restored_is_set_back_to_the_baseline(
    tmp_path: Path, first: str
) -> None:
    """The gateway may have restored a baseline the core refused (its answers lost): the
    core reads which it restored, and where it was that one, restores its own baseline.
    Its reading may come before the report and release the setting: the report takes that
    back."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await asyncio.sleep(0.1)
        if first == "reading":
            await device.someone_writes("x.fake.offset", 1, tell=False)  # the gateway
            await until(lambda: r.executor.claims[OFFSET].drift is not None)
        else:
            device.quiet = True  # the report comes before any reading
            device.registers["x.fake.offset"] = 1
        r.executor._on_event("dev", triggered("restored", put=1))
        device.quiet = False
        await until(lambda: device.registers["x.fake.offset"] == -4)
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert r.executor.claims[OFFSET].drift is None
        # Kept in the audit log once the restore is over: after the setting is released.
        await until(lambda: any(e["what"] == "setting.restore" for e in audited(r)))
        restore = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore[-1]["why"] == (
            "the gateway's fail-safe timeout restored a value that isn't its baseline"
        )


@pytest.mark.parametrize(("found", "drift"), [(-4, False), (5, True)])
async def test_a_restore_that_may_not_be_the_baseline_is_read_first(
    tmp_path: Path, found: int, drift: bool
) -> None:
    """Found at the baseline, nothing is left to do; found at someone else's value, the
    setting is released and that value stands."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        device.quiet = True
        device.registers["x.fake.offset"] = found
        r.executor._on_event("dev", triggered("restored", put=1))
        claim = r.executor.claims[OFFSET]
        await until(
            lambda: (
                claim.pending is None and any(e["what"] == "setting.failsafe" for e in audited(r))
            )
        )
        await asyncio.sleep(0.2)
        assert (claim.drift is not None) == drift
        assert not claim.changed
        assert device.registers["x.fake.offset"] == found
        assert len(device.acts) == 1  # nothing written


@pytest.mark.parametrize(
    ("put", "written"), [([-4], False), ([1, -4], True), ([-4, 1], True), (1, True)]
)
async def test_a_restore_names_every_value_it_may_have_written(
    tmp_path: Path, put: Value | list[Value], written: bool
) -> None:
    """The route names every value its fail-safe timeout may have written, its entry's own among
    them, which an edit stopped half-way may have left other than the core's baseline:
    any that isn't the baseline is read for, and set back; only the baseline is a plain
    restore. One value alone, as protocol 0.9 sent it, is taken as before."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        device.quiet = True
        device.registers["x.fake.offset"] = 1 if written else -4
        r.executor._on_event("dev", triggered("restored", put=put))
        device.quiet = False
        await until(lambda: any(e["what"] == "setting.failsafe" for e in audited(r)))
        await until(lambda: not r.executor.claims[OFFSET].changed)
        await asyncio.sleep(0.2)
        assert device.registers["x.fake.offset"] == -4
        assert len(device.acts) == (2 if written else 1)


@pytest.mark.parametrize("overlap", [False, True])
async def test_a_newer_change_ends_the_recovery_of_a_restore(tmp_path: Path, overlap: bool) -> None:
    """A change sent while a restore's recovery waits is newer: it stands, and the recovery
    doesn't set the baseline over it. Sent after the recovery, it stands too."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device, min_hold_s=0) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        device.registers["x.fake.offset"] = 1  # the gateway restored a refused baseline
        if overlap:
            r.executor._poll_s = 0.5  # the recovery waits: the change comes first
        r.executor._on_event("dev", triggered("restored", put=1))
        await until(lambda: any(e["what"] == "setting.failsafe" for e in audited(r)))
        if not overlap:
            await until(lambda: device.registers["x.fake.offset"] == -4)
        newer = await r.executor.act(OFFSET, "set", {"value": 3}, who="planner")
        assert newer.outcome == "verified"
        await asyncio.sleep(0.8)
        assert device.registers["x.fake.offset"] == 3
        assert r.executor.claims[OFFSET].last == 3


async def test_a_change_sent_after_a_restart_isnt_restored_by_the_reconciliation(
    tmp_path: Path,
) -> None:
    """What an earlier run left changed is restored once a reading says so; a change sent
    in this run before then is newer, and stands."""
    device = SettingDevice()
    modes: dict[str, SettingMode] = {OFFSET: "control"}
    async with rig(tmp_path, modes, device, min_hold_s=0) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.stop()  # no restore: as if the process died
    async with rig(tmp_path, modes, device, min_hold_s=0) as r:
        newer = await r.executor.act(OFFSET, "set", {"value": 3}, who="planner")
        assert newer.outcome == "verified"
        await asyncio.sleep(0.5)
        assert device.registers["x.fake.offset"] == 3
        assert r.executor.claims[OFFSET].last == 3


@pytest.mark.parametrize("put", [1, [1, 3]])
async def test_a_restore_that_may_not_be_the_baseline_outlives_a_restart(
    tmp_path: Path, put: Value | list[Value]
) -> None:
    """Stopped before a reading says which the gateway restored, the core reads it when it
    starts again, and puts its baseline back, whichever of the values it may have written
    the device holds."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        device.registers["x.fake.offset"] = 1
        device.stale["x.fake.offset"] = 1  # only a reading from before: nothing settles it
        r.executor._on_event("dev", triggered("restored", put=put))
        await until(lambda: any(e["what"] == "setting.failsafe" for e in audited(r)))
        await asyncio.sleep(0.2)
        values = put if isinstance(put, list) else [put]
        pending = {"op": "set", "params": {"value": values[-1], "or": values}}
        assert r.executor.claims[OFFSET].pending == pending
        await r.executor.stop()  # no restore: as if the process died
    device.stale.clear()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await until(lambda: device.registers["x.fake.offset"] == -4)
        await until(lambda: not r.executor.claims[OFFSET].changed)


async def test_a_restore_reported_as_the_plugin_comes_up_is_heard(tmp_path: Path) -> None:
    """Thermaestro stopped without putting the offset back, and the gateway did. Started
    again, the plugin tells so as soon as it is up, and only once: the core hears it before
    it starts, and the setting is as found, restored by the gateway."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.stop()  # no restore: as if the process died
    device.registers["x.fake.offset"] = -4  # the gateway
    device.outbox = [triggered("restored")]
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await until(lambda: any(e["what"] == "setting.failsafe" for e in audited(r)))
        assert not r.executor.claims[OFFSET].changed
        reported = [e for e in audited(r) if e["what"] == "setting.failsafe"]
        assert [e["outcome"] for e in reported] == ["restored"]
        assert len(device.acts) == 1  # nothing written


class SlowToDescribe(SettingDevice):
    """Describes its settings a while after it is up, as a plugin identifying its device does."""

    async def handle(self, request: Message, send: Send) -> None:
        if isinstance(request, Describe):
            await asyncio.sleep(0.2)
        await super().handle(request, send)


@pytest.mark.parametrize(("put", "found"), [([1, -4], 1), ([1, -4, 3], 1), ([1, -4, 3], 3)])
@pytest.mark.parametrize("waits", [True, False])
async def test_a_restore_reported_before_the_setting_is_described_is_still_read_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: bool, put: list[Value], found: int
) -> None:
    """The plugin tells of the restore as it comes up, before it describes its settings, and
    the gateway may have restored any of the baselines the core refused: once the setting is
    described, the core reads which, and sets its own baseline back. Not described in
    time, the values are taken as they are, rather than released."""
    if not waits:
        monkeypatch.setattr(executor_module, "DESCRIBED_S", 0.0)
    device = SlowToDescribe()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.stop()  # no restore: as if the process died
    device.registers["x.fake.offset"] = found  # a refused baseline, restored by the gateway
    device.outbox = [triggered("restored", put=put)]
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await until(lambda: device.registers["x.fake.offset"] == -4)
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert r.executor.claims[OFFSET].drift is None


async def test_a_value_the_gateway_found_and_left_lets_go(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.executor._on_event("dev", triggered("skipped", 0))
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert (
            r.executor.claims[OFFSET].drift == "while Thermaestro was offline, it was changed to 0"
        )


@pytest.mark.parametrize("fate", ["verified", "in_flight"])
async def test_a_report_from_before_a_newer_change_leaves_it(tmp_path: Path, fate: str) -> None:
    """The plugin took in a restore before Thermaestro changed the setting again, and the
    core hears of it after: the newer change, taken or still in flight, stands and is
    restored."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device, act_timeout_s=0.5) as r:
        report = triggered("restored")  # taken in now, before the change
        await asyncio.sleep(0.01)
        if fate == "in_flight":
            device.quiet = True  # no reading settles it meanwhile
            device.unanswered.add("hp1/offset")
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        device.unanswered.clear()
        r.executor._on_event("dev", report)
        await until(lambda: any(e["what"] == "setting.failsafe" for e in audited(r)))
        claim = r.executor.claims[OFFSET]
        assert claim.changed
        assert (claim.last, claim.pending) == (
            (2, None) if fate == "verified" else (None, {"op": "set", "params": {"value": 2}})
        )
        device.quiet = False
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[OFFSET].outcome == "verified"
        assert device.registers["x.fake.offset"] == -4


async def test_a_baseline_chosen_anew_reaches_the_failsafe(tmp_path: Path) -> None:
    """In a route with a fail-safe timeout, a baseline chosen while the setting is changed is
    sent to the plugin first; one it can't be sent is not taken."""
    device = SettingDevice()
    device.transport = Promises(fate="exact", ack=Ack(means="accepted"), failsafe="supported")
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        assert await r.executor.set_baseline(OFFSET, 0, who="anna") is None
        assert device.acts == []  # as found: nothing armed
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert await r.executor.set_baseline(OFFSET, 1, who="anna") is None
        assert [(a.op, a.params) for a in device.acts] == [
            ("set", {"value": 2}),
            ("baseline", {"value": 1}),
        ]
        assert device.registers["x.fake.offset"] == 2
        device.refused.add("hp1/offset")
        refused = await r.executor.set_baseline(OFFSET, 3, who="anna")
        assert refused == "the fail-safe timeout in its route couldn't be notified: it wasn't taken"
        assert r.executor.claims[OFFSET].baseline == 1


async def test_an_offset_beyond_three_steps_is_made_only_with_the_failsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heating offset further than three steps from its restore value is refused where no
    fail-safe timeout in its route restores it, and asked of the plugin as needing it armed
    where one does. A route that loses it between deciding and writing writes nothing."""
    import settingfake

    heating = settingfake.SETTINGS[0].model_copy(update={"path": "hp1/cs1/heating.offset"})
    monkeypatch.setattr(settingfake, "SETTINGS", (heating, *settingfake.SETTINGS[1:]))
    ref = "dev:hp1/cs1/heating.offset"
    (tmp_path / "plain").mkdir()
    async with rig(tmp_path / "plain", {ref: "control"}) as r:  # found at -4
        far = await r.executor.act(ref, "set", {"value": 0}, who="planner")
        assert (far.outcome, far.detail) == ("refused", executor_module.BEYOND_REACH)
        assert r.device.acts == []
        near = await r.executor.act(ref, "set", {"value": -1}, who="planner")
        assert near.outcome == "verified"
        assert [a.failsafe_required for a in r.device.acts] == [False]
    (tmp_path / "covered").mkdir()
    async with rig(tmp_path / "covered", {ref: "control"}, covered()) as r:
        far = await r.executor.act(ref, "set", {"value": 2}, who="planner")
        assert far.outcome == "verified"
        assert [(a.params, a.baseline, a.failsafe_required) for a in r.device.acts] == [
            ({"value": 2}, -4, True)
        ]
        # The route's fail-safe timeout gone once the change is decided, before it is sent.
        r.clock[0] += 3600  # past the shortest time between two changes
        checks = iter([True, False])
        monkeypatch.setattr(r.executor, "guarded", lambda ref: next(checks))
        gone = await r.executor.act(ref, "set", {"value": 3}, who="planner")
        assert (gone.outcome, gone.detail) == ("dropped", executor_module.BEYOND_REACH)
        assert len(r.device.acts) == 1  # nothing sent
        assert r.device.registers["x.fake.offset"] == 2


async def test_another_clients_write_lets_go_of_a_hold(tmp_path: Path) -> None:
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        await r.device.someone_writes("x.fake.start", 44, tell=True)
        await until(lambda: r.executor.claims[BLOCK].drift is not None)
        assert r.executor.claims[BLOCK].drift == "another client wrote x.fake.start"


async def test_a_block_described_anew_is_moved(tmp_path: Path) -> None:
    """What the block acts on moved: released and activated again, in Shadow as in Active."""
    modes: tuple[SettingMode, ...] = ("control", "shadow")
    for mode in modes:
        path = tmp_path / mode
        path.mkdir()
        async with rig(path, {BLOCK: mode}) as r:
            await r.device.redescribe("hp1/block")  # not active: nothing to move
            await r.executor.act(BLOCK, "activate", who="planner")
            await r.device.redescribe("hp1/block")
            async with asyncio.timeout(5):
                while len(acts(path / "t.db")) < 3:
                    await asyncio.sleep(0.02)
            active = mode == "control"
            outcome = "awaiting_effect" if active else "shadowed"
            assert [(op, o) for _, op, _, o in acts(path / "t.db")] == [
                ("activate", outcome),
                ("release", "verified" if active else "shadowed"),
                ("activate", outcome),
            ]
            assert r.executor.claims[BLOCK].active
            sent = ["activate", "release", "activate"] if mode == "control" else []
            assert [a.op for a in r.device.acts] == sent


async def test_a_move_whose_release_isnt_kept_is_tried_again_before_the_next_round(
    tmp_path: Path,
) -> None:
    """Moving the block, the device didn't keep its release: still in place on what it acted
    on, it isn't activated anew, and the move is tried again before the planner decides."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.device.not_retained.add("hp1/block")
        await r.device.redescribe("hp1/block")
        await until(lambda: len(r.device.acts) == 2)
        await r.executor.confirm_blocks()  # still not kept: tried, and left
        assert [a.op for a in r.device.acts] == ["activate", "release", "release"]
        assert r.executor.claims[BLOCK].active
        r.device.not_retained.clear()
        await r.executor.confirm_blocks()
        assert [a.op for a in r.device.acts] == [
            "activate",
            "release",
            "release",
            "release",
            "activate",
        ]
        assert r.executor.claims[BLOCK].active
        await r.executor.confirm_blocks()  # moved: nothing more
        assert len(r.device.acts) == 5


async def test_a_block_described_anew_before_the_start_is_moved_at_the_first_round(
    tmp_path: Path,
) -> None:
    """A plugin that comes up before the write path starts says the block moved: it is
    moved before the planner's first round, not left where it no longer blocks."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.executor._started = False
        await r.device.redescribe("hp1/block")
        await asyncio.sleep(0.2)
        assert [a.op for a in r.device.acts] == ["activate"]
        r.executor._started = True
        await r.executor.confirm_blocks()
        assert [a.op for a in r.device.acts] == ["activate", "release", "activate"]


async def test_a_setting_kept_for_people(tmp_path: Path) -> None:
    reset = "dev:hp1/alarm.reset"
    async with rig(tmp_path, {reset: "control"}) as r:
        for who in ("planner", "core", "mqtt"):
            result = await r.executor.act(reset, "start", who=who)
            assert (result.outcome, result.detail) == (
                "refused",
                "only a person may use this controlled setting",
            )
        assert (await r.executor.act(reset, "start", who="anna")).outcome == "unverifiable"
        assert [a.setting for a in r.device.acts] == ["hp1/alarm.reset"]


async def test_after_a_crash_what_was_left_changed_is_restored(tmp_path: Path) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control", "dev:hp1/curve": "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act("dev:hp1/curve", "set", {"value": 9}, who="planner")
        await r.executor.stop()  # no restore: as if the process died
    # Meanwhile someone set the curve in the menu.
    device.registers["x.fake.curve"] = 12
    async with rig(tmp_path, {OFFSET: "control", "dev:hp1/curve": "control"}, device) as r:
        await until(lambda: device.registers["x.fake.offset"] == -4)
        await until(lambda: r.executor.claims["dev:hp1/curve"].drift is not None)
        assert device.registers["x.fake.curve"] == 12  # never written over
        assert "it reads 12, not 9" in str(r.executor.claims["dev:hp1/curve"].drift)
        assert not r.executor.claims[OFFSET].changed


async def test_what_was_left_changed_and_forgetting(tmp_path: Path) -> None:
    """What a start would restore is known before it; settings as they were found, or
    released, are forgotten, so the next request takes control of them afresh."""
    curve = "dev:hp1/curve"
    async with rig(tmp_path, {OFFSET: "control", BLOCK: "control", curve: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(BLOCK, "activate", who="planner")
        await r.executor.act(curve, "set", {"value": 9}, who="planner")
        await r.device.someone_writes("x.fake.curve", 12, tell=True)
        await until(lambda: r.executor.claims[curve].drift is not None)
        assert await left_changed(r.db) == [BLOCK, OFFSET]
        await r.executor.restore("done", [OFFSET])
        await r.executor.forget()
        assert set(r.executor.claims) == {BLOCK}  # still active: kept
        assert await left_changed(r.db) == [BLOCK]
        with closing(sqlite3.connect(tmp_path / "t.db")) as raw:
            assert [setting for (setting,) in raw.execute("SELECT setting FROM claims")] == [BLOCK]


async def test_an_offline_planner_has_everything_restored(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.executor.heartbeat()
        await until(lambda: any(e["what"] == "setting.restore" for e in audited(r)), timeout=5)
        restore = [e for e in audited(r) if e["what"] == "setting.restore"]
        assert restore[-1]["why"] == "the planner stopped answering"
        assert r.device.registers["x.fake.offset"] == -4


async def test_a_newer_request_replaces_one_still_waiting(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, min_hold_s=0) as r:
        r.device.delay_s = 0.3
        first = asyncio.create_task(r.executor.act(OFFSET, "set", {"value": 1}, who="p"))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(r.executor.act(OFFSET, "set", {"value": 2}, who="p"))
        await asyncio.sleep(0.05)
        third = asyncio.create_task(r.executor.act(OFFSET, "set", {"value": 3}, who="p"))
        outcomes = [(await t).outcome for t in (first, second, third)]
        assert outcomes == ["verified", "replaced", "verified"]
        assert [a.params["value"] for a in r.device.acts] == [1, 3]


async def test_a_lease_is_renewed_only_while_held(tmp_path: Path) -> None:
    async with rig(tmp_path, {"dev:hp1/leased": "control"}) as r:
        await r.executor.act("dev:hp1/leased", "set", {"value": 40}, who="planner")
        await until(lambda: sum(a.op == "renew" for a in r.device.acts) >= 2)
        await r.executor.restore("done")
        renewed = sum(a.op == "renew" for a in r.device.acts)
        await asyncio.sleep(0.6)
        assert sum(a.op == "renew" for a in r.device.acts) == renewed


async def test_a_setting_whose_plugin_is_down(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.host.stop()
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert result.outcome in ("dropped", "refused")
        assert r.device.registers["x.fake.offset"] == -4


# --- A person's write, and a baseline a person sets ---------------------------------------

CURVE = "dev:hp1/curve"


async def test_a_person_writes_a_setting_outside_the_settings(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        refused = await r.executor.write("dev", "hp1/x.fake.start", 50, who="planner")
        assert (refused.outcome, refused.detail) == (
            "refused",
            "only a person may write a device's settings",
        )
        result = await r.executor.write("dev", "hp1/x.fake.start", 50, who="admin", why="as before")
        assert result.outcome == "verified"
        assert r.device.registers["x.fake.start"] == 50
        assert [w.point for w in r.device.writes] == ["hp1/x.fake.start"]
        assert acts(tmp_path / "t.db")[-1] == (
            "dev:hp1/x.fake.start",
            "write",
            '{"value": 50}',
            "verified",
        )
        written = [e for e in audited(r) if e["what"] == "device.write"]
        assert [(e["who"], e["why"], e["outcome"]) for e in written] == [
            ("admin", "as before", "verified")
        ]


async def test_a_setting_in_control_keeps_its_setting(tmp_path: Path) -> None:
    """Changing it would only be restored: its baseline is the way."""
    async with rig(tmp_path, {CURVE: "control"}) as r:
        assert (await r.executor.act(CURVE, "set", {"value": 9}, who="planner")).outcome == (
            "verified"
        )
        result = await r.executor.write("dev", "hp1/x.fake.curve", 5, who="admin")
        assert (result.outcome, result.detail) == (
            "refused",
            "hp1/curve is Active: change its restore value instead",
        )
        assert r.device.writes == []


async def test_a_write_under_a_setting_in_shadow_starts_it_afresh(tmp_path: Path) -> None:
    async with rig(tmp_path, {CURVE: "shadow"}) as r:
        await r.executor.act(CURVE, "set", {"value": 9}, who="planner")
        assert r.executor.claims[CURVE].baseline == 7
        assert (await r.executor.write("dev", "hp1/x.fake.curve", 5, who="admin")).outcome == (
            "verified"
        )
        assert CURVE not in r.executor.claims
        await until(lambda: r.host.values.latest[Key("dev", "hp1/x.fake.curve")].value == 5)
        await r.executor.act(CURVE, "set", {"value": 9}, who="planner")
        assert r.executor.claims[CURVE].baseline == 5


async def test_a_baseline_a_person_sets_is_what_is_restored(tmp_path: Path) -> None:
    async with rig(tmp_path, {CURVE: "control"}) as r:
        # Before Thermaestro has taken it over: kept, and used when it does.
        assert await r.executor.set_baseline(CURVE, 8, who="admin") is None
        assert r.executor.claims[CURVE].baseline == 8
        assert await r.executor.set_baseline(CURVE, 20, who="admin") == "20 is above 15"
        assert await r.executor.set_baseline(BLOCK, 1, who="admin") == (
            "only a setting has a restore value"
        )
        assert (await r.executor.act(CURVE, "set", {"value": 10}, who="planner")).outcome == (
            "verified"
        )
        assert r.executor.claims[CURVE].baseline == 8
        await r.executor.restore("stopping")
        assert r.device.registers["x.fake.curve"] == 8
        changes = [e["details"] for e in audited(r) if e["what"] == "setting.baseline"]
        assert changes == [{"setting": CURVE, "from": None, "to": 8}]


async def test_a_connection_ending_during_the_read_back(tmp_path: Path) -> None:
    """The device took the change; its read-back was cut off: kept as taken, so it is
    restored later and isn't taken for someone else's change."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        link = r.host.instances["dev"].link
        assert link is not None

        async def gone(*args: object, **kwargs: object) -> None:
            raise Closed

        link.read = gone  # type: ignore[method-assign, assignment]
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert result.outcome == "unverifiable"
        claim = r.executor.claims[OFFSET]
        assert claim.changed
        assert acts(tmp_path / "t.db")[-1][3] == "unverifiable"
        # The device's next reading says it was taken.
        await until(lambda: claim.pending is None)
        assert (claim.last, claim.drift) == (2, None)


async def test_one_setting_failing_to_be_restored_leaves_the_others_restored(
    tmp_path: Path,
) -> None:
    async with rig(tmp_path, {OFFSET: "control", BLOCK: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(BLOCK, "activate", who="planner")
        acting = r.executor._act

        async def failing(ref: str, *args: object, **kwargs: object) -> object:
            if ref == OFFSET:
                raise RuntimeError("the plugin's answer made no sense")
            return await acting(ref, *args, **kwargs)  # type: ignore[arg-type]

        r.executor._act = failing  # type: ignore[method-assign, assignment]
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[OFFSET].outcome == "dropped"
        assert results[BLOCK].outcome == "verified"
        assert r.device.active == set()


# --- Restoring, when it doesn't go as it should -----------------------------------------


async def test_a_baseline_changed_after_the_setting_was_taken_over_outlasts_a_restart(
    tmp_path: Path,
) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {CURVE: "control"}, device) as r:
        assert (await r.executor.act(CURVE, "set", {"value": 10}, who="planner")).outcome == (
            "verified"
        )
        assert await r.executor.set_baseline(CURVE, 8, who="admin") is None
        await r.executor.stop()  # no restore: as if the process died
    async with rig(tmp_path, {CURVE: "control"}, device) as r:
        assert r.executor.claims[CURVE].baseline == 8
        await until(lambda: device.registers["x.fake.curve"] == 8)


async def test_a_setting_taken_out_of_active_while_its_plugin_is_down(tmp_path: Path) -> None:
    """Off or in Shadow, a setting that couldn't be restored is tried again once its plugin
    is back, and until then not decided on in Shadow, so what it was found at isn't lost."""
    async with rig(tmp_path, {OFFSET: "control", CURVE: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(CURVE, "set", {"value": 9}, who="planner")
        await r.host.stop()
        await r.executor.set_mode(OFFSET, "off", who="anna")
        await r.executor.set_mode(CURVE, "shadow", who="anna")
        assert await left_changed(r.db) == [CURVE, OFFSET]
        refused = await r.executor.act(CURVE, "set", {"value": 10}, who="planner")
        assert (refused.outcome, refused.detail) == ("refused", "it isn't restored yet")
        await r.host.start()
        async with asyncio.timeout(5):  # kept once read back, after the device has it
            while await left_changed(r.db):
                await asyncio.sleep(0.02)
        assert (r.device.registers["x.fake.offset"], r.device.registers["x.fake.curve"]) == (-4, 7)
        shadowed = await r.executor.act(CURVE, "set", {"value": 10}, who="planner")
        assert shadowed.outcome == "shadowed"
        assert r.device.registers["x.fake.curve"] == 7


async def test_a_setting_taken_out_of_control_while_its_plugin_is_down_then_a_restart(
    tmp_path: Path,
) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.host.stop()
        await r.executor.set_mode(OFFSET, "off", who="anna")
        await r.executor.stop()
    async with rig(tmp_path, {}, device) as r:
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert device.registers["x.fake.offset"] == -4


@pytest.mark.parametrize("first", ["off", "shadow", "confirm"])
async def test_changes_to_control_made_at_once_are_all_kept(tmp_path: Path, first: str) -> None:
    """Three people change Control at the same moment, each a different part of it: each
    change is made on what is stored as it is made, so none undoes another, whichever comes
    first, and all are there after a restart."""
    modes: dict[str, SettingMode] = {OFFSET: "control", BLOCK: "control"}
    async with rig(tmp_path, modes) as r:
        changes = {
            "off": lambda: r.executor.set_mode(OFFSET, "off", who="anna"),
            "shadow": lambda: r.executor.set_mode(BLOCK, "shadow", who="ben"),
            "confirm": lambda: r.executor.confirm_off("dev:hp1/mode", ["the schedule"], who="carl"),
        }
        order = [first, *(k for k in changes if k != first)]
        await asyncio.gather(*(changes[k]() for k in order))
    async with await Database.open(tmp_path / "t.db") as db:
        control = await db.get(Control)
    assert control is not None
    assert control.settings == {BLOCK: "shadow"}
    assert control.confirmed_off == {"dev:hp1/mode": ("the schedule",)}


async def _changed(r: Rig, ref: str) -> None:
    """Change a controlled setting in Active: activate the block, or set the offset to 2."""
    if ref == BLOCK:
        assert (await r.executor.act(BLOCK, "activate", who="planner")).outcome in TAKEN
    else:
        assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")).outcome in TAKEN


def _as_found(r: Rig, ref: str) -> bool:
    if ref == BLOCK:
        return r.device.active == set()
    return r.device.registers["x.fake.offset"] == -4


@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
@pytest.mark.parametrize("fails", ["the switch", "everything", "everything, once refused"])
async def test_taken_out_of_active_its_restore_doesnt_wait_on_the_audit_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, fails: str
) -> None:
    """Off is stored, and the audit log fails to record it, or to record anything, as with
    a full disk: the setting is restored all the same, at once or, where the device refuses,
    by a later try, and the failure is still raised to whoever asked."""
    async with rig(tmp_path, {ref: "control"}) as r:
        await _changed(r, ref)
        audit = r.executor._audit
        record = audit.record

        async def failing(who: str, what: str, **details: Any) -> None:
            if what == "setting.mode" or fails != "the switch":
                raise OSError("no space left on the device")
            await record(who, what, **details)

        monkeypatch.setattr(audit, "record", failing)
        if fails == "everything, once refused":
            r.device.refused = {ref.partition(":")[2]}
        with pytest.raises(OSError, match="no space left"):
            await r.executor.set_mode(ref, "off", who="anna")
        assert (await r.db.get(Control) or Control()).settings == {}
        if r.device.refused:
            assert r.executor.claims[ref].changed
            r.device.refused = set()
            await until(lambda: not r.executor.claims[ref].changed)
        else:
            assert (r.executor.claims[ref].changed, r.executor.claims[ref].mode) == (False, "off")
        assert _as_found(r, ref)


@pytest.mark.parametrize("again", ["off", "restart"])
@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
async def test_an_off_cut_short_is_restored_by_off_again_or_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, again: str
) -> None:
    """Off is stored, and the change is cut short before the setting is restored: Off again
    restores it, though Control says Off already, as does a restart instead. What is owed is
    the claim's, not what Control said before."""
    async with rig(tmp_path, {ref: "control"}) as r:
        await _changed(r, ref)
        audit = r.executor._audit
        record = audit.record
        stuck = asyncio.Event()

        async def hangs(who: str, what: str, **details: Any) -> None:
            if what == "setting.mode":
                stuck.set()
                await asyncio.Event().wait()
            await record(who, what, **details)

        monkeypatch.setattr(audit, "record", hangs)
        off = asyncio.create_task(r.executor.set_mode(ref, "off", who="anna"))
        await stuck.wait()
        off.cancel()
        with pytest.raises(asyncio.CancelledError):
            await off
        monkeypatch.setattr(audit, "record", record)
        assert (await r.db.get(Control) or Control()).settings == {}
        assert r.executor.claims[ref].changed  # cut short before its restore
        if again == "off":
            await r.executor.set_mode(ref, "off", who="anna")
            assert not r.executor.claims[ref].changed
            assert _as_found(r, ref)
            return
    async with rig(tmp_path, {}, r.device) as r:
        await until(lambda: not r.executor.claims[ref].changed)
        assert _as_found(r, ref)


async def test_a_watchdog_restore_that_failed_is_tried_again(tmp_path: Path) -> None:
    """The planner stopped while the plugin was down: once the plugin is back, the setting is
    restored, the planner still stopped; meanwhile it is an event."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        events = r.executor.events = Events(r.db)
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.host.stop()
        r.executor.heartbeat()
        await until(lambda: any(e["what"] == "setting.restore" for e in audited(r)))
        await asyncio.sleep(1.0)  # several of the watchdog's periods
        assert r.device.registers["x.fake.offset"] == 2
        [unrestored] = await events.open("setting.not_back:")
        assert unrestored.args == {"setting": OFFSET, "why": "its plugin isn't running"}
        await r.host.start()
        await until(lambda: r.device.registers["x.fake.offset"] == -4)
        # Recorded once the event is cleared.
        await until(
            lambda: any(e["what"] == "setting.restore" and e["outcome"] == "ok" for e in audited(r))
        )
        assert not r.executor.claims[OFFSET].changed
        assert await events.open("setting.not_back:") == []


async def test_a_change_cut_off_after_the_device_took_it_is_restored_after_a_restart(
    tmp_path: Path,
) -> None:
    """The process stopped after the device took a change and before its fate was kept:
    kept as in flight before it was sent, it is restored on the next start."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        link = r.host.instances["dev"].link
        assert link is not None

        async def never(*args: object, **kwargs: object) -> None:
            await asyncio.Event().wait()

        link.read = never  # type: ignore[method-assign, assignment]
        acting = asyncio.create_task(r.executor.act(OFFSET, "set", {"value": 2}, who="planner"))
        await until(lambda: device.registers["x.fake.offset"] == 2)
        acting.cancel()  # the process stops here
        with contextlib.suppress(asyncio.CancelledError):
            await acting
        await r.executor.stop()
    async with rig(tmp_path, {OFFSET: "control"}, device, act_timeout_s=2.0) as r:
        await until(lambda: device.registers["x.fake.offset"] == -4)  # at once
        assert r.executor.claims[OFFSET].changed  # and it may still come
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert device.registers["x.fake.offset"] == -4
        assert r.executor.claims[OFFSET].drift is None


async def test_a_change_in_flight_that_never_came_isnt_taken_for_someone_elses(
    tmp_path: Path,
) -> None:
    """The device still reads what Thermaestro set before: the change in flight didn't
    reach it, and nobody else changed anything."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.stop()
    with closing(sqlite3.connect(tmp_path / "t.db", autocommit=True)) as raw:
        raw.execute(
            "INSERT INTO claim_inflight (setting, op, params) VALUES (?, 'set', ?)",
            (OFFSET, json.dumps({"value": 3})),
        )
    # Once what was in flight at the restart can't land any more.
    async with rig(tmp_path, {OFFSET: "control"}, device, act_timeout_s=0.3) as r:
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert device.registers["x.fake.offset"] == -4
        claim = r.executor.claims[OFFSET]
        assert (claim.drift, claim.pending) == (None, None)


async def test_how_the_write_path_stands(tmp_path: Path) -> None:
    """For a readiness check: whether the planner sends its heartbeat, and what is still to
    be restored."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        assert r.executor.readiness() == {
            "planner": "not yet",
            "unrestored": 0,
            "restoring": 0,
            "in_flight": 0,
            "tasks_down": 0,
        }
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.executor.heartbeat()
        assert r.executor.readiness()["planner"] == "running"
        await r.host.stop()
        await until(
            lambda: (
                r.executor.readiness()
                == {
                    "planner": "offline",
                    "unrestored": 1,
                    "restoring": 0,
                    "in_flight": 0,
                    "tasks_down": 0,
                }
            )
        )


# --- Changes whose fate isn't known ------------------------------------------------------


async def test_a_change_whose_connection_ends_is_resolved_by_the_next_reading(
    tmp_path: Path,
) -> None:
    """The plugin took the change, then its connection ended before it said so: not taken
    for undelivered. Back, the device's reading says it was taken."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        r.device.cut_off.add("hp1/offset")
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert result.outcome == "lost"
        claim = r.executor.claims[OFFSET]
        assert claim.pending == {"op": "set", "params": {"value": 2}}
        assert await left_changed(r.db) == [OFFSET]
        await until(lambda: claim.pending is None)
        assert (claim.last, claim.drift, r.device.registers["x.fake.offset"]) == (2, None, 2)


async def test_a_change_whose_connection_ends_is_restored_after_a_restart(
    tmp_path: Path,
) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        device.cut_off.add("hp1/offset")
        assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")).outcome == (
            "lost"
        )
        await r.executor.stop()
    async with rig(tmp_path, {OFFSET: "control"}, device, act_timeout_s=2.0) as r:
        await until(lambda: device.registers["x.fake.offset"] == -4)  # at once
        assert r.executor.claims[OFFSET].changed  # and it may still come
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert device.registers["x.fake.offset"] == -4
        assert r.executor.claims[OFFSET].drift is None


async def test_a_restore_queued_and_never_done_stays_unrestored(tmp_path: Path) -> None:
    """No answer in time: the setting is still to be restored, and is restored once the
    device takes it."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.3) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.device.stalled.add("hp1/offset")
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[OFFSET].outcome == "timeout"
        assert r.device.registers["x.fake.offset"] == 2
        assert await left_changed(r.db) == [OFFSET]
        assert r.executor.readiness()["unrestored"] == 1
        assert audited(r)[-1]["outcome"] == "failed"
        r.device.stalled.clear()
        await until(lambda: r.executor.readiness()["unrestored"] == 0, timeout=10)
        assert r.device.registers["x.fake.offset"] == -4
        assert not r.executor.claims[OFFSET].changed


async def test_a_restore_done_but_unanswered_is_resolved_by_reading(tmp_path: Path) -> None:
    """The device restored it and the answer was lost: still to be restored until a reading
    shows it back, and not taken for someone else's change."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.3) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.device.unanswered.add("hp1/offset")
        r.device.quiet = True  # no reading yet to say what became of it
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[OFFSET].outcome == "timeout"
        assert r.device.registers["x.fake.offset"] == -4
        assert r.executor.readiness() == {
            "planner": "not yet",
            "unrestored": 1,
            "restoring": 0,
            "in_flight": 1,
            "tasks_down": 0,
        }
        r.device.quiet = False
        await until(lambda: r.executor.readiness()["unrestored"] == 0)
        claim = r.executor.claims[OFFSET]
        assert (claim.changed, claim.drift, claim.pending) == (False, None, None)
        assert r.device.registers["x.fake.offset"] == -4


async def test_someone_changing_a_setting_still_unrestored_releases_it(tmp_path: Path) -> None:
    """Restored by hand while Thermaestro couldn't: never written over, no longer to be
    restored."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        events = r.executor.events = Events(r.db)
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.device.refused.add("hp1/offset")
        await r.executor.restore("Thermaestro is stopping")
        assert len(await events.open("setting.not_back:")) == 1
        await r.device.someone_writes("x.fake.offset", 0, tell=False)
        await until(lambda: r.executor.readiness()["unrestored"] == 0)
        assert r.executor.claims[OFFSET].drift == "it reads 0, not 2 as set"
        r.device.refused.clear()
        await asyncio.sleep(0.5)
        assert await events.open("setting.not_back:") == []
        assert r.device.registers["x.fake.offset"] == 0


async def test_a_setting_on_another_device_by_now_is_released_not_restored(tmp_path: Path) -> None:
    """The pump was replaced while its plugin was down: its old value isn't written to the
    new one."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.host.stop()
        await r.executor.set_mode(OFFSET, "off", who="anna")
        r.device.identity = r.device.identity.model_copy(update={"serial": "B2"})
        await r.host.start()
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert r.executor.claims[OFFSET].drift == (
            "the device isn't the one Thermaestro took control of it on: serial A1 is now B2"
        )
        await asyncio.sleep(0.3)
        assert r.device.registers["x.fake.offset"] == 2
        assert r.executor.readiness()["unrestored"] == 0


async def test_a_retry_long_failing_waits_no_more_than_the_watchdog(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        r.executor._unrestored[OFFSET] = _Unrestored("stopping", tries=1024)
        before = time.time() + r.clock[0]
        await r.executor._retry_later(OFFSET, "stopping", "its plugin isn't running")
        assert r.executor._unrestored[OFFSET].due - before <= 0.3 + 0.05


# --- A change in flight, and a value read before it ----------------------------------------


async def test_a_restore_right_after_a_lost_change_reads_the_device_afresh(
    tmp_path: Path,
) -> None:
    """The device took the change and the connection ended; the value read before it is
    all there is. Restoring reads the device anew, rather than take that value for it."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=2.0) as r:
        r.device.quiet = True  # nothing new comes by itself
        r.device.cut_off.add("hp1/offset")
        cut = r.host.instances["dev"].link
        lost = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert lost.outcome == "lost"
        assert r.host.values.latest[Key("dev", "hp1/x.fake.offset")].value == -4
        await until(lambda: r.host.instances["dev"].link not in (None, cut))  # back
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[OFFSET].outcome == "verified"
        assert r.device.registers["x.fake.offset"] == -4
        assert not r.executor.all_restored([OFFSET])  # it may still come
        await until(lambda: r.executor.all_restored([OFFSET]))
        assert r.device.registers["x.fake.offset"] == -4


async def test_a_lost_change_with_no_way_to_the_device_stays_unrestored(tmp_path: Path) -> None:
    """Restored, or taken out of Active, before anything says what became of it, with the
    plugin down: it stays in flight and still to be restored, and a restart restores it."""
    device = SettingDevice()
    for leave in ("restore", "off"):
        path = tmp_path / leave
        path.mkdir()
        device.registers["x.fake.offset"] = -4
        async with rig(path, {OFFSET: "control"}, device) as r:
            device.quiet = True
            device.cut_off.add("hp1/offset")
            assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="p")).outcome == "lost"
            await r.host.stop()
            if leave == "restore":
                results = await r.executor.restore("Thermaestro is stopping")
                assert results[OFFSET].outcome == "refused"
            else:
                await r.executor.set_mode(OFFSET, "off", who="anna")
            assert device.registers["x.fake.offset"] == 2
            assert r.executor.claims[OFFSET].pending == {"op": "set", "params": {"value": 2}}
            assert not r.executor.all_restored([OFFSET])
            assert await left_changed(r.db) == [OFFSET]
            await r.executor.stop()
        device.quiet = False
        async with rig(path, {}, device, act_timeout_s=1.0) as r:
            await until(lambda: not r.executor.claims[OFFSET].changed)
            assert device.registers["x.fake.offset"] == -4
            assert r.executor.claims[OFFSET].drift is None


async def test_a_restore_right_after_an_unanswered_change_reads_the_device_afresh(
    tmp_path: Path,
) -> None:
    """No answer in time, the device having taken it; the value read before is stale."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.3) as r:
        r.device.quiet = True
        r.device.unanswered.add("hp1/offset")
        late = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert late.outcome == "timeout"
        assert r.host.values.latest[Key("dev", "hp1/x.fake.offset")].value == -4
        r.device.unanswered.clear()
        results = await r.executor.restore("Thermaestro is stopping")
        assert results[OFFSET].outcome == "verified"
        assert r.device.registers["x.fake.offset"] == -4
        await until(lambda: r.executor.all_restored([OFFSET]))  # once it can't come


async def test_after_a_restart_only_a_reading_taken_since_counts(tmp_path: Path) -> None:
    """A plugin may send a reading taken before the restart: it says nothing of what the
    earlier run left changed, with a change in flight or one read back as set."""
    for how in ("lost", "verified"):
        path = tmp_path / how
        path.mkdir()
        device = SettingDevice()
        async with rig(path, {OFFSET: "control"}, device) as r:
            if how == "lost":
                device.cut_off.add("hp1/offset")
            result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
            assert result.outcome == how
            await r.executor.stop()
        device.stale["x.fake.offset"] = -4  # as it read before the change
        async with rig(path, {OFFSET: "control"}, device, act_timeout_s=1.0) as r:
            assert r.host.values.latest[Key("dev", "hp1/x.fake.offset")].value == -4
            await asyncio.sleep(0.5)  # rounds of restoring that find no reading since
            assert r.executor.claims[OFFSET].changed
            assert device.registers["x.fake.offset"] == 2
            device.stale.clear()
            await until(lambda: not r.executor.claims[OFFSET].changed)
            assert device.registers["x.fake.offset"] == -4
            assert r.executor.claims[OFFSET].drift is None


async def test_a_reading_pushed_while_the_device_is_read_anew(tmp_path: Path) -> None:
    """The device pushes a reading that settles the change in flight before it answers
    the read asked for it: the push stands, and the request continues from there; a value
    someone else set releases the setting, unwritten."""
    for other in (None, 0):
        path = tmp_path / str(other)
        path.mkdir()
        async with rig(path, {OFFSET: "control"}, act_timeout_s=0.3) as r:
            r.device.quiet = True
            r.device.unanswered.add("hp1/offset")
            late = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
            assert late.outcome == "timeout"
            r.device.unanswered.clear()
            if other is not None:
                r.device.registers["x.fake.offset"] = other  # the pump's menu
                r.executor._look_due[OFFSET] = math.inf  # the restore finds it, not the look
                await asyncio.sleep(0.4)  # what was in flight can't land over it any more
            r.device.push_before_read = True
            results = await r.executor.restore("Thermaestro is stopping")
            if other is None:
                assert results[OFFSET].outcome == "verified"
                assert r.device.registers["x.fake.offset"] == -4
                await until(lambda: r.executor.all_restored([OFFSET]))
            else:
                assert results[OFFSET].outcome == "refused"
                assert r.executor.claims[OFFSET].drift == "it reads 0, neither 2 as sent nor -4"
                assert r.device.registers["x.fake.offset"] == 0


def offset_reads(value: int, *, dated: bool, at: float | None = None) -> Envelope:
    """The offset's reading as the plugin sends it, with when the device took it (now, or
    `at`) or, over a route that can't say (a late reply), without."""
    t = datetime.now(UTC)
    taken = datetime.fromtimestamp(at, UTC) if at is not None else t
    return Envelope(
        point="hp1/x.fake.offset",
        value=value,
        t_observed=taken if dated else None,
        t_received=t,
        quality="good",
        source="measured",
    )


async def test_a_reading_that_doesnt_say_when_it_was_taken_says_nothing_of_a_change(
    tmp_path: Path,
) -> None:
    """Set to 2, then to 5 with no answer. The old 2 comes in late, not saying when it was
    taken: it neither settles the change in flight nor, once 5 is read, makes 5 someone
    else's. A reading that says when it was taken does both."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.3) as r:
        r.device.quiet = True
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.device.unanswered.add("hp1/offset")
        late = await r.executor.act(OFFSET, "set", {"value": 5}, who="planner", protecting=True)
        assert late.outcome == "timeout"
        claim = r.executor.claims[OFFSET]
        r.executor._on_value("dev", offset_reads(2, dated=False))
        assert r.executor.claims[OFFSET].pending is not None
        r.executor._on_value("dev", offset_reads(5, dated=True))
        await asyncio.sleep(0.1)
        assert (claim.pending, claim.last, claim.drift) == (None, 5, None)
        r.executor._on_value("dev", offset_reads(2, dated=False))
        await asyncio.sleep(0.1)
        assert claim.drift is None
        await until(lambda: not claim.outstanding)  # the 5 can't come again by now
        r.executor._on_value("dev", offset_reads(2, dated=True))
        await asyncio.sleep(0.1)
        assert claim.drift == "it reads 2, not 5 as set"


async def test_a_reading_that_doesnt_say_when_it_was_taken_isnt_newer_than_a_change(
    tmp_path: Path,
) -> None:
    """Set to 2 and back to -4: the latest reading, 2, doesn't say when it was taken, so it
    may be from before the change back. Asked for -4 again, -4 stands, unwritten."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        r.device.quiet = True
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.executor.act(OFFSET, "set", {"value": -4}, who="planner")
        r.host.values.latest[Key("dev", "hp1/x.fake.offset")] = offset_reads(2, dated=False)
        again = await r.executor.act(OFFSET, "set", {"value": -4}, who="planner")
        assert again.outcome == "unchanged"
        assert [a.params["value"] for a in r.device.acts] == [2, -4]


async def test_a_reading_taken_while_a_change_was_on_its_way_isnt_newer_than_it(
    tmp_path: Path,
) -> None:
    """The device takes a change a moment after it is asked. A reading taken in between
    shows the value before: set to 2, it doesn't make 2 someone else's change back; set
    back to -4, it doesn't make 2 the device's value, unwritten."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        r.device.quiet = True
        r.device.delay_s = 0.3
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        claim = r.executor.claims[OFFSET]
        assert claim.last_t is not None
        r.executor._on_value("dev", offset_reads(-4, dated=True, at=claim.last_t + 0.1))
        await asyncio.sleep(0.1)
        assert claim.drift is None
        await r.executor.act(OFFSET, "set", {"value": -4}, who="planner")
        assert claim.last_t is not None
        between = offset_reads(2, dated=True, at=claim.last_t + 0.1)
        r.host.values.latest[Key("dev", "hp1/x.fake.offset")] = between
        again = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner", protecting=True)
        assert again.outcome == "verified"
        assert [a.params["value"] for a in r.device.acts] == [2, -4, 2]


async def test_a_fresh_reading_is_asked_for_from_no_earlier_than_the_start(
    tmp_path: Path,
) -> None:
    """A time as a datetime is rounded to the microsecond, at times down: the fence asked
    of the device is never earlier than the moment it stands for."""
    device = SettingDevice()
    for start in range(6):  # each start a new moment, and a new rounding
        async with rig(tmp_path, {OFFSET: "control"}, device, min_hold_s=0) as r:
            if start:
                await until(lambda: not r.executor.claims[OFFSET].changed)  # restored
                assert device.read_after
                assert all(a.timestamp() >= r.executor._born for a in device.read_after)
            result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
            assert result.outcome == "verified"
            device.read_after.clear()
            await r.executor.stop()  # no restore: the next start finds it changed
    t = next(
        x
        for x in (1_800_000_000 + i * 1e-7 for i in range(100))
        if (datetime.fromtimestamp(x, UTC).timestamp() < x)
    )  # one a plain conversion rounds down
    assert _not_before(t).timestamp() >= t
    assert _not_before(t) - datetime.fromtimestamp(t, UTC) == timedelta(microseconds=1)


async def test_a_value_read_before_the_last_change_doesnt_make_a_request_unchanged(
    tmp_path: Path,
) -> None:
    """Restored, the device reads as found; what was read just before still says the
    value Thermaestro had set. Asked for that value again, it is sent."""
    async with rig(tmp_path, {OFFSET: "control"}, min_hold_s=0) as r:
        assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="p")).outcome == "verified"
        await until(lambda: r.host.values.latest[Key("dev", "hp1/x.fake.offset")].value == 2)
        r.device.quiet = True  # nothing new comes by itself
        assert (await r.executor.restore("done"))[OFFSET].outcome == "verified"
        assert r.host.values.latest[Key("dev", "hp1/x.fake.offset")].value == 2
        again = await r.executor.act(OFFSET, "set", {"value": 2}, who="p")
        assert again.outcome == "verified"
        assert r.device.registers["x.fake.offset"] == 2


async def test_a_loop_of_the_write_path_that_ended_is_reported(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        assert r.executor.loops_down() == []
        r.executor._loops["leases"].cancel()
        await until(lambda: r.executor.loops_down() == ["leases"])
        assert r.executor.readiness()["tasks_down"] == 1
