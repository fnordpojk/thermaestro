"""The executor after a restart, and restoring when it doesn't go as it should: what a
read after the restart says, a change in flight on a setting that can't be read, a block
whose move fails, a baseline the fail-safe timeout can't be sent, the watchdog's event."""

import asyncio
import contextlib
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path

import pytest
from settingfake import SettingDevice
from test_core_executor import BLOCK, OFFSET, Rig, covered, rig, until

from thermaestro.cap.messages import Op, Values
from thermaestro.core.events import Events


def fresh_reads(r: Rig) -> None:
    """A reading asked for is taken now, whatever the device pushes: with its pushes an
    hour old, what a restart finds is what a read says."""
    link = r.host.instances["dev"].link
    assert link is not None
    read = link.read

    async def fresh(
        points: Collection[str], *, after: datetime | None = None, timeout: float = 5.0
    ) -> Values:
        answer = await read(points, after=after, timeout=timeout)
        now = datetime.now(UTC)
        values = tuple(e.model_copy(update={"t_observed": now}) for e in answer.values)
        return answer.model_copy(update={"values": values})

    link.read = fresh  # type: ignore[method-assign]


async def left_set_to_2(tmp_path: Path, device: SettingDevice) -> None:
    """The offset set to 2, and the process gone without restoring it."""
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        assert (await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")).outcome == (
            "verified"
        )
        await r.executor.stop()


async def test_a_setting_restored_by_hand_while_down_is_found_as_found(tmp_path: Path) -> None:
    """Someone set it back to what it was found at while Thermaestro was down: a read after
    the restart says so, and nothing is written, nor released."""
    device = SettingDevice()
    await left_set_to_2(tmp_path, device)
    device.registers["x.fake.offset"] = -4
    device.stale["x.fake.offset"] = -4
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        fresh_reads(r)
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert r.executor.claims[OFFSET].drift is None
    assert [a.params for a in device.acts] == [{"value": 2}]


async def test_a_setting_changed_while_down_is_released_not_written_over(tmp_path: Path) -> None:
    device = SettingDevice()
    await left_set_to_2(tmp_path, device)
    device.registers["x.fake.offset"] = 0
    device.stale["x.fake.offset"] = 0
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        fresh_reads(r)
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert r.executor.claims[OFFSET].drift == "after a restart it reads 0, not 2"
        await asyncio.sleep(0.3)
    assert device.registers["x.fake.offset"] == 0
    assert [a.params for a in device.acts] == [{"value": 2}]


async def test_a_device_replaced_while_down_isnt_written_after_a_restart(tmp_path: Path) -> None:
    device = SettingDevice()
    await left_set_to_2(tmp_path, device)
    device.identity = device.identity.model_copy(update={"serial": "B2"})
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert r.executor.claims[OFFSET].drift == (
            "the device isn't the one Thermaestro took control of it on: serial A1 is now B2"
        )
        await asyncio.sleep(0.3)
    assert device.registers["x.fake.offset"] == 2
    assert [a.op for a in device.acts] == ["set"]


@pytest.mark.parametrize(("op", "how"), [("activate", "unanswered"), ("release", "stalled")])
async def test_a_holds_change_in_flight_at_a_crash_is_released_after_a_restart(
    tmp_path: Path, op: Op, how: str
) -> None:
    """A block can't be read back: a change of it in flight is taken as made, an activation as
    activated and a release as not yet done, so the restart releases it either way."""
    device = SettingDevice()
    async with rig(tmp_path, {BLOCK: "control"}, device) as r:
        if op == "release":
            await r.executor.act(BLOCK, "activate", who="planner")
        getattr(device, how).add("hp1/block")
        acting = asyncio.create_task(r.executor.act(BLOCK, op, who="planner"))
        await until(lambda: bool(device.acts) and device.acts[-1].op == op)
        acting.cancel()  # the process stops here
        with contextlib.suppress(asyncio.CancelledError):
            await acting
        await r.executor.stop()
    getattr(device, how).clear()
    assert device.active == {"hp1/block"}
    async with rig(tmp_path, {BLOCK: "control"}, device, act_timeout_s=1.0) as r:
        await until(lambda: not r.executor.claims[BLOCK].changed)
        assert device.active == set()
    assert device.acts[-1].op == "release"


async def test_a_hold_that_cant_be_released_to_move_stays_where_it_is(tmp_path: Path) -> None:
    """What the block acts on moved, and its release is refused: it isn't activated again,
    so nothing is activated twice, and it stays active, to be restored."""
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        await r.executor.act(BLOCK, "activate", who="planner")
        r.device.refused.add("hp1/block")
        await r.device.redescribe("hp1/block")
        await until(lambda: len(r.device.acts) == 2)
        await asyncio.sleep(0.2)
        assert [a.op for a in r.device.acts] == ["activate", "release"]
        assert r.executor.claims[BLOCK].active


async def test_a_baseline_the_failsafe_cant_be_notified_of_isnt_taken(tmp_path: Path) -> None:
    """No answer from its plugin in time, or its plugin down: the baseline stays as it was,
    so the fail-safe timeout and the executor restored the same."""
    async with rig(tmp_path, {OFFSET: "control"}, covered(), act_timeout_s=0.3) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.device.unanswered.add("hp1/offset")
        untold = "the fail-safe timeout in its route couldn't be notified"
        assert await r.executor.set_baseline(OFFSET, 1, who="anna") == (
            f"{untold}: the plugin didn't say what became of it"
        )
        r.device.unanswered.clear()
        await r.host.stop()
        assert await r.executor.set_baseline(OFFSET, 1, who="anna") == (
            f"{untold}: its plugin isn't running"
        )
        assert r.executor.claims[OFFSET].baseline == -4


async def test_a_watchdog_restore_is_raised_as_an_event(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        events = r.executor.events = Events(r.db)
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        r.executor.heartbeat()
        async with asyncio.timeout(5):
            while not await events.since(0, "restore.watchdog"):
                await asyncio.sleep(0.02)
        [reported] = await events.since(0, "restore.watchdog")
        assert reported.cleared is not None  # over as it happens
        assert r.device.registers["x.fake.offset"] == -4
