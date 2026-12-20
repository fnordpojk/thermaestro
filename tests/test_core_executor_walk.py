"""A heating offset's own restore: walked back a few steps at a time while Thermaestro runs,
left where it is at a stop where the fail-safe timeout covers it, and Shadow as Active."""

import asyncio
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
import settingfake
from settingfake import SettingDevice
from test_core_executor import OFFSET, Rig, audited, beating, covered, rig, until

from thermaestro.core.events import Events
from thermaestro.core.executor import Claim, Result
from thermaestro.store import SettingMode

HEATING = "dev:hp1/cs1/heating.offset"
"""A climate system's heating offset: found at -4, in steps of 1 from -10 to 10."""


@pytest.fixture(autouse=True)
def heating(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake device with a heating offset, as well as its other settings."""
    offset = settingfake.SETTINGS[0].model_copy(update={"path": "hp1/cs1/heating.offset"})
    monkeypatch.setattr(settingfake, "SETTINGS", (*settingfake.SETTINGS, offset))


def register(r: Rig) -> object:
    return r.device.registers["x.fake.offset"]


def reads(r: Rig, value: int) -> Callable[[], bool]:
    return lambda: register(r) == value


def shadowed_at(r: Rig, value: int) -> Callable[[], bool]:
    return lambda: r.executor.claims[HEATING].last == value


def sent(device: SettingDevice) -> list[object]:
    return [a.params["value"] for a in device.acts if a.setting == "hp1/cs1/heating.offset"]


def restores(r: Rig) -> list[dict[str, object]]:
    return [e for e in audited(r) if e["what"] == "setting.restore"]


def recorded(r: Rig, count: int) -> Callable[[], bool]:
    """Whether this many restores are recorded: the device shows a step before its restore
    is done."""
    return lambda: len(restores(r)) == count


async def test_a_restore_while_running_walks_a_heating_offset_back(tmp_path: Path) -> None:
    """Three steps at a time, each once the shortest time between two changes has passed
    since the last: from 6 to its restore value -4 in four changes, never one jump."""
    async with rig(tmp_path, {HEATING: "control"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        results = await r.executor.restore("no prices", [HEATING])
        assert results == {}  # its next change isn't due yet
        assert register(r) == 6
        for steps, value in enumerate((3, 0, -3, -4), 1):
            r.clock[0] += 900
            await until(recorded(r, steps))
            assert register(r) == value
        assert not r.executor.claims[HEATING].changed
        assert sent(r.device) == [6, 3, 0, -3, -4]
        assert [e["outcome"] for e in restores(r)] == ["walking", "walking", "walking", "ok"]
        assert {e["why"] for e in restores(r)} == {"no prices"}
        await asyncio.sleep(0.2)
        assert HEATING not in r.executor._walking


async def test_a_change_the_planner_makes_ends_the_walk(tmp_path: Path) -> None:
    """One refused (too soon) leaves it walking; one taken is where the planner wants it."""
    async with rig(tmp_path, {HEATING: "control"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.restore("no prices", [HEATING])
        r.clock[0] += 900
        await until(lambda: register(r) == 3)
        held = await r.executor.act(HEATING, "set", {"value": 5}, who="planner")
        assert held.detail == "changed less than 15 min ago"
        r.clock[0] += 900
        await until(lambda: register(r) == 0)
        taken = await r.executor.act(HEATING, "set", {"value": 2}, who="planner", protecting=True)
        assert taken.outcome == "verified"
        r.clock[0] += 900
        await asyncio.sleep(0.3)
        assert register(r) == 2
        assert sent(r.device) == [6, 3, 0, 2]


async def test_a_step_waiting_its_turn_is_dropped_when_the_planner_keeps_the_offset(
    tmp_path: Path,
) -> None:
    """The step is due and waits for the setting while the planner's request has it; the
    planner keeps the offset where it is, unchanged: the step isn't made after it."""
    async with rig(tmp_path, {HEATING: "control"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.restore("no prices", [HEATING])
        async with r.executor._lock(HEATING):  # the planner's request, under way
            r.clock[0] += 900
            await asyncio.sleep(0.3)  # the step is due, and waits for the setting
            kept = await r.executor._act(HEATING, "set", {"value": 6}, "planner", None)
            assert kept.outcome == "unchanged"
        await asyncio.sleep(0.3)
        assert register(r) == 6
        assert sent(r.device) == [6]
        assert HEATING not in r.executor._walking


async def test_a_step_made_isnt_walked_on_when_the_planner_keeps_it_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The planner keeps the offset where a step left it while the restore that made the
    step is still recording it: the walk is over, and no further step comes."""
    async with rig(tmp_path, {HEATING: "control"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.restore("no prices", [HEATING])
        planner: list[asyncio.Task[Result]] = []
        recording = r.executor._restored

        async def meanwhile(ref: str) -> None:
            if register(r) == 3 and not planner:
                keep = r.executor.act(HEATING, "set", {"value": 3}, who="planner")
                planner.append(asyncio.create_task(keep))
                await asyncio.sleep(0.2)
            await recording(ref)

        monkeypatch.setattr(r.executor, "_restored", meanwhile)
        r.clock[0] += 900
        await until(recorded(r, 1))
        [kept] = planner
        assert (await kept).outcome == "unchanged"
        r.clock[0] += 900
        await asyncio.sleep(0.3)
        assert sent(r.device) == [6, 3]
        assert HEATING not in r.executor._walking


async def test_shadow_doesnt_walk_on_when_the_planner_keeps_it_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with rig(tmp_path, {HEATING: "shadow"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.restore("no prices", [HEATING])
        planner: list[asyncio.Task[Result]] = []
        saving = r.executor._save

        async def meanwhile(claim: Claim) -> None:
            if claim.setting == HEATING and claim.last == 3 and not planner:
                keep = r.executor.act(HEATING, "set", {"value": 3}, who="planner")
                planner.append(asyncio.create_task(keep))
                await asyncio.sleep(0.2)
            await saving(claim)

        monkeypatch.setattr(r.executor, "_save", meanwhile)
        r.clock[0] += 900
        await until(lambda: len(planner) == 1 and planner[0].done())
        assert planner[0].result().outcome == "unchanged"
        await asyncio.sleep(0.1)
        r.clock[0] += 900
        await asyncio.sleep(0.3)
        assert r.executor.claims[HEATING].last == 3
        assert HEATING not in r.executor._walking


async def test_a_retry_waiting_its_turn_is_dropped_when_the_planner_keeps_the_offset(
    tmp_path: Path,
) -> None:
    """A step the device refused is tried again; before it is, the planner keeps the offset
    where it is: it is the planner's again, not to be restored."""
    async with rig(tmp_path, {HEATING: "control"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        r.device.refused.add("hp1/cs1/heating.offset")
        await r.executor.restore("no prices", [HEATING])
        r.clock[0] += 900
        await until(lambda: HEATING in r.executor._unrestored)
        async with r.executor._lock(HEATING):
            r.device.refused.clear()
            await asyncio.sleep(0.5)  # the retry is due, and waits for the setting
            kept = await r.executor._act(HEATING, "set", {"value": 6}, "planner", None)
            assert kept.outcome == "unchanged"
        await asyncio.sleep(0.5)
        assert register(r) == 6
        assert HEATING not in r.executor._unrestored


async def test_a_step_is_reckoned_from_where_a_change_in_flight_left_the_offset(
    tmp_path: Path,
) -> None:
    """Set to -1, then to 2 with no answer: the device took it. A step back from -1 would be
    to -4, six steps from 2. What became of the change is read first, so the step is from 2,
    once the shortest time between two changes has passed since it."""
    async with rig(tmp_path, {HEATING: "control"}, covered(), act_timeout_s=0.3) as r:
        r.device.quiet = True  # nothing settles it by itself
        await r.executor.act(HEATING, "set", {"value": -1}, who="planner")
        r.device.unanswered.add("hp1/cs1/heating.offset")
        late = await r.executor.act(HEATING, "set", {"value": 2}, who="planner", protecting=True)
        assert late.outcome == "timeout"
        r.device.unanswered.clear()
        await r.executor.restore("no prices", [HEATING])
        r.clock[0] += 900
        await until(lambda: register(r) != 2)
        assert register(r) == -1
        assert sent(r.device) == [-1, 2, -1]


@pytest.mark.parametrize("which", ["another setting", "the fail-safe timeout gone"])
async def test_what_isnt_a_guarded_heating_offset_is_restored_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """Another setting, however far it was moved; a heating offset whose route lost its
    fail-safe timeout, which may not be left away from its restore value."""
    ref = OFFSET if which == "another setting" else HEATING
    async with rig(tmp_path, {ref: "control"}, covered()) as r:
        await r.executor.act(ref, "set", {"value": 6}, who="planner")
        if ref == HEATING:
            monkeypatch.setattr(r.executor, "guarded", lambda ref: False)
        results = await r.executor.restore("no prices", [ref])
        assert results[ref].outcome == "verified"
        assert register(r) == -4
        assert ref not in r.executor._walking


@pytest.mark.parametrize(
    ("device", "managed", "value", "left"),
    [
        (covered, {HEATING}, 6, True),
        (covered, set(), 6, False),  # not the planner's: restored, in one change
        (SettingDevice, {HEATING}, -1, False),  # no fail-safe timeout to restore it
    ],
    ids=["managed-and-covered", "unmanaged", "uncovered"],
)
async def test_a_stop_leaves_a_heating_offset_only_to_the_failsafe_and_the_planner(
    tmp_path: Path,
    device: Callable[[], SettingDevice],
    managed: set[str],
    value: int,
    left: bool,
) -> None:
    async with rig(tmp_path, {HEATING: "control"}, device()) as r:
        await r.executor.act(HEATING, "set", {"value": value}, who="planner")
        r.executor.manages(managed)
        results = await r.executor.stopping("Thermaestro is stopping")
        assert register(r) == (value if left else -4)
        assert sent(r.device) == ([value] if left else [value, -4])
        assert (HEATING in results) is not left
        lefts = [e["details"] for e in audited(r) if e["what"] == "setting.left"]
        assert lefts == ([{"settings": [HEATING], "to": "failsafe"}] if left else [])


async def left_at_6(tmp_path: Path, device: SettingDevice, mode: SettingMode = "control") -> None:
    """The heating offset at 6, the planner managing it, and Thermaestro stopped."""
    async with rig(tmp_path, {HEATING: mode}, device) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        r.executor.manages({HEATING})
        await r.executor.stopping("Thermaestro is stopping")
        assert r.executor.claims[HEATING].last == 6


async def test_an_offset_left_at_a_stop_is_the_planners_after_a_restart(tmp_path: Path) -> None:
    device = covered()
    await left_at_6(tmp_path, device)
    async with rig(tmp_path, {HEATING: "control"}, device) as r:
        await beating(r, 0.8, frozenset({HEATING}))
        assert r.executor.claims[HEATING].last == 6
        assert register(r) == 6
        assert sent(device) == [6]  # nothing sent since
        assert not any(e["what"] == "setting.restore" for e in audited(r))


async def test_an_offset_left_at_a_stop_the_planner_doesnt_manage_walks_back(
    tmp_path: Path,
) -> None:
    device = covered()
    await left_at_6(tmp_path, device)
    async with rig(tmp_path, {HEATING: "control"}, device, watchdog_s=60.0) as r:
        planner = asyncio.create_task(beating(r, 4.0, frozenset({"dev:hp1/other"})))
        try:
            r.clock[0] += 900
            await until(recorded(r, 1))
        finally:
            planner.cancel()
        assert register(r) == 3
        assert sent(device) == [6, 3]  # a step, not a jump
        [restore] = restores(r)
        assert restore["why"] == "the planner doesn't manage a heating offset left changed"
        assert restore["outcome"] == "walking"


async def test_shadow_leaves_an_offset_at_a_stop_as_active_does(tmp_path: Path) -> None:
    """Back within the fail-safe timeout, it is still where Shadow left it; away longer,
    the gateway would have restored it, so Shadow takes it as restored."""
    device = covered()
    await left_at_6(tmp_path, device, "shadow")
    async with rig(tmp_path, {HEATING: "shadow"}, device) as r:
        await beating(r, 0.5, frozenset({HEATING}))
        assert r.executor.claims[HEATING].last == 6
    with closing(sqlite3.connect(tmp_path / "t.db", autocommit=True)) as raw:
        raw.execute("UPDATE core_alive SET at = at - 901")  # away longer than the timeout
    async with rig(tmp_path, {HEATING: "shadow"}, device) as r:
        assert not r.executor.claims[HEATING].changed
    assert device.acts == []


async def test_shadow_walks_back_as_active_does(tmp_path: Path) -> None:
    async with rig(tmp_path, {HEATING: "shadow"}, covered()) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.restore("no prices", [HEATING])
        assert r.executor.claims[HEATING].last == 6
        for value in (3, 0, -3):
            r.clock[0] += 900
            await until(shadowed_at(r, value))
        r.clock[0] += 900
        await until(lambda: not r.executor.claims[HEATING].changed)
        assert r.device.acts == []


async def test_the_watchdog_says_all_is_restored_once_the_walk_is_done(tmp_path: Path) -> None:
    async with rig(tmp_path, {HEATING: "control"}, covered()) as r:
        events = r.executor.events = Events(r.db)
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        r.executor.heartbeat()
        await until(lambda: HEATING in r.executor._walking)
        for value in (3, 0, -3):
            r.clock[0] += 900
            await until(reads(r, value))
            assert await events.since(0, "restore.watchdog") == []
        r.clock[0] += 900
        async with asyncio.timeout(5):
            while not await events.since(0, "restore.watchdog"):
                await asyncio.sleep(0.02)
        assert register(r) == -4
        restore = [e for e in audited(r) if e["what"] == "setting.restore"][-1]
        assert restore["outcome"] == "ok"
        assert restore["why"] == "the planner stopped answering"
