"""What the device holds and what may still reach it are two things: a request given up on while
its plugin has it stays outstanding, whatever is read, sent or restored meanwhile and across a
restart, until it can't come any more. The plugin here carries a delayed request out by itself,
at its own time."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
import settingfake
from settingfake import SettingDevice
from test_core_executor import BLOCK, OFFSET, Rig, _changed, rig, until
from test_core_executor_late import next_run
from test_core_executor_owed import LEFT, cancelled, put_mode

from thermaestro.cap.model import Ack, Promises
from thermaestro.core.executor import UNRESOLVED, Delivery
from thermaestro.store import SettingMode

ACT_S = 4.0
"""How long a plugin has for a request here: a late one is carried out within it."""


async def delayed(r: Rig, ref: str, op: str = "set", **params: Any) -> asyncio.Event:
    """A request given up on once its plugin has it, which carries it out when the event
    returned is set, or never."""
    sent = len(r.device.acts)
    r.device.late = comes = asyncio.Event()
    acting = asyncio.create_task(
        r.executor.act(ref, op, params, who="planner", protecting=True)  # type: ignore[arg-type]
    )
    await until(lambda: len(r.device.acts) > sent)
    await asyncio.sleep(0.05)
    r.device.late = None
    await cancelled(acting)
    return comes


def values(r: Rig) -> list[Any]:
    return [a.params["value"] for a in r.device.acts if a.op == "set"]


def ops(r: Rig) -> list[str]:
    return [a.op for a in r.device.acts]


def owed(r: Rig, ref: str) -> bool:
    return r.executor.claims[ref].changed


async def as_found(r: Rig, ref: str) -> None:
    """Restored for good: nothing owed, said so once that is stored, and still so once
    anything late has come."""
    await until(lambda: not owed(r, ref), 12)
    await until(lambda: r.executor.standing(ref) == "as_found")
    await asyncio.sleep(0.2)
    assert not owed(r, ref)
    assert r.executor.standing(ref) == "as_found"
    assert r.executor.claims[ref].drift is None
    await until(lambda: r.executor.readiness()["unrestored"] == 0)


# --- The same value from someone else -----------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("mode", LEFT)
@pytest.mark.parametrize("told", [True, False], ids=["seen", "read"])
async def test_someone_elses_same_value_doesnt_say_a_change_came(
    tmp_path: Path, told: bool, mode: SettingMode, restarted: bool
) -> None:
    """Someone sets the very value a change given up on asked for, and it is restored. The
    change itself comes after that, and is restored too."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0) as r:
        comes = await delayed(r, OFFSET, value=2)
        await r.device.someone_writes("x.fake.offset", 2, tell=told)
        await until(lambda: r.executor.reads(OFFSET) == 2)
        if restarted:
            await put_mode(r, OFFSET, mode)
            async with next_run(r, act_timeout_s=ACT_S):
                pass
        else:
            await r.executor.set_mode(OFFSET, mode, who="anna")
        await until(lambda: r.device.registers["x.fake.offset"] == -4)  # at once
        assert owed(r, OFFSET)  # and it may still come
        assert r.executor.standing(OFFSET) != "as_found"
        comes.set()
        await as_found(r, OFFSET)
        assert values(r) == [2, -4, -4]
        assert r.device.registers["x.fake.offset"] == -4
        await until(lambda: r.executor.claims[OFFSET].mode == mode)


async def test_a_restart_after_the_restore_still_knows_what_may_come(tmp_path: Path) -> None:
    """Restored, and the change still on its way as Thermaestro restarts."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0) as r:
        comes = await delayed(r, OFFSET, value=2)
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert values(r) == [2]  # it is as found: nothing to write
        async with next_run(r, act_timeout_s=ACT_S):
            await asyncio.sleep(0.2)
            assert owed(r, OFFSET)
            comes.set()
            await as_found(r, OFFSET)
            assert r.device.registers["x.fake.offset"] == -4


async def test_someone_elses_value_after_a_restore_stands(tmp_path: Path) -> None:
    """A change that never comes, restored meanwhile: what someone sets then isn't written
    over, now or once the change no longer can come."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        await delayed(r, OFFSET, value=2)
        r.device.registers["x.fake.offset"] = 2  # someone else's, taken for the change
        await until(lambda: r.executor.claims[OFFSET].last == 2)
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert r.device.registers["x.fake.offset"] == -4
        await r.device.someone_writes("x.fake.offset", 5, tell=True)
        await as_found(r, OFFSET)
        assert r.device.registers["x.fake.offset"] == 5
        assert values(r) == [2, -4]


async def test_an_unknown_result_read_back_may_still_come(tmp_path: Path) -> None:
    """The plugin doesn't know, and the device reads the value sent: someone else's, maybe."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0) as r:
        r.device.registers["x.fake.offset"] = -4
        r.device.unknown_after_apply.add("hp1/offset")
        await _changed(r, OFFSET)
        r.device.unknown_after_apply.clear()
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert r.device.registers["x.fake.offset"] == -4
        assert owed(r, OFFSET)
        r.device.registers["x.fake.offset"] = 2  # it comes now
        await as_found(r, OFFSET)
        assert r.device.registers["x.fake.offset"] == -4


# --- A newer request while an older one may still come ------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("held", [True, False], ids=["read", "unreadable"])
@pytest.mark.parametrize("second", ["accepted", "refused", "cut short"])
async def test_a_second_activation_doesnt_hide_the_first(
    tmp_path: Path, second: str, held: bool, restarted: bool
) -> None:
    device = SettingDevice()
    if not held:
        device.settings = tuple(
            s.model_copy(update={"held": None}) if s.path == "hp1/block" else s
            for s in settingfake.SETTINGS
        )
    async with rig(tmp_path, {BLOCK: "control"}, device, act_timeout_s=ACT_S, watchdog_s=60.0) as r:
        comes = await delayed(r, BLOCK, "activate")
        if second == "cut short":
            await delayed(r, BLOCK, "activate")
        else:
            if second == "refused":
                device.refused.add("hp1/block")
            await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
            device.refused.clear()
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert device.active == set()
        assert owed(r, BLOCK)
        assert r.executor.standing(BLOCK) != "as_found"
        if restarted:
            async with next_run(r, act_timeout_s=ACT_S):
                pass
        comes.set()  # the first one, late
        await until(lambda: device.active == {"hp1/block"})
        await as_found(r, BLOCK)
        assert device.active == set()
        assert device.registers["x.fake.start"] == 45
        await until(lambda: r.executor.claims[BLOCK].mode == "off")


async def test_an_older_change_over_a_newer_one_is_still_thermaestros(tmp_path: Path) -> None:
    """5 is given up on, 2 is set and read back, and then the 5 comes: not someone else's."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=60.0) as r:
        comes = await delayed(r, OFFSET, value=5)
        await r.device.someone_writes("x.fake.offset", 5, tell=False)
        await until(lambda: r.executor.claims[OFFSET].last == 5)
        newer = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner", protecting=True)
        assert newer.outcome == "verified"
        assert r.executor.standing(OFFSET) == "unknown"
        comes.set()
        await until(lambda: r.executor.claims[OFFSET].last == 5)
        assert r.executor.claims[OFFSET].drift is None
        await r.executor.set_mode(OFFSET, "off", who="anna")
        await as_found(r, OFFSET)
        assert r.device.registers["x.fake.offset"] == -4


async def test_a_late_restore_over_a_newer_change_isnt_someone_elses(tmp_path: Path) -> None:
    """Back in Active, and changed again, before a restore given up on comes."""
    async with rig(
        tmp_path, {OFFSET: "control"}, act_timeout_s=ACT_S, watchdog_s=1e6, min_hold_s=0
    ) as r:
        await _changed(r, OFFSET)
        r.device.late = comes = asyncio.Event()
        leaving = asyncio.create_task(r.executor.set_mode(OFFSET, "off", who="anna"))
        await until(lambda: len(r.device.acts) == 2)
        await asyncio.sleep(0.05)
        r.device.late = None
        await cancelled(leaving)
        await r.executor.set_mode(OFFSET, "control", who="anna")
        await r.device.someone_writes("x.fake.offset", -4, tell=False)
        await until(lambda: r.executor.claims[OFFSET].last is None)
        await r.executor.act(OFFSET, "set", {"value": 3}, who="planner", protecting=True)
        assert r.device.registers["x.fake.offset"] == 3
        comes.set()
        await until(lambda: r.device.registers["x.fake.offset"] == -4)
        await asyncio.sleep(0.3)
        assert r.executor.claims[OFFSET].drift is None


async def test_a_late_release_of_a_block_activated_since_is_seen(tmp_path: Path) -> None:
    async with rig(
        tmp_path, {BLOCK: "control"}, act_timeout_s=ACT_S, watchdog_s=1e6, min_hold_s=0
    ) as r:
        await _changed(r, BLOCK)
        comes = await delayed(r, BLOCK, "release")
        r.device._apply(settingfake.SETTINGS[5], r.device.acts[-1])  # gone, by someone else
        await r.executor.confirm_blocks()
        assert not r.executor.claims[BLOCK].active
        await r.executor.act(BLOCK, "activate", who="planner", protecting=True)
        assert r.executor.claims[BLOCK].active
        comes.set()
        await until(lambda: r.device.active == set())
        await until(lambda: not r.executor.claims[BLOCK].active)  # with no round asking
        assert r.executor.standing(BLOCK) == "as_found"


async def test_a_change_that_may_still_come_isnt_let_come_over_a_persons(tmp_path: Path) -> None:
    """A restore given up on, the setting Off: a person's own write waits until it can't come
    any more, as it would be written over."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        r.device.unknown_after_apply.add("hp1/offset")
        await r.executor.set_mode(OFFSET, "off", who="anna")
        r.device.unknown_after_apply.clear()
        assert r.executor.claims[OFFSET].mode == "off"
        early = await r.executor.write("dev", "hp1/x.fake.offset", 5, who="anna")
        assert early.outcome == "refused"
        await asyncio.sleep(1.1)
        assert (await r.executor.write("dev", "hp1/x.fake.offset", 5, who="anna")).outcome == (
            "verified"
        )


# --- Nothing waits without need -----------------------------------------------------------


@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
async def test_an_answered_change_is_restored_with_nothing_to_wait_for(
    tmp_path: Path, ref: str
) -> None:
    async with rig(tmp_path, {ref: "control"}, act_timeout_s=60.0, watchdog_s=60.0) as r:
        await _changed(r, ref)
        assert r.executor.claims[ref].outstanding == []
        await r.executor.set_mode(ref, "off", who="anna")
        assert not owed(r, ref)
        assert r.executor.claims[ref].mode == "off"
        assert r.executor.readiness()["unrestored"] == 0
        assert len(r.device.acts) == 2


async def test_a_refused_activation_leaves_nothing_to_wait_for(tmp_path: Path) -> None:
    async with rig(tmp_path, {BLOCK: "control"}, act_timeout_s=60.0, watchdog_s=60.0) as r:
        r.device.refused.add("hp1/block")
        refused = await r.executor.act(BLOCK, "activate", who="planner")
        assert refused.outcome == "device_refused"
        assert not owed(r, BLOCK)
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert ops(r) == ["activate"]


# --- Keeping a change that can't be read --------------------------------------------------


async def released(r: Rig) -> str:
    """Someone sets 0 over Thermaestro's 2; the change as it is shown."""
    await _changed(r, OFFSET)
    await asyncio.sleep(0.1)
    await r.device.someone_writes("x.fake.offset", 0, tell=False)
    await until(lambda: r.executor.claims[OFFSET].drift is not None)
    await until(lambda: r.executor.reads(OFFSET) == 0)
    return r.executor.change(OFFSET) or ""


@pytest.mark.parametrize("moved", [True, False])
async def test_a_change_shown_over_a_route_that_cant_tell_isnt_kept(
    tmp_path: Path, moved: bool
) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device, watchdog_s=1e6) as r:
        await released(r)
        await r.executor.stop()
    device.transport = Promises(fate="best_effort", ack=Ack(means="none"))
    async with rig(tmp_path, {OFFSET: "control"}, device, watchdog_s=1e6) as r:
        await until(lambda: r.executor.reads(OFFSET) == 0)
        shown = r.executor.change(OFFSET) or ""
        device.quiet = True
        await asyncio.sleep(0.1)
        if moved:
            device.registers["x.fake.offset"] = 7
        refused = await r.executor.accept_drift(OFFSET, shown, who="anna")
        assert refused == "it can't be read now, so what would be kept isn't known"
        assert r.executor.claims[OFFSET].drift is not None


async def test_a_change_of_a_setting_with_nothing_to_read_isnt_kept(tmp_path: Path) -> None:
    device = SettingDevice()
    async with rig(tmp_path, {BLOCK: "control"}, device, watchdog_s=1e6) as r:
        await _changed(r, BLOCK)
        await r.device.someone_writes("x.fake.start", 44, tell=True)
        await until(lambda: r.executor.claims[BLOCK].drift is not None)
        found = r.host.instances["dev"]
        assert found.described is not None
        found.described = found.described.model_copy(
            update={
                "settings": tuple(
                    s.model_copy(update={"held": None}) for s in found.described.settings
                )
            }
        )
        shown = r.executor.change(BLOCK) or ""
        refused = await r.executor.accept_drift(BLOCK, shown, who="anna")
        assert refused == "it can't be read now, so what would be kept isn't known"


async def test_a_change_isnt_kept_while_one_may_still_come_over_it(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=1e6) as r:
        shown = await released(r)
        claim = r.executor.claims[OFFSET]
        claim.outstanding = [Delivery("set", {"value": 2}, r.executor._clock() + 1.0)]
        assert await r.executor.accept_drift(OFFSET, shown, who="anna") == UNRESOLVED
        await r.executor.forget([OFFSET])
        assert r.executor.claims[OFFSET] is claim
        await until(lambda: claim.outstanding == [])
        assert await r.executor.accept_drift(OFFSET, shown, who="anna") is None


# --- Someone else's change stands ---------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("mode", LEFT)
async def test_someone_elses_other_value_is_never_written_over(
    tmp_path: Path, mode: SettingMode, restarted: bool
) -> None:
    """The change never comes: released once it can't, with nothing sent after it."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        await delayed(r, OFFSET, value=2)
        await r.device.someone_writes("x.fake.offset", 5, tell=False)
        if restarted:
            await put_mode(r, OFFSET, mode)
            async with next_run(r, act_timeout_s=1.0):
                pass
        else:
            await r.executor.set_mode(OFFSET, mode, who="anna")
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert r.device.registers["x.fake.offset"] == 5
        assert values(r) == [2]
