"""What comes late: a change whose request is over and that the device takes only afterwards,
also across a restart or behind the release sent meanwhile; a setting no plugin describes after
a restart; a restore that Active no longer asks for; and a change made elsewhere that isn't the
one shown any more."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import settingfake
from settingfake import SettingDevice
from test_core_executor import BLOCK, OFFSET, Rig, _changed, covered, rig, until
from test_core_executor_owed import HEATING, LEFT, cancelled, put_mode

from thermaestro.cap import Message, Send
from thermaestro.cap.messages import Act, FailsafeTriggered, Read
from thermaestro.core import Executor
from thermaestro.core.events import Events
from thermaestro.core.executor import Claim, Result
from thermaestro.store import SettingMode

STEP_S = 900.0


@pytest.fixture(autouse=True)
def heating(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake device with a heating offset, as well as its other settings."""
    offset = settingfake.SETTINGS[0].model_copy(update={"path": "hp1/cs1/heating.offset"})
    monkeypatch.setattr(settingfake, "SETTINGS", (*settingfake.SETTINGS, offset))


@asynccontextmanager
async def next_run(r: Rig, act_timeout_s: float) -> AsyncIterator[Executor]:
    """Another write path on the same database, the plugin and what it has queued left alone."""
    await r.executor.stop()
    old = r.executor
    executor = Executor(
        r.db,
        r.host,
        old._values,
        old._audit,
        clock=old._clock,
        verify_s=0.5,
        act_timeout_s=act_timeout_s,
        watchdog_s=60.0,
        poll_s=0.05,
    )
    await executor.listen()
    await executor.start()
    r.executor = executor
    yield executor


async def cut_short(r: Rig, ref: str) -> None:
    """The planner's change, given up on once the plugin has it. The device takes it when the
    test says so (`lands`), or never."""
    sent, path = len(r.device.acts), ref.partition(":")[2]
    r.device.stalled.add(path)
    acting = asyncio.create_task(_changed(r, ref))
    await until(lambda: len(r.device.acts) > sent)
    await asyncio.sleep(0.05)  # the plugin waits with it by now
    r.device.stalled.discard(path)
    await cancelled(acting)


def lands(r: Rig, op: str = "activate", **params: Any) -> None:
    """The device takes a change its plugin had given up on: the gateway still had it."""
    path = "hp1/block" if op in ("activate", "release") else "hp1/offset"
    setting = next(s for s in settingfake.SETTINGS if s.path == path)
    r.device._apply(setting, Act(id=1, setting=path, op=op, params=params))


# --- A change that lands late -------------------------------------------------------------


@pytest.mark.parametrize("mode", LEFT)
async def test_a_change_still_on_its_way_at_a_restart_is_restored_once_it_lands(
    tmp_path: Path, mode: SettingMode
) -> None:
    """Given up on, then a restart: the first reading of the new run is from before the device
    takes it, and doesn't say it never came."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await cut_short(r, OFFSET)
        await put_mode(r, OFFSET, mode)
        async with next_run(r, act_timeout_s=3.0) as executor:
            await asyncio.sleep(0.4)
            assert r.device.registers["x.fake.offset"] == -4  # not there yet
            assert executor.claims[OFFSET].changed
            assert executor.standing(OFFSET) != "as_found"
            lands(r, "set", value=2)
            await until(lambda: r.device.registers["x.fake.offset"] == -4)
            assert executor.claims[OFFSET].changed  # until no more can come
            await until(lambda: not executor.claims[OFFSET].changed)
            assert r.device.registers["x.fake.offset"] == -4
            assert executor.claims[OFFSET].drift is None
            await until(lambda: executor.claims[OFFSET].mode == mode)


async def test_a_change_that_never_lands_is_over_once_it_no_longer_can(tmp_path: Path) -> None:
    """The control: the device never takes it. Nothing is written, and it is as found once the
    plugin's time is up."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        await cut_short(r, OFFSET)
        async with next_run(r, act_timeout_s=1.0) as executor:
            await until(lambda: not executor.claims[OFFSET].changed)
            assert executor.claims[OFFSET].drift is None
            assert len(r.device.acts) == 1


@pytest.mark.parametrize("ended", ["the connection", "with no result"])
async def test_a_change_the_gateway_still_had_is_restored(tmp_path: Path, ended: str) -> None:
    """The connection ended, or the plugin says it doesn't know, and the device still reads the
    value from before: the change comes after that reading, and Off by then restores it."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=2.0, watchdog_s=60.0) as r:
        if ended == "the connection":
            r.device.stalled.add("hp1/offset")
            acting = asyncio.create_task(r.executor.act(OFFSET, "set", {"value": 2}, who="p"))
            await until(lambda: bool(r.device.acts))
            await asyncio.sleep(0.05)
            r.device._cut.set()
            assert (await acting).outcome == "lost"
            r.device.stalled.clear()
        else:
            r.device.unknowing.add("hp1/offset")
            unknown = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
            assert (unknown.outcome, unknown.detail) == ("timeout", "no answer came")
            r.device.unknowing.clear()
        await asyncio.sleep(0.4)  # readings of the value from before
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert r.executor.claims[OFFSET].changed
        lands(r, "set", value=2)
        await until(lambda: r.device.registers["x.fake.offset"] == -4)  # as it is read
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert r.device.registers["x.fake.offset"] == -4
        assert r.executor.claims[OFFSET].drift is None


@pytest.mark.parametrize("comes", [True, False])
@pytest.mark.parametrize("told", [True, False], ids=["seen", "read"])
@pytest.mark.parametrize("cut", [True, False], ids=["cut short", "with no result"])
async def test_someone_elses_value_before_a_change_lands_isnt_the_last_word(
    tmp_path: Path, cut: bool, told: bool, comes: bool
) -> None:
    """Changed in the pump's menu while the change may still be on its way: landing after it,
    the change is Thermaestro's to restore. Not landing, the setting is released, unwritten."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.5, watchdog_s=60.0) as r:
        if cut:
            await cut_short(r, OFFSET)
        else:
            r.device.unknowing.add("hp1/offset")
            await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
            r.device.unknowing.clear()
        claim = r.executor.claims[OFFSET]
        await r.device.someone_writes("x.fake.offset", 0, tell=told)
        await asyncio.sleep(0.3)
        assert claim.drift is None
        if comes:
            lands(r, "set", value=2)
            await until(lambda: claim.last == 2)
            await r.executor.set_mode(OFFSET, "off", who="anna")
            assert r.device.registers["x.fake.offset"] == -4
            assert claim.drift is None
        else:
            await until(lambda: claim.drift is not None)
            assert r.device.registers["x.fake.offset"] == 0
            assert len(r.device.acts) == 1


class TheirsNext(SettingDevice):
    """Someone writes 0 right after the reading that shows Thermaestro's 2 was taken, and
    before Thermaestro has it: so always while its request is under way."""

    wrote = False

    async def handle(self, request: Message, send: Send) -> None:
        async def after_theirs(message: Message) -> None:
            await self.someone_writes("x.fake.offset", 0, tell=True)
            await send(message)

        since = isinstance(request, Read) and request.after is not None
        if since and not self.wrote and self.registers["x.fake.offset"] == 2:
            self.wrote = True
            await super().handle(request, after_theirs)
        else:
            await super().handle(request, send)


@pytest.mark.parametrize("last", ["ours", "theirs"])
async def test_a_write_seen_during_a_request_is_judged_by_what_stands_after_it(
    tmp_path: Path, last: str
) -> None:
    """Another client's write is seen while a change is under way. The change landing after
    it, the setting is still Thermaestro's to restore; theirs coming last, it is released."""
    device = TheirsNext() if last == "theirs" else SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device, watchdog_s=60.0) as r:
        if last == "ours":
            device.late = lands = asyncio.Event()
            acting = asyncio.create_task(_changed(r, OFFSET))
            await until(lambda: bool(device.acts))
            await device.someone_writes("x.fake.offset", 0, tell=True)
            lands.set()
            await acting
            device.late = None
        else:
            await _changed(r, OFFSET)
            assert device.wrote  # type: ignore[attr-defined]
        claim = r.executor.claims[OFFSET]
        if last == "theirs":
            await until(lambda: claim.drift is not None)
        else:
            await asyncio.sleep(0.3)
            assert claim.drift is None
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert r.device.registers["x.fake.offset"] == (0 if last == "theirs" else -4)


async def test_a_write_seen_after_a_change_landed_releases_with_nothing_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The device pushes no reading: the write seen is looked into all the same."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        r.device.quiet = True
        verify = r.executor._verify

        async def then_theirs(*args: Any) -> Result:
            result = await verify(*args)
            await r.device.someone_writes("x.fake.offset", 0, tell=True)
            await asyncio.sleep(0.1)  # seen before the request is over
            assert OFFSET in r.executor._writing
            return result

        monkeypatch.setattr(r.executor, "_verify", then_theirs)
        await _changed(r, OFFSET)
        claim = r.executor.claims[OFFSET]
        await until(lambda: claim.drift == "another client wrote x.fake.offset")


async def test_a_block_activated_over_a_write_seen_is_still_restored(tmp_path: Path) -> None:
    async with rig(tmp_path, {BLOCK: "control"}, watchdog_s=60.0) as r:
        r.device.delay_s = 0.4
        acting = asyncio.create_task(_changed(r, BLOCK))
        await until(lambda: bool(r.device.acts))
        await r.device.someone_writes("x.fake.start", 44, tell=True)
        await acting
        r.device.delay_s = 0.0
        await asyncio.sleep(0.3)
        assert r.executor.claims[BLOCK].drift is None
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert r.device.active == set()


@pytest.mark.parametrize("held", [True, False], ids=["read", "unreadable"])
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_block_activated_behind_its_release_is_released_again(
    tmp_path: Path, restarted: bool, held: bool
) -> None:
    """The plugin carries out two requests at once: the activation given up on lands after the
    release that Off sent. The block isn't taken as restored before that can't happen."""
    device = SettingDevice()
    if not held:
        device.settings = tuple(
            s.model_copy(update={"held": None}) if s.path == "hp1/block" else s
            for s in settingfake.SETTINGS
        )
    async with rig(tmp_path, {BLOCK: "control"}, device, act_timeout_s=3.0, watchdog_s=60.0) as r:
        await cut_short(r, BLOCK)
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert [a.op for a in device.acts] == ["activate", "release"]  # undone at once, if there
        assert device.active == set()
        assert r.executor.claims[BLOCK].changed
        assert r.executor.standing(BLOCK) == "unknown"
        if restarted:
            async with next_run(r, act_timeout_s=3.0):
                pass
        await asyncio.sleep(0.2)
        assert r.executor.claims[BLOCK].changed  # read as gone, and may still come
        lands(r)
        await until(lambda: not r.executor.claims[BLOCK].changed, 10)
        assert device.active == set()
        assert device.registers["x.fake.start"] == 45
        await until(lambda: r.executor.claims[BLOCK].mode == "off")
        assert r.executor.standing(BLOCK) == "as_found"


async def test_a_block_whose_activation_never_lands_is_over(tmp_path: Path) -> None:
    """The control: released once, read as gone when it no longer can come, and no more."""
    async with rig(tmp_path, {BLOCK: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        await cut_short(r, BLOCK)
        await r.executor.set_mode(BLOCK, "off", who="anna")
        await until(lambda: not r.executor.claims[BLOCK].changed)
        assert [a.op for a in r.device.acts] == ["activate", "release"]
        await until(lambda: r.executor.claims[BLOCK].mode == "off")


async def test_a_block_whose_result_the_plugin_doesnt_know_may_still_come(tmp_path: Path) -> None:
    """Read at once as not in place, and Off: activated after that, it is released."""
    async with rig(tmp_path, {BLOCK: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        r.device.unknowing.add("hp1/block")
        unknown = await r.executor.act(BLOCK, "activate", who="planner")
        assert unknown.outcome == "timeout"
        assert not r.executor.claims[BLOCK].active
        r.device.unknowing.clear()
        await r.executor.set_mode(BLOCK, "off", who="anna")
        lands(r)
        await until(lambda: not r.executor.claims[BLOCK].changed)
        assert r.device.active == set()


@pytest.mark.parametrize("comes", [True, False])
async def test_in_active_a_block_cut_short_is_settled_before_a_round(
    tmp_path: Path, comes: bool
) -> None:
    """The planner decides from what the device has once that can't change any more."""
    async with rig(tmp_path, {BLOCK: "control"}, act_timeout_s=1.5, watchdog_s=60.0) as r:
        await cut_short(r, BLOCK)
        claim = r.executor.claims[BLOCK]
        await r.executor.confirm_blocks()
        assert claim.pending is not None  # it may still come
        if comes:
            lands(r)
        await asyncio.sleep(1.6)
        await r.executor.confirm_blocks()
        assert claim.active is comes
        assert not r.executor.readiness()["in_flight"]
        assert [a.op for a in r.device.acts] == ["activate"]


# --- Not described after a restart --------------------------------------------------------


@pytest.mark.parametrize("mode", ["off", "control"])
async def test_a_block_no_longer_described_after_a_restart_is_said_unrestored(
    tmp_path: Path, mode: SettingMode
) -> None:
    """The plugin is back with fresh readings and doesn't describe the block: that can't be
    restored, which is counted and raised once it is overdue. Described again, it is restored,
    or in Active, activated anew where it acts now."""
    device = SettingDevice()
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=60.0) as r:
        await _changed(r, BLOCK)
        await r.executor.stop()
    device.settings = tuple(s for s in settingfake.SETTINGS if s.path != "hp1/block")
    async with rig(tmp_path, {BLOCK: mode}, device, watchdog_s=60.0) as r:
        events = r.executor.events = Events(r.db)
        if mode == "off":
            await until(lambda: r.executor.readiness()["restoring"] == 1)
        await asyncio.sleep(0.2)
        assert r.executor.readiness()["unrestored"] == 0  # not overdue yet
        r.clock[0] += 120
        await until(lambda: r.executor.readiness()["unrestored"] == 1)
        assert r.executor.readiness()["restoring"] == 0
        assert r.executor.standing(BLOCK) == "not_restored"
        async with asyncio.timeout(5):
            while not (raised := await events.open("setting.not_back:")):
                await asyncio.sleep(0.02)
        assert raised[0].args == {"setting": BLOCK, "why": "its plugin doesn't describe it now"}
        assert device.registers["x.fake.start"] == 25
        await device.redescribe("hp1/block")
        if mode == "off":
            await until(lambda: not r.executor.claims[BLOCK].changed)
            assert device.registers["x.fake.start"] == 45
        await until(lambda: r.executor.readiness()["unrestored"] == 0)
        async with asyncio.timeout(5):
            while await events.open("setting.not_back:"):
                await asyncio.sleep(0.02)


async def test_a_setting_not_read_after_a_restart_is_said_unrestored(tmp_path: Path) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        await r.executor.stop()
    device.stale["x.fake.offset"] = 2  # only readings from before the restart
    async with rig(tmp_path, {OFFSET: "control"}, device, watchdog_s=60.0) as r:
        await asyncio.sleep(0.3)
        assert r.executor.readiness()["unrestored"] == 0
        r.clock[0] += 120
        await until(lambda: r.executor.readiness()["unrestored"] == 1)
        device.stale.clear()
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert device.registers["x.fake.offset"] == -4
        await until(lambda: r.executor.readiness()["unrestored"] == 0)


async def test_a_block_waiting_for_the_planner_after_a_restart_isnt_overdue(
    tmp_path: Path,
) -> None:
    """The control: described, covered and still in Active, it waits for the planner."""
    device = covered()
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=300.0) as r:
        await _changed(r, BLOCK)
        await r.executor.stop()
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=300.0) as r:
        await asyncio.sleep(0.2)
        r.clock[0] += 120
        await asyncio.sleep(0.3)
        assert r.executor.standing(BLOCK) == "changed"
        assert r.executor.readiness()["unrestored"] == 0
        assert device.active == {"hp1/block"}


# --- Back in Active -----------------------------------------------------------------------


def offsets(r: Rig) -> list[Any]:
    return [a.params["value"] for a in r.device.acts if a.setting == "hp1/cs1/heating.offset"]


async def later(r: Rig, steps: int = 3) -> None:
    """Long enough for each step or retry that is still to come."""
    for _ in range(steps):
        r.clock[0] += STEP_S
        await asyncio.sleep(0.3)


@pytest.mark.parametrize("cut", [False, True], ids=["asked", "cut short"])
@pytest.mark.parametrize("steps", [0, 1])
async def test_back_in_active_a_walk_back_for_off_ends(
    tmp_path: Path, steps: int, cut: bool
) -> None:
    """Off, then Active again before the next step: the offset stays where it is, for the
    planner to decide on, also when only Control says so."""
    async with rig(tmp_path, {HEATING: "control"}, covered(), watchdog_s=1e6) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.set_mode(HEATING, "off", who="anna")
        assert r.executor.standing(HEATING) == "restoring"
        for _ in range(steps):
            r.clock[0] += STEP_S
            await until(lambda: r.device.registers["x.fake.offset"] == 3)
            await until(lambda: r.executor._walking[HEATING].due > r.executor._clock())
        if cut:
            await put_mode(r, HEATING, "control")
            await until(lambda: r.executor.standing(HEATING) == "changed")
        else:
            await r.executor.set_mode(HEATING, "control", who="anna")
        assert r.executor.standing(HEATING) == "changed"
        assert r.executor.readiness()["restoring"] == 0
        await later(r)
        assert offsets(r) == [6, 3][: steps + 1]
        moved = await r.executor.act(HEATING, "set", {"value": 4}, who="planner")
        assert moved.outcome == "verified"


async def test_back_in_active_a_refused_release_for_off_isnt_tried_again(tmp_path: Path) -> None:
    async with rig(tmp_path, {BLOCK: "control"}, watchdog_s=1e6) as r:
        events = r.executor.events = Events(r.db)
        await _changed(r, BLOCK)
        r.device.refused.add("hp1/block")
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert len(await events.open("setting.not_back:")) == 1
        await r.executor.set_mode(BLOCK, "control", who="anna")
        r.device.refused.clear()
        assert await events.open("setting.not_back:") == []
        await later(r)
        assert [a.op for a in r.device.acts] == ["activate", "release"]
        assert r.device.active == {"hp1/block"}
        assert r.executor.standing(BLOCK) == "changed"


@pytest.mark.parametrize("first", ["protection", "off"])
async def test_a_protective_walk_back_goes_on_whatever_the_mode(tmp_path: Path, first: str) -> None:
    """The control: restored for want of prices as well, before or after Off. Active again
    takes back only what Off asked for."""
    async with rig(tmp_path, {HEATING: "control"}, covered(), watchdog_s=1e6) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        if first == "protection":
            await r.executor.restore("no prices", [HEATING])
        await r.executor.set_mode(HEATING, "off", who="anna")
        if first == "off":
            await r.executor.restore("no prices", [HEATING])
        await r.executor.set_mode(HEATING, "control", who="anna")
        for value in (3, 0, -3, -4):
            r.clock[0] += STEP_S
            await until(lambda value=value: r.device.registers["x.fake.offset"] == value)  # type: ignore[misc]
        assert offsets(r) == [6, 3, 0, -3, -4]


@pytest.mark.parametrize("first", ["protection", "off"])
async def test_a_protective_release_is_tried_again_whatever_the_mode(
    tmp_path: Path, first: str
) -> None:
    async with rig(tmp_path, {BLOCK: "control"}, watchdog_s=1e6) as r:
        await _changed(r, BLOCK)
        r.device.refused.add("hp1/block")
        if first == "protection":
            await r.executor.restore("no prices", [BLOCK])
        await r.executor.set_mode(BLOCK, "off", who="anna")
        if first == "off":
            await r.executor.restore("no prices", [BLOCK])
        await r.executor.set_mode(BLOCK, "control", who="anna")
        r.device.refused.clear()
        r.clock[0] += STEP_S
        await until(lambda: r.device.active == set())


@pytest.mark.parametrize("decides", [True, False])
async def test_back_in_active_after_a_restart_the_planner_has_the_offset(
    tmp_path: Path, decides: bool
) -> None:
    """Off by the restart, so it walks back; Active again before its first step: as if it had
    been in Active at the start. The planner continues from where it was left, or it is
    restored when no planner has decided on it within the watchdog's period."""
    device = covered()
    async with rig(tmp_path, {HEATING: "control"}, device, watchdog_s=1e6) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await r.executor.stop()
    async with rig(tmp_path, {HEATING: "off"}, device, watchdog_s=1e4) as r:
        await until(lambda: HEATING in r.executor._walking)
        await r.executor.set_mode(HEATING, "control", who="anna")
        assert HEATING not in r.executor._walking
        await later(r)
        assert offsets(r) == [6]
        if decides:
            r.executor.manages({HEATING})
            r.executor.heartbeat()
            await asyncio.sleep(0.3)
            assert offsets(r) == [6]
            assert HEATING not in r.executor._walking
        else:
            r.clock[0] += 1e4
            await until(lambda: HEATING in r.executor._walking)
            await later(r, 1)
            assert offsets(r)[:2] == [6, 3]


# --- A change made elsewhere --------------------------------------------------------------


async def elsewhere(r: Rig, value: int) -> str:
    """Someone changes the offset; the change as it is shown then."""
    await asyncio.sleep(0.1)
    await r.device.someone_writes("x.fake.offset", value, tell=False)
    await until(lambda: r.executor.claims[OFFSET].drift is not None)
    await until(lambda: r.executor.reads(OFFSET) == value)
    shown = r.executor.change(OFFSET)
    assert shown is not None
    return shown


async def test_a_later_change_in_the_same_words_isnt_the_one_shown(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=1e6, min_hold_s=0) as r:
        await _changed(r, OFFSET)
        first = await elsewhere(r, 0)
        said = r.executor.claims[OFFSET].drift
        assert await r.executor.accept_drift(OFFSET, first, who="anna") is None
        await _changed(r, OFFSET)
        second = await elsewhere(r, 0)
        assert r.executor.claims[OFFSET].drift == said
        assert await r.executor.accept_drift(OFFSET, first, who="anna") is not None
        assert r.executor.claims[OFFSET].drift == said
        assert await r.executor.accept_drift(OFFSET, second, who="anna") is None


async def test_a_change_after_a_release_was_withdrawn_isnt_the_one_shown(
    tmp_path: Path,
) -> None:
    """Released on the value the gateway restored, and taken back by its report: the same
    value set in the pump's menu later is another change."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=1e6, min_hold_s=0) as r:
        await _changed(r, OFFSET)
        first = await elsewhere(r, -4)
        claim = r.executor.claims[OFFSET]
        said, at = claim.drift, datetime.fromtimestamp(r.executor._clock(), UTC)
        report = FailsafeTriggered(t=at, setting="hp1/offset", outcome="restored", triggered=at)
        await r.executor._triggered(OFFSET, report)
        assert claim.drift is None
        await asyncio.sleep(0.05)
        await _changed(r, OFFSET)
        second = await elsewhere(r, -4)
        assert r.executor.claims[OFFSET] is claim
        assert claim.drift == said
        assert await r.executor.accept_drift(OFFSET, first, who="anna") is not None
        assert await r.executor.accept_drift(OFFSET, second, who="anna") is None


async def test_a_change_that_moved_on_isnt_the_one_shown(tmp_path: Path) -> None:
    """Shown as 0, the device has moved to 5: read by the page or not, 0 isn't kept."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=1e6) as r:
        await _changed(r, OFFSET)
        shown = await elsewhere(r, 0)
        r.device.quiet = True  # nobody has read the 5 yet
        await asyncio.sleep(0.1)
        await r.device.someone_writes("x.fake.offset", 5, tell=False)
        assert r.executor.reads(OFFSET) == 0
        refused = await r.executor.accept_drift(OFFSET, shown, who="anna")
        assert refused is not None
        assert "5" in refused
        r.device.quiet = False
        await until(lambda: r.executor.reads(OFFSET) == 5)
        now = r.executor.change(OFFSET)
        assert now != shown
        assert await r.executor.accept_drift(OFFSET, now or "", who="anna") is None


@pytest.mark.parametrize("change", ["", "it reads 0, not 2 as set", "x:y", "a:0"])
async def test_what_isnt_a_change_shown_keeps_nothing(tmp_path: Path, change: str) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=1e6) as r:
        await _changed(r, OFFSET)
        await elsewhere(r, 0)
        assert await r.executor.accept_drift(OFFSET, change, who="anna") is not None
        assert r.executor.claims[OFFSET].drift is not None


@pytest.mark.parametrize("value", ["", "nonsense", "{", "5"])
async def test_a_change_with_another_value_than_was_shown_isnt_kept(
    tmp_path: Path, value: str
) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=1e6) as r:
        await _changed(r, OFFSET)
        shown = await elsewhere(r, 0)
        other = f"{shown.partition(':')[0]}:{value}"
        assert await r.executor.accept_drift(OFFSET, other, who="anna") is not None
        assert r.executor.claims[OFFSET].drift is not None


async def test_a_change_that_cant_be_read_now_isnt_kept(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=1e6) as r:
        await _changed(r, OFFSET)
        shown = await elsewhere(r, 0)
        r.device.stale["x.fake.offset"] = 0  # only a reading from an hour ago
        refused = await r.executor.accept_drift(OFFSET, shown, who="anna")
        assert refused == "it can't be read now, so what would be kept isn't known"
        r.device.stale.clear()
        assert await r.executor.accept_drift(OFFSET, shown, who="anna") is None


@pytest.mark.xfail(reason="a task of its own stores it", raises=AssertionError)
async def test_a_change_shown_right_before_a_stop_is_stored(tmp_path: Path) -> None:
    """On a disk that takes a moment. What is shown is stored, or a stop waits for it."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=1e6) as r:
        await _changed(r, OFFSET)
        save = r.executor._save

        async def slowly(claim: Claim) -> None:
            await asyncio.sleep(0.2)
            await save(claim)

        r.executor._save = slowly  # type: ignore[method-assign]
        await elsewhere(r, 0)
        async with next_run(r, act_timeout_s=1.0) as executor:
            assert executor.claims[OFFSET].drift is not None


async def test_a_change_shown_before_a_restart_is_looked_at_again(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=1e6) as r:
        await _changed(r, OFFSET)
        shown = await elsewhere(r, 0)
        async with next_run(r, act_timeout_s=1.0) as executor:
            assert await executor.accept_drift(OFFSET, shown, who="anna") is not None
            assert executor.claims[OFFSET].drift is not None
            again = executor.change(OFFSET)
            assert await executor.accept_drift(OFFSET, again or "", who="anna") is None
