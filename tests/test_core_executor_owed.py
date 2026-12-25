"""What is owed to the device stays owed: a setting taken out of Active is restored though
whoever asked is gone, a request under way or a restart comes in between; and a change cut
short stays unknown until a reading that can say."""

import asyncio
import contextlib
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import settingfake
from settingfake import SettingDevice
from test_core_executor import (
    BLOCK,
    OFFSET,
    Rig,
    _as_found,
    _changed,
    audited,
    beating,
    covered,
    left_under_the_failsafe,
    rig,
    until,
)

from thermaestro.core import Executor
from thermaestro.core.executor import TAKEN, Claim, left_changed
from thermaestro.store import Control, SettingMode, Transaction

HEATING = "dev:hp1/cs1/heating.offset"
LEASED = "dev:hp1/leased"
LEFT: list[SettingMode] = ["off", "shadow"]
MODES_S = 0.8
"""Longer than between two looks at the stored modes, at the rig's pace."""


@pytest.fixture(autouse=True)
def heating(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake device with a heating offset, as well as its other settings."""
    offset = settingfake.SETTINGS[0].model_copy(update={"path": "hp1/cs1/heating.offset"})
    monkeypatch.setattr(settingfake, "SETTINGS", (*settingfake.SETTINGS, offset))


async def stored(r: Rig, ref: str) -> str:
    return (await r.db.get(Control) or Control()).settings.get(ref, "off")


async def stores(r: Rig, ref: str, mode: str) -> None:
    async with asyncio.timeout(5):
        while await stored(r, ref) != mode:
            await asyncio.sleep(0.01)


async def put_mode(r: Rig, ref: str, mode: SettingMode) -> None:
    """Control says so, and nothing else was done: as after a change of mode cut short."""

    def change(control: Control) -> Control:
        return control.model_copy(update={"settings": {**control.settings, ref: mode}})

    await r.db.update(Control, change, Control())


async def cancelled(task: "asyncio.Task[Any]") -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def cut_after_the_commit(
    r: Rig, monkeypatch: pytest.MonkeyPatch, ref: str, mode: SettingMode
) -> None:
    """Whoever changes the mode is gone while waiting on the audit log, Control stored."""
    audit = r.executor._audit
    record = audit.record
    waiting = asyncio.Event()

    async def hangs(who: str, what: str, **details: Any) -> None:
        if what == "setting.mode":
            waiting.set()
            await asyncio.Event().wait()
        await record(who, what, **details)

    monkeypatch.setattr(audit, "record", hangs)
    asked = asyncio.create_task(r.executor.set_mode(ref, mode, who="anna"))
    await waiting.wait()
    await cancelled(asked)
    monkeypatch.setattr(audit, "record", record)


async def cut_during_the_commit(
    r: Rig, monkeypatch: pytest.MonkeyPatch, ref: str, mode: SettingMode
) -> None:
    """Whoever changes the mode is gone while the database's thread stores Control."""
    put = Transaction.put
    storing, go_on = threading.Event(), threading.Event()

    def slow(self: Transaction, config: Any, id: str = "") -> None:
        if isinstance(config, Control):
            storing.set()
            go_on.wait(5)
        put(self, config, id)

    monkeypatch.setattr(Transaction, "put", slow)
    asked = asyncio.create_task(r.executor.set_mode(ref, mode, who="anna"))
    await until(storing.is_set)
    await cancelled(asked)
    go_on.set()
    monkeypatch.setattr(Transaction, "put", put)


# --- Whoever asked is gone ----------------------------------------------------------------


@pytest.mark.parametrize("cut", [cut_after_the_commit, cut_during_the_commit])
@pytest.mark.parametrize("mode", LEFT)
@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
async def test_taken_out_of_active_its_restore_doesnt_hang_on_who_asked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: Callable[..., Awaitable[None]],
    mode: SettingMode,
    ref: str,
) -> None:
    """Off or Shadow is stored, and the request that asked is cancelled before the restore:
    the setting is restored without another request or a restart, the planner sending its
    heartbeat and confirming its blocks meanwhile. Back in Active, it is used as before."""
    async with rig(tmp_path, {ref: "control"}, watchdog_s=60.0, min_hold_s=0) as r:
        await _changed(r, ref)
        await cut(r, monkeypatch, ref, mode)
        async with asyncio.timeout(5):
            while r.executor.claims[ref].changed or r.executor.claims[ref].mode != mode:
                r.executor.manages({BLOCK})
                r.executor.heartbeat()
                await r.executor.confirm_blocks()
                await asyncio.sleep(0.05)
        assert await stored(r, ref) == mode
        assert _as_found(r, ref)
        sent = len(r.device.acts)
        await asyncio.sleep(0.3)
        assert len(r.device.acts) == sent == 2  # the change, and its restore, once
        await r.executor.set_mode(ref, "control", who="anna")
        await _changed(r, ref)
        await asyncio.sleep(0.3)
        await asyncio.sleep(MODES_S)
        assert not _as_found(r, ref)  # nothing left over restores it now
        assert r.executor.claims[ref].changed


@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
@pytest.mark.parametrize("taken", [True, False])
async def test_a_restore_under_way_isnt_made_twice(tmp_path: Path, ref: str, taken: bool) -> None:
    """The device is slow to answer the restore a change of mode asked for, and the write path
    looks meanwhile: it is sent once. Refused, it is tried again when that is due, not at once."""
    async with rig(tmp_path, {ref: "control"}, watchdog_s=60.0) as r:
        await _changed(r, ref)
        r.device.delay_s = MODES_S
        if not taken:
            r.device.refused.add(ref.partition(":")[2])
        await r.executor.set_mode(ref, "off", who="anna")
        r.device.delay_s = 0.0
        await asyncio.sleep(MODES_S)
        assert len(r.device.acts) == 2  # the change, and its restore
        assert len([e for e in audited(r) if e["what"] == "setting.restore"]) == 1
        assert r.executor.claims[ref].changed is not taken


async def test_restored_by_another_just_before_its_turn_nothing_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two decided on the same restore, and the other's is done as this one's turn comes."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        restoring = Executor._restore
        results: list[Any] = []

        async def twice(self: Executor, why: str, *args: Any, **kw: Any) -> Any:
            lock = self._lock(OFFSET)
            await lock.acquire()  # the other has its turn first
            mine = asyncio.create_task(restoring(self, why, *args, **kw))
            await asyncio.sleep(0.1)  # this one has seen it owed, and waits
            claim = self.claims[OFFSET]
            await self._act(OFFSET, "set", {"value": -4}, "core", why, restoring=True)
            assert not claim.changed
            lock.release()
            results.append(await mine)
            return results[-1]

        monkeypatch.setattr(Executor, "_restore", twice)
        await r.executor.set_mode(OFFSET, "off", who="anna")
        assert results == [{}]
        assert not any(e["what"] == "setting.restore" for e in audited(r))
        assert _as_found(r, OFFSET)


async def test_back_in_active_before_its_restore_a_setting_stays(tmp_path: Path) -> None:
    """Taken out of Active and put back while the setting is busy: what is stored when the
    restore's turn comes counts, and that is Active."""
    async with rig(tmp_path, {BLOCK: "control"}, watchdog_s=60.0) as r:
        await _changed(r, BLOCK)
        async with r.executor._lock(BLOCK):
            await put_mode(r, BLOCK, "off")
            await asyncio.sleep(MODES_S)
            await put_mode(r, BLOCK, "control")
        await asyncio.sleep(MODES_S)
        assert [a.op for a in r.device.acts] == ["activate"]
        assert (r.executor.claims[BLOCK].active, r.executor.claims[BLOCK].mode) == (True, "control")


async def test_back_in_active_just_before_its_restore_a_setting_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off when its restore was decided, Active again by the time it would be sent."""
    async with rig(tmp_path, {BLOCK: "control"}, watchdog_s=60.0) as r:
        await _changed(r, BLOCK)
        restoring = Executor._restore
        decided: list[str] = []

        async def after_a_change(self: Executor, why: str, *args: Any, **kw: Any) -> Any:
            decided.append(why)
            await put_mode(r, BLOCK, "control")
            return await restoring(self, why, *args, **kw)

        monkeypatch.setattr(Executor, "_restore", after_a_change)
        await r.executor.set_mode(BLOCK, "off", who="anna")
        assert len(decided) == 1
        assert [a.op for a in r.device.acts] == ["activate"]
        assert (r.executor.claims[BLOCK].active, r.executor.claims[BLOCK].mode) == (True, "control")


@pytest.mark.parametrize("mode", LEFT)
async def test_a_heating_offset_whoever_asked_is_gone_walks_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: SettingMode
) -> None:
    """In steps a quarter hour apart, as any restore of it while Thermaestro runs."""
    async with rig(tmp_path, {HEATING: "control"}, covered(), watchdog_s=60.0) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        await cut_after_the_commit(r, monkeypatch, HEATING, mode)
        await until(lambda: HEATING in r.executor._walking)
        for value in (3, 0, -3, -4):
            r.clock[0] += 900
            await until(lambda value=value: r.device.registers["x.fake.offset"] == value)  # type: ignore[misc]
        await until(lambda: r.executor.claims[HEATING].mode == mode)
        assert [a.params["value"] for a in r.device.acts] == [6, 3, 0, -3, -4]


async def test_someone_elses_change_before_the_restore_stands(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        async with r.executor._lock(OFFSET):
            await put_mode(r, OFFSET, "off")
            await r.device.someone_writes("x.fake.offset", 5, tell=True)
            await until(lambda: r.executor.claims[OFFSET].drift is not None)
        await until(lambda: r.executor.claims[OFFSET].mode == "off")
        assert r.device.registers["x.fake.offset"] == 5
        assert [a.params["value"] for a in r.device.acts] == [2]


async def test_another_device_by_then_isnt_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        r.executor.claims[OFFSET].unit = {"serial": "Z9"}
        await cut_after_the_commit(r, monkeypatch, OFFSET, "off")
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        assert "serial Z9 is now A1" in str(r.executor.claims[OFFSET].drift)
        assert [a.params["value"] for a in r.device.acts] == [2]


async def test_the_watchdog_tries_again_when_its_restore_fails_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The planner stopped, and the database fails as the watchdog reads Control: what it
    owes isn't forgotten with that try."""
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await _changed(r, OFFSET)
        restore = Executor.restore
        tries: list[str] = []

        async def fails_once(self: Executor, why: str, *args: Any, **kw: Any) -> Any:
            tries.append(why)
            if len(tries) == 1:
                raise sqlite3.OperationalError("disk I/O error")
            return await restore(self, why, *args, **kw)

        monkeypatch.setattr(Executor, "restore", fails_once)
        r.executor.heartbeat()
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert r.device.registers["x.fake.offset"] == -4
        await asyncio.sleep(0.5)
        assert len(tries) == 2  # restored: not again


# --- A request under way ------------------------------------------------------------------


@pytest.mark.parametrize("ref", [OFFSET, BLOCK])
@pytest.mark.parametrize("mode", LEFT)
@pytest.mark.parametrize("at", ["before it is counted", "as it is sent"])
async def test_a_request_under_way_doesnt_outlive_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, mode: SettingMode, at: str
) -> None:
    """The planner's request has read that the setting is Active when it is switched Off or
    to Shadow: not sent yet, it isn't sent; already on its way, it is undone."""
    async with rig(tmp_path, {ref: "control"}, watchdog_s=60.0) as r:
        reached, go_on = asyncio.Event(), asyncio.Event()
        claiming, saving = r.executor._claim, r.executor._save

        async def claims(*args: Any) -> Any:
            found = await claiming(*args)
            if at == "before it is counted":
                reached.set()
                await go_on.wait()
            return found

        async def saves(claim: Claim) -> None:
            if at == "as it is sent" and claim.pending is not None and not reached.is_set():
                reached.set()
                await go_on.wait()
            await saving(claim)

        monkeypatch.setattr(r.executor, "_claim", claims)
        monkeypatch.setattr(r.executor, "_save", saves)
        acting = asyncio.create_task(_changed(r, ref))
        await reached.wait()
        switching = asyncio.create_task(r.executor.set_mode(ref, mode, who="anna"))
        await stores(r, ref, mode)
        await asyncio.sleep(0.1)  # all a change of mode could do meanwhile
        go_on.set()
        with contextlib.suppress(AssertionError):  # refused, where not sent yet
            await acting
        await switching
        assert _as_found(r, ref)
        assert (r.executor.claims[ref].changed, r.executor.claims[ref].mode) == (False, mode)
        assert len(r.device.acts) == (0 if at == "before it is counted" else 2)


async def test_two_changes_of_mode_at_once_end_in_the_one_stored_last(tmp_path: Path) -> None:
    async with rig(tmp_path, {BLOCK: "control"}, watchdog_s=60.0, min_hold_s=0) as r:
        await _changed(r, BLOCK)
        async with r.executor._lock(BLOCK):
            first = asyncio.create_task(r.executor.set_mode(BLOCK, "off", who="anna"))
            await stores(r, BLOCK, "off")
            second = asyncio.create_task(r.executor.set_mode(BLOCK, "control", who="ben"))
            await stores(r, BLOCK, "control")
        await asyncio.gather(first, second)
        assert r.executor.claims[BLOCK].mode == "control"
        assert r.executor.claims[BLOCK].active
        assert [a.op for a in r.device.acts] == ["activate"]


# --- A change cut short -------------------------------------------------------------------


async def test_a_change_cut_short_isnt_settled_by_a_reading_from_before_it(tmp_path: Path) -> None:
    """The plugin still has the change when the planner's request is cancelled, and the
    device takes it a little later. A reading between the two shows the value from before,
    and doesn't say it never came: it is still owed, and restored."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=1.0, watchdog_s=60.0) as r:
        r.device.delay_s = 0.5
        acting = asyncio.create_task(_changed(r, OFFSET))
        await until(lambda: bool(r.device.acts))
        await cancelled(acting)
        r.device.delay_s = 0.0
        assert r.device.registers["x.fake.offset"] == -4  # not there yet
        await r.executor.restore("no prices", [OFFSET])
        assert r.executor.claims[OFFSET].changed
        await until(lambda: r.device.registers["x.fake.offset"] == 2)
        await asyncio.sleep(1.0)
        r.clock[0] += 11  # the retry is due
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert r.device.registers["x.fake.offset"] == -4
        assert r.executor.claims[OFFSET].drift is None


async def test_a_change_cut_short_but_taken_is_restored_at_once(tmp_path: Path) -> None:
    """As Thermaestro stops: the planner's request is cancelled, the device has the change, and
    a reading says so. The restore doesn't wait for the time the plugin might have needed."""
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=30.0, watchdog_s=60.0) as r:
        r.device.unanswered.add("hp1/offset")
        r.device.quiet = True
        acting = asyncio.create_task(_changed(r, OFFSET))
        await until(lambda: r.device.registers["x.fake.offset"] == 2)
        await cancelled(acting)
        r.device.unanswered.clear()
        results = await r.executor.stopping("Thermaestro is stopping")
        assert results[OFFSET].outcome == "verified"
        assert r.device.registers["x.fake.offset"] == -4


async def test_a_change_cut_short_and_taken_is_known_by_the_next_reading(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.3, watchdog_s=60.0) as r:
        r.device.unanswered.add("hp1/offset")
        acting = asyncio.create_task(_changed(r, OFFSET))
        await until(lambda: r.device.registers["x.fake.offset"] == 2)
        await cancelled(acting)
        claim = r.executor.claims[OFFSET]
        assert claim.pending is not None
        await until(lambda: claim.pending is None)
        assert (claim.last, claim.drift) == (2, None)


# --- A restart ----------------------------------------------------------------------------


@pytest.mark.parametrize("planner", ["answering", "silent"])
@pytest.mark.parametrize("mode", LEFT)
async def test_a_block_out_of_active_isnt_left_to_the_planner_after_a_restart(
    tmp_path: Path, mode: SettingMode, planner: str
) -> None:
    """Left active under the fail-safe timeout, and out of Active by the time Thermaestro is
    back: the planner may name the tank's block, but doesn't decide on it."""
    device = covered()
    await left_under_the_failsafe(tmp_path, device)
    async with rig(tmp_path, {BLOCK: mode}, device, watchdog_s=60.0) as r:
        beats = asyncio.create_task(beating(r, 4.0 if planner == "answering" else 0.0))
        try:
            await until(lambda: not r.executor.claims[BLOCK].changed)
        finally:
            beats.cancel()
        assert device.active == set()
        await until(lambda: r.executor.claims[BLOCK].mode == mode)


@pytest.mark.parametrize(("ref", "value"), [(BLOCK, None), (HEATING, 6)])
async def test_a_stop_doesnt_leave_what_is_out_of_active(
    tmp_path: Path, ref: str, value: int | None
) -> None:
    """Switched Off, and Thermaestro stopped before it was restored: the planner named it as
    its own at its last heartbeat, and it isn't left to the gateway."""
    async with rig(tmp_path, {ref: "control"}, covered(), watchdog_s=60.0) as r:
        if value is None:
            await _changed(r, ref)
        else:
            assert (
                await r.executor.act(ref, "set", {"value": value}, who="planner")
            ).outcome in TAKEN
        r.executor.manages({ref})
        for task in r.executor._loops.values():
            task.cancel()
        await put_mode(r, ref, "off")
        await r.executor.stopping("Thermaestro is stopping")
        assert not r.executor.claims[ref].changed
        assert not any(e["what"] == "setting.left" for e in audited(r))


async def test_someone_elses_change_while_down_stands_though_out_of_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out of Active, Thermaestro stopped before the restore, and the setting changed at the
    pump meanwhile. Until a reading of this run has said so, nothing is written, however long
    that takes."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await _changed(r, OFFSET)
        await r.executor.stop()
    device.registers["x.fake.offset"] = 5
    sent = len(device.acts)
    look = Executor._left_changed
    go_on = asyncio.Event()

    async def later(self: Executor, ref: str) -> None:
        await go_on.wait()
        await look(self, ref)

    restoring = Executor._restore
    asked: list[str] = []

    async def seen(self: Executor, why: str, *args: Any, **kw: Any) -> Any:
        asked.append(why)
        return await restoring(self, why, *args, **kw)

    monkeypatch.setattr(Executor, "_left_changed", later)
    monkeypatch.setattr(Executor, "_on_value", lambda *_: None)  # no value pushed yet
    monkeypatch.setattr(Executor, "_restore", seen)
    async with rig(tmp_path, {OFFSET: "off"}, device, watchdog_s=60.0) as r:
        await asyncio.sleep(MODES_S)
        assert asked == []
        go_on.set()
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        await asyncio.sleep(MODES_S)
        assert device.registers["x.fake.offset"] == 5
        assert len(device.acts) == sent


async def test_a_reconciliation_that_fails_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a restart, the first look at what was left changed fails: it is looked at
    again, not forgotten until the next restart."""
    device = SettingDevice()
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await _changed(r, OFFSET)
        await r.executor.stop()
    look = Executor._since_restart
    tries: list[str] = []

    async def fails_once(self: Executor, ref: str, *args: Any) -> bool | None:
        tries.append(ref)
        if len(tries) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return await look(self, ref, *args)

    monkeypatch.setattr(Executor, "_since_restart", fails_once)
    async with rig(tmp_path, {OFFSET: "control"}, device) as r:
        await until(lambda: not r.executor.claims[OFFSET].changed)
        assert device.registers["x.fake.offset"] == -4


async def test_a_step_in_flight_at_a_stop_counts_from_when_it_is_known(tmp_path: Path) -> None:
    """Thermaestro stopped as a heating offset's change was on its way, and the device took
    it: the next step back waits the shortest time between two changes from when that is
    known, not from the change before it."""
    device = covered()
    async with rig(tmp_path, {HEATING: "control"}, device) as r:
        await r.executor.act(HEATING, "set", {"value": 3}, who="planner")
        await r.executor.stop()
    with closing(sqlite3.connect(tmp_path / "t.db", autocommit=True)) as raw:
        raw.execute("UPDATE claims SET last_t = last_t - 3600")
        raw.execute(
            "INSERT INTO claim_inflight (setting, op, params) VALUES (?, 'set', ?)",
            (HEATING, '{"value": 6}'),
        )
    device.registers["x.fake.offset"] = 6
    async with rig(tmp_path, {HEATING: "control"}, device) as r:
        await until(lambda: HEATING in r.executor._walking or len(device.acts) > 1)
        await asyncio.sleep(0.2)
        assert device.registers["x.fake.offset"] == 6
        r.clock[0] += 900
        await until(lambda: device.registers["x.fake.offset"] == 3)


# --- A lease ------------------------------------------------------------------------------


async def test_a_lease_isnt_renewed_once_its_setting_is_restored(tmp_path: Path) -> None:
    """Due as the setting is being restored, the renewal waits its turn; by then there is
    nothing left to renew."""
    async with rig(tmp_path, {LEASED: "control"}, watchdog_s=60.0) as r:
        await r.executor.act(LEASED, "set", {"value": 40}, who="planner")
        async with r.executor._lock(LEASED):
            sent = len(r.device.acts)
            await asyncio.sleep(0.5)  # the renewal is due, and waits
            claim = r.executor.claims[LEASED]
            restored = await r.executor._act(
                LEASED, "set", {"value": claim.baseline or 0}, "core", None, restoring=True
            )
            assert restored.outcome == "verified"
        await asyncio.sleep(0.3)
        assert [a.op for a in r.device.acts[sent:]] == ["set"]


# --- Keeping a change ---------------------------------------------------------------------


async def test_keeping_a_change_never_drops_what_is_owed(tmp_path: Path) -> None:
    """Asked for a setting that isn't released, as from a page left open: what Thermaestro
    changed stays to be restored."""
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        refusal = await r.executor.accept_drift(OFFSET, "it reads 0, not 2 as set", who="anna")
        assert refusal == "it isn't released: there is no change to keep"
        assert r.executor.claims[OFFSET].changed
        assert await left_changed(r.db) == [OFFSET]
        await r.executor.restore("Thermaestro is stopping")
        assert _as_found(r, OFFSET)


async def test_only_the_change_that_was_shown_is_kept(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        await asyncio.sleep(0.1)
        await r.device.someone_writes("x.fake.offset", 0, tell=False)
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        refusal = await r.executor.accept_drift(OFFSET, "it reads 5, not 2 as set", who="anna")
        assert refusal is not None
        assert "it reads 0, not 2 as set" in refusal
        assert r.executor.claims[OFFSET].drift == "it reads 0, not 2 as set"


# --- How it stands ------------------------------------------------------------------------


async def test_a_walk_back_is_on_its_way_until_it_is_overdue(tmp_path: Path) -> None:
    async with rig(tmp_path, {HEATING: "control"}, covered(), watchdog_s=60.0) as r:
        await r.executor.act(HEATING, "set", {"value": 6}, who="planner")
        assert r.executor.standing(HEATING) == "changed"
        await until(lambda: r.executor.reads(HEATING) == 6)
        await r.executor.restore("no prices", [HEATING])
        ready = r.executor.readiness()
        assert (ready["unrestored"], ready["restoring"]) == (0, 1)
        assert r.executor.standing(HEATING) == "restoring"
        r.executor._loops["walks"].cancel()  # its next step never comes
        r.clock[0] += 900 + 120
        ready = r.executor.readiness()
        assert (ready["unrestored"], ready["restoring"]) == (1, 0)
        assert r.executor.standing(HEATING) == "not_restored"


async def test_a_restore_refused_isnt_on_its_way(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        r.device.refused.add("hp1/offset")
        await r.executor.set_mode(OFFSET, "off", who="anna")
        ready = r.executor.readiness()
        assert (ready["unrestored"], ready["restoring"]) == (1, 0)
        assert r.executor.standing(OFFSET) == "not_restored"
        r.device.refused.clear()
        r.clock[0] += 11
        await until(lambda: r.executor.standing(OFFSET) == "as_found")
        assert r.executor.readiness()["unrestored"] == 0


async def test_out_of_active_and_waiting_its_turn_is_on_its_way(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, watchdog_s=60.0) as r:
        await _changed(r, OFFSET)
        r.device.delay_s = 0.4
        switching = asyncio.create_task(r.executor.set_mode(OFFSET, "off", who="anna"))
        await until(lambda: r.executor.readiness()["restoring"] == 1)
        assert r.executor.readiness()["unrestored"] == 0
        await switching
        assert r.executor.readiness()["restoring"] == 0


async def test_a_change_whose_result_isnt_known_is_said_so(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}, act_timeout_s=0.3, watchdog_s=60.0) as r:
        r.device.unanswered.add("hp1/offset")
        r.device.quiet = True
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert result.outcome == "timeout"
        assert r.executor.standing(OFFSET) == "unknown"
