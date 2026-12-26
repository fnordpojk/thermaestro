"""One turn at a time for whatever writes a register, by any name; a block nothing can read that may
not be in place; and a release for someone else's change that ends nothing Thermaestro sent."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import settingfake
from settingfake import SettingDevice
from test_core_executor import BLOCK, OFFSET, Rig, _changed, rig, triggered, until
from test_core_executor_late import next_run
from test_core_executor_outstanding import as_found, delayed, ops, values
from test_core_executor_owed import cancelled

from thermaestro.cap.model import Ack, Promises
from thermaestro.core.executor import UNRESOLVED, Result
from thermaestro.planner.service import Planner
from thermaestro.store import SettingMode

ACT_S = 2.0
TWIN = "dev:hp1/twin"
CURVE = "dev:hp1/curve"
POINT = "hp1/x.fake.offset"


def blind() -> SettingDevice:
    """Its block can't be read to be in place or not."""
    device = SettingDevice()
    device.settings = tuple(
        s.model_copy(update={"held": None}) if s.path == "hp1/block" else s
        for s in settingfake.SETTINGS
    )
    return device


def moves(r: Rig) -> None:
    """The plugin describes the offset anew, writing another register."""
    found = r.host.instances["dev"]
    assert found.described is not None
    settings = tuple(
        s.model_copy(update={"touches": ("x.fake.curve",)}) if s.path == "hp1/offset" else s
        for s in found.described.settings
    )
    found.described = found.described.model_copy(update={"settings": settings})


async def off_and_claimed(r: Rig) -> None:
    """The offset Off, as found at -4, which Thermaestro has stored."""
    await _changed(r, OFFSET)
    await r.executor.set_mode(OFFSET, "off", who="anna")
    assert r.executor.claims[OFFSET].baseline == -4


async def writing(r: Rig, value: float) -> tuple["asyncio.Task[Result]", asyncio.Event]:
    """A person's write the device has taken and been read back for, that answer still to come."""
    r.device.late_read = answered = asyncio.Event()
    task = asyncio.create_task(r.executor.write("dev", POINT, value, who="anna"))
    await until(lambda: r.device.late_read is None)
    return task, answered


# --- One turn at a time -------------------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
async def test_a_slow_persons_write_doesnt_delete_a_newer_claim(
    tmp_path: Path, restarted: bool
) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0, min_hold_s=0) as r:
        await off_and_claimed(r)
        written, answered = await writing(r, 0)

        async def planner() -> Result:
            await r.executor.set_mode(OFFSET, "control", who="anna")
            return await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")

        planned = asyncio.create_task(planner())
        await asyncio.wait({planned}, timeout=0.2)
        answered.set()
        assert (await written).outcome == "verified"
        assert (await planned).outcome == "verified"
        assert r.device.registers["x.fake.offset"] == 5
        if restarted:
            async with next_run(r, act_timeout_s=ACT_S):
                pass
        await r.executor.set_mode(OFFSET, "off", who="anna")
        await asyncio.sleep(0.2)
        assert r.device.registers["x.fake.offset"] == 0  # as the person left it
        assert r.executor.claims[OFFSET].baseline == 0
        await as_found(r, OFFSET)


async def test_a_slow_persons_write_doesnt_delete_a_request_still_to_come(tmp_path: Path) -> None:
    async with rig(
        tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        await off_and_claimed(r)
        written, answered = await writing(r, 0)

        async def planner() -> asyncio.Event:
            await r.executor.set_mode(OFFSET, "control", who="anna")
            return await delayed(r, OFFSET, value=5)

        planned = asyncio.create_task(planner())
        await asyncio.wait({planned}, timeout=0.2)
        answered.set()
        assert (await written).outcome == "verified"
        comes = await planned
        await r.executor.set_mode(OFFSET, "off", who="anna")
        comes.set()
        await until(lambda: r.device.registers["x.fake.offset"] == 5)
        await until(lambda: r.device.registers["x.fake.offset"] == 0)
        await as_found(r, OFFSET)


async def test_a_persons_write_during_a_change_is_refused_at_once(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        r.device.delay_s = 0.4
        acting = asyncio.create_task(_changed(r, OFFSET))
        await until(lambda: bool(r.device.acts))
        refused = await asyncio.wait_for(r.executor.write("dev", POINT, 0, who="anna"), 0.2)
        assert refused.outcome == "refused"
        await acting
        assert r.device.writes == []
        assert r.executor.claims[OFFSET].last == 2


async def test_two_settings_over_one_register_have_one_turn(tmp_path: Path) -> None:
    """Whichever name it is asked by: the second waits, and finds the register taken."""
    async with rig(tmp_path, {OFFSET: "control", TWIN: "control"}, watchdog_s=60.0) as r:
        async with r.executor._lock(OFFSET):
            twin = asyncio.create_task(r.executor.act(TWIN, "set", {"value": 3}, who="planner"))
            await asyncio.sleep(0.1)
            assert r.device.acts == []
        assert (await twin).outcome == "verified"
        other = await r.executor.act(OFFSET, "set", {"value": 1}, who="planner")
        assert other.outcome == "refused"


async def test_another_register_waits_for_nothing(tmp_path: Path) -> None:
    async with rig(tmp_path, {CURVE: "control"}, watchdog_s=60.0) as r:
        written, answered = await writing(r, 0)
        done = await asyncio.wait_for(
            r.executor.act(CURVE, "set", {"value": 9}, who="planner"), timeout=0.4
        )
        assert done.outcome == "verified"
        answered.set()
        assert (await written).outcome == "verified"


async def test_a_setting_described_anew_while_waited_for_takes_its_new_register(
    tmp_path: Path,
) -> None:
    async with rig(tmp_path) as r:
        async with r.executor._lock(OFFSET):
            turn = r.executor._lock(OFFSET)
            waiting = asyncio.create_task(turn.acquire())
            await asyncio.sleep(0.05)
            moves(r)
        await waiting
        assert r.executor._locks["dev#x.fake.curve"].locked()
        assert not r.executor._locks["dev#x.fake.offset"].locked()
        turn.release()
        assert not any(lock.locked() for lock in r.executor._locks.values())


async def test_given_up_on_halfway_to_its_turn_it_keeps_nothing(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        r.executor._locks[OFFSET] = name = asyncio.Lock()
        async with name:
            waiting = asyncio.create_task(r.executor._lock(OFFSET).acquire())
            await until(lambda: "dev#x.fake.offset" in r.executor._locks)
            await asyncio.sleep(0.05)
            assert r.executor._locks["dev#x.fake.offset"].locked()
            await cancelled(waiting)
            assert not r.executor._locks["dev#x.fake.offset"].locked()


async def test_a_write_retires_only_the_claim_it_was_made_over(tmp_path: Path) -> None:
    """Described anew during the write, the setting no longer waits for it."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0, min_hold_s=0) as r:
        await off_and_claimed(r)
        written, answered = await writing(r, 0)
        moves(r)
        await r.executor.set_mode(OFFSET, "control", who="anna")
        assert (await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")).outcome == (
            "verified"
        )
        answered.set()
        await written
        assert r.executor.claims[OFFSET].last == 5


async def test_forgetting_waits_for_the_request_that_has_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        go_on = asyncio.Event()
        stored_mode = r.executor._stored_mode

        async def slow(ref: str) -> SettingMode:
            await go_on.wait()
            return await stored_mode(ref)

        monkeypatch.setattr(r.executor, "_stored_mode", slow)
        acting = asyncio.create_task(_changed(r, OFFSET))
        await until(lambda: OFFSET in r.executor.claims)
        await asyncio.sleep(0.05)
        forgetting = asyncio.create_task(r.executor.forget())
        await asyncio.sleep(0.05)
        go_on.set()
        await acting
        await forgetting
        assert r.executor.claims[OFFSET].last == 2


async def test_a_persons_write_given_up_on_may_still_come(tmp_path: Path) -> None:
    """Until it can't, nothing of the planner's goes to its register; then the setting is taken
    control of afresh, so what the person set is what is restored."""
    async with rig(
        tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        await off_and_claimed(r)
        r.device.late_write = comes = asyncio.Event()
        written = asyncio.create_task(r.executor.write("dev", POINT, 0, who="anna"))
        await until(lambda: bool(r.device.writes))
        await asyncio.sleep(0.05)
        r.device.late_write = None
        await cancelled(written)
        await r.executor.set_mode(OFFSET, "control", who="anna")
        early = await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")
        assert (early.outcome, early.detail) == (
            "refused",
            "a change a person made of it may still come",
        )
        comes.set()
        await asyncio.sleep(ACT_S)
        later = await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")
        assert later.outcome == "verified"
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert r.device.registers["x.fake.offset"] == 0


@pytest.mark.parametrize("wanted", [5, -4])
async def test_after_a_persons_write_nothing_read_before_it_counts(
    tmp_path: Path, wanted: int
) -> None:
    """The device has sent no reading since: what the person set is read, to be restored, and the
    value from before isn't taken for what the device has."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0, min_hold_s=0) as r:
        await off_and_claimed(r)
        await until(lambda: r.executor.reads(OFFSET) == -4)
        r.device.quiet = True
        await asyncio.sleep(0.1)
        assert (await r.executor.write("dev", POINT, 0, who="anna")).outcome == "verified"
        await r.executor.set_mode(OFFSET, "control", who="anna")
        done = await r.executor.act(OFFSET, "set", {"value": wanted}, who="planner")
        assert done.outcome == "verified"
        assert r.device.registers["x.fake.offset"] == wanted
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert r.device.registers["x.fake.offset"] == 0


async def test_a_persons_write_refused_changes_nothing_stored(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0, min_hold_s=0) as r:
        await off_and_claimed(r)
        r.device.refused.add(POINT)
        assert (await r.executor.write("dev", POINT, 0, who="anna")).outcome == "device_refused"
        assert r.executor.claims[OFFSET].baseline == -4
        await r.executor.set_mode(OFFSET, "control", who="anna")
        done = await r.executor.act(OFFSET, "set", {"value": 5}, who="planner")
        assert done.outcome == "verified"  # nothing to wait for


# --- A block nothing can read -------------------------------------------------------------


async def undone(r: Rig, *, restarted: bool = False) -> None:
    """Activated, its release given up on, Off, Active and activated again: then the first
    release comes, and no more can."""
    await _changed(r, BLOCK)
    comes = await delayed(r, BLOCK, "release")
    await r.executor.set_mode(BLOCK, "off", who="anna")
    await r.executor.set_mode(BLOCK, "control", who="anna")
    again = await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
    assert again.outcome == "awaiting_effect"
    assert r.device.active == {"hp1/block"}
    if restarted:
        async with next_run(r, act_timeout_s=ACT_S):
            r.executor.manages({BLOCK})
    comes.set()
    await until(lambda: r.device.active == set())
    await until(lambda: r.executor.claims[BLOCK].outstanding == [])
    await r.executor.confirm_blocks()
    await r.executor.confirm_blocks()  # however many rounds: it isn't settled by asking


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("device", [SettingDevice, blind], ids=["read", "unreadable"])
async def test_a_late_release_doesnt_defeat_a_newer_activation(
    tmp_path: Path, device: Any, restarted: bool
) -> None:
    made = device()
    made.transport = Promises(fate="exact", ack=Ack(means="accepted"), failsafe="supported")
    async with rig(
        tmp_path, {BLOCK: "control"}, made, act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        await undone(r, restarted=restarted)
        sent = len(r.device.acts)
        again = await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
        assert again.outcome == "awaiting_effect"
        assert r.device.active == {"hp1/block"}
        assert len(r.device.acts) == sent + 1
        # Accepted, with nothing able to undo it: certain now, and asked for no more.
        await r.executor.confirm_blocks()
        settled = await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
        assert settled.outcome == "unchanged"
        assert r.executor.standing(BLOCK) == "changed"


@pytest.mark.parametrize("comes", [True, False])
async def test_a_block_that_may_not_be_in_place_is_still_released(
    tmp_path: Path, comes: bool
) -> None:
    async with rig(
        tmp_path, {BLOCK: "control"}, blind(), act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        await undone(r)
        if not comes:
            r.device._apply(settingfake.SETTINGS[5], r.device.acts[0])  # in place all along
        assert r.executor.standing(BLOCK) == "unknown"
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert ops(r)[-1] == "release"
        await as_found(r, BLOCK)
        assert r.device.active == set()


@pytest.mark.parametrize("fails", ["refused", "cut short"])
async def test_a_block_isnt_certain_after_an_activation_that_failed(
    tmp_path: Path, fails: str
) -> None:
    async with rig(
        tmp_path, {BLOCK: "control"}, blind(), act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        await undone(r)
        if fails == "refused":
            r.device.refused.add("hp1/block")
            await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
            r.device.refused.clear()
        else:
            await delayed(r, BLOCK, "activate")
        await r.executor.confirm_blocks()
        await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
        assert r.device.active == {"hp1/block"}


@pytest.mark.parametrize("cut", [True, False], ids=["cut short", "with no result"])
async def test_an_activation_not_known_to_be_taken_is_made_again(tmp_path: Path, cut: bool) -> None:
    async with rig(
        tmp_path, {BLOCK: "control"}, blind(), act_timeout_s=0.5, watchdog_s=60.0, min_hold_s=0
    ) as r:
        if cut:
            await delayed(r, BLOCK, "activate")
        else:
            r.device.unknowing.add("hp1/block")
            await r.executor.act(BLOCK, "activate", who="planner")
            r.device.unknowing.clear()
        assert r.device.active == set()
        await asyncio.sleep(0.6)
        await r.executor.confirm_blocks()
        await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
        assert r.device.active == {"hp1/block"}


async def test_over_a_route_that_never_says_an_activation_isnt_repeated_for_good(
    tmp_path: Path,
) -> None:
    device = SettingDevice()
    device.transport = Promises(fate="best_effort", ack=Ack(means="none"))
    async with rig(
        tmp_path, {BLOCK: "control"}, device, act_timeout_s=0.3, watchdog_s=60.0, min_hold_s=0
    ) as r:
        for _ in range(4):
            await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
            await asyncio.sleep(0.4)
            await r.executor.confirm_blocks()
        assert ops(r) == ["activate"]


async def test_the_planner_is_told_a_block_may_not_be_in_place(tmp_path: Path) -> None:
    async with rig(
        tmp_path, {BLOCK: "control"}, blind(), act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        planner: Any = SimpleNamespace(_values=r.host.values, _executor=r.executor)
        setting, control = r.executor.setting(BLOCK), await r.executor._control()
        assert setting is not None
        await _changed(r, BLOCK)
        sure = Planner._setting_state(planner, "dev", BLOCK, setting, control)
        assert (sure.active, sure.maybe_gone) == (True, False)
        await r.executor.set_mode(BLOCK, "off", who="anna")
        await r.executor.set_mode(BLOCK, "control", who="anna")
        await undone(r)
        unsure = Planner._setting_state(planner, "dev", BLOCK, setting, control)
        assert (unsure.active, unsure.maybe_gone) == (True, True)


# --- Released for someone else's change ---------------------------------------------------


async def reported(r: Rig, ref: str, found: int) -> None:
    """The gateway's report, that it found someone else's value and left it."""
    report = triggered("skipped", found).model_copy(update={"setting": ref.partition(":")[2]})
    r.executor._on_event("dev", report)
    await until(lambda: r.executor.claims[ref].drift is not None)


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("mode", ["off", "shadow", "control"])
async def test_a_change_after_someone_elses_is_restored_though_it_was_released(
    tmp_path: Path, mode: SettingMode, restarted: bool
) -> None:
    async with rig(
        tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0, min_hold_s=0
    ) as r:
        await _changed(r, OFFSET)
        comes = await delayed(r, OFFSET, value=5)
        await r.device.someone_writes("x.fake.offset", 0, tell=False)
        await reported(r, OFFSET, 0)
        await r.executor.set_mode(OFFSET, mode, who="anna")
        said = [r.executor.standing(OFFSET)]
        if restarted:
            async with next_run(r, act_timeout_s=ACT_S):
                pass
        comes.set()
        await until(lambda: r.device.registers["x.fake.offset"] == 5)
        said.append(r.executor.standing(OFFSET))
        if mode != "control":
            await until(lambda: r.device.registers["x.fake.offset"] == -4)
        await until(lambda: r.executor.claims[OFFSET].drift is None)
        assert said == ["unknown", "unknown"]
        if mode == "control" and not restarted:  # the planner's to decide on again
            await until(lambda: r.executor.claims[OFFSET].last == 5)
            assert r.executor.standing(OFFSET) == "changed"
            await r.executor.set_mode(OFFSET, "off", who="anna")
        await as_found(r, OFFSET)
        assert r.device.registers["x.fake.offset"] == -4


@pytest.mark.parametrize("mode", ["off", "control"])
async def test_a_change_that_never_comes_leaves_someone_elses(
    tmp_path: Path, mode: SettingMode
) -> None:
    """The control: released for good, nothing written over it, and theirs to keep once nothing
    can come over it. Until then nothing else has the register either."""
    async with rig(
        tmp_path, {OFFSET: "control", TWIN: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0
    ) as r:
        await _changed(r, OFFSET)
        await delayed(r, OFFSET, value=5)
        await r.device.someone_writes("x.fake.offset", 0, tell=False)
        await reported(r, OFFSET, 0)
        await r.executor.set_mode(OFFSET, mode, who="anna")
        await until(lambda: r.executor.reads(OFFSET) == 0)
        shown = r.executor.change(OFFSET) or ""
        assert await r.executor.accept_drift(OFFSET, shown, who="anna") == UNRESOLVED
        twin = await r.executor.act(TWIN, "set", {"value": 1}, who="planner")
        assert twin.outcome == "refused"
        assert (await r.executor.write("dev", POINT, 1, who="anna")).outcome == "refused"
        await r.executor.forget()
        assert OFFSET in r.executor.claims
        await until(lambda: r.executor.claims[OFFSET].outstanding == [])
        await until(lambda: r.executor.claims[OFFSET].mode == mode)
        assert r.executor.claims[OFFSET].drift == (
            "while Thermaestro was offline, it was changed to 0"
        )
        assert r.executor.standing(OFFSET) == "as_found"
        assert r.device.registers["x.fake.offset"] == 0
        assert values(r) == [2, 5]
        assert await r.executor.accept_drift(OFFSET, shown, who="anna") is None


@pytest.mark.parametrize("comes", [True, False])
@pytest.mark.parametrize("device", [SettingDevice, blind], ids=["read", "unreadable"])
async def test_a_block_activated_after_its_release_was_reported_is_released(
    tmp_path: Path, device: Any, comes: bool
) -> None:
    async with rig(
        tmp_path, {BLOCK: "control"}, device(), act_timeout_s=ACT_S, watchdog_s=60.0
    ) as r:
        late = await delayed(r, BLOCK, "activate")
        await reported(r, BLOCK, 44)
        await r.executor.set_mode(BLOCK, "off", who="anna")
        if comes:
            late.set()
            await until(lambda: r.device.active == {"hp1/block"})
        await until(lambda: r.executor.claims[BLOCK].outstanding == [])
        if comes or device is blind:  # nothing to read it by: taken as having come
            await as_found(r, BLOCK)
            assert ops(r) == ["activate", "release"]
        else:
            assert r.executor.claims[BLOCK].drift is not None
            assert ops(r) == ["activate"]
        assert r.device.active == set()


async def test_what_came_late_is_waited_for_while_its_plugin_cant_read_it(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.5, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        comes = await delayed(r, OFFSET, value=5)
        await reported(r, OFFSET, 0)
        r.device.stale["x.fake.offset"] = 0  # only a reading from before
        await r.executor.set_mode(OFFSET, "off", who="anna")
        comes.set()
        await asyncio.sleep(1.2)
        assert r.executor.standing(OFFSET) == "unknown"
        assert values(r) == [2, 5]
        r.device.stale.clear()
        r.clock[0] += 10  # past the wait before the next look
        await as_found(r, OFFSET)
        assert r.device.registers["x.fake.offset"] == -4


async def test_on_another_device_nothing_that_came_late_is_restored(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.5, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        comes = await delayed(r, OFFSET, value=5)
        await reported(r, OFFSET, 0)
        r.executor.claims[OFFSET].unit = {"serial": "Z9"}
        comes.set()
        await until(lambda: r.executor.claims[OFFSET].outstanding == [])
        await r.executor.set_mode(OFFSET, "off", who="anna")
        await asyncio.sleep(0.3)
        assert values(r) == [2, 5]
        assert r.executor.claims[OFFSET].drift == (
            "while Thermaestro was offline, it was changed to 0"
        )
