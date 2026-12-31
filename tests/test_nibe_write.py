"""The Nibe plugin's write side, against the simulated pump through the Python gateway:
every setting over both routes, the hot-water block and what it keeps, another client's
writes, and the executor driving it all from shadow to control and back."""

import asyncio
import contextlib
import dataclasses
import json
import socket
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import only_telegrams
from simpump import TEST_PSK, OtherClient, SimPump
from test_nibe_plugin import FAST_PLAIN, FAST_TGW, PUMP, config, until
from thermaestro_gateway import nibe as gateway_nibe
from thermaestro_gateway.failsafe import Client as FailsafeClient
from thermaestro_gateway.failsafe import Outcome
from thermaestro_gateway.protocol import Arm, Armed, ArmRefusal, ArmResult, DropReason, Request
from thermaestro_gateway.server import Config, Gateway, now_us

from thermaestro import clock
from thermaestro.cap import Link, Message, Send, pair, serve
from thermaestro.cap.messages import Described, FailsafeTriggered, Fate, ForeignWrite, Op
from thermaestro.cap.model import Knowledge, Value
from thermaestro.core import Core, Key, run
from thermaestro.core.executor import left_changed
from thermaestro.core.plugins import PluginStore
from thermaestro.nibe import plugin as plugin_module
from thermaestro.nibe import profile
from thermaestro.nibe.maps import decode, load
from thermaestro.nibe.maps.codec import encode
from thermaestro.nibe.plugin import NibePlugin
from thermaestro.nibe.probe import PSK_NAME
from thermaestro.nibe.rig import Options
from thermaestro.nibe.rig import run as rig_run
from thermaestro.nibe.rig.bench import Bench
from thermaestro.nibe.transport import tgw
from thermaestro.nibe.transport.base import WriteOutcome, WriteResult
from thermaestro.nibe.transport.tgw import TgwClient
from thermaestro.store import Control, Database, Layout, NibeGateway, Plugin, SecretStore

SCHEDULE = "the pump's hot-water schedule (menu 2.3)"
PRICED = "the pump's Smart Price Adaption (with myUplink)"
# The start the block lowers to: behind the gateway's fail-safe timeout, and without it.
TIMED = 150
UNTIMED = 350

STOCK = {
    **PUMP,
    47394: 0,  # the pump's room control: off
    47043: 480,  # start temperatures: Luxury 48.0, Normal 45.0, Economy 42.0
    47044: 450,
    47045: 420,
    47137: 0,  # auto mode
    47375: 170,  # heating stop 17.0
    47376: 50,  # auxiliary heater's stop 5.0
    47212: 650,  # most internal auxiliary heater power 6.5 kW
    48088: 1,  # pool 1: accessory on, BT51 25.0, start 22.0, stop 28.0, activated
    40042: 250,
    48090: 220,
    48092: 280,
    48094: 1,
    48087: 0,  # no pool 2
}


@pytest.fixture
def stocked(pump: SimPump) -> SimPump:
    pump.registers.update(STOCK)
    pump.info_interval_s = 0.2
    return pump


def plugin(gateway: Gateway, state: PluginStore | None = None) -> NibePlugin:
    return NibePlugin(
        config(gateway),
        transport_config={"plain_config": FAST_PLAIN},
        identify_timeout_s=5,
        health_interval_s=0.5,
        state=state,
    )


@contextlib.asynccontextmanager
async def served(p: NibePlugin, events: list[object] | None = None) -> AsyncIterator[Link]:
    """The plugin served as the core would, described; the core's end of the link."""
    core, plugin_side = pair()
    task = asyncio.create_task(serve(plugin_side, p))
    link = Link(core, on_event=events.append if events is not None else None)
    link.start()
    try:
        await link.hello(timeout=5)
        await link.describe(timeout=15)
        yield link
    finally:
        await link.close()
        await plugin_side.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def act(link: Link, setting: str, op: Op, params: dict[str, Value] | None = None) -> Fate:
    """The final fate of an act."""
    fates = [f async for f in link.act(f"hp1/{setting}", op, params or {}, timeout=20)]
    return fates[-1]


def signed(word: int) -> int:
    word &= 0xFFFF
    return word - 0x1_0000 if word & 0x8000 else word


async def test_the_settings_on_offer(stocked: SimPump, gateway: Gateway) -> None:
    async with served(plugin(gateway)) as link:
        described = await link.describe(timeout=5)
    settings = {lv.path.removeprefix("hp1/"): lv for lv in described.settings}
    assert set(settings) == {
        *profile.SETTING_PATHS,
        "pool1/start_temp",
        "pool1/stop_temp",
    }  # a pool has no block: switched off and left so, it would stay off
    offset = settings["cs1/heating.offset"]
    assert offset.preconditions.value == ("hp1/cs1/x.nibe.47394 == 0",)
    assert [f.name for f in offset.competing_features] == [PRICED]
    mode = settings["dhw/mode"]
    assert mode.params["value"].enum.value == {"eco": 0, "normal": 1, "lux": 2}
    assert [f.name for f in mode.competing_features] == [SCHEDULE, PRICED]
    block = settings["dhw/block"]
    assert block.implementation.how == "Normal's start temperature (47044) lowered to 35.0 °C"
    assert [f.name for f in block.competing_features] == [SCHEDULE, PRICED]
    assert settings["auxiliary/stop_temp"].competing_features == ()
    assert settings["auxiliary/stop_temp"].preconditions.value == ("hp1/x.nibe.47137 == 0",)
    nodes = {n.path: n for n in described.nodes}
    assert nodes["hp1/pool1"].kind == "pool"
    assert nodes["hp1/pool1"].presence.rule == "48088 = 1 and pool sensor 40042 connected"
    assert "hp1/pool2" not in nodes
    points = {p.path: p for p in described.points}
    assert points["hp1/pool1/temp"].unit == "degC"


def test_no_setting_writes_what_is_never_written() -> None:
    maps = load("bus")
    for name in maps.models:
        model = maps.model(name)
        layout = profile.BUS.layout(model, list(range(1, 9)), [1, 2])
        for spec in profile.settings(model, layout.points, {}, None):
            registers = {int(t.removeprefix("x.nibe.")) for t in spec.setting.touches}
            assert not registers & profile.NEVER_WRITTEN, (name, spec.path)
            assert all(model.register(r).writable for r in registers), (name, spec.path)


async def over_the_protocol(
    gateway: Gateway,
    tmp_path: Path,
    state: PluginStore | None = None,
    *,
    model: str | None = None,
) -> NibePlugin:
    """A plugin on the Thermaestro gateway protocol, with the gateway's key; the model
    named, where the pump's registers don't say it."""
    secrets = SecretStore(tmp_path / "secrets.json")
    await secrets.set("nibe.psk", TEST_PSK.hex())
    return NibePlugin(
        NibeGateway(
            host="127.0.0.1",
            protocol="thermaestro-gw",
            control_port=gateway.ports["control"],
            read_port=gateway.ports["read"],
            psk="nibe.psk",
            model=model,
        ),
        secrets=secrets,
        transport_config={"tgw_config": FAST_TGW},
        identify_timeout_s=5,
        state=state,
    )


def test_every_setting_fits_its_register_on_every_model() -> None:
    """The model-table check: each number a setting takes fits its register's range and
    size, and both ends encode and decode back to themselves."""
    maps = load("bus")
    checked = 0
    for name in maps.models:
        model = maps.model(name)
        layout = profile.BUS.layout(model, list(range(1, 9)), [1, 2])
        for spec in profile.settings(model, layout.points, {}, None):
            param = spec.setting.params.get("value")
            if param is None or param.type != "number" or spec.register is None:
                continue
            limits = param.range.value
            assert limits is not None, (name, spec.path)
            register = model.register(spec.register)
            for end in (limits.min, limits.max):
                assert end is not None
                raw = encode(register, end)
                low, high = raw & 0xFFFF, raw >> 16
                decoded = decode(register, low, high, high_word_first=True)
                assert decoded.value == pytest.approx(end), (name, spec.path, end)
                checked += 1
    assert checked > 100


@pytest.fixture(params=["nibegw", "thermaestro-gw"])
async def routed(
    request: pytest.FixtureRequest, stocked: SimPump, tmp_path: Path
) -> AsyncIterator[NibePlugin]:
    """A plugin over plain NibeGW, and one over the Thermaestro gateway protocol."""
    protocol = request.param == "thermaestro-gw"
    gateway = Gateway(
        Config(
            serial_port=stocked.end.path,
            listen="127.0.0.1",
            read_port=0,
            write_port=0,
            control_port=0,
            psk=TEST_PSK if protocol else None,
            state_file=tmp_path / "failsafe.json" if protocol else None,
        )
    )
    await gateway.start()
    stocked.start()
    try:
        yield await over_the_protocol(gateway, tmp_path) if protocol else plugin(gateway)
    finally:
        await stocked.stop()
        await gateway.close()


@pytest.mark.parametrize(
    ("setting", "op", "params", "register", "word"),
    [
        ("cs1/heating.offset", "set", {"value": 2}, 47011, 2),
        ("cs1/heating.offset", "set", {"value": -7}, 47011, -7),
        ("dhw/mode", "set", {"value": "eco"}, 47041, 0),
        ("dhw/block", "activate", {}, 47044, TIMED),
        ("dhw/boost_once", "start", {}, 48132, 4),
        ("dhw/boost_once", "cancel", {}, 48132, 0),
        ("alarm.reset", "start", {}, 45171, 1),
        ("auxiliary/stop_temp", "set", {"value": -10.5}, 47376, -105),
        ("auxiliary/max_power", "set", {"value": 3.5}, 47212, 350),
        ("pool1/start_temp", "set", {"value": 21.5}, 48090, 215),
        ("pool1/stop_temp", "set", {"value": 29}, 48092, 290),
    ],
)
async def test_each_setting_over_each_route(
    request: pytest.FixtureRequest,
    stocked: SimPump,
    routed: NibePlugin,
    setting: str,
    op: Op,
    params: dict[str, Value],
    register: int,
    word: int,
) -> None:
    """Over the Thermaestro gateway protocol each is made; over plain NibeGW, which can't
    say whether a change reached the pump, none is, and why is said."""
    before = signed(stocked.registers.get(register, 0))
    async with served(routed) as link:
        fate = await act(link, setting, op, params)
    if request.node.callspec.params["routed"] == "nibegw":
        assert (fate.stage, fate.detail) == ("dropped", plugin_module.PLAIN_READS_ONLY)
        assert stocked.taken_writes == []
        assert signed(stocked.registers.get(register, 0)) == before
        return
    assert fate.stage == "device_accepted", fate.detail
    assert [r for r, _ in stocked.taken_writes] == [register]
    assert signed(stocked.registers[register]) == word


async def test_plain_nibegw_only_reads(stocked: SimPump, gateway: Gateway) -> None:
    """Every setting is offered for Shadow only, saying why; nothing is written, neither a
    setting's change nor a person's, nor a write that gets past the checks before it."""
    p = plugin(gateway)
    assert "write" not in p.features
    async with served(p) as link:
        described = await link.describe(timeout=5)
        assert described.settings
        assert {lv.shadow_only for lv in described.settings} == {plugin_module.PLAIN_READS_ONLY}
        # Refused for the route before anything else is looked at, the pump asked nothing.
        refused = ("dropped", plugin_module.PLAIN_READS_ONLY)
        fate = await act(link, "cs1/heating.offset", "set", {"value": 11})
        assert (fate.stage, fate.detail) == refused
        fate = await act(link, "dhw/block", "activate", {})
        assert (fate.stage, fate.detail) == refused
        assert p.blocks == {}
        with pytest.raises(plugin_module.Refused, match="only reads"):
            await p._send_write(47011, 0)
    assert stocked.taken_writes == []


async def test_over_plain_nibegw_a_block_released_before_stays_whatever_it_reads(
    stocked: SimPump, gateway: Gateway, tmp_path: Path
) -> None:
    """Released before a restart, over a route that could tell, and whether it took isn't
    known: over plain NibeGW no reading says, as a reply may be put to the wrong request, one
    from before the release. The block stays this plugin's, to restore, whether the pump
    reads it gone or still in place."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        released = {"register": 47044, "value": 45.0, "mode": 1, "released": True}
        await state.save({"blocks": {"hp1/dhw/block": released}})
        p = plugin(gateway, state)
        async with served(p) as link:
            for start in (450, 350):  # gone, as a late reply may say; in place, as it is
                stocked.registers[47044] = start
                answer = await link.read(["hp1/dhw/x.nibe.47044"], after=datetime.now(UTC))
                assert [e.value for e in answer.values] == [start / 10]
                assert p.blocks == {"hp1/dhw/block": released}
        assert (await state.load())["blocks"] == {"hp1/dhw/block": released}
    assert stocked.taken_writes == []


async def test_over_plain_nibegw_a_write_seen_ends_no_block(
    stocked: SimPump, gateway: Gateway, tmp_path: Path
) -> None:
    """Activated before a restart, over a route that could tell: over plain NibeGW a write of
    the register seen there may be one from before the block, or this plugin's own, come in
    late. It is reported, and the block stays this plugin's, to restore."""
    events: list[object] = []
    other = OtherClient("127.0.0.1", gateway.ports["read"], gateway.ports["write"])
    await other.start()
    try:
        async with await Database.open(tmp_path / "db.sqlite") as db:
            state = PluginStore(db, "pump")
            active = {"register": 47044, "value": 45.0, "mode": 1}
            await state.save({"blocks": {"hp1/dhw/block": active}})
            p = plugin(gateway, state)
            async with served(p, events):
                other.write(47044, 400)
                await until(lambda: any(isinstance(e, ForeignWrite) for e in events))
                await asyncio.sleep(0.3)
                assert p.blocks == {"hp1/dhw/block": active}
            assert (await state.load())["blocks"] == {"hp1/dhw/block": active}
    finally:
        other.close()


async def test_over_the_gateway_protocol(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    events: list[object] = []
    async with served(p, events) as link:
        assert (await act(link, "cs1/heating.offset", "set", {"value": 3})).stage == (
            "device_accepted"
        )
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        assert stocked.registers[47044] == TIMED
        assert (await act(link, "dhw/block", "release")).stage == "device_accepted"
        stocked.refuse.add(47041)
        assert (await act(link, "dhw/mode", "set", {"value": "lux"})).stage == "device_refused"
        await asyncio.sleep(0.5)
    assert signed(stocked.registers[47011]) == 3
    assert stocked.registers[47044] == 450
    assert not [e for e in events if isinstance(e, ForeignWrite)]  # its own aren't reported


async def act_from(
    link: Link, setting: str, op: Op, params: dict[str, Value], baseline: Value
) -> Fate:
    """The final fate of an act that gives the setting as found, as the executor does."""
    fates = [f async for f in link.act(f"hp1/{setting}", op, params, timeout=20, baseline=baseline)]
    return fates[-1]


def armed(gateway: Gateway) -> list[tuple[int, int, int]]:
    """What the gateway's fail-safe timeout holds armed: each register, the word it expects there,
    and the value its write restores."""
    return sorted(
        (e.register, e.expected, int.from_bytes(e.frame[5:9], "little"))
        for c in clients(gateway)
        for e in c.armed.values()
    )


def clients(gateway: Gateway) -> list[FailsafeClient]:
    """The clients the gateway's fail-safe timeout holds for: here, Thermaestro alone."""
    failsafe = gateway.control.failsafe
    assert failsafe is not None
    return list(failsafe.clients.values())


def triggered(gateway: Gateway) -> dict[int, Outcome]:
    """What the gateway's fail-safe timeout triggered and holds unacknowledged."""
    return {n: o for c in clients(gateway) for n, o in c.triggered.items()}


@pytest.fixture(autouse=True)
def shows_soon(monkeypatch: pytest.MonkeyPatch) -> None:
    """The timeout is shortened here from minutes to a fraction of a second. So is how long the
    gateway takes a write not to show yet, which in fact is always over long before that."""
    monkeypatch.setattr("thermaestro_gateway.failsafe.SHOWS_US", 20_000)


def set_failsafe(gateway: Gateway, us: int) -> None:
    for c in clients(gateway):
        c.failsafe_us = us


async def test_a_restart_is_the_same_client_to_the_gateway(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """The plugin's client id is made once and kept with its state: after a restart, the
    entries the gateway holds are still its own, not another client's."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            fate = await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)
            assert fate.stage == "device_accepted"
        (first,) = failsafe.clients
        assert (await state.load())["failsafe_client"] == first.hex()
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again) as link:
            fate = await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
            assert fate.stage == "device_accepted"
        assert list(failsafe.clients) == [first]
        assert armed(gateway_with_psk) == [(47011, 5, 0xFFFF_FFFC)]


async def test_each_change_arms_the_gateways_failsafe(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Over the protocol with a key, a setting changed and a block activated are armed, to be
    restored to their original values; restored by Thermaestro itself, they are disarmed."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        described = await link.describe(timeout=5)
        unit = next(n for n in described.nodes if n.path == "hp1")
        assert unit.transport is not None
        assert unit.transport.failsafe == "supported"
        offset = await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)
        assert offset.stage == "device_accepted"
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC), (47044, TIMED, 450)]
        back = await act_from(link, "cs1/heating.offset", "set", {"value": -4}, -4)
        assert back.stage == "device_accepted"
        assert (await act(link, "dhw/block", "release")).stage == "device_accepted"
        await until(lambda: not armed(gateway_with_psk))
    assert p.armed == {}


async def test_a_change_the_pump_refused_leaves_the_failsafe_as_it_was(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        stocked.refuse.add(47011)
        refused = await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
        assert refused.stage == "device_refused"
        assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)]


@pytest.mark.parametrize(
    ("meanwhile", "outcome", "found"), [(None, "restored", None), (1, "skipped", 1)]
)
async def test_the_gateway_puts_back_what_a_offline_thermaestro_left(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    meanwhile: int | None,
    outcome: str,
    found: int | None,
) -> None:
    """Thermaestro changes the offset and goes offline: the gateway restores it to its
    original value, or leaves a value someone set meanwhile. Started again, the plugin tells
    the core what the gateway did, and the gateway forgets its report."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
        if meanwhile is not None:
            stocked.registers[47011] = meanwhile  # the pump's menu
        set_failsafe(gateway_with_psk, 200_000)  # the fail-safe timeout, shortened
        await until(lambda: bool(triggered(gateway_with_psk)), 10)
        assert signed(stocked.registers[47011]) == (-4 if meanwhile is None else meanwhile)
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events) as link:
            await until(lambda: any(isinstance(e, FailsafeTriggered) for e in events), 10)
            await until(lambda: not triggered(gateway_with_psk))
        reported = next(e for e in events if isinstance(e, FailsafeTriggered))
        assert (reported.setting, reported.outcome, reported.found) == (
            "hp1/cs1/heating.offset",
            outcome,
            found,
        )
        assert reported.triggered is not None
        assert again.armed == {}


def answers_held(pump: SimPump, register: int) -> Callable[[], None]:
    """The pump takes reads of the register and answers none, until what is returned is called;
    then in the order it took them, as it does."""
    held: list[bytes] | None = []

    class Due(deque[tuple[float, bytes]]):
        def append(self, item: tuple[float, bytes]) -> None:
            frame = item[1]
            of = int.from_bytes(frame[5:7], "little")
            if held is not None and (frame[3], of) == (gateway_nibe.READ_ANSWER, register):
                held.append(frame)
            else:
                super().append(item)

    pump._due = Due()

    def let_go() -> None:
        nonlocal held
        frames, held = held or [], None
        for frame in frames:
            pump._due.append((time.monotonic(), frame))

    return let_go


async def left_with(
    pump: SimPump, gateway: Gateway, tmp_path: Path, *, under_way: bool
) -> tuple[str, int]:
    """Thermaestro is away until the gateway restores the offset, and back when that is `under_way`,
    read and not answered yet, or done. A person then sets it to 1: what they are told, and what
    the pump has in the end."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway, tmp_path, state)
        async with served(p) as link:
            fate = await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)
            if fate.stage != "device_accepted":
                pytest.fail("the offset wasn't changed")
        let_go = answers_held(pump, 47011)
        if not under_way:
            let_go()
        reads = pump.taken_reads.count(47011)
        set_failsafe(gateway, 200_000)  # the fail-safe timeout, shortened
        await until(lambda: pump.taken_reads.count(47011) > reads, 10)
        if not under_way:
            await until(lambda: signed(pump.registers[47011]) == -4, 10)
        again = await over_the_protocol(gateway, tmp_path, state)
        async with served(again) as link:
            *_, written = [f async for f in link.write("hp1/x.nibe.47011", 1, timeout=20)]
            let_go()
            await asyncio.sleep(1.0)
            return written.stage, signed(pump.registers[47011])


async def test_a_persons_write_isnt_undone_by_a_restore_under_way(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Nothing the gateway says by itself shows that it is. Told it was accepted, it stays; or it
    is refused for now."""
    told, holds = await left_with(stocked, gateway_with_psk, tmp_path, under_way=True)
    assert holds == (1 if told == "device_accepted" else -4)


async def test_a_persons_write_after_the_gateways_restore_stays(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    left = await left_with(stocked, gateway_with_psk, tmp_path, under_way=False)
    assert left == ("device_accepted", 1)


async def test_a_triggered_entry_isnt_armed_again_before_its_report_comes(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The reports a WELCOME announces may come a while after it. The gateway refuses an
    entry that triggered until its report is acknowledged, so the plugin waits for them before
    it arms again what it keeps."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
        set_failsafe(gateway_with_psk, 200_000)  # the fail-safe timeout, shortened
        await until(lambda: bool(triggered(gateway_with_psk)), 10)
        on_triggered = TgwClient._on_triggered

        def late(client: TgwClient, report: Any) -> None:
            asyncio.get_running_loop().call_later(0.5, on_triggered, client, report)

        monkeypatch.setattr(TgwClient, "_on_triggered", late)
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events):
            await until(lambda: any(isinstance(e, FailsafeTriggered) for e in events), 10)
            await until(lambda: not triggered(gateway_with_psk))
            client = again._transport
            assert isinstance(client, TgwClient)
            assert await client.reports_in()
        assert "didn't arm" not in caplog.text
        assert again.armed == {}


async def silenced_with_the_block_activated(
    stocked: SimPump, gateway: Gateway, activate: Any
) -> int:
    """The block activated, then Thermaestro offline: the gateway restores the start. How
    many writes the pump has taken by then."""
    await activate()
    assert stocked.registers[47044] == TIMED
    set_failsafe(gateway, 200_000)  # the fail-safe timeout, shortened
    await until(lambda: bool(triggered(gateway)), 10)
    assert stocked.registers[47044] == 450
    return len(stocked.taken_writes)


async def test_a_block_the_gateway_restored_is_released_with_nothing_written(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Started again, the plugin takes the gateway's report in; a release asked before the
    core has heard of it finds the block restored, and writes nothing."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)

        async def activate() -> None:
            async with served(p) as link:
                assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"

        writes = await silenced_with_the_block_activated(stocked, gateway_with_psk, activate)
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events) as link:
            await until(lambda: any(isinstance(e, FailsafeTriggered) for e in events), 10)
            released = await act(link, "dhw/block", "release")
            assert released.stage == "device_accepted", released.detail
            assert (await act(link, "dhw/block", "release")).stage != "device_accepted"  # once
        assert len(stocked.taken_writes) == writes
        assert stocked.registers[47044] == 450


async def test_a_killed_runs_block_the_gateway_restored_is_found_so_by_restore(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The rig is killed with the block activated, and the gateway restores it. `restore`,
    the same client to the gateway, hears its report as the pump is identified: nothing is
    left to restore, nothing is armed again before the report came, and no check is kept
    from starting."""
    gw = NibeGateway(
        host="127.0.0.1",
        protocol="thermaestro-gw",
        control_port=gateway_with_psk.ports["control"],
        read_port=gateway_with_psk.ports["read"],
        psk=PSK_NAME,  # as the command names it: the key itself is given to the test tool
    )
    state = tmp_path / "rig"

    async def yes(question: str) -> bool:
        return True

    bench = Bench(
        gw,
        state=state,
        write=True,
        say=lambda _: None,
        ask=yes,
        psk=TEST_PSK,
        transport_config={"tgw_config": FAST_TGW},
        identify_timeout_s=5,
    )

    async def activate() -> None:
        await bench.open()
        await bench.ready(["dhw/block"], [])
        await bench.consent([], ["dhw/block"])
        await bench.act("dhw/block", "activate", why="a run that is killed")
        # Killed, without putting anything back.
        await bench.executor.stop()
        assert bench._host is not None
        assert bench._tmp is not None
        await bench._host.stop()
        await bench.db.close()
        bench._tmp.cleanup()

    writes = await silenced_with_the_block_activated(stocked, gateway_with_psk, activate)
    said: list[str] = []
    report = await rig_run(
        "restore",
        gw,
        state=state,
        write=True,
        options=Options(),
        say=said.append,
        ask=yes,
        psk=TEST_PSK,
        transport_config={"tgw_config": FAST_TGW},
        identify_timeout_s=5,
    )
    assert not report.failed, said
    assert len(stocked.taken_writes) == writes
    assert report.written == 0
    assert "restore on F1245, firmware 9721R4: nothing was written" in report.table()
    assert "didn't arm" not in caplog.text
    async with await Database.open(state / "rig.db") as db:
        assert await left_changed(db) == []
    audit = [
        json.loads(line) for line in (state / "audit" / "audit.jsonl").read_text().splitlines()
    ]
    reported = [e["outcome"] for e in audit if e["what"] == "setting.failsafe"]
    assert reported == ["restored"]


async def test_a_negative_byte_is_armed_as_the_pump_gives_it(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """A pump may give -2 in an 8-bit register as 0x00FE rather than 0xFFFE: the gateway
    compares words, so the fail-safe timeout is armed again with the pump's word."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": -2}, -4)).stage == (
            "device_accepted"
        )
        assert armed(gateway_with_psk) == [(47011, 0xFFFE, 0xFFFF_FFFC)]
        stocked.registers[47011] = 0x00FE
        after = datetime.now(UTC)
        await link.read(["hp1/cs1/x.nibe.47011"], after=after, timeout=10)
        await until(lambda: armed(gateway_with_psk) == [(47011, 0x00FE, 0xFFFF_FFFC)])


async def test_a_change_cut_off_before_its_write_is_still_restored(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Changing a value Thermaestro set, the entry for it stays armed beside the new one
    until the write is known to be taken. Cut off between the two, the gateway restores the
    setting to its original value from whichever it holds, and the core is notified of just
    that: the
    other entry, finding Thermaestro's own earlier value, says nothing new."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            for value in (3, 5):
                fate = await act_from(link, "cs1/heating.offset", "set", {"value": value}, -4)
                assert fate.stage == "device_accepted"
            assert armed(gateway_with_psk) == [(47011, 5, 0xFFFF_FFFC)]
            reached = asyncio.Event()

            async def cut_off(register: int, raw: int, session: int | None = None) -> WriteOutcome:
                reached.set()
                await asyncio.Event().wait()  # Thermaestro stops here
                raise AssertionError

            p._send_write = cut_off  # type: ignore[method-assign]
            changing = asyncio.create_task(
                act_from(link, "cs1/heating.offset", "set", {"value": 7}, -4)
            )
            await asyncio.wait_for(reached.wait(), 10)
            # The new entry is the lower: it triggers first and finds 5, not its 7.
            assert sorted(n for c in clients(gateway_with_psk) for n in c.armed) == [0, 1]
            assert armed(gateway_with_psk) == [(47011, 5, 0xFFFF_FFFC), (47011, 7, 0xFFFF_FFFC)]
            changing.cancel()
            await asyncio.gather(changing, return_exceptions=True)
        assert signed(stocked.registers[47011]) == 5
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: len(triggered(gateway_with_psk)) == 2, 10)
        assert signed(stocked.registers[47011]) == -4
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events) as link:
            await until(lambda: not triggered(gateway_with_psk), 10)
            await asyncio.sleep(0.3)
        reported = [(e.outcome, e.found) for e in events if isinstance(e, FailsafeTriggered)]
        assert reported == [("restored", None)]
        assert again.armed == {}


@pytest.mark.parametrize("arming", ["refused", "no_answer", "no_entry_left"])
async def test_a_change_the_failsafe_isnt_armed_for_isnt_made(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arming: str,
) -> None:
    """On a route with a fail-safe timeout, a change it doesn't confirm is armed for isn't written:
    the gateway refused it, didn't answer, or has no entry left."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        client = p._transport
        assert isinstance(client, TgwClient)
        assert client.failsafe is not None
        if arming == "no_entry_left":
            client.failsafe = dataclasses.replace(client.failsafe, entries=1)
            other = await act_from(link, "auxiliary/stop_temp", "set", {"value": -10}, 5)
            assert other.stage == "device_accepted"
        else:

            async def arm(entry: int, *args: object) -> Armed | None:
                if arming == "no_answer":
                    return None
                return Armed(entry=entry, result=ArmResult.REFUSED, detail=ArmRefusal.NOT_GRANTED)

            monkeypatch.setattr(client, "arm", arm)
        fate = await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)
        assert fate.stage == "dropped"
        assert "fail-safe" in str(fate.detail)
        assert 47011 not in [r for r, _ in stocked.taken_writes]
        assert all(register != 47011 for register, _, _ in armed(gateway_with_psk))
    assert signed(stocked.registers[47011]) == -4


async def required(link: Link, baseline: Value | None = -4) -> Fate:
    """The final fate of a change the core asks to be made only with the fail-safe timeout
    armed for it (`failsafe_required`): the offset to +3, found at -4."""
    fates = [
        f
        async for f in link.act(
            "hp1/cs1/heating.offset",
            "set",
            {"value": 3},
            timeout=20,
            baseline=baseline,
            failsafe_required=True,
        )
    ]
    return fates[-1]


async def test_a_change_that_needs_the_failsafe_isnt_made_on_a_gateway_without_one(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    async with served(await over_the_protocol(keyed, tmp_path)) as link:
        fate = await required(link)
        unknown = await required(link, baseline=None)  # nothing to restore it to
    for found in (fate, unknown):
        assert (found.stage, found.detail) == (
            "dropped",
            "hp1/cs1/heating.offset: no fail-safe timeout is armed to restore it",
        )
    assert 47011 not in [r for r, _ in stocked.taken_writes]


async def test_a_change_that_needs_the_failsafe_isnt_made_once_its_grant_is_gone(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """A gateway whose fail-safe timeout is no longer granted: dropped, nothing written. With
    the grant, armed and made."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        client = p._transport
        assert isinstance(client, TgwClient)
        granted = client.failsafe
        assert granted is not None
        client.failsafe = None  # the grant gone, as after a session that didn't give it
        assert (await required(link)).stage == "dropped"
        assert 47011 not in [r for r, _ in stocked.taken_writes]
        client.failsafe = granted
        assert (await required(link)).stage == "device_accepted"
        assert [register for register, _, _ in armed(gateway_with_psk)] == [47011]
    assert signed(stocked.registers[47011]) == 3


async def test_a_protected_write_isnt_retried_in_another_session(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway confirms the arm, then drops the write as it shuts down, and the next
    session comes up without the fail-safe timeout: the retry isn't sent there, so nothing
    is written where nothing would restore it. Armed in a session that lasts, it is made."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        client = p._transport
        assert isinstance(client, TgwClient)
        granted, first = client.failsafe, client.session
        run = client._run
        tied: list[int | None] = []

        async def shutting_down(
            token: int, frame: bytes, deadline: float, session: int | None = None
        ) -> tgw._Request:
            if token == gateway_nibe.WRITE_TOKEN and not tied:
                tied.append(session)
                loop = asyncio.get_running_loop()
                request = tgw._Request(0, token, frame, loop.create_future())
                request.final.set_result(tgw._Final(dropped=DropReason.SHUTDOWN))
                client.session += 1  # the next session, without the grant
                client.failsafe = None
                return request
            return await run(token, frame, deadline, session)

        monkeypatch.setattr(client, "_run", shutting_down)
        fate = await required(link)
        assert tied == [first]
        assert (fate.stage, fate.detail) == (
            "dropped",
            "the session its restore was armed in ended",
        )
        assert 47011 not in [r for r, _ in stocked.taken_writes]
        client.failsafe = granted
        assert (await required(link)).stage == "device_accepted"
    assert signed(stocked.registers[47011]) == 3


@pytest.mark.parametrize("lost", ["before_arming", "on_retry"])
async def test_the_blocks_low_start_is_written_only_armed_and_in_its_session(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lost: str,
) -> None:
    """The block's start below plain NibeGW's is safe only while the gateway can restore it.
    The fail-safe timeout's grant gone between choosing it and arming, or the write dropped
    as the gateway shuts down and the next session without the grant: nothing is written.
    With the grant back, the block is activated, armed."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        client = p._transport
        assert isinstance(client, TgwClient)
        granted = client.failsafe
        if lost == "before_arming":
            arm = p._arm

            async def grant_gone(*args: Any) -> tuple[int, bool] | None:
                client.failsafe = None  # the grant gone, the start already chosen
                return await arm(*args)

            monkeypatch.setattr(p, "_arm", grant_gone)
        else:
            run = client._run

            async def shutting_down(
                token: int, frame: bytes, deadline: float, session: int | None = None
            ) -> tgw._Request:
                if token == gateway_nibe.WRITE_TOKEN and client.failsafe is not None:
                    loop = asyncio.get_running_loop()
                    request = tgw._Request(0, token, frame, loop.create_future())
                    request.final.set_result(tgw._Final(dropped=DropReason.SHUTDOWN))
                    client.session += 1  # the next session, without the grant
                    client.failsafe = None
                    return request
                return await run(token, frame, deadline, session)

            monkeypatch.setattr(client, "_run", shutting_down)
        fate = await act(link, "dhw/block", "activate")
        assert fate.stage == "dropped"
        assert 47044 not in [r for r, _ in stocked.taken_writes]
        assert p.blocks == {}
        monkeypatch.undo()
        client.failsafe = granted
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        assert armed(gateway_with_psk) == [(47044, TIMED, 450)]
    assert stocked.registers[47044] == TIMED


async def test_a_report_outlives_a_stop_before_the_core_was_notified(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin stops after taking a report in and before the core heard it: the gateway
    keeps the report, and the plugin started again still knows whose it is."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: bool(triggered(gateway_with_psk)), 10)
        stopping = await over_the_protocol(gateway_with_psk, tmp_path, state)
        reached = asyncio.Event()

        def until_told(send: Send) -> Send:
            async def sending(message: Message) -> None:
                if isinstance(message, FailsafeTriggered):
                    reached.set()
                    await asyncio.Event().wait()  # it stops before the core hears
                await send(message)

            return sending

        events_of = stopping.events
        monkeypatch.setattr(stopping, "events", lambda send: events_of(until_told(send)))
        async with served(stopping):
            await asyncio.wait_for(reached.wait(), 10)
        assert triggered(gateway_with_psk)  # not acknowledged
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events):
            await until(lambda: not triggered(gateway_with_psk), 10)
        reported = [(e.setting, e.outcome) for e in events if isinstance(e, FailsafeTriggered)]
        assert reported == [("hp1/cs1/heating.offset", "restored")]
        assert again.reported == {}


async def test_a_baseline_chosen_anew_is_what_the_failsafe_puts_back(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Nothing is written: the entry is armed again to restore the new baseline, and
    disarmed where the setting is at it already."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        writes = len(stocked.taken_writes)
        assert (await act(link, "cs1/heating.offset", "baseline", {"value": 1})).stage == (
            "device_accepted"
        )
        assert armed(gateway_with_psk) == [(47011, 3, 1)]
        assert (await act(link, "cs1/heating.offset", "baseline", {"value": 3})).stage == (
            "device_accepted"
        )
        assert armed(gateway_with_psk) == []
        assert len(stocked.taken_writes) == writes
    assert p.armed == {}


async def test_a_failsafe_kept_by_an_earlier_version_is_read(tmp_path: Path) -> None:
    """It kept one entry per setting, not a list."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        stored = {"entry": 2, "register": 47011, "expected": 3, "back": 0xFFFF_FFFC}
        await state.save({"failsafe": {"hp1/cs1/heating.offset": stored}})
        p = NibePlugin(NibeGateway(host="127.0.0.1"), state=state)
        await p._restore()
    assert p.armed == {"hp1/cs1/heating.offset": [stored]}


async def test_what_was_kept_and_cant_be_read_is_left_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A damaged record doesn't stop the plugin starting: each part that can't be read is
    left out, and said so, and what can is still taken. A client id that can't be read is
    made anew and kept."""
    block = {"register": 47044, "value": 45.0, "mode": 1}
    entry = {"entry": 1, "register": 47011, "expected": 3, "back": 0xFFFF_FFFC}
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        await state.save(
            {
                "failsafe_client": "not hex",
                "meters": {"40000": {"words": [1], "idle": 0.0}},
                "blocks": {"hp1/dhw/block": block, "hp1/pool1/block": {"register": "47044"}},
                "failsafe": {"hp1/cs1/heating.offset": [entry], "hp1/auxiliary/stop_temp": []},
                "failsafe_reported": {"0": {"path": "hp1/cs1/heating.offset"}},
                "failsafe_disarming": "3",
                "failsafe_may_hold": {"1": []},
            }
        )
        p = NibePlugin(NibeGateway(host="127.0.0.1"), state=state)
        await p._restore()
        assert (await state.load())["failsafe_client"] == p._client_id.hex()
    assert len(p._client_id) == 16
    assert p._restored == {}
    assert p.blocks == {"hp1/dhw/block": block}
    assert p.armed == {"hp1/cs1/heating.offset": [entry]}
    assert (p.reported, p.disarming, p.may_hold) == ({}, set(), {})
    said = [r.getMessage() for r in caplog.records if r.name == plugin_module.__name__]
    assert len([s for s in said if "can't be read" in s]) == 6
    assert any("the counts start over" in s for s in said)


async def uncertain(register: int, raw: int, session: int | None = None) -> WriteOutcome:
    """A write whose outcome isn't known, and that didn't reach the pump."""
    return WriteOutcome(register, raw, WriteResult.UNKNOWN, "no answer", clock.monotonic(), ())


async def test_a_number_still_awaiting_a_report_isnt_given_to_a_new_value(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway restores the offset from one of the setting's entries while the other is
    still under way as Thermaestro returns. A change made before the core is notified gets a
    number of its own: clearing up the old entries leaves it armed."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
            p._send_write = uncertain  # type: ignore[method-assign]
            await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
            assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC), (47011, 5, 0xFFFF_FFFC)]
        stalled: list[tuple[object, Request]] = []
        submit = failsafe._submit

        def stall_entry_1(client: object, request: Request, now: int) -> None:
            if failsafe._current is not None and failsafe._current[1].number == 1:
                stalled.append((client, request))  # its read waits on the bus
            else:
                submit(client, request, now)

        failsafe._submit = stall_entry_1
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: 0 in triggered(gateway_with_psk) and bool(stalled), 10)
        set_failsafe(gateway_with_psk, 900_000_000)
        assert signed(stocked.registers[47011]) == -4
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        reached, deliver = asyncio.Event(), asyncio.Event()

        def until_delivered(send: Send) -> Send:
            async def sending(message: Message) -> None:
                if isinstance(message, FailsafeTriggered) and not deliver.is_set():
                    reached.set()
                    await deliver.wait()
                await send(message)

            return sending

        events_of = again.events
        monkeypatch.setattr(again, "events", lambda send: events_of(until_delivered(send)))
        events: list[object] = []
        async with served(again, events) as link:
            await asyncio.wait_for(reached.wait(), 10)
            fate = await act_from(link, "cs1/heating.offset", "set", {"value": 7}, -4)
            assert fate.stage == "device_accepted"
            for client, request in stalled:  # entry 1 finds 7, not its 5, and leaves it
                submit(client, request, now_us())
            await until(lambda: 1 not in triggered(gateway_with_psk) and not failsafe._current, 10)
            deliver.set()
            await until(lambda: not triggered(gateway_with_psk), 10)
            await asyncio.sleep(0.3)
            assert armed(gateway_with_psk) == [(47011, 7, 0xFFFF_FFFC)]
        reported = [(e.setting, e.outcome) for e in events if isinstance(e, FailsafeTriggered)]
        assert reported == [("hp1/cs1/heating.offset", "restored")]
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: signed(stocked.registers[47011]) == -4, 10)


async def test_an_entry_kept_but_not_armed_in_this_session_is_armed_before_a_change(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway restarted without its state, and arming the entries kept failed: a change
    to a value one of them is for is armed first, and not made while it can't be. They are
    armed again soon, the gateway answering."""
    monkeypatch.setattr(plugin_module, "FAILSAFE_RETRY_S", 0.2)
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
            p._send_write = uncertain  # type: ignore[method-assign]
            await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
        failsafe.clients.clear()
        arm = failsafe.arm

        def refused(client: bytes, msg: Arm, entries: int, failsafe_s: int, now: int) -> Armed:
            return Armed(
                entry=msg.entry, result=ArmResult.REFUSED, detail=ArmRefusal.NOT_GRANTED, id=msg.id
            )

        monkeypatch.setattr(failsafe, "arm", refused)
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again) as link:
            fate = await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
            assert fate.stage == "dropped"
            assert "fail-safe" in str(fate.detail)
            assert signed(stocked.registers[47011]) == 3
            monkeypatch.setattr(failsafe, "arm", arm)
            both = [(47011, 3, 0xFFFF_FFFC), (47011, 5, 0xFFFF_FFFC)]
            await until(lambda: armed(gateway_with_psk) == both, 5)
            fate = await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
            assert fate.stage == "device_accepted"
            assert armed(gateway_with_psk) == [(47011, 5, 0xFFFF_FFFC)]


@pytest.mark.parametrize("disarming", ["refused", "no_answer"])
async def test_a_value_held_taken_as_the_baseline_waits_for_the_gateway_to_disarm(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disarming: str,
) -> None:
    """The value the pump holds chosen as the baseline: refused unless the gateway confirms
    its entry disarmed, and the setting's other entries then left restoring the old one."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        p._send_write = uncertain  # type: ignore[method-assign]
        await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)
        client = p._transport
        assert isinstance(client, TgwClient)

        async def disarm(entry: int) -> Armed | None:
            if disarming == "no_answer":
                return None
            return Armed(entry=entry, result=ArmResult.REFUSED, detail=ArmRefusal.NOT_GRANTED)

        monkeypatch.setattr(client, "disarm", disarm)
        fate = await act(link, "cs1/heating.offset", "baseline", {"value": 3})
        assert fate.stage == "dropped"
        assert "fail-safe" in str(fate.detail)
        assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC), (47011, 5, 0xFFFF_FFFC)]
        assert [k["expected"] for k in p.armed["hp1/cs1/heating.offset"]] == [3, 5]


@pytest.mark.parametrize("answering", [False, True])
async def test_a_refused_baseline_the_gateway_may_hold_is_reported_with_its_restore(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answering: bool,
) -> None:
    """A baseline chosen anew reaches the gateway, but its answer is lost, and so is the
    arming that restores the old one: the change is refused, and the gateway may restore
    the refused baseline. Its restore names that value besides its own, for the core to read
    which it was. Answering again before it times out, the gateway holds the old baseline,
    and the restore is reported as one."""
    monkeypatch.setattr(plugin_module, "FAILSAFE_RETRY_S", 0.2)
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
            client = p._transport
            assert isinstance(client, TgwClient)
            arm, sent = client.arm, [0]

            async def answers_lost(entry: int, *args: Any) -> Armed | None:
                sent[0] += 1
                if sent[0] == 1:
                    await arm(entry, *args)  # it reaches the gateway
                return None

            monkeypatch.setattr(client, "arm", answers_lost)
            fate = await act(link, "cs1/heating.offset", "baseline", {"value": 1})
            assert fate.stage == "dropped"
            assert armed(gateway_with_psk) == [(47011, 3, 1)]
            if answering:
                monkeypatch.setattr(client, "arm", arm)
                await until(lambda: armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)], 5)
                await until(lambda: not p.may_hold)
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: bool(triggered(gateway_with_psk)), 10)
        assert signed(stocked.registers[47011]) == (-4 if answering else 1)
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events):
            await until(lambda: any(isinstance(e, FailsafeTriggered) for e in events), 10)
        reported = next(e for e in events if isinstance(e, FailsafeTriggered))
        assert (reported.outcome, reported.put) == ("restored", [-4] if answering else [-4, 1])
        assert again.may_hold == {}


async def test_a_stop_while_an_arming_is_answered_still_knows_what_the_gateway_may_hold(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thermaestro stops after a baseline chosen anew reached the gateway, before its answer
    came: the entry kept says the new one, which the core never took. What the gateway may
    hold was kept before it was sent, so its restore names both, for the core to read."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
            client = p._transport
            assert isinstance(client, TgwClient)
            arm = client.arm

            async def stopped_waiting(entry: int, *args: Any) -> Armed | None:
                await arm(entry, *args)  # it reaches the gateway
                await asyncio.Event().wait()  # Thermaestro stops before the answer is had
                raise AssertionError

            monkeypatch.setattr(client, "arm", stopped_waiting)
            choosing = asyncio.create_task(
                act(link, "cs1/heating.offset", "baseline", {"value": 1})
            )
            await until(lambda: armed(gateway_with_psk) == [(47011, 3, 1)], 10)
            choosing.cancel()
            await asyncio.gather(choosing, return_exceptions=True)
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: bool(triggered(gateway_with_psk)), 10)
        assert signed(stocked.registers[47011]) == 1
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events):
            await until(lambda: any(isinstance(e, FailsafeTriggered) for e in events), 10)
        reported = next(e for e in events if isinstance(e, FailsafeTriggered))
        assert (reported.outcome, reported.put) == ("restored", [1, -4])


async def test_a_failsafe_granted_later_is_used_from_then_on(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """The gateway had no fail-safe timeout when the plugin started (one updated meanwhile): granted
    in a later session, the unit is described anew as covered, and from then on what is
    changed is armed, and armed again in each new session."""
    failsafe = gateway_with_psk.control.failsafe
    assert failsafe is not None
    gateway_with_psk.control.failsafe = None  # not yet
    events: list[object] = []
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p, events) as link:
        described = await link.describe(timeout=5)
        unit = next(n for n in described.nodes if n.path == "hp1")
        assert unit.transport is not None
        assert unit.transport.failsafe == "unsupported"
        client = p._transport
        assert isinstance(client, TgwClient)
        gateway_with_psk.control.failsafe = failsafe  # the gateway updated
        client._lose_session("the gateway restarted", gone=True)

        def covered() -> bool:
            return any(
                isinstance(e, Described)
                and any(
                    n.path == "hp1" and n.transport and n.transport.failsafe == "supported"
                    for n in e.nodes
                )
                for e in events
            )

        await until(covered, 10)
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)]
        failsafe.clients.clear()  # restarted without its state
        client._lose_session("the gateway restarted", gone=True)
        await until(lambda: armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)], 10)


async def test_a_disarm_the_gateway_didnt_confirm_is_sent_again(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry for a value replaced stays armed at the gateway while its disarm isn't
    confirmed; it is sent again, so the entry can't restore over a value someone sets."""
    monkeypatch.setattr(plugin_module, "FAILSAFE_RETRY_S", 0.2)
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        client = p._transport
        assert isinstance(client, TgwClient)
        disarm, lost = client.disarm, [0]

        async def once_lost(entry: int) -> Armed | None:
            if not lost[0]:
                lost[0] = entry + 1
                return None
            return await disarm(entry)

        monkeypatch.setattr(client, "disarm", once_lost)
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 5}, -4)).stage == (
            "device_accepted"
        )
        assert lost[0]
        # The gateway disarms first, and the plugin hears its answer after: both are waited for.
        await until(
            lambda: armed(gateway_with_psk) == [(47011, 5, 0xFFFF_FFFC)] and not p.disarming, 5
        )


async def test_a_restore_the_pump_refuses_stays_armed(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Written back as found, a setting is disarmed only when the pump takes it: refused,
    the entry for the value it still holds stays."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        stocked.refuse.add(47011)
        back = await act_from(link, "cs1/heating.offset", "set", {"value": -4}, -4)
        assert back.stage == "device_refused"
        assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)]
    assert [k["expected"] for k in p.armed["hp1/cs1/heating.offset"]] == [3]
    assert signed(stocked.registers[47011]) == 3


async def test_a_change_armed_but_not_sent_is_disarmed(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Armed, and then not sent (the route lost before it went out): its entry goes, so it
    can't restore over a value someone sets later."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)

    async def not_connected(register: int, raw: int, session: int | None = None) -> WriteOutcome:
        raise plugin_module.Refused("not connected")

    async with served(p) as link:
        p._send_write = not_connected  # type: ignore[method-assign]
        fate = await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)
        assert fate.stage == "dropped"
        assert "not connected" in str(fate.detail)
        await until(lambda: not armed(gateway_with_psk) and not p.disarming)
    assert p.armed == {}
    assert 47011 not in [r for r, _ in stocked.taken_writes]


@pytest.mark.parametrize(("baseline", "after"), [(1, [(47011, 3, 1)]), (3, [])])
async def test_a_baseline_chosen_between_sessions_reaches_the_gateway_in_the_next(
    stocked: SimPump,
    gateway_with_psk: Gateway,
    tmp_path: Path,
    baseline: int,
    after: list[tuple[int, int, int]],
) -> None:
    """Chosen while no session grants the fail-safe timeout, nothing is sent: once one does, the
    entry is armed to restore the new baseline, or disarmed where the setting is at it."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
            "device_accepted"
        )
        client = p._transport
        assert isinstance(client, TgwClient)
        client.failsafe = None  # between sessions
        chosen = await act(link, "cs1/heating.offset", "baseline", {"value": baseline})
        assert chosen.stage == "device_accepted"
        assert armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)]
        client._lose_session("the gateway restarted", gone=True)
        await until(lambda: armed(gateway_with_psk) == after and not p.disarming, 10)
    assert signed(stocked.registers[47011]) == 3


async def test_a_restore_the_pump_refused_is_armed_again_once_reported(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """The pump refused the gateway's restore: the setting is still Thermaestro's, so the
    core is notified, and the entry is armed again."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
        stocked.refuse.add(47011)
        set_failsafe(gateway_with_psk, 200_000)
        await until(lambda: bool(triggered(gateway_with_psk)), 10)
        set_failsafe(gateway_with_psk, 900_000_000)
        assert signed(stocked.registers[47011]) == 3
        events: list[object] = []
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again, events):
            await until(lambda: not triggered(gateway_with_psk), 10)
            await until(lambda: armed(gateway_with_psk) == [(47011, 3, 0xFFFF_FFFC)], 10)
        reported = [(e.setting, e.outcome) for e in events if isinstance(e, FailsafeTriggered)]
        assert reported == [("hp1/cs1/heating.offset", "refused")]


async def test_entries_the_gateway_holds_and_the_plugin_doesnt_know_are_disarmed(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """What was kept lost an entry (restored from an older copy, say): the gateway's entry
    for it is disarmed in the next session, so it can't restore over a later value."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p) as link:
            assert (await act_from(link, "cs1/heating.offset", "set", {"value": 3}, -4)).stage == (
                "device_accepted"
            )
        await state.save({**(await state.load()), "failsafe": {}})
        again = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(again):
            await until(lambda: not armed(gateway_with_psk), 10)
        assert again.armed == {}


async def test_a_report_the_gateway_was_notified_of_isnt_sent_again(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Stopped after telling the gateway a report was taken in, before that was kept: the
    gateway holds nothing triggered, so the report kept is dropped, not sent to the core
    twice."""
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        report = {
            "path": "hp1/cs1/heating.offset",
            "register": 47011,
            "outcome": "restored",
            "t": "2026-11-22T12:00:00+00:00",
        }
        await state.save({"failsafe_reported": {"0": report}})
        events: list[object] = []
        p = await over_the_protocol(gateway_with_psk, tmp_path, state)
        async with served(p, events):
            await until(lambda: not p.reported, 10)
        assert (await state.load())["failsafe_reported"] == {}
    assert not [e for e in events if isinstance(e, FailsafeTriggered)]


async def test_what_isnt_sent(stocked: SimPump, keyed: Gateway, tmp_path: Path) -> None:
    async with served(await over_the_protocol(keyed, tmp_path)) as link:
        cases: list[tuple[str, Op, dict[str, Value], str]] = [
            ("cs1/heating.offset", "set", {"value": 11}, "outside the register's range"),
            ("cs1/heating.offset", "set", {"value": 1.5}, "isn't a step"),
            ("cs1/heating.offset", "set", {"value": True}, "isn't a number"),
            ("dhw/mode", "set", {"value": "turbo"}, "isn't one of"),
            ("dhw/mode", "set", {"value": 3}, "isn't one of"),
            ("dhw/boost_once", "set", {"value": 1}, "doesn't take set"),
            ("alarm.reset", "cancel", {}, "doesn't take cancel"),
            ("dhw/block", "release", {}, "no block activated by this plugin"),
            ("cs9/heating.offset", "set", {"value": 1}, "no such controlled setting"),
        ]
        for setting, op, params, why in cases:
            fate = await act(link, setting, op, params)
            assert fate.stage == "dropped", setting
            assert why in (fate.detail or ""), (setting, fate.detail)
    assert stocked.taken_writes == []


async def test_a_change_whose_turn_comes_too_late_isnt_sent(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Behind another request for so long that the core may have given up on it, a change
    isn't sent any more. What restores still is, and so is a change whose turn comes in time."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:

        async def held_back(setting: str, op: Op, params: dict[str, Value]) -> Fate:
            async with p._act_lock:  # another request is being carried out
                asked = asyncio.create_task(act_from(link, setting, op, params, -4))
                await asyncio.sleep(0.5)
            return await asked

        in_time = await held_back("cs1/heating.offset", "set", {"value": 3})
        assert in_time.stage == "device_accepted"
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        monkeypatch.setattr(plugin_module, "WRITE_BY_S", 0.2)
        sent = p.writes_sent
        late = await held_back("cs1/heating.offset", "set", {"value": 5})
        assert (late.stage, late.detail) == ("dropped", "its turn came too late: nothing was sent")
        assert p.writes_sent == sent
        assert signed(stocked.registers[47011]) == 3
        released = await held_back("dhw/block", "release", {})
        assert released.stage == "device_accepted"
        restored = await held_back("cs1/heating.offset", "set", {"value": -4})
        assert restored.stage == "device_accepted"
        assert signed(stocked.registers[47011]) == -4


@pytest.mark.xfail(reason="a restoration has no deadline", raises=AssertionError)
async def test_a_restoration_whose_turn_comes_too_late_isnt_sent(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who asked goes by the deadline: past it, the next request may be on its way."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        monkeypatch.setattr(plugin_module, "WRITE_BY_S", 0.2)
        sent = p.writes_sent
        async with p._act_lock:  # another request is being carried out
            asked = asyncio.create_task(act(link, "dhw/block", "release"))
            await asyncio.sleep(0.5)
        assert (await asked).stage == "dropped"
        assert p.writes_sent == sent


@pytest.mark.xfail(reason="its deadline starts as the plugin receives it", raises=AssertionError)
async def test_a_request_received_too_late_isnt_sent(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handed over in time, to a plugin that was busy: it was on its way all that while."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        monkeypatch.setattr(plugin_module, "WRITE_BY_S", 0.2)
        handle = p.handle

        async def behind(request: Message, send: Send) -> None:
            await asyncio.sleep(0.5)
            await handle(request, send)

        monkeypatch.setattr(p, "handle", behind)
        assert (await act(link, "cs1/heating.offset", "set", {"value": 3})).stage == "dropped"
        assert p.writes_sent == 0


@pytest.mark.xfail(reason="only its last register is said", raises=AssertionError)
async def test_an_activation_done_in_part_isnt_said_to_be_refused(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """The mode changed, so it restores one start temperature and lowers another."""
    async with served(await over_the_protocol(keyed, tmp_path)) as link:
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        assert stocked.registers[47044] != 450
        stocked.registers[47041] = 2
        stocked.refuse.add(47043)
        fate = await act(link, "dhw/block", "activate")
        if stocked.registers[47044] != 450:
            pytest.fail("the first part wasn't done")
        assert fate.stage not in ("device_refused", "dropped")


async def test_a_refused_write_and_one_not_retained(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    stocked.refuse.add(47011)
    stocked.not_retained.add(47041)
    async with served(await over_the_protocol(keyed, tmp_path)) as link:
        refused = await act(link, "cs1/heating.offset", "set", {"value": 1})
        dropped = await act(link, "dhw/mode", "set", {"value": "eco"})
    assert (refused.stage, refused.detail) == ("device_refused", "0x6C = 0")
    assert dropped.stage == "device_accepted"  # accepted isn't kept: the core reads it back
    assert stocked.registers[47041] == 1


async def test_the_hot_water_block(stocked: SimPump, keyed: Gateway, tmp_path: Path) -> None:
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        assert stocked.registers[47044] == 350
        assert p.blocks == {"hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}}
        assert (await act(link, "dhw/block", "release")).stage == "device_accepted"
        assert stocked.registers[47044] == 450
        # Accepted isn't applied: kept until the pump's next reading says it is over.
        assert p.blocks["hp1/dhw/block"]["released"]
        await until(lambda: p.blocks == {})
        # A start already as low as the block's: what to restore isn't known.
        stocked.registers[47045] = 350
        stocked.registers[47041] = 0
        fate = await act(link, "dhw/block", "activate")
        assert fate.stage == "dropped"
        assert "already reads 35 °C" in (fate.detail or "")
        # Smart Control has no start of its own.
        stocked.registers[47041] = 4
        fate = await act(link, "dhw/block", "activate")
        assert (fate.stage, fate.detail) == (
            "dropped",
            "Smart Control has no start temperature of its own to lower",
        )
    assert [r for r, _ in stocked.taken_writes] == [47044, 47044]


async def test_whether_the_block_is_in_place(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`dhw/x.nibe.block.held`: true while the start a block of this plugin's lowered reads the
    block's, whatever the mode now: in Economy, whose own start reads as low, and in Smart
    Control, which has none, it is still in place on Normal's; not once someone puts the
    start back. Asked after a time, read anew from the pump; asked after one its readings
    are already newer than, answered from them."""
    p = await over_the_protocol(keyed, tmp_path)
    point = "hp1/dhw/x.nibe.block.held"

    def held() -> object:
        return p.envelope(point).value

    began = datetime.now(UTC)
    async with served(p) as link:
        await until(lambda: held() is False)
        assert point in {pt.path for pt in p.describe().points}
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        await until(lambda: held() is True)
        stocked.registers[47045] = 350

        def in_mode(mode: int) -> bool:
            sample = p._samples.get(47041)
            return sample is not None and sample.words[0] & 0xFF == mode

        for mode in (0, 4, 1):
            stocked.registers[47041] = mode
            await until(lambda: in_mode(mode))  # noqa: B023 - awaited here, in this turn
            assert held() is True
        stocked.registers[47045] = 420
        # An answer stored now to a request taken before is no reading since: the start is
        # asked for anew. Unanswered meanwhile, so no poll stores one taken since: nor one of
        # Luxury's start, whose answer carries Normal's, as a poll may land here.
        stocked.lost[47044] = 1000
        stocked.lost[47043] = 1000
        asked = datetime.now(UTC)
        p._store(47044, (450, 0), clock.monotonic() - 5.0)
        assert await p._read(47043) is None
        anew: list[int] = []
        read = p._read

        async def recorded(register: int, after: float | None = None) -> tuple[int, int] | None:
            if after is not None:
                anew.append(register)
            return await read(register, after)

        monkeypatch.setattr(p, "_read", recorded)
        reading = asyncio.ensure_future(link.read([point], after=asked, timeout=10))
        await until(lambda: 47044 in anew)  # asked for: its answer isn't waited for here
        reading.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await reading
        monkeypatch.undo()
        del stocked.lost[47044], stocked.lost[47043]
        stocked.registers[47044] = 450  # put back at the pump's display
        asked = datetime.now(UTC)
        (now,) = (await link.read([point], after=asked, timeout=10)).values
        assert (now.value, now.quality) == (False, "good")
        stocked.registers[47044] = 350
        await act(link, "dhw/block", "release")
        await until(lambda: held() is False)
        stocked.lost[47044] = 1000  # a pump no longer answering isn't waited for
        found = await asyncio.wait_for(link.read([point], after=began, timeout=10), 2.0)
        assert [(e.value, e.quality) for e in found.values] == [(False, "good")]
        del stocked.lost[47044]


@pytest.mark.parametrize("mode", [1, 0], ids=["normal", "economy_since"])
async def test_an_answer_the_pump_took_before_a_read_is_no_reading_since(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, mode: int
) -> None:
    """A reply that comes in after a read was asked, to a request the pump took before it:
    with the read anew unanswered, neither the start's point nor whether the block is in
    place is given as read since, from the value from before. Blocked in Normal and in
    Economy since, it is Normal's start that has to be read since, not Economy's."""
    p = await over_the_protocol(keyed, tmp_path)
    held, start = "hp1/dhw/x.nibe.block.held", "hp1/dhw/x.nibe.47044"
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        await until(lambda: p.envelope(held).value is True)
        stocked.registers[47041] = mode
        await until(lambda: p._samples[47041].words[0] & 0xFF == mode)
        stocked.lost[47044] = 1000
        stocked.lost[47043] = 1000  # its answer carries Normal's start too
        asked = datetime.now(UTC)
        p._store(47044, (450, 0), clock.monotonic() - 5.0)  # taken before, come in now
        for point in (held, start):  # each start the read waits for, unanswered
            (found,) = (await link.read([point], after=asked, timeout=60)).values
            assert found.quality != "good", (point, found)
        del stocked.lost[47044], stocked.lost[47043]
        (found,) = (await link.read([held], after=asked, timeout=60)).values
        assert (found.value, found.quality) == (True, "good")  # read anew, since


async def test_a_release_the_pump_doesnt_keep_keeps_the_block(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path
) -> None:
    """Accepted, but the start still reads the block's: the block stays this plugin's, held,
    so the core releases it again, and its fail-safe timeout armed; the next release that
    takes ends both."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    point = "hp1/dhw/x.nibe.block.held"
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.not_retained.add(47044)
        assert (await act(link, "dhw/block", "release")).stage == "device_accepted"
        asked = datetime.now(UTC)
        (held,) = (await link.read([point], after=asked, timeout=10)).values
        assert (held.value, held.quality) == (True, "good")
        assert p.blocks["hp1/dhw/block"] == {
            "register": 47044,
            "value": 45.0,
            "mode": 1,
            "released": True,
        }
        assert p.armed  # the fail-safe timeout still restores it
        stocked.not_retained.clear()
        assert (await act(link, "dhw/block", "release")).stage == "device_accepted"
        await until(lambda: p.blocks == {} and not p.armed)
    assert stocked.registers[47044] == 450


@pytest.mark.parametrize("mode", [0, 4], ids=["economy", "smart_control"])
async def test_a_release_in_another_mode_is_read_on_the_start_it_restores(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, mode: int
) -> None:
    """Blocked in Normal, released after the mode changed: whether it is still in place is
    read on Normal's start, which the release restores, not on the one the mode reads now."""
    p = await over_the_protocol(keyed, tmp_path)
    point = "hp1/dhw/x.nibe.block.held"
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47041] = mode
        await until(lambda: p._samples[47041].words[0] & 0xFF == mode)
        stocked.not_retained.add(47044)
        # Asked as the core asks, after the pump accepted the release: a reading taken
        # before then may be one from before the release reached the pump.
        fate = await act(link, "dhw/block", "release")
        assert fate.stage == "device_accepted"
        (held,) = (await link.read([point], after=fate.t, timeout=60)).values
        assert (held.value, held.quality) == (True, "good")
        stocked.not_retained.clear()
        fate = await act(link, "dhw/block", "release")
        assert fate.stage == "device_accepted"
        (held,) = (await link.read([point], after=fate.t, timeout=60)).values
        assert (held.value, held.quality) == (False, "good")
        assert p.blocks == {}
    assert stocked.registers[47044] == 450


@pytest.mark.parametrize("mode", [1, 0], ids=["normal", "economy"])
async def test_a_release_read_gone_is_answered_from_the_start_that_said_so(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, mode: int
) -> None:
    """The release read gone on the start it restored: whether the block is in place is
    answered from that reading, with the mode, which no longer decides it, unanswered. Asked
    as the core asks, after the pump accepted the release."""
    p = await over_the_protocol(keyed, tmp_path)
    point = "hp1/dhw/x.nibe.block.held"
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47041] = mode
        await until(lambda: p._samples[47041].words[0] & 0xFF == mode)
        stocked.lost[47041] = 1000
        fate = await act(link, "dhw/block", "release")
        assert fate.stage == "device_accepted"
        found = await link.read([point], after=fate.t, timeout=60)
        assert [(e.value, e.quality) for e in found.values] == [(False, "good")]
        assert p.blocks == {}
        del stocked.lost[47041]


@pytest.mark.parametrize(
    ("point", "mode", "seen", "deciding"),
    [
        ("hp1/dhw/x.nibe.block.held", 1, True, {47044}),
        ("hp1/dhw/x.nibe.block.held", 0, True, {47044}),
        ("hp1/dhw/temp.start", 1, True, {47041, 47044}),
        ("hp1/dhw/temp.start", 0, True, {47041, 47045}),
        ("hp1/dhw/temp.start", 0, False, {47041, 47045}),
    ],
    ids=["held", "held_economy", "start", "start_economy", "start_mode_changed_unseen"],
)
async def test_a_read_since_asks_only_for_what_decides_the_point(
    stocked: SimPump,
    keyed: Gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    mode: int,
    seen: bool,
    deciding: set[int],
) -> None:
    """A read since a moment asks the pump anew only for the registers that decide the point:
    whether the block is in place, the start it lowered, in any mode; a start by mode, the
    mode and that mode's start, the mode read first, so a mode changed since the last poll
    picks the start it reads now. Each read waits its turn behind the polls: a check that
    read the other modes' starts too outran its window."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        await until(lambda: p.envelope("hp1/dhw/x.nibe.block.held").value is True)
        stocked.registers[47041] = mode
        if seen:
            await until(lambda: p._samples[47041].words[0] & 0xFF == mode)
        asked: list[int] = []
        read = p._read

        async def recorded(register: int, after: float | None = None) -> tuple[int, int] | None:
            if after is not None:
                asked.append(register)
            return await read(register, after)

        monkeypatch.setattr(p, "_read", recorded)
        found = await link.read([point], after=datetime.now(UTC), timeout=60)
        assert [e.quality for e in found.values] == ["good"]
        assert set(asked) <= deciding, asked
        assert len(asked) == len(set(asked)), asked
        if point.endswith("temp.start"):
            start = {1: 45.0, 0: stocked.registers[47045] / 10}[mode]  # the block holds Normal's
            assert found.values[0].value == start


@pytest.mark.parametrize(
    ("taken", "since"),
    [(1.0, True), (-1.0, False), (None, False)],
    ids=["after", "before", "unknown"],
)
async def test_only_when_the_pump_took_it_says_a_reading_is_since(
    stocked: SimPump, gateway: Gateway, taken: float | None, since: bool
) -> None:
    """A reading come in now is since a moment only if the pump took it after that moment;
    one whose route didn't show when the pump took it isn't, whenever it came in. Asked at
    once, before any other reading of the register can come in."""
    p = plugin(gateway)
    point = "hp1/dhw/x.nibe.47044"
    async with served(p):
        await until(lambda: 47044 in p._samples)
        moment = clock.monotonic()
        p._store(47044, (450, 0), None if taken is None else moment + taken)
        assert p._taken_since(point, moment) is since


@pytest.mark.parametrize("released", [False, True], ids=["active", "release_not_kept"])
async def test_a_block_left_on_another_modes_start_is_described_anew_at_the_start(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, released: bool
) -> None:
    """Thermaestro stopped with the block on Normal's start and came back in Economy: the
    block is described anew once the mode is read, so the core moves it, as it would have
    had it seen the mode change. So too where its release was accepted before the stop
    and the start still reads the block's."""
    stocked.registers.update({47041: 0, 47044: 350})
    block: dict[str, object] = {"register": 47044, "value": 45.0, "mode": 1}
    if released:
        block["released"] = True
    events: list[object] = []
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        await state.save({"blocks": {"hp1/dhw/block": block}})
        p = await over_the_protocol(keyed, tmp_path, state)
        async with served(p, events):
            await until(lambda: any(isinstance(e, Described) for e in events))
            [anew] = [e for e in events if isinstance(e, Described)]
            assert [lv.implementation.how for lv in anew.settings] == [
                "Economy's start temperature (47045) lowered to 35.0 °C"
            ]
            await until(lambda: p.envelope("hp1/dhw/x.nibe.block.held").value is True)


async def test_a_release_that_took_before_the_stop_isnt_described_as_a_move(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Released before the stop, and the pump took it: the start reads as found, so the
    block is over, and nothing is described anew for the core to move."""
    stocked.registers.update({47041: 0, 47044: 450})
    block = {"register": 47044, "value": 45.0, "mode": 1, "released": True}
    events: list[object] = []
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        await state.save({"blocks": {"hp1/dhw/block": block}})
        p = await over_the_protocol(keyed, tmp_path, state)
        async with served(p, events):
            await until(lambda: p.blocks == {})
            since = clock.monotonic()
            await until(lambda: p._samples[47041].t > since)  # the mode read again since
            assert p.envelope("hp1/dhw/x.nibe.block.held").value is False
    assert [e for e in events if isinstance(e, Described)] == []


@pytest.mark.parametrize("start", [350, 450], ids=["still_lowered", "restored"])
async def test_a_release_before_the_stop_isnt_settled_from_readings_no_one_can_date(
    stocked: SimPump, gateway: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: int
) -> None:
    """Over a gateway that forwards only the pump's telegrams, no reading says when the
    pump took it, and a reply can come late: a block whose release was accepted before the
    stop stays stored, released, and nothing is described anew for the core to move, from
    either value of its start."""
    only_telegrams(monkeypatch)
    stocked.registers.update({47041: 0, 47044: start})
    block = {"register": 47044, "value": 45.0, "mode": 1, "released": True}
    events: list[object] = []
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        await state.save({"blocks": {"hp1/dhw/block": block}})
        p = plugin(gateway, state)
        async with served(p, events):
            since = clock.monotonic()

            def read_since() -> bool:
                mode, lowered = p._samples.get(47041), p._samples.get(47044)
                return all(s is not None and s.t > since for s in (mode, lowered))

            await until(read_since)
            assert p._samples[47044].taken is None
            assert p.blocks == {"hp1/dhw/block": block}
    assert [e for e in events if isinstance(e, Described)] == []


async def test_a_pushed_value_is_dated_only_by_the_gateways_own_time(
    request: pytest.FixtureRequest, stocked: SimPump, routed: NibePlugin
) -> None:
    """What the pump pushes says when it was sent only where the gateway gives its time;
    over plain NibeGW when it came in doesn't, as it can come in late. A read since of it
    is answered on both routes all the same: over plain NibeGW, by reading it."""
    stocked.log_set = [47044]
    stocked.log_set_interval_s = 0.1
    point = "hp1/dhw/x.nibe.47044"
    async with served(routed) as link:
        await until(lambda: 47044 in routed.pushed)
        dated = request.node.callspec.params["routed"] == "thermaestro-gw"
        await until(lambda: (routed._samples[47044].taken is not None) is dated)
        asked = datetime.now(UTC)
        (found,) = (await link.read([point], after=asked, timeout=30)).values
        assert found.quality == "good", found
        assert routed._samples[47044].taken is not None


async def test_a_released_blocks_start_is_read_where_its_pushes_arent_dated(
    stocked: SimPump, gateway: Gateway, tmp_path: Path
) -> None:
    """Over plain NibeGW only a reading asked for says whether a block released before the
    stop is over, so the start it lowered is read even where the pump pushes it."""
    stocked.log_set = [47044]
    stocked.log_set_interval_s = 0.1
    stocked.registers.update({47041: 1, 47044: 350})  # still lowered: the block stays
    block = {"register": 47044, "value": 45.0, "mode": 1, "released": True}
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        await state.save({"blocks": {"hp1/dhw/block": block}})
        p = plugin(gateway, state)
        async with served(p):
            await until(lambda: 47044 in p.pushed)
            taken = len(stocked.taken_reads)
            await until(lambda: 47044 in stocked.taken_reads[taken:])
            assert p.blocks == {"hp1/dhw/block": block}


async def test_a_released_blocks_start_read_before_the_pump_is_identified_waits(
    gateway: Gateway,
) -> None:
    """A dated reading of the start a released block lowered, come before the pump is
    identified (pushed, over the Thermaestro gateway's route), can't be decoded yet: it is
    stored, and the block waits for a later one."""
    p = plugin(gateway)
    block = {"register": 47044, "value": 45.0, "mode": 1, "released": True}
    p.blocks["hp1/dhw/block"] = block
    p._store(47044, (450, 0), clock.monotonic())
    assert p._samples[47044].words == (450, 0)
    assert p.blocks == {"hp1/dhw/block": block}


@pytest.mark.parametrize("took", [True, False])
async def test_a_release_whose_answer_was_lost_waits_for_a_reading(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, took: bool
) -> None:
    """No 0x6C came: the release may or may not have taken. The block is kept, released,
    until a reading says which: over where it took, still held where it didn't."""
    p = await over_the_protocol(keyed, tmp_path)
    send = p._send_write

    async def lost(register: int, raw: int, *, session: int | None = None) -> WriteOutcome:
        if took:
            await send(register, raw, session=session)
        return WriteOutcome(register, raw, WriteResult.UNKNOWN, "no 0x6C came")

    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        monkeypatch.setattr(p, "_send_write", lost)
        assert (await act(link, "dhw/block", "release")).stage == "unknown"
        monkeypatch.undo()
        if took:
            await until(lambda: p.blocks == {})
        else:
            asked = datetime.now(UTC)
            point = "hp1/dhw/x.nibe.block.held"
            (held,) = (await link.read([point], after=asked, timeout=10)).values
            assert held.value is True
            assert p.blocks["hp1/dhw/block"]["released"]
    assert stocked.registers[47044] == (450 if took else 350)


async def test_a_release_is_confirmed_only_by_a_reading_taken_after_it(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """An answer can come after the release's 0x6C and still carry the start from before it:
    what counts is when the pump took the request, and one the route didn't see doesn't."""
    p = await over_the_protocol(keyed, tmp_path)
    path = "hp1/dhw/block"
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.not_retained.add(47044)  # every reading of its own says the block is in place
        await act(link, "dhw/block", "release")
        since = p._released[path]
        for taken in (since - 1.0, since, None):
            p._store(47044, (450, 0), taken)
            assert p.blocks[path]["released"], taken
        p._store(47044, (450, 0), since + 0.001)
        assert path not in p.blocks


async def test_a_block_moved_waits_for_the_old_start_to_read_restored(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Activated on Normal, the mode now Economy, and the pump accepts Normal's restore but
    keeps the block's start: Economy's isn't lowered, and the block stays on Normal's."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47041] = 0
        stocked.not_retained.add(47044)
        fate = await act(link, "dhw/block", "activate")
        assert (fate.stage, fate.detail) == (
            "dropped",
            "the pump accepted restoring 47044, but it still reads 35",
        )
    assert (stocked.registers[47044], stocked.registers[47045]) == (350, 420)
    assert p.blocks["hp1/dhw/block"]["register"] == 47044


async def test_a_block_left_without_the_failsafe_keeps_what_to_restore(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its start lowered without a fail-safe timeout (35 °C), activated again where one
    would lower it further: the block is still in place, so whatever comes of the
    activation, its release restores the start found before it, never the block's 35."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        monkeypatch.setattr(p, "_timeout", lambda: True)
        fate = await act(link, "dhw/block", "activate")
        assert fate.stage == "dropped"
    assert p.blocks == {"hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}}
    assert stocked.registers[47044] == 350


async def test_a_persons_write_ends_a_block_whose_release_isnt_confirmed(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Their value is theirs: the block and its fail-safe entries are over, so no release
    is sent over it, even of a start that reads as low as the block's."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.not_retained.add(47044)
        await act(link, "dhw/block", "release")
        stocked.not_retained.clear()
        fates = [f async for f in link.write("hp1/x.nibe.47044", 35, timeout=20)]
        assert fates[-1].stage == "device_accepted"
        assert "hp1/dhw/block" not in p.blocks
    assert stocked.registers[47044] == 350


def test_a_start_reads_lowered_only_as_a_block_leaves_it() -> None:
    """Either route's block start, and not the start its release restores: a household's
    own start of 35 °C, kept where the block wrote 15 °C, isn't a block in place."""
    lowered = plugin_module._lowered
    assert lowered(15.0, {"value": 35.0})
    assert lowered(35.0, {"value": 45.0})
    assert not lowered(35.0, {"value": 35.0})
    assert not lowered(44.0, {"value": 44.0})
    assert not lowered(40.0, {"value": 44.0})


async def test_the_start_and_stop_under_standard_names(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """The current mode's; while the block lowers the start, what its release restores;
    none in Smart Control. The pool's as they are."""
    stocked.registers.update({47047: 530, 47048: 500, 47049: 470})
    p = await over_the_protocol(keyed, tmp_path)

    def edges(node: str = "dhw") -> tuple[object, ...]:
        return tuple(p.envelope(f"hp1/{node}/temp.{e}").value for e in ("start", "stop"))

    async with served(p) as link:
        await until(lambda: edges() == (45.0, 50.0))
        await until(lambda: edges("pool1") == (22.0, 28.0))
        points = {pt.path for pt in p.describe().points}
        assert {"hp1/dhw/temp.start", "hp1/dhw/temp.stop", "hp1/pool1/temp.start"} <= points
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        await until(lambda: p.envelope("hp1/dhw/x.nibe.47044").value == 35.0)
        assert edges() == (45.0, 50.0)
        stocked.registers[47041] = 0
        await until(lambda: edges() == (42.0, 47.0))
        stocked.registers[47041] = 4
        await until(lambda: edges() == (None, None))
        assert p.envelope("hp1/dhw/temp.start").why == "Smart Control has no setting of its own"
        stocked.registers[47041] = 1
        await until(lambda: edges() == (45.0, 50.0))
        await act(link, "dhw/block", "release")


async def test_a_blocks_release_outlives_a_restart(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    async with await Database.open(tmp_path / "db.sqlite") as db:
        state = PluginStore(db, "pump")
        async with served(await over_the_protocol(keyed, tmp_path, state)) as link:
            assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        assert stocked.registers[47044] == 350
        assert (await state.load())["blocks"] == {
            "hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}
        }
        again = await over_the_protocol(keyed, tmp_path, state)
        async with served(again) as link:
            assert (await act(link, "dhw/block", "release")).stage == "device_accepted"
            await stored_none(state)  # once a reading says it took
        assert stocked.registers[47044] == 450


async def stored_none(state: PluginStore) -> None:
    """Until the plugin has stored that no block is left."""
    async with asyncio.timeout(10):
        while (await state.load())["blocks"]:
            await asyncio.sleep(0.05)


async def test_the_block_moves_with_the_mode(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Activated on Normal, the mode goes to Economy: release restores Normal's start,
    activation lowers Economy's."""
    events: list[object] = []
    async with served(await over_the_protocol(keyed, tmp_path), events) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47041] = 0
        await until(lambda: any(isinstance(e, Described) for e in events))
        anew = next(e for e in events if isinstance(e, Described))
        assert not anew.complete
        assert [lv.implementation.how for lv in anew.settings] == [
            "Economy's start temperature (47045) lowered to 35.0 °C"
        ]
        await act(link, "dhw/block", "release")
        await act(link, "dhw/block", "activate")
    assert (stocked.registers[47044], stocked.registers[47045]) == (450, 350)


async def test_an_activation_puts_a_stray_block_back_first(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """A block left activated on another mode's start is restored before the next one."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47041] = 0
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
    assert (stocked.registers[47044], stocked.registers[47045]) == (450, 350)
    assert p.blocks == {"hp1/dhw/block": {"register": 47045, "value": 42.0, "mode": 0}}


async def test_a_block_the_pump_refuses_keeps_nothing(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Refused, the block holds nothing, so no release later writes what wasn't changed."""
    p = await over_the_protocol(keyed, tmp_path)
    stocked.refuse.add(47044)
    async with served(p) as link:
        assert (await act(link, "dhw/block", "activate")).stage == "device_refused"
        assert p.blocks == {}
        stocked.refuse.clear()
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
    assert p.blocks == {"hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}}


async def test_a_block_activated_again_and_refused_keeps_what_to_restore(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Still activated when activated again (after a restart, say): a refusal then leaves it
    activated, and what its release restores is still the start found before it."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.refuse.add(47044)
        assert (await act(link, "dhw/block", "activate")).stage == "device_refused"
    assert p.blocks == {"hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}}
    assert stocked.registers[47044] == 350


async def test_a_stray_block_that_cant_be_restored_stops_the_next(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Activated on Normal, the mode now Economy: if Normal's start can't be restored, Economy's
    isn't lowered, and the block stays on Normal's, to be restored later."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47041] = 0
        stocked.refuse.add(47044)
        assert (await act(link, "dhw/block", "activate")).stage == "device_refused"
    assert (stocked.registers[47044], stocked.registers[47045]) == (350, 420)
    assert p.blocks == {"hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}}


async def test_a_block_the_failsafe_isnt_armed_for_keeps_nothing(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        client = p._transport
        assert isinstance(client, TgwClient)

        async def arm(entry: int, *args: object) -> Armed | None:
            return Armed(entry=entry, result=ArmResult.REFUSED, detail=ArmRefusal.NOT_GRANTED)

        monkeypatch.setattr(client, "arm", arm)
        fate = await act(link, "dhw/block", "activate")
        assert fate.stage == "dropped"
        assert "fail-safe" in str(fate.detail)
        assert p.blocks == {}
    assert 47044 not in [r for r, _ in stocked.taken_writes]
    assert stocked.registers[47044] == 450


async def test_a_block_activated_again_the_failsafe_wont_arm_stays_as_it_was(
    stocked: SimPump, gateway_with_psk: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still activated, its entry not confirmed in this session (the gateway restarted, say),
    and the gateway won't arm it: nothing is written, and the block keeps what its release
    restores."""
    p = await over_the_protocol(gateway_with_psk, tmp_path)
    async with served(p) as link:
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        client = p._transport
        assert isinstance(client, TgwClient)

        async def arm(entry: int, *args: object) -> Armed | None:
            return Armed(entry=entry, result=ArmResult.REFUSED, detail=ArmRefusal.NOT_GRANTED)

        monkeypatch.setattr(client, "arm", arm)
        p._confirmed.clear()
        fate = await act(link, "dhw/block", "activate")
        assert fate.stage == "dropped"
        assert "fail-safe" in str(fate.detail)
        assert p.blocks == {"hp1/dhw/block": {"register": 47044, "value": 45.0, "mode": 1}}
    assert [r for r, _ in stocked.taken_writes] == [47044]
    assert stocked.registers[47044] == TIMED


async def test_a_stray_block_restored_meanwhile_isnt_written_again(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Activated on Normal, someone set Normal's start, and the mode went to Economy: only
    Economy's start is written, and Normal's is left as they set it."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        await act(link, "dhw/block", "activate")
        stocked.registers[47044] = 460
        stocked.registers[47041] = 0
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
    assert [r for r, _ in stocked.taken_writes] == [47044, 47045]
    assert (stocked.registers[47044], stocked.registers[47045]) == (460, UNTIMED)
    assert p.blocks == {"hp1/dhw/block": {"register": 47045, "value": 42.0, "mode": 0}}


async def test_a_block_isnt_activated_on_a_mode_or_start_it_cant_read(
    stocked: SimPump, keyed: Gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mode says which start the block lowers, and the start what its release
    restores: unread, or no good value, nothing is written."""
    p = await over_the_protocol(keyed, tmp_path)
    read = p._read

    async def mode_unread(register: int, after: float | None = None) -> tuple[int, int] | None:
        if register == 47041 and after is not None:
            return None
        return await read(register, after)

    async with served(p) as link:
        monkeypatch.setattr(p, "_read", mode_unread)
        fate = await act(link, "dhw/block", "activate")
        assert (fate.stage, fate.detail) == ("dropped", "47041 can't be read now")
        monkeypatch.setattr(p, "_read", read)
        stocked.registers[47044] = 0x8000
        fate = await act(link, "dhw/block", "activate")
        assert (fate.stage, fate.detail) == ("dropped", "47044 gives no good value now")
    assert stocked.taken_writes == []
    assert p.blocks == {}


async def test_a_setting_writes_only_its_own_registers(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """The last check before a write: a register outside the setting, one never written, or a
    value the register can't take is refused, and nothing is sent; nor without a route."""
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p):
        spec = p._specs()["hp1/cs1/heating.offset"]
        with pytest.raises(plugin_module.Refused, match="isn't one hp1/cs1/heating"):
            await p._write(spec, 47041, 0)
        touches = [*spec.setting.touches, "x.nibe.47137"]
        wider = dataclasses.replace(
            spec, setting=spec.setting.model_copy(update={"touches": touches})
        )
        with pytest.raises(plugin_module.Refused, match="47137 is never written"):
            await p._write(wider, 47137, 1)
        with pytest.raises(plugin_module.Refused, match="outside the register's range"):
            await p._write(spec, 47011, 99)
    assert stocked.taken_writes == []
    with pytest.raises(plugin_module.Refused, match="not connected"):
        await (await over_the_protocol(keyed, tmp_path))._send_write(47011, 0)


async def test_another_clients_write_is_reported(stocked: SimPump, gateway: Gateway) -> None:
    events: list[object] = []
    other = OtherClient("127.0.0.1", gateway.ports["read"], gateway.ports["write"])
    await other.start()
    try:
        async with served(plugin(gateway), events):
            other.write(47011, 0xFFFF_FFFE)
            await until(lambda: any(isinstance(e, ForeignWrite) for e in events))
            await asyncio.sleep(0.3)
    finally:
        other.close()
    foreign = [e for e in events if isinstance(e, ForeignWrite)]
    assert [(e.unit, e.datapoint, e.value) for e in foreign] == [("hp1", "x.nibe.47011", -2)]


@pytest.fixture
async def keyed_and_plain(stocked: SimPump, tmp_path: Path) -> AsyncIterator[Gateway]:
    """A gateway with a key whose plain write port still takes writes, as a household's
    may while another program writes through it."""
    gateway = Gateway(
        Config(
            serial_port=stocked.end.path,
            listen="127.0.0.1",
            read_port=0,
            write_port=0,
            control_port=0,
            psk=TEST_PSK,
            plain_writes=True,
            state_file=tmp_path / "failsafe.json",
        )
    )
    await gateway.start()
    stocked.start()
    try:
        yield gateway
    finally:
        await stocked.stop()
        await gateway.close()


@pytest.mark.parametrize(
    ("word", "ends"),
    [(400, True), (TIMED, False), (450, False)],
    ids=["someone-elses-value", "the-holds-own", "what-its-release-puts-back"],
)
async def test_another_clients_value_ends_a_hold_and_disarms_its_entries(
    stocked: SimPump, keyed_and_plain: Gateway, tmp_path: Path, word: int, ends: bool
) -> None:
    """Someone else's start temperature written while the block holds: the block is over and
    the gateway no longer holds its entry, so a fail-safe timeout never writes over that
    value, and a person may write the register again. The block's own value, or the one its
    release restores (a fail-safe timeout's restore, as its report says), leaves both as they
    were."""
    gateway = keyed_and_plain
    p = await over_the_protocol(gateway, tmp_path)
    events: list[object] = []
    other = OtherClient("127.0.0.1", gateway.ports["read"], gateway.ports["write"])
    await other.start()
    try:
        async with served(p, events) as link:
            assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
            assert armed(gateway) == [(47044, TIMED, 450)]
            other.write(47044, word)
            await until(lambda: any(isinstance(e, ForeignWrite) for e in events))
            if ends:
                await until(lambda: not p.blocks and not armed(gateway))
                fates = [f async for f in link.write("hp1/x.nibe.47044", 44, timeout=20)]
                assert fates[-1].stage == "device_accepted"
            else:
                await asyncio.sleep(0.5)
                assert "hp1/dhw/block" in p.blocks
                assert armed(gateway) == [(47044, TIMED, 450)]
    finally:
        other.close()


async def test_a_persons_write_of_the_pumps_own_settings(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Any writable register, even one no setting writes, read back though no point describes
    it; never the word order, a register a block has activated, or a value it doesn't take."""
    stocked.registers[47134] = 0  # the hot-water period, as NibePi's learning left it
    p = await over_the_protocol(keyed, tmp_path)
    async with served(p) as link:
        assert "write" in p.features

        async def write(point: str, value: float) -> Fate:
            return [f async for f in link.write(f"hp1/{point}", value, timeout=20)][-1]

        accepted = await write("x.nibe.47134", 30)
        assert accepted.stage == "device_accepted"
        back = await link.read(["hp1/x.nibe.47134"], after=accepted.t, timeout=10)
        assert (back.values[0].value, back.values[0].quality) == (30, "good")
        assert (await act(link, "dhw/block", "activate")).stage == "device_accepted"
        cases = [
            ("x.nibe.48852", 1, "the word order other clients decode by is never written"),
            ("x.nibe.47044", 30, "hp1/dhw/block has it now"),
            ("x.nibe.47011", 11, "outside the register's range"),
            ("x.nibe.40004", 1, "read-only"),
            ("x.nibe.1", 1, "not one of the pump's registers"),
            ("cs1/heating.offset", 1, "not one of the pump's registers"),
        ]
        for point, value, why in cases:
            fate = await write(point, value)
            assert fate.stage == "dropped", point
            assert why in (fate.detail or ""), (point, fate.detail)
    assert stocked.registers[47134] == 30
    assert [r for r, _ in stocked.taken_writes] == [47134, 47044]


async def test_writes_wait_for_a_route_that_has_them() -> None:
    """Writing isn't built for Modbus TCP: an S-series pump's plugin doesn't offer it."""
    s = NibePlugin(NibeGateway(protocol="modbus-tcp", host="192.0.2.30", model="S1255"))
    assert "write" not in s.features


async def test_nothing_is_written_unasked(stocked: SimPump, keyed: Gateway, tmp_path: Path) -> None:
    async with served(await over_the_protocol(keyed, tmp_path)):
        stocked.registers[47041] = 0  # what the block follows changes
        await asyncio.sleep(2.0)
    assert stocked.taken_writes == []


# --- With the executor --------------------------------------------------------------------


READ = (
    "cs1/x.nibe.47011",
    "cs1/x.nibe.47394",
    "dhw/x.nibe.47041",
    "x.nibe.47137",
    "auxiliary/x.nibe.47376",
)


def good(core: Core, point: str) -> bool:
    found = core.values.latest.get(Key("pump", f"hp1/{point}"))
    return found is not None and found.quality == "good"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


async def daemon(
    tmp_path: Path,
    gateway: Gateway,
    settings: dict[str, Any],
    started: Any,
    prepare: Any = None,
    *,
    plain: bool = False,
) -> None:
    """Thermaestro run against the gateway: over the Thermaestro gateway protocol, with its
    key, or over plain NibeGW."""
    lay = Layout(tmp_path / "config", tmp_path / "state")
    lay.config.mkdir()
    lay.startup.write_text(
        f'[web]\nlisten = "127.0.0.1"\nport = {free_port()}\nhttps_port = {free_port()}\n'
    )
    lay.state.mkdir(mode=0o700)
    route: dict[str, Any] = {"host": "127.0.0.1", "read_port": gateway.ports["read"]}
    if plain:
        route["write_port"] = gateway.ports["write"]
    else:
        await SecretStore(lay.secrets).set("nibe.psk", TEST_PSK.hex())
        route |= {
            "protocol": "thermaestro-gw",
            "control_port": gateway.ports["control"],
            "psk": "nibe.psk",
        }
    async with await Database.open(lay.database) as db:
        await db.put(Plugin(plugin="nibe", config=route), "pump")
        # The household has confirmed the pump's built-in schedule and price adaption are off.
        confirmed = {f"pump:hp1/{lv}": (SCHEDULE, PRICED) for lv in settings}
        await db.put(
            Control(
                settings={f"pump:hp1/{k}": v for k, v in settings.items()}, confirmed_off=confirmed
            )
        )
        if prepare is not None:
            await prepare(db)

    def factory(context: Any) -> NibePlugin:
        return NibePlugin(
            NibeGateway.model_validate(dict(context.config)),
            state=context.state,
            secrets=context.secrets,
            transport_config={"plain_config": FAST_PLAIN} if plain else {"tgw_config": FAST_TGW},
            identify_timeout_s=5,
            health_interval_s=0.5,
        )

    stop = asyncio.Event()

    async def then(core: Core) -> None:
        try:
            async with asyncio.timeout(20):  # the points the settings read back and rest on
                while not all(good(core, p) for p in READ):
                    await asyncio.sleep(0.05)
            await started(core)
        finally:
            stop.set()

    await asyncio.wait_for(
        run(lay, stop=stop, factories={"nibe": factory}, started=then, flush_s=0.2), 120
    )


async def test_the_executor_active_and_restoring(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    outcomes: dict[str, str] = {}

    async def started(core: Core) -> None:
        requests: list[tuple[str, str, Op, dict[str, Value]]] = [
            ("offset", "cs1/heating.offset", "set", {"value": -1}),  # 3 steps from its -4
            ("block", "dhw/block", "activate", {}),
            ("smart", "dhw/mode", "set", {"value": "smart"}),
            ("eco", "dhw/mode", "set", {"value": "eco"}),
            ("reset", "alarm.reset", "start", {}),
        ]
        for name, setting, op, params in requests:
            result = await core.executor.act(f"pump:hp1/{setting}", op, params, who="planner")
            outcomes[name] = f"{result.outcome}: {result.detail}"
        # The mode changed under the block: it moves to Economy's start.
        async with asyncio.timeout(20):
            while stocked.registers[47045] != 350 or stocked.registers[47044] != 450:
                await asyncio.sleep(0.1)

    await daemon(
        tmp_path,
        keyed,
        {
            "cs1/heating.offset": "control",
            "dhw/block": "control",
            "dhw/mode": "control",
            "alarm.reset": "control",
        },
        started,
    )
    assert outcomes["offset"] == "verified: None"
    assert outcomes["block"].startswith("awaiting_effect")
    assert outcomes["smart"] == "refused: 'smart' isn't one of eco, normal, lux"
    assert outcomes["eco"] == "verified: None"
    assert outcomes["reset"] == "refused: only a person may use this controlled setting"
    # Stopping put everything back as it was found.
    assert signed(stocked.registers[47011]) == -4
    assert stocked.registers[47041] == 1
    assert (stocked.registers[47044], stocked.registers[47045]) == (450, 420)
    assert 45171 not in [r for r, _ in stocked.taken_writes]


async def test_the_room_control_must_be_off(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    stocked.registers[47394] = 1
    outcomes: list[str] = []

    async def started(core: Core) -> None:
        result = await core.executor.act(
            "pump:hp1/cs1/heating.offset", "set", {"value": 1}, who="planner"
        )
        outcomes.append(f"{result.outcome}: {result.detail}")

    await daemon(tmp_path, keyed, {"cs1/heating.offset": "control"}, started)
    assert outcomes == ["refused: hp1/cs1/x.nibe.47394 == 0 doesn't hold"]
    assert stocked.taken_writes == []


async def test_over_plain_nibegw_shadow_decides_and_active_is_refused(
    stocked: SimPump, gateway: Gateway, tmp_path: Path
) -> None:
    """Shadow decides on what plain NibeGW offers, as it would over a gateway that can make
    the change, so it can be tried out; Active is refused, with why, and nothing written."""
    outcomes: list[str] = []

    async def started(core: Core) -> None:
        for setting in ("cs1/heating.offset", "dhw/mode"):
            params: dict[str, Value] = {"value": -1 if "offset" in setting else "eco"}
            result = await core.executor.act(f"pump:hp1/{setting}", "set", params, who="planner")
            outcomes.append(f"{result.outcome}: {result.detail}")

    modes = {"cs1/heating.offset": "shadow", "dhw/mode": "control"}
    await daemon(tmp_path, gateway, modes, started, plain=True)
    assert outcomes[0].startswith("shadowed")
    assert outcomes[1] == f"refused: {plugin_module.PLAIN_READS_ONLY}"
    assert stocked.taken_writes == []


async def test_shadow_sends_nothing(stocked: SimPump, gateway: Gateway, tmp_path: Path) -> None:
    outcomes: list[str] = []

    async def started(core: Core) -> None:
        requests: list[tuple[str, Op, dict[str, Value]]] = [
            ("cs1/heating.offset", "set", {"value": -1}),  # 3 steps from its -4
            ("dhw/block", "activate", {}),
            ("dhw/mode", "set", {"value": "eco"}),
            ("auxiliary/stop_temp", "set", {"value": -20}),
            ("auxiliary/max_power", "set", {"value": 3.5}),
        ]
        for setting, op, params in requests:
            result = await core.executor.act(f"pump:hp1/{setting}", op, params, who="planner")
            outcomes.append(result.outcome)

    shadow = (
        "cs1/heating.offset",
        "dhw/block",
        "dhw/mode",
        "auxiliary/stop_temp",
        "auxiliary/max_power",
    )
    await daemon(tmp_path, gateway, dict.fromkeys(shadow, "shadow"), started, plain=True)
    assert outcomes == ["shadowed"] * 5
    assert stocked.taken_writes == []


def test_settings_tried_on_a_pump_are_verified_on_that_model_and_firmware_only() -> None:
    """What the pump test tool showed on a real pump counts for that model on that
    firmware; elsewhere, and where the firmware isn't known, as documented."""
    maps = load("bus")
    f1245, f1155 = maps.model("F1245"), maps.model("F1155")
    documented = Knowledge[bool](value=True, known="documented", basis="a manual")
    for path in ("cs1/heating.offset", "dhw/mode", "dhw/block", "dhw/boost_once"):
        found = profile.tried(path, f1245, "9721R4", documented)
        assert (found.known, found.value) == ("verified", True)
        assert "F1245, firmware 9721R4" in str(found.basis)
        assert profile.tried(path, f1155, "9721R4", documented) == documented
        assert profile.tried(path, f1245, "9800R1", documented) == documented
        assert profile.tried(path, f1245, None, documented) == documented
    # Only climate system 1's offset was tried.
    assert profile.tried("cs2/heating.offset", f1245, "9721R4", documented) == documented
    assert profile.tried("auxiliary/stop_temp", f1245, "9721R4", documented) == documented


async def test_a_pool_block_left_by_an_earlier_version_is_released(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """An earlier version switched pool heating off and kept the block: the setting is offered
    again for its release only, and goes once released. Switched on meanwhile by someone
    else, it is let be: nothing is written."""
    for meanwhile, writes in ((0, [(48094, 1)]), (1, [])):
        async with await Database.open(tmp_path / f"db{meanwhile}.sqlite") as db:
            state = PluginStore(db, "pump")
            await state.save({"blocks": {"hp1/pool1/block": {"register": 48094, "value": 1}}})
            stocked.registers[48094] = meanwhile
            stocked.taken_writes.clear()
            p = await over_the_protocol(keyed, tmp_path, state)
            async with served(p) as link:
                offered = {lv.path for lv in (await link.describe(timeout=5)).settings}
                assert "hp1/pool1/block" in offered
                refused = await act(link, "pool1/block", "activate")
                assert (refused.stage, refused.detail) == (
                    "dropped",
                    "no longer activated; offered only to release what was activated before",
                )
                assert (await act(link, "pool1/block", "release")).stage == "device_accepted"
                await stored_none(state)  # once a reading says it took
                after = {lv.path for lv in (await link.describe(timeout=5)).settings}
                assert "hp1/pool1/block" not in after
            assert stocked.registers[48094] == 1
            assert [(r, v) for r, v in stocked.taken_writes] == writes


async def test_an_upgrade_puts_back_a_pool_block_an_earlier_version_left(
    stocked: SimPump, keyed: Gateway, tmp_path: Path
) -> None:
    """Thermaestro stopped uncleanly with pool heating switched off, and starts again as a
    version without the pool block: the active claim and the plugin's block both settle, the
    heating on again. Switched on meanwhile by someone else, it is left as it is."""
    from thermaestro.core.executor import Claim, _store_claim

    ref = "pump:hp1/pool1/block"
    for meanwhile in (0, 1):
        stocked.registers[48094] = meanwhile
        stocked.taken_writes.clear()

        async def left_active(db: Database) -> None:
            claim = Claim(ref, 1.0, None, "control", active=True, last_t=1.0)
            await db.run(lambda t: _store_claim(t, claim))
            blocks = {"hp1/pool1/block": {"register": 48094, "value": 1}}
            await PluginStore(db, "pump").save({"blocks": blocks})

        async def started(core: Core) -> None:
            async with asyncio.timeout(30):
                while (claim := core.executor.claims.get(ref)) is None or claim.changed:
                    await asyncio.sleep(0.1)
            assert core.executor.all_restored([ref])

        (tmp_path / str(meanwhile)).mkdir()
        await daemon(
            tmp_path / str(meanwhile), keyed, {"pool1/block": "control"}, started, left_active
        )
        assert stocked.registers[48094] == 1
        assert [(r, v) for r, v in stocked.taken_writes] == ([(48094, 1)] if meanwhile == 0 else [])
