"""`thermaestro rig` against the plant, in simulated time: each check through the executor,
read-only unless asked, everything restored on every way out, and a run that was killed
restored by `restore`. And the command, in real time, against the simulated pump."""

import asyncio
import inspect
import json
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from plant import Draw, Plant, Scenario, begin, draw
from plant.bus import SimBus
from plant.model import STEP_S, s16, signed
from plant.scenario import Pool
from plant.vloop import every, simulate
from simpump import TEST_PSK, SimPump
from test_nibe_plugin import PUMP
from thermaestro_gateway.server import Gateway

from thermaestro import clock
from thermaestro.cli import main
from thermaestro.nibe.rig import CHECKS, Options, Report, RigError, run
from thermaestro.nibe.rig import bench as bench_module
from thermaestro.nibe.rig import checks as checks_module
from thermaestro.nibe.rig.bench import Bench
from thermaestro.store import NibeGateway

PLANT_PUMP = NibeGateway(host="plant.invalid", model="F1245")
PLUGIN = {"poll_round_s": 300.0, "health_interval_s": 60.0}


def scenario(seed: int = 1, **changes: Any) -> Scenario:
    return replace(draw(seed, emitter="radiators"), **changes)


@dataclass
class Person:
    """Answers the rig's questions: yes, unless told otherwise for a question."""

    answers: dict[str, bool | None] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)

    async def __call__(self, question: str) -> bool | None:
        self.asked.append(question)
        return next((a for q, a in self.answers.items() if q in question), True)


@dataclass
class Rigged:
    report: Report
    plant: Plant
    bus: SimBus
    said: list[str]
    person: Person

    def outcomes(self) -> list[tuple[str, str]]:
        return [(s.what, s.outcome) for s in self.report.steps]

    def step(self, start: str) -> Any:
        return next(s for s in self.report.steps if s.what.startswith(start))


def rig(
    tmp_path: Path,
    s: Scenario,
    check: str,
    *,
    write: bool = True,
    options: Options | None = None,
    person: Person | None = None,
    prepare: Callable[[Plant], None] | None = None,
    during: Callable[[Plant, SimBus, asyncio.Event], Coroutine[Any, Any, None]] | None = None,
) -> Rigged:
    """Run a check against a plant in simulated time; `during` runs beside it."""
    plant = begin(s)
    if prepare is not None:
        prepare(plant)
    bus = SimBus(plant)
    said: list[str] = []
    person = person or Person()

    async def body() -> Report:
        stepping = asyncio.create_task(every(STEP_S, lambda: plant.run(clock.time() - plant.t)))
        interrupt = asyncio.Event()
        beside: asyncio.Task[None] | None = None
        if during is not None:
            beside = asyncio.create_task(during(plant, bus, interrupt))
        try:
            return await run(
                check,
                PLANT_PUMP,
                state=tmp_path / "rig-state",
                write=write,
                options=options or Options(),
                say=said.append,
                ask=person,
                connect_fn=bus.connect,
                identify_timeout_s=120.0,
                plugin_options=PLUGIN,
                interrupt=interrupt,
            )
        finally:
            for task in (stepping, beside):
                if task is not None:
                    task.cancel()
            await asyncio.gather(stepping, *([beside] if beside else []), return_exceptions=True)
            await bus.close()

    report = simulate(body, s.start_time)
    return Rigged(report, plant, bus, said, person)


def written(bus: SimBus) -> list[tuple[int, int]]:
    return [(register, value) for _, register, value in bus.writes]


def test_offset(tmp_path: Path) -> None:
    s = scenario()
    found = signed(begin(s).registers[47011], 8)
    r = rig(tmp_path, s, "offset")
    assert r.outcomes()[-2:] == [
        (f"set cs1/heating.offset to {found + 1}", "verified"),
        ("restore cs1/heating.offset", "verified"),
    ]
    sent = [(register, signed(value & 0xFF, 8)) for register, value in written(r.bus)]
    assert sent == [(47011, found + 1), (47011, found)]
    assert r.report.evidence is not None
    assert r.report.evidence["settings"] == ["hp1/cs1/heating.offset"]
    assert "Go ahead?" in r.person.asked
    assert not r.report.failed
    assert "1  " in r.report.table()
    assert "offset on F1245, firmware 9721R4: wrote to the pump" in r.report.table()


def test_read_only_writes_nothing_and_says_what_it_would(tmp_path: Path) -> None:
    s = scenario()
    r = rig(tmp_path, s, "offset", write=False)
    assert r.bus.writes == []
    assert [o for _, o in r.outcomes()][-2:] == ["shadowed", "shadowed"]
    assert "Go ahead?" not in r.person.asked
    assert r.report.evidence is None
    assert not r.report.wrote
    assert any("It would write" in line for line in r.said)
    # A second run takes the setting over afresh: nothing is left of the first.
    again = rig(tmp_path, s, "offset", write=False)
    assert again.bus.writes == []


def test_declining_writes_nothing(tmp_path: Path) -> None:
    r = rig(tmp_path, scenario(), "offset", person=Person({"Go ahead?": False}))
    assert r.bus.writes == []
    assert r.outcomes()[-1] == ("go ahead", "declined: nothing was written")


def test_a_competing_feature_not_confirmed_off_refuses_the_setting(tmp_path: Path) -> None:
    r = rig(tmp_path, scenario(), "mode", person=Person({"hot-water schedule": False}))
    assert r.bus.writes == []
    refused = r.step("set dhw/mode")
    assert refused.outcome == "refused"
    assert "may be on" in refused.detail
    assert r.report.failed


def test_mode(tmp_path: Path) -> None:
    r = rig(tmp_path, scenario(), "mode")
    assert written(r.bus) == [(47041, 0), (47041, 1)]  # normal to eco and back
    assert r.step("set dhw/mode to eco").outcome == "verified"
    assert r.step("the start temperature now").what.startswith("the start temperature now: 42 °C")
    assert r.step("restore dhw/mode").outcome == "verified"
    assert not r.report.failed


def test_block(tmp_path: Path) -> None:
    """A draw at 01:00 takes the charge sensor below the start: the block holds the charge
    off, restores the start, and the pump charges then."""
    s = scenario(draws=(Draw(hour=1.0, liters=30.0, minutes=4.0),)).set({47050: 0})
    r = rig(tmp_path, s, "block", options=Options(minutes=6 * 60))
    blocked = r.step("blocked:")
    assert blocked.passed is True
    assert r.step("the start temperature (47044) reads 35.0").passed is True
    assert r.step("the start temperature (47044) is back at 45").passed is True
    assert r.step("a charge started").what.endswith("after the release")
    assert r.report.evaluated is True
    assert r.plant.registers[47044] == s16(45.0)
    assert written(r.bus) == [(47044, s16(35.0)), (47044, s16(45.0))]
    assert r.report.evidence is not None
    assert r.report.timeline
    assert "charge sensor" in r.report.timeline[0]
    # The start shown as the pump holds it while blocked, not what the release restores.
    starts = [row["start"] for row in r.report.timeline]
    assert 35.0 in starts
    assert starts[0] == starts[-1] == 45.0


def test_a_block_is_a_minimum_too(tmp_path: Path) -> None:
    """A big draw takes the charge sensor below the start the block sets: the pump charges
    anyway, so a block left active can't let the tank fall further."""
    s = scenario(draws=(Draw(hour=1.0, liters=120.0, minutes=10.0),)).set({47050: 0})
    r = rig(tmp_path, s, "block", options=Options(minutes=6 * 60))
    # The periodic increase is off: only the block's own start can have started it.
    assert r.step("a charge started while the block was active").passed is False
    assert r.plant.registers[47044] == s16(45.0)


def test_block_with_nothing_to_hold_off(tmp_path: Path) -> None:
    s = scenario().set({47050: 0})
    r = rig(tmp_path, s, "block", options=Options(minutes=30))
    assert r.step("the charge sensor stayed at or above").outcome == "not observed"
    assert r.plant.registers[47044] == s16(45.0)
    assert not r.report.failed
    assert r.report.evidence is not None  # the write and the restore went as they should


def test_boost(tmp_path: Path) -> None:
    s = scenario().set({47050: 0})
    r = rig(tmp_path, s, "boost")
    assert r.step("start dhw/boost_once").outcome == "awaiting_effect"
    assert r.step("a charge started").passed is True
    assert r.step("the charge ended").passed is True
    assert written(r.bus) == [(48132, 4)]
    assert r.report.evaluated is True


def cold(s: Scenario) -> Scenario:
    """A pump too small for its house in the cold: the auxiliary heater runs."""
    return replace(s, heat_kw=1.5, weather=replace(s.weather, mean_c=-15.0, swing_c=1.0))


def test_auxiliary(tmp_path: Path) -> None:
    def deep(plant: Plant) -> None:
        plant.dm = -900.0

    r = rig(tmp_path, cold(scenario()).set({47050: 0}), "auxiliary", prepare=deep)
    assert r.step("set auxiliary/stop_temp to -25").outcome == "verified"
    assert r.step("the auxiliary heater stopped").passed is True
    assert r.step("restore auxiliary/stop_temp").outcome == "verified"
    assert r.plant.registers[47376] == s16(5.0)
    assert not r.report.failed


def test_auxiliary_max_power(tmp_path: Path) -> None:
    def deep(plant: Plant) -> None:
        plant.dm = -900.0

    options = Options(setting="max_power")
    r = rig(tmp_path, cold(scenario()).set({47050: 0}), "auxiliary", options=options, prepare=deep)
    assert r.step("set auxiliary/max_power to 0").outcome == "verified"
    assert r.step("the auxiliary heater stopped").passed is True
    assert r.plant.registers[47212] == 650


def test_auxiliary_that_doesnt_run(tmp_path: Path) -> None:
    s = scenario(weather=replace(scenario().weather, mean_c=10.0)).set({47050: 0})
    r = rig(tmp_path, s, "auxiliary", options=Options(minutes=20))
    assert r.step("the auxiliary heater didn't run").outcome == "not observed"
    assert r.bus.writes == []


def test_pool(tmp_path: Path) -> None:
    s = scenario(pool=Pool(start_c=20.0)).set({47050: 0})
    r = rig(tmp_path, s, "pool")
    assert r.step("set pool1/start_temp to 21").outcome == "verified"
    assert r.step("set pool1/stop_temp to 29").outcome == "verified"
    for register, word in ((48090, 220), (48092, 280), (48094, 1)):
        assert r.plant.registers[register] == word
    assert not r.report.failed


def test_a_setting_the_pump_lacks(tmp_path: Path) -> None:
    with pytest.raises(RigError, match="this pump has no pool1/start_temp"):
        rig(tmp_path, scenario(), "pool")


def test_stopped_by_the_person_puts_back(tmp_path: Path) -> None:
    s = scenario().set({47050: 0})

    async def stop(plant: Plant, bus: SimBus, interrupt: asyncio.Event) -> None:
        while plant.registers[47044] != s16(35.0):
            await asyncio.sleep(10)
        await asyncio.sleep(1800)
        interrupt.set()

    r = rig(tmp_path, s, "block", during=stop)
    assert ("stopped", "stopped by the person") in r.outcomes()
    assert r.step("restore dhw/block").passed is True
    assert r.plant.registers[47044] == s16(45.0)


def test_another_clients_change_is_released_not_written_over(tmp_path: Path) -> None:
    """NibePi beside the rig sets the start while the block holds: the rig lets the setting
    go, says so, and doesn't write over it."""
    s = scenario().set({47050: 0})

    async def nibepi(plant: Plant, bus: SimBus, interrupt: asyncio.Event) -> None:
        while plant.registers[47044] != s16(35.0):
            await asyncio.sleep(10)
        await asyncio.sleep(600)
        bus.foreign_write(47044, s16(40.0))

    r = rig(tmp_path, s, "block", options=Options(minutes=60), during=nibepi)
    released = r.step("dhw/block was changed by something else")
    assert released.outcome == "released"
    assert "47044" in released.detail
    assert r.report.failed
    assert r.plant.registers[47044] == s16(40.0)
    assert written(r.bus) == [(47044, s16(35.0)), (47044, s16(40.0))]  # the rig's, NibePi's


def test_restore_restores_what_a_killed_run_changed(tmp_path: Path) -> None:
    """A run that dies with the block activated: no check starts until `restore` has
    restored it, and restore writes only with --write."""
    s = scenario().set({47050: 0})
    plant = begin(s)
    bus = SimBus(plant)

    async def dies() -> None:
        bench = Bench(
            PLANT_PUMP,
            state=tmp_path / "rig-state",
            write=True,
            say=lambda _: None,
            ask=Person(),
            connect_fn=bus.connect,
            identify_timeout_s=120.0,
            plugin_options=PLUGIN,
        )
        await bench.open()
        await bench.ready(["dhw/block"], [])
        await bench.consent([], ["dhw/block"])
        await bench.act("dhw/block", "activate", why="a run that dies")
        # Gone, without putting anything back.
        await bench.executor.stop()
        assert bench._host is not None
        assert bench._tmp is not None
        await bench._host.stop()
        await bench.db.close()
        bench._tmp.cleanup()

    simulate(dies, s.start_time)
    assert plant.registers[47044] == s16(35.0)

    def again(check: str, write: bool) -> Rigged:
        return rig(
            tmp_path, s, check, write=write, prepare=lambda p: p.registers.update(plant.registers)
        )

    with pytest.raises(RigError, match="restore it first"):
        again("block", True)
    shown = again("restore", False)
    assert shown.outcomes()[-1] == ("would restore pump:hp1/dhw/block", "shadowed")
    assert shown.bus.writes == []
    restored = again("restore", True)
    assert restored.step("restore dhw/block").passed is True
    assert restored.plant.registers[47044] == s16(45.0)
    assert again("restore", True).outcomes()[-1] == (
        "anything left changed by an earlier run",
        "nothing",
    )


def test_a_setting_released_by_a_run_that_died_is_forgotten_by_restore(tmp_path: Path) -> None:
    """A run let the block go after someone else's change, then died. `restore` has nothing
    to restore, but says the setting was released and forgets it: the next check takes control of it
    afresh instead of refusing it for good."""
    s = scenario().set({47050: 0})
    plant = begin(s)
    bus = SimBus(plant)

    async def lets_go_and_dies() -> None:
        bench = Bench(
            PLANT_PUMP,
            state=tmp_path / "rig-state",
            write=True,
            say=lambda _: None,
            ask=Person(),
            connect_fn=bus.connect,
            identify_timeout_s=120.0,
            plugin_options=PLUGIN,
        )
        await bench.open()
        await bench.ready(["dhw/block"], [])
        await bench.consent([], ["dhw/block"])
        await bench.act("dhw/block", "activate", why="a run that lets go and dies")
        bus.foreign_write(47044, s16(40.0))
        ref = bench.ref("dhw/block")
        while bench.executor.claims[ref].drift is None:
            await asyncio.sleep(1)
        await bench.executor.stop()
        assert bench._host is not None
        assert bench._tmp is not None
        await bench._host.stop()
        await bench.db.close()
        bench._tmp.cleanup()

    simulate(lets_go_and_dies, s.start_time)
    assert plant.registers[47044] == s16(40.0)

    def again(check: str) -> Rigged:
        return rig(tmp_path, s, check, prepare=lambda p: p.registers.update(plant.registers))

    restored = again("restore")
    assert ("anything left changed by an earlier run", "nothing") in restored.outcomes()
    assert ("dhw/block was changed by something else", "released") in restored.outcomes()
    assert restored.bus.writes == []
    blocked = again("block")
    assert blocked.step("activate dhw/block").outcome != "refused"
    assert (47044, s16(35.0)) in written(blocked.bus)


def test_the_rig_writes_only_through_the_executor() -> None:
    for module in (bench_module, checks_module):
        source = inspect.getsource(module)
        assert ".write(" not in source
        assert "link.act" not in source


def test_every_check_is_listed() -> None:
    assert set(CHECKS) == {"offset", "mode", "block", "boost", "auxiliary", "pool", "periodic"}


def due_in_an_hour(plant: Plant) -> None:
    plant.last_periodic = plant.t - plant.word(47051) * 86_400 + 3600


def test_periodic(tmp_path: Path) -> None:
    """The block is activated half an hour before the periodic increase is due, kept until
    the charge sensor reaches its stop, and restored. The simulated pump runs it whatever
    the start temperature: whether a real one does is what the check is for."""
    s = scenario()
    due = datetime.fromtimestamp(s.start_time.timestamp() + 3600, UTC).astimezone()
    options = Options(due=f"{due:%Y-%m-%d %H:%M}")
    r = rig(tmp_path, s, "periodic", options=options, prepare=due_in_an_hour)
    assert r.step("activate dhw/block").outcome == "awaiting_effect"
    ran = r.step("the periodic increase ran while the block was active")
    assert ran.passed is True
    assert r.report.evaluated is True
    assert r.plant.registers[47044] == s16(45.0)
    assert written(r.bus) == [(47044, s16(35.0)), (47044, s16(45.0))]


def test_a_tank_already_hot_is_no_periodic_increase(tmp_path: Path) -> None:
    """Warm from an earlier charge, above the periodic increase's stop less a degree, and
    no charge while the block holds: nothing ran, so nothing passes."""
    s = scenario()

    def hot_and_not_due(plant: Plant) -> None:
        plant.last_periodic = plant.t  # the next one is days away
        plant.top, plant.bottom = 58.0, 54.8

    due = datetime.fromtimestamp(s.start_time.timestamp() + 600, UTC).astimezone()
    options = Options(due=f"{due:%Y-%m-%d %H:%M}")
    r = rig(tmp_path, s, "periodic", options=options, prepare=hot_and_not_due)
    assert r.step("no periodic increase while the block was active").passed is None
    assert all(not step.what.startswith("the periodic increase ran") for step in r.report.steps)
    assert r.plant.registers[47044] == s16(45.0)


def due_late(seconds: float) -> Callable[[Plant], None]:
    """The pump's periodic increase due `seconds` from the start, later than the tool is given;
    the tank a little above its start, so the increase takes a while."""

    def prepare(plant: Plant) -> None:
        plant.last_periodic = plant.t - plant.word(47051) * 86_400 + seconds
        plant.top, plant.bottom = 48.0, 46.0

    return prepare


def test_an_increase_begun_under_the_block_is_not_put_down_to_the_release(
    tmp_path: Path,
) -> None:
    """The increase starts while the block holds and reaches its stop only after the
    release: it ran under the block, and the release didn't start it."""
    s = scenario()
    given = datetime.fromtimestamp(s.start_time.timestamp() + 3600, UTC).astimezone()
    options = Options(due=f"{given:%Y-%m-%d %H:%M}")
    # The watch under the block ends at 7200 s; the increase starts ten minutes before.
    r = rig(tmp_path, s, "periodic", options=options, prepare=due_late(6600))
    assert r.step("a charge began while the block was active").outcome == "not finished"
    after = r.step("the charge that began while the block was active reached")
    assert after.outcome == "observed"
    assert after.passed is None
    assert not any("ran once the block was released" in line for line in r.said)
    assert any("didn't keep it from starting" in line for line in r.said)
    assert r.plant.registers[47044] == s16(45.0)


def test_an_increase_begun_after_the_release_was_held_off(tmp_path: Path) -> None:
    """No charge while the block holds; the increase starts after the release."""
    s = scenario()
    given = datetime.fromtimestamp(s.start_time.timestamp() + 3600, UTC).astimezone()
    options = Options(due=f"{given:%Y-%m-%d %H:%M}")
    r = rig(tmp_path, s, "periodic", options=options, prepare=due_late(7800))
    assert r.step("no periodic increase while the block was active").outcome == "not observed"
    assert r.step("it ran").outcome == "observed"
    assert any("ran once the block was released" in line for line in r.said)


def test_periodic_refuses_a_mode_whose_stop_reaches_the_periodic_one(tmp_path: Path) -> None:
    with pytest.raises(RigError, match="couldn't be told from it"):
        rig(tmp_path, scenario().set({47048: 545}), "periodic", options=Options(due="03:30"))


def test_periodic_needs_to_know_when_it_is_due(tmp_path: Path) -> None:
    with pytest.raises(RigError, match="--due is needed"):
        rig(tmp_path, scenario(), "periodic")
    with pytest.raises(RigError, match="the periodic increase is off"):
        rig(tmp_path, scenario().set({47050: 0}), "periodic", options=Options(due="03:30"))


def due_in_an_hour_told(s: Scenario) -> Options:
    due = datetime.fromtimestamp(s.start_time.timestamp() + 3600, UTC).astimezone()
    return Options(due=f"{due:%Y-%m-%d %H:%M}")


@pytest.mark.parametrize("check", ["mode", "block", "boost", "auxiliary", "pool", "periodic"])
def test_each_check_read_only_writes_nothing(tmp_path: Path, check: str) -> None:
    """Read-only, each check goes as far as the executor's shadow goes: it says what it
    would write, and writes nothing, nor waits on the pump for what it would see."""
    s = scenario(pool=Pool(start_c=20.0))
    periodic = check == "periodic"
    options = due_in_an_hour_told(s) if periodic else Options(minutes=30)
    prepare = due_in_an_hour if periodic else None
    r = rig(tmp_path, s, check, write=False, options=options, prepare=prepare)
    assert r.bus.writes == []
    assert "shadowed" in [o for _, o in r.outcomes()]
    assert not [w for w, o in r.outcomes() if o in ("observed", "not observed", "not finished")]
    assert not r.report.wrote


@pytest.mark.parametrize("check", ["block", "boost"])
def test_a_check_doesnt_start_while_a_charge_runs(tmp_path: Path, check: str) -> None:
    """A charge running as the check would begin: it waits for it to end, and, the charge
    still running when its time is up, writes nothing."""

    def charging(plant: Plant) -> None:
        plant.top, plant.bottom = 30.0, 28.0

    s = scenario().set({47050: 0})
    r = rig(tmp_path, s, check, options=Options(minutes=5), prepare=charging)
    assert r.step("a charge was still running after").outcome == "not observed"
    assert r.bus.writes == []


def test_a_boost_still_charging_when_its_time_is_up_is_canceled(tmp_path: Path) -> None:
    r = rig(tmp_path, scenario().set({47050: 0}), "boost", options=Options(minutes=10))
    assert r.step("a charge started").passed is True
    assert r.step("the charge was still running after").outcome == "observed"
    assert written(r.bus) == [(48132, 4), (48132, 0)]


def test_checks_that_cant_be_tried_as_things_are_write_nothing(tmp_path: Path) -> None:
    with pytest.raises(RigError, match="is normal already: name another with --mode"):
        rig(tmp_path, scenario(), "mode", options=Options(mode="normal"))
    with pytest.raises(RigError, match="Smart Control"):
        rig(tmp_path, scenario().set({47041: 4}), "block")
    with pytest.raises(RigError, match="was due at 2020-01-01 00:00"):
        rig(tmp_path, scenario(), "periodic", options=Options(due="2020-01-01 00:00"))


def test_a_block_refused_writes_nothing(tmp_path: Path) -> None:
    """The household doesn't confirm the pump's schedule off: the block is refused, and the
    run fails without a write."""
    s = scenario().set({47050: 0})
    r = rig(tmp_path, s, "block", person=Person({"hot-water schedule": False}))
    assert r.step("activate dhw/block").outcome == "refused"
    assert r.bus.writes == []
    assert r.report.failed
    assert not [w for w, o in r.outcomes() if o in ("observed", "not observed")]  # nothing to watch


def test_mode_from_smart_control_is_restored_to_it(tmp_path: Path) -> None:
    """Smart Control isn't a mode the setting offers, but it is what the pump was found in:
    the check tries Economy, and puts Smart Control back."""
    r = rig(tmp_path, scenario().set({47041: 4}), "mode")
    assert r.step("set dhw/mode to eco").outcome == "verified"
    assert written(r.bus) == [(47041, 0), (47041, 4)]
    assert r.plant.registers[47041] == 4


def test_when_the_periodic_increase_is_due() -> None:
    now = datetime(2026, 10, 20, 17, 0, tzinfo=UTC)
    assert checks_module.due_at("03:30", now) == datetime(2026, 10, 21, 3, 30, tzinfo=UTC)
    assert checks_module.due_at("18:00", now) == datetime(2026, 10, 20, 18, 0, tzinfo=UTC)
    assert checks_module.due_at("2026-10-27 03:30", now) == datetime(
        2026, 10, 27, 3, 30, tzinfo=UTC
    )
    with pytest.raises(RigError, match="HH:MM"):
        checks_module.due_at("half past three", now)


async def test_the_command(
    pump: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pump.registers.update(PUMP)
    pump.registers[47394] = 0  # the pump's room control off
    pump.info_interval_s = 0.2
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))
    key = tmp_path / "key"
    key.write_text(TEST_PSK.hex())
    plain = ["rig", "offset", "127.0.0.1", "--read-port", str(keyed.ports["read"])]
    # Plain NibeGW only reads: refused before anything is sent.
    assert await asyncio.to_thread(main, [*plain, "--write"]) == 2
    argv = [
        *plain,
        "--protocol",
        "thermaestro-gw",
        "--control-port",
        str(keyed.ports["control"]),
        "--key-file",
        str(key),
    ]
    assert await asyncio.to_thread(main, argv) == 0  # read-only
    assert pump.taken_writes == []
    # Without --out, the log is kept with Thermaestro's own state.
    assert sorted((tmp_path / "state" / "rig").glob("rig-offset-F1245-*.json"))
    assert await asyncio.to_thread(main, [*argv, "--out", str(tmp_path), "--write"]) == 0
    assert [(r, signed(v & 0xFF, 8)) for r, v in pump.taken_writes] == [(47011, -3), (47011, -4)]
    logs = sorted(tmp_path.glob("rig-offset-F1245-*.json"))
    assert logs
    log = json.loads(logs[-1].read_text())
    assert log["format"] == "thermaestro-rig"
    assert log["wrote"] is True
    assert log["written"] == 2
    assert log["evidence"]["firmware"] == "9721R4"
    assert "127.0.0.1" not in logs[-1].read_text()
