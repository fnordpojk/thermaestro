"""A block its client left behind is released, and that is tried again until it is read to have come
of it. Once its client is back, the block is the client's (docs/gateway-protocol.md §15)."""

import json
import os
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest
from test_failsafe import (
    LASTING,
    RIG,
    THERMAESTRO,
    A,
    B,
    Client,
    Pump,
    S,
    arm,
    asking,
    make,
)
from test_last_write import NO_ANSWER, RESTORED, write
from test_power_loss import answered, takes, told_now
from test_power_loss import says as answers
from test_seen import SKIPPED, reads, says
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.control import Control
from thermaestro_gateway.failsafe import RELEASE_AGAIN_US

BLOCK = 47387
FREE, BLOCKED, ELSE = 1, 0, 2
UNVERIFIED = p.TriggeredOutcome.UNVERIFIED
ARMED = (p.ArmResult.ARMED, 0)
BUSY = (p.ArmResult.REFUSED, p.ArmRefusal.TRIGGERED)
RELEASE = p.Option.u8(p.Tag.RELEASE | p.CRITICAL, 1)
GONE = 400 * S
"""Its client, last heard at 2 s, has been gone for its 300."""


class Registers(dict[int, int]):
    """What the pump holds. The next `lost` writes are accepted, and nothing comes of them."""

    lost = 0

    def __setitem__(self, register: int, value: int) -> None:
        if self.lost > 0:
            self.lost -= 1
        else:
            super().__setitem__(register, value)


class Deaf(Pump):
    """It never answers a reading of these registers."""

    deaf: frozenset[int] = frozenset()

    def _said(self, answer: bytes, now_us: int) -> None:
        payload = nibe.parse_telegram(answer).payload
        reading = answer[3] == nibe.READ_ANSWER
        if not (reading and int.from_bytes(payload[:2], "little") in self.deaf):
            super()._said(answer, now_us)


def block(entry: int = 0, register: int = BLOCK) -> p.Arm:
    return replace(arm(entry, register, BLOCKED, FREE), options=(RELEASE,))


def activates(client: Client, pump: Pump, at: int, msg: p.Arm | None = None) -> None:
    msg = msg or block()
    assert answered(client, msg, at) == ARMED
    client.send(write(msg.expected, msg.register), at)
    pump.cycle(at)
    assert pump.registers[msg.register] == msg.expected


def left(state: Path | None = None) -> tuple[Control, Deaf]:
    """Thermaestro has activated a block, and is gone."""
    control = make(state)
    pump = Deaf(control, Registers({BLOCK: FREE}))
    activates(Client(control, A, 0, asking(300)), pump, 2 * S)
    pump.writes.clear()
    return control, pump


def back(control: Control, at: int, addr: tuple[str, int] = B) -> Client:
    return Client(control, addr, at, asking(300), LASTING)


def outcomes(control: Control, at: int) -> list[int]:
    return [r.outcome for r in control.failsafe.reports(THERMAESTRO, at)]  # type: ignore[union-attr]


def test_the_gateway_says_that_it_does_this() -> None:
    features = p.find(Client(make(), A, 0).welcome.options, p.Tag.FEATURES)
    assert features is not None
    assert p.Feature.RELEASES in p.Feature(features.as_int())


# --- What is released ----------------------------------------------------------------------------


def test_it_is_released_and_read_to_be() -> None:
    control, pump = left()
    pump.run(GONE, GONE + 3 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([(BLOCK, FREE)], [UNVERIFIED])
    assert told_now(control) == (0, 1)
    pump.run(GONE + 4 * S, GONE + 20 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([(BLOCK, FREE)], [RESTORED])
    pump.registers[BLOCK] = BLOCKED  # someone's, now
    pump.run(GONE + 21 * S, GONE + 2000 * S)
    assert pump.writes == [(BLOCK, FREE)]


@pytest.mark.parametrize("lost", [1, 3, 6])
def test_it_is_tried_again_until_something_comes_of_it(lost: int) -> None:
    control, pump = left()
    pump.registers.lost = lost  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 2000 * S)
    assert pump.writes == [(BLOCK, FREE)] * (lost + 1)
    assert pump.registers[BLOCK] == FREE
    assert outcomes(control, GONE) == [RESTORED]


def test_also_where_the_pump_refuses_or_doesnt_answer_for_a_while() -> None:
    for how in ("refuses", "silent"):
        control, pump = left()
        setattr(pump, how, True)
        pump.run(GONE, GONE + 300 * S)
        assert pump.registers[BLOCK] == BLOCKED
        setattr(pump, how, False)
        pump.run(GONE + 301 * S, GONE + 1500 * S)
        assert (pump.registers[BLOCK], outcomes(control, GONE)) == (FREE, [RESTORED])


def test_ever_less_often_but_never_less_than_every_quarter_of_an_hour() -> None:
    control, pump = left()
    pump.registers.lost = 1000  # type: ignore[attr-defined]
    at, written, times = GONE, 0, list[int]()
    while at < GONE + 20_000 * S:
        pump.run(at, at)
        if len(pump.writes) > written:
            written = len(pump.writes)
            times.append(at)
        at += S
    waits = [b - a for a, b in pairwise(times)]
    assert waits == sorted(waits)
    first, most = RELEASE_AGAIN_US
    assert waits[0] <= first + 5 * S
    assert most <= waits[-1] <= most + 5 * S
    assert outcomes(control, at) == [UNVERIFIED]


def test_whoever_wrote_the_same_since() -> None:
    """Whose it is can't be told, and left there it does harm."""
    control, pump = left()
    rig = Client(control, B, 3 * S, asking(300), client=RIG)
    rig.send(write(BLOCKED, BLOCK), 3 * S)
    pump.cycle(3 * S)
    pump.writes.clear()
    pump.run(GONE, GONE + 20 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([(BLOCK, FREE)], [RESTORED])


def test_an_entry_that_doesnt_say_it_only_releases_is_tried_once() -> None:
    """And isn't restored where another has written since: that rule is for blocks alone."""
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    activates(Client(control, A, 0, asking(300)), pump, 2 * S, arm(0, BLOCK, BLOCKED, FREE))
    Client(control, B, 3 * S, client=RIG).send(write(BLOCKED, BLOCK), 3 * S)
    pump.cycle(3 * S)
    pump.writes.clear()
    pump.run(GONE, GONE + 2000 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([], [NO_ANSWER])


# --- What isn't ----------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", [b"\x00", None])
def test_nor_is_one_the_pump_hasnt_said_it_accepted(answer: bytes | None) -> None:
    """Someone else's is there then, for all that is known here."""
    control = make()
    client, pump = Client(control, A, 0, asking(300)), Pump(control, Registers({BLOCK: BLOCKED}))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    takes(control, nibe.WRITE_TOKEN, 2 * S)
    if answer is not None:
        answers(control, nibe.WRITE_ANSWER, answer, 2 * S + 1000)
    # Its own word for it goes too, as another writes the same after it.
    pump.run(20 * S, 21 * S)
    Client(control, B, 22 * S, client=RIG).send(write(BLOCKED, BLOCK), 22 * S)
    pump.cycle(22 * S)
    pump.writes.clear()
    pump.run(GONE, GONE + 100 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([], [NO_ANSWER])


def test_nor_one_the_pump_said_was_another_since() -> None:
    """Once its own can't but show: `test_shown.py`."""
    control, pump = left()
    says(pump, ELSE, 30 * S, BLOCK)
    pump.run(GONE, GONE + 100 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([], [NO_ANSWER])


def test_nor_once_it_says_so_with_the_release_waiting() -> None:
    control, pump = left()
    control.tick(GONE)
    pump.cycle(GONE, (nibe.READ_TOKEN,))
    says(pump, ELSE, GONE + 1, BLOCK)
    pump.run(GONE + S, GONE + 100 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([], [NO_ANSWER])


def test_what_is_there_instead_stands() -> None:
    control, pump = left()
    pump.registers[BLOCK] = ELSE
    pump.run(GONE, GONE + 100 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([], [SKIPPED])


# --- Each in its turn ----------------------------------------------------------------------------


def test_a_register_that_never_answers_keeps_no_other_waiting() -> None:
    control = make()
    others = {BLOCK + n: BLOCKED for n in range(1, 4)}
    pump = Deaf(control, Registers({BLOCK: FREE, **dict.fromkeys(others, FREE)}))
    client = Client(control, A, 0, asking(300))
    for n in range(4):
        activates(client, pump, (2 + n) * S, block(n, BLOCK + n))
    pump.writes.clear()
    pump.deaf = frozenset({BLOCK})
    pump.registers.lost = 1  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 200 * S)
    assert {register for register, _ in pump.writes} == set(others)
    assert all(pump.registers[register] == FREE for register in others)
    assert outcomes(control, GONE) == [RESTORED] * 3
    assert told_now(control) == (1, 3)  # nothing was written there, so nothing is reported
    pump.deaf = frozenset()
    pump.run(GONE + 201 * S, GONE + 1300 * S)
    assert (pump.registers[BLOCK], outcomes(control, GONE)) == (FREE, [RESTORED] * 4)


# --- Handed over ---------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["read waits", "read taken", "write waits"])
def test_a_client_that_is_back_has_it_at_once_where_nothing_was_written(step: str) -> None:
    """What the pump hasn't taken is withdrawn: the client is told that the entry is armed."""
    control, pump = left()
    control.tick(GONE)
    if step == "read taken":
        takes(control, nibe.READ_TOKEN, GONE)
    elif step == "write waits":
        pump.cycle(GONE, (nibe.READ_TOKEN,))
        assert control.engine.depths()[nibe.MODBUS40, nibe.WRITE_TOKEN] == 1
    client = back(control, GONE + S)
    assert (told_now(control), client.after_welcome) == ((1, 0), [])
    pump.run(GONE + 2 * S, GONE + 290 * S)
    assert pump.writes == []
    assert told_now(control) == (1, 0)
    msg = p.Disarm(entry=0, id=7)
    assert answered(client, msg, GONE + 291 * S) == (p.ArmResult.DISARMED, 0)


def test_what_the_pump_has_taken_is_finished_and_told_first() -> None:
    """Until then the client is told neither that it is armed nor what came of it."""
    control, pump = left()
    control.tick(GONE)
    pump.cycle(GONE, (nibe.READ_TOKEN,))
    takes(control, nibe.WRITE_TOKEN, GONE + S)
    client = back(control, GONE + 2 * S)
    assert (told_now(control), client.after_welcome) == ((0, 0), [])
    for msg in (block(), p.Disarm(entry=0, id=7), p.AckTriggered(entry=0, id=8)):
        assert answered(client, msg, GONE + 2 * S) == BUSY
    answers(control, nibe.WRITE_ANSWER, b"\x01", GONE + 3 * S)
    assert (told_now(control), outcomes(control, GONE)) == ((0, 1), [UNVERIFIED])
    pump.run(GONE + 4 * S, GONE + 290 * S)
    assert pump.writes == []


def test_nothing_is_begun_while_it_is_there_whatever_it_has_acknowledged() -> None:
    control, pump = left()
    pump.registers.lost = 1000  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 100 * S)
    client = back(control, GONE + 101 * S)
    (report,) = client.after_welcome
    assert isinstance(report, p.Triggered)
    assert report.outcome == UNVERIFIED
    pump.writes.clear()
    pump.run(GONE + 102 * S, GONE + 300 * S)
    for msg in (block(), p.Disarm(entry=0, id=7)):
        assert answered(client, msg, GONE + 301 * S) == BUSY
    assert answered(client, p.AckTriggered(entry=0, id=8), GONE + 302 * S) == ARMED
    assert answered(client, p.AckTriggered(entry=0, id=8), GONE + 302 * S) == ARMED
    assert told_now(control) == (1, 0)
    pump.run(GONE + 303 * S, GONE + 550 * S)
    assert pump.writes == []


@pytest.mark.parametrize("acknowledged", [False, True])
def test_and_gone_again_the_gateway_goes_on(acknowledged: bool) -> None:
    control, pump = left()
    pump.registers.lost = 1  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 3 * S)
    client = back(control, GONE + 4 * S)
    if acknowledged:
        assert answered(client, p.AckTriggered(entry=0, id=8), GONE + 4 * S) == ARMED
    pump.writes.clear()
    pump.run(GONE + 5 * S, GONE + 303 * S)
    assert pump.writes == []
    pump.run(GONE + 304 * S, GONE + 340 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([(BLOCK, FREE)], [RESTORED])


def test_a_report_of_what_isnt_released_yet_is_never_dropped() -> None:
    control, pump = left()
    pump.registers.lost = 100_000  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 40 * 24 * 3600 * S, 300 * S)
    assert outcomes(control, GONE) == [UNVERIFIED]


# --- After a loss of power -----------------------------------------------------------------------


def test_a_gateway_that_lost_power_says_that_it_may_have_written_and_goes_on(
    tmp_path: Path,
) -> None:
    """Stored as the pump takes it, before anything else can happen."""
    control, pump = left(tmp_path / "state.json")
    control.tick(GONE)
    pump.cycle(GONE, (nibe.READ_TOKEN,))
    takes(control, nibe.WRITE_TOKEN, GONE + S)
    again = make(tmp_path / "state.json")
    assert (told_now(again), outcomes(again, 0)) == ((0, 1), [UNVERIFIED])
    after = Pump(again, {BLOCK: BLOCKED})
    after.run(S, 290 * S)
    assert after.writes == []
    after.run(GONE, GONE + 20 * S)
    assert (after.writes, outcomes(again, GONE)) == ([(BLOCK, FREE)], [RESTORED])


def test_a_block_whose_release_cant_be_stored_is_released_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control, pump = left(tmp_path / "state.json")
    with monkeypatch.context() as m:

        def fails(_: int) -> None:
            raise OSError("no space left on device")

        m.setattr(os, "fsync", fails)
        pump.run(GONE, GONE + 20 * S)
    assert (pump.registers[BLOCK], outcomes(control, GONE)) == (FREE, [RESTORED])


def test_what_is_stored_of_it(tmp_path: Path) -> None:
    left(tmp_path / "state.json")
    (entry,) = json.loads((tmp_path / "state.json").read_text())["clients"][0]["armed"]
    assert (entry["release"], entry["activated"]) == (True, "accepted")


def test_armed_again_for_the_same_it_stays_known_to_be_activated() -> None:
    control, pump = left()
    client = back(control, 10 * S)
    assert answered(client, block(), 11 * S) == ARMED
    client.send(p.Bye(id=3), 12 * S)
    pump.run(GONE, GONE + 20 * S)
    assert pump.writes == [(BLOCK, FREE)]


# --- What is easily left out ---------------------------------------------------------------------


def test_what_was_so_before_it_was_activated_says_nothing_of_it() -> None:
    """Read before the pump had accepted it, and answered only after that."""
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), 2 * S) == ARMED
    reads(client, 3 * S, BLOCK)
    takes(control, nibe.READ_TOKEN, 3 * S)
    client.send(write(BLOCKED, BLOCK), 3 * S)
    pump.cycle(3 * S + 1000, (nibe.WRITE_TOKEN,))
    payload = BLOCK.to_bytes(2, "little") + FREE.to_bytes(4, "little")
    answers(control, nibe.READ_ANSWER, payload, 3 * S + 5000)
    rig = Client(control, B, 5 * S, client=RIG)
    rig.send(write(BLOCKED, BLOCK), 5 * S)  # so that only that it was activated counts
    pump.cycle(5 * S)
    pump.writes.clear()
    pump.run(GONE, GONE + 20 * S)
    assert pump.writes == [(BLOCK, FREE)]


def test_gone_again_it_is_tried_at_once_however_long_the_pause_was() -> None:
    control, pump = left()
    pump.registers.lost = 100_000  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 3000 * S)
    pump.writes.clear()
    at = GONE + 3001 * S
    while not pump.writes and at < GONE + 5000 * S:
        pump.run(at, at)
        at += S
    pump.writes.clear()
    pump.registers.lost = 0  # type: ignore[attr-defined]
    back(control, at)  # right after an attempt: the next would be a quarter of an hour away
    pump.run(at + S, at + 310 * S)
    assert pump.writes == [(BLOCK, FREE)]


def test_a_report_stays_though_nothing_is_written_any_more() -> None:
    control, pump = left()
    pump.registers.lost = 1  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 3 * S)
    pump.deaf = frozenset({BLOCK})
    pump.run(GONE + 10 * S, GONE + 40 * 24 * 3600 * S, 300 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([(BLOCK, FREE)], [UNVERIFIED])


def test_that_it_is_being_released_is_stored_at_once_whoever_wrote_last(tmp_path: Path) -> None:
    """Whose the last write was says nothing new then."""
    control, pump = left(tmp_path / "state.json")
    rig = Client(control, B, 3 * S, client=RIG)
    rig.send(write(BLOCKED, BLOCK), 3 * S)
    pump.cycle(3 * S)
    control.tick(GONE)
    pump.cycle(GONE, (nibe.READ_TOKEN,))
    takes(control, nibe.WRITE_TOKEN, GONE + S)
    assert told_now(make(tmp_path / "state.json")) == (0, 1)
