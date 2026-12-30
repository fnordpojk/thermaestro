"""The gateway sees what the pump says a register holds, whoever asked. Once that was another
value than its client's, its client's number found there later is somebody else's
(docs/gateway-protocol.md §15).
And what doesn't say so isn't taken for it: then nothing would be restored."""

import json
from pathlib import Path

import pytest
from test_failsafe import FOUND, OFFSET, RIG, SET, A, B, Client, Pump, S, arm, asking, make
from test_last_write import ANOTHER, NO_ANSWER, RESTORED, armed, came_to, sent, write
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.bus import Reply
from thermaestro_gateway.control import Control

SKIPPED = p.TriggeredOutcome.SKIPPED
PUSHED = 0x68


def reads(client: Client, at: int, register: int = OFFSET) -> None:
    client.send(
        p.Request(
            address=nibe.MODBUS40,
            token=nibe.READ_TOKEN,
            flags=p.RequestFlag.EXPECT_ANSWER,
            frame=nibe.read_request(register),
            id=60,
        ),
        at,
    )


def not_kept(control: Control, client: Client, pump: Pump) -> None:
    """The pump accepts the change, and doesn't do it."""
    sent(client, pump, SET, 2 * S)
    pump.registers[OFFSET] = FOUND


def says(pump: Pump, value: int, at: int, register: int = OFFSET) -> None:
    """The pump pushes it by itself, among others."""
    words = (40004, 17, register, value & 0xFFFF, 0xFFFF, 0)
    pump.says(PUSHED, b"".join(w.to_bytes(2, "little") for w in words), at)


@pytest.mark.parametrize("who", ["itself", "another", "a plain program"])
def test_what_was_read_as_another_value_isnt_restored_later(who: str) -> None:
    control, client, pump = armed()
    not_kept(control, client, pump)
    if who == "a plain program":
        frame = nibe.read_request(OFFSET)
        control.engine.submit_plain(nibe.MODBUS40, nibe.READ_TOKEN, frame, 5 * S)
    else:
        asks = client if who == "itself" else Client(control, B, 4 * S, client=RIG)
        reads(asks, 5 * S)
    pump.cycle(5 * S)
    pump.registers[OFFSET] = SET  # at the display
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_nor_what_the_pump_said_so_by_itself() -> None:
    control, client, pump = armed()
    not_kept(control, client, pump)
    says(pump, FOUND, 10 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_somebodys_value_that_was_read_says_so_too() -> None:
    """It was kept, someone set another, and that was read; then someone sets the first again."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    pump.registers[OFFSET] = ANOTHER
    reads(client, 5 * S)
    pump.cycle(5 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_read_as_its_own_it_is_restored() -> None:
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    reads(client, 5 * S)
    pump.cycle(5 * S)
    says(pump, SET, 9 * S)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_its_own_written_again_after_that_is_restored() -> None:
    control, client, pump = armed()
    not_kept(control, client, pump)
    reads(client, 5 * S)
    pump.cycle(5 * S)
    sent(client, pump, SET, 7 * S)
    assert came_to(control, pump) == (RESTORED, FOUND)


@pytest.mark.parametrize("register", [OFFSET - 1, OFFSET + 1])
def test_what_another_register_holds_says_nothing_of_it(register: int) -> None:
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    reads(client, 5 * S, register)
    pump.cycle(5 * S)
    says(pump, ANOTHER, 9 * S, register)
    assert came_to(control, pump) == (RESTORED, FOUND)


def taken(pump: Pump, at: int) -> Reply:
    read = pump.control.engine.reply_for(nibe.MODBUS40, nibe.READ_TOKEN, at)
    assert read is not None
    return read


def test_a_reading_asked_for_before_the_change_was_answered_says_nothing_of_it() -> None:
    """The pump may have looked before it did the change, however late it answers."""
    control, client, pump = armed()
    reads(client, 2 * S)
    client.send(write(SET), 2 * S)
    pump.silent = True
    pump.cycle(2 * S)
    pump.silent = False
    pump.says(nibe.WRITE_ANSWER, b"\x01", 3 * S)
    before = OFFSET.to_bytes(2, "little") + FOUND.to_bytes(4, "little")
    pump.says(nibe.READ_ANSWER, before, 4 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_nor_one_while_its_change_is_under_way() -> None:
    control, client, pump = armed()
    pump.silent = True
    sent(client, pump, SET, 2 * S)
    reads(client, 3 * S)
    pump.cycle(3 * S)
    pump.silent = False
    before = OFFSET.to_bytes(2, "little") + FOUND.to_bytes(4, "little")
    pump.says(nibe.READ_ANSWER, before, 4 * S)
    says(pump, FOUND, 4 * S)
    pump.says(nibe.WRITE_ANSWER, b"\x01", 5 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_nor_what_the_pump_pushes_right_after_it() -> None:
    """When it looked isn't told: it may have been before."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    says(pump, FOUND, 2 * S + 500_000)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_nor_what_it_pushes_right_after_the_gateway_started(tmp_path: Path) -> None:
    """It may have lost power with the change just taken."""
    state = tmp_path / "state.json"
    _, client, pump = armed(state)
    sent(client, pump, SET, 2 * S)
    again = make(state, started_us=50 * S)
    pump = Pump(again, {OFFSET: SET})
    says(pump, FOUND, 51 * S)
    assert came_to(again, pump) == (RESTORED, FOUND)


def test_nor_an_answer_nobody_waits_for() -> None:
    """To a request that was given up on: from when isn't known."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    before = OFFSET.to_bytes(2, "little") + FOUND.to_bytes(4, "little")
    pump.says(nibe.READ_ANSWER, before, 9 * S)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_what_was_read_during_a_change_that_is_refused_counts_for_the_one_before() -> None:
    """Its own was there no more; then the pump refuses another, which leaves things so."""
    control, client, pump = armed()
    not_kept(control, client, pump)
    pump.silent = True
    sent(client, pump, ANOTHER, 5 * S)
    reads(client, 6 * S)
    pump.cycle(6 * S)
    pump.silent = False
    still = OFFSET.to_bytes(2, "little") + FOUND.to_bytes(4, "little")
    pump.says(nibe.READ_ANSWER, still, 7 * S)
    pump.says(nibe.WRITE_ANSWER, b"\x00", 8 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_it_is_stored_before_anyone_is_told_what_was_read(tmp_path: Path) -> None:
    """So whoever knows that it was read as another value has a gateway that knows it too."""
    state = tmp_path / "state.json"
    control, client, pump = armed(state)
    not_kept(control, client, pump)
    reads(client, 5 * S)
    pump.sent.clear()
    pump.cycle(5 * S, (nibe.READ_TOKEN,))
    assert pump.sent
    assert not json.loads(state.read_text())["clients"][0]["armed"][0]["wrote"]
    again = make(state)
    assert came_to(again, Pump(again, {OFFSET: SET})) == (NO_ANSWER, SET)


# --- A register of one byte ---------------------------------------------------------------


def of_a_byte(expected: int = SET) -> tuple[Control, Client, Pump]:
    control = make()
    client = Client(control, A, 0, asking(), p.Option.u16(p.Tag.LEASE_S, 600))
    whole = arm(expected=expected)
    (said,) = client.send(
        p.Arm(id=1, entry=0, width=1, register=OFFSET, expected=expected, frame=whole.frame), 1 * S
    )
    assert isinstance(said, p.Armed)
    assert said.result == p.ArmResult.ARMED
    return control, client, Pump(control, {OFFSET: FOUND})


@pytest.mark.parametrize("given", [0x00FE, 0xFFFE])
def test_a_negative_byte_is_the_same_however_the_pump_gives_it(given: int) -> None:
    """Sign-extended, or not."""
    control, client, pump = of_a_byte()
    sent(client, pump, SET, 2 * S)
    pump.registers[OFFSET] = given
    reads(client, 5 * S)
    pump.cycle(5 * S)
    says(pump, given, 9 * S)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_another_byte_is_another_value() -> None:
    control, client, pump = of_a_byte()
    sent(client, pump, SET, 2 * S)
    pump.registers[OFFSET] = 0x00FC
    reads(client, 5 * S)
    pump.cycle(5 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)
    control, client, pump = of_a_byte()
    sent(client, pump, SET, 2 * S)
    pump.registers[OFFSET] = 3
    assert came_to(control, pump) == (SKIPPED, 3)


def test_an_entry_of_a_byte_is_kept_through_a_restart(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    client = Client(make(state), A, 0, asking())
    frame = arm().frame
    client.send(p.Arm(id=1, entry=0, width=1, register=OFFSET, expected=SET, frame=frame), 1 * S)
    control = make(state)
    assert control.failsafe is not None
    ((known),) = control.failsafe.clients.values()
    assert known.armed[0].width == 1
