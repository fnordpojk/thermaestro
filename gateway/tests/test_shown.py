"""From when on what the pump says of a register tells what came of a write to it: not while the
pump has the write, nor right after, as it may show it only a while later. And a block that is read
once its client's write can show counts as activated, though nobody heard the pump accept it
(docs/gateway-protocol.md §15)."""

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from test_failsafe import RIG, THERMAESTRO, A, B, Client, Pump, S, arm, asking, make
from test_last_write import NO_ANSWER, RESTORED, write
from test_power_loss import answered, takes
from test_power_loss import says as answers
from test_releasing import (
    ARMED,
    BLOCK,
    BLOCKED,
    ELSE,
    FREE,
    GONE,
    UNVERIFIED,
    Deaf,
    Registers,
    back,
    block,
    outcomes,
)
from test_seen import SKIPPED, reads, says
from test_stored import unreadable
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.control import Control
from thermaestro_gateway.engine import DEFAULT_ANSWER_TIMEOUT_US
from thermaestro_gateway.failsafe import SHOWS_US, StateFileError

OVER = 2 * S + DEFAULT_ANSWER_TIMEOUT_US
"""When a write that the pump took at 2 s is given up on."""
SHOWN = OVER + SHOWS_US


def unheard(
    state: Path | None = None, *, holds: int = BLOCKED, msg: p.Arm | None = None
) -> tuple[Control, Client, Deaf]:
    """The pump has taken Thermaestro's block at 2 s, and what it answered was lost."""
    control = make(state)
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, msg or block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    takes(control, nibe.WRITE_TOKEN, 2 * S)
    control.tick(OVER)
    pump.registers[BLOCK] = holds
    return control, client, pump


def read_at(client: Client, pump: Pump, at: int) -> None:
    reads(client, at, BLOCK)
    pump.cycle(at, (nibe.READ_TOKEN,))


def not_released(client: Client, pump: Deaf, at: int) -> None:
    """Its client's release, which the pump accepts and doesn't do."""
    pump.registers.lost = 1  # type: ignore[attr-defined]
    client.send(write(FREE, BLOCK), at)
    pump.cycle(at)
    pump.writes.clear()


def came_to(control: Control, pump: Pump) -> tuple[list[tuple[int, int]], list[int]]:
    pump.run(GONE, GONE + 100 * S)
    return pump.writes, outcomes(control, GONE)


RELEASED = ([(BLOCK, FREE)], [RESTORED])
LEFT: tuple[list[tuple[int, int]], list[int]] = ([], [NO_ANSWER])


def activation(control: Control) -> str:
    ((known),) = control.failsafe.clients.values()  # type: ignore[union-attr]
    return str(known.armed[0].activated.value)


# --- A block that is read ------------------------------------------------------------------------


def test_a_block_that_is_read_is_released_though_nobody_heard_it_accepted() -> None:
    """And its client's own release came to nothing."""
    control, client, pump = unheard()
    read_at(client, pump, SHOWN)
    assert activation(control) == "read"
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == RELEASED


@pytest.mark.parametrize("lost", [1, 3])
def test_nor_does_the_gateways_own_release_that_comes_to_nothing_end_it(lost: int) -> None:
    """Its client never tried. What the gateway reads before it writes counts as any reading."""
    control, _, pump = unheard()
    pump.registers.lost = lost  # type: ignore[attr-defined]
    pump.run(GONE, GONE + 400 * S)
    assert (pump.writes, pump.registers[BLOCK]) == ([(BLOCK, FREE)] * (lost + 1), FREE)
    assert outcomes(control, GONE) == [RESTORED]


@pytest.mark.parametrize("who", ["another", "pushed"])
def test_whoever_was_told(who: str) -> None:
    control, client, pump = unheard()
    if who == "another":
        read_at(Client(control, B, 3 * S, client=RIG), pump, SHOWN)
    else:
        says(pump, BLOCKED, SHOWN + 2 * S, BLOCK)
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == RELEASED


def test_it_stays_so_through_restarts_and_releases_that_come_to_nothing(tmp_path: Path) -> None:
    state, copy = tmp_path / "state.json", tmp_path / "copy.json"
    control, client, pump = unheard(state)
    read_at(client, pump, SHOWN)
    not_released(client, pump, 30 * S)
    shutil.copy(state, copy)
    for _ in range(2):
        control = make(copy)
        pump = Deaf(control, Registers({BLOCK: BLOCKED}))
        pump.registers.lost = 1  # type: ignore[attr-defined]
        pump.run(GONE, GONE + 3 * S)
        assert pump.writes == [(BLOCK, FREE)]
    assert pump.registers[BLOCK] == BLOCKED
    pump.run(GONE + 4 * S, GONE + 60 * S)
    assert outcomes(control, GONE) == [RESTORED]


def test_how_it_is_known_is_told_apart_and_stored(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    control, client, pump = unheard(state)

    def stored() -> str:
        (entry,) = json.loads(state.read_text())["clients"][0]["armed"]
        return str(entry["activated"])

    assert (activation(control), stored()) == ("no", "no")
    read_at(client, pump, SHOWN)
    assert (activation(control), stored()) == ("read", "read")
    client.send(write(BLOCKED, BLOCK), 30 * S)
    pump.cycle(30 * S)
    assert (activation(control), stored()) == ("accepted", "accepted")
    read_at(client, pump, 50 * S)
    assert (activation(control), stored()) == ("accepted", "accepted")


@pytest.mark.parametrize("said", [True, False, "maybe", None])
def test_a_state_file_that_doesnt_say_how_is_refused(tmp_path: Path, said: object) -> None:
    state = tmp_path / "state.json"
    unheard(state)
    body = json.loads(state.read_text())
    body["clients"][0]["armed"][0]["activated"] = said
    state.write_text(json.dumps(body))
    with pytest.raises(StateFileError, match="activated"):
        make(state)


# --- And its nearest neighbors, which aren't -----------------------------------------------------


def test_not_one_whose_write_the_pump_never_got() -> None:
    control = make()
    pump = Deaf(control, Registers({BLOCK: BLOCKED}))  # someone else's
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    read_at(client, pump, 20 * S)
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


def test_nor_one_it_refused() -> None:
    control = make()
    pump = Deaf(control, Registers({BLOCK: BLOCKED}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    pump.refuses = True
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    pump.refuses = False
    read_at(client, pump, 20 * S)
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


@pytest.mark.parametrize("at", [SHOWN - 1, SHOWN])
def test_nor_one_read_before_it_could_show(at: int) -> None:
    """What was there then may have been there before."""
    control, client, pump = unheard()
    read_at(client, pump, at)
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == (RELEASED if at == SHOWN else LEFT)


def test_nor_one_read_while_the_pump_has_it() -> None:
    control = make()
    pump = Deaf(control, Registers({BLOCK: BLOCKED}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    takes(control, nibe.WRITE_TOKEN, 2 * S)
    read_at(client, pump, 3 * S)
    answers(control, nibe.WRITE_ANSWER, b"\x00", 4 * S)  # refused, after all
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


def test_nor_what_another_register_holds() -> None:
    control, client, pump = unheard()
    pump.registers[BLOCK + 1] = BLOCKED
    reads(client, 20 * S, BLOCK + 1)
    pump.cycle(20 * S, (nibe.READ_TOKEN,))
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


def test_nor_half_of_a_value() -> None:
    """What the pump pushes is two bytes of a register's four."""
    control, client, pump = unheard(msg=replace(block(), width=4))
    says(pump, BLOCKED, 25 * S, BLOCK)
    assert activation(control) == "no"
    read_at(client, pump, 26 * S)
    assert activation(control) == "read"


@pytest.mark.parametrize("then", [None, BLOCKED])
def test_nor_one_read_to_have_ended(then: int | None) -> None:
    """Before it is read as the block, or after."""
    control, client, pump = unheard()
    if then is not None:
        read_at(client, pump, SHOWN)
    pump.registers[BLOCK] = ELSE
    read_at(client, pump, 20 * S)
    pump.registers[BLOCK] = BLOCKED  # someone's
    read_at(client, pump, 25 * S)
    assert activation(control) == "no"
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


@pytest.mark.parametrize("plain", [False, True])
@pytest.mark.parametrize("value", [BLOCKED, ELSE])
def test_nor_one_that_another_wrote_over_before_it_was_read(value: int, plain: bool) -> None:
    control, client, pump = unheard()
    if plain:
        frame = nibe.write_request(BLOCK, value)
        control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 10 * S)
    else:
        Client(control, B, 9 * S, client=RIG).send(write(value, BLOCK), 10 * S)
    pump.cycle(10 * S, (nibe.WRITE_TOKEN,))
    pump.registers[BLOCK] = BLOCKED
    read_at(client, pump, 25 * S)
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


def test_nor_an_ordinary_setting() -> None:
    """Only an entry that says that it releases a block."""
    control, client, pump = unheard(msg=arm(0, BLOCK, BLOCKED, FREE))
    read_at(client, pump, SHOWN)
    assert activation(control) == "no"
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == LEFT


# --- What the pump says too soon -----------------------------------------------------------------


@pytest.mark.parametrize("heard", [True, False])
@pytest.mark.parametrize("route", ["read", "pushed"])
def test_the_value_from_before_said_too_soon_doesnt_end_a_block(heard: bool, route: str) -> None:
    """The pump has accepted it, and shows it only a few seconds later."""
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    takes(control, nibe.WRITE_TOKEN, 2 * S)
    over = OVER
    if heard:
        over = 3 * S
        answers(control, nibe.WRITE_ANSWER, b"\x01", over)
    else:
        control.tick(over)
    if route == "read":
        read_at(client, pump, over + 1 * S)
    else:
        says(pump, FREE, over + 4 * S, BLOCK)
    pump.registers[BLOCK] = BLOCKED
    read_at(client, pump, over + SHOWS_US)
    not_released(client, pump, 30 * S)
    assert came_to(control, pump) == RELEASED


@pytest.mark.parametrize("at", [SHOWS_US - 1, SHOWS_US])
def test_said_once_it_would_show_it_does(at: int) -> None:
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    pump.registers[BLOCK] = FREE  # not kept
    read_at(client, pump, 2 * S + 1000 + at)
    pump.registers[BLOCK] = BLOCKED
    pump.writes.clear()
    assert came_to(control, pump) == (LEFT if at == SHOWS_US else RELEASED)


@pytest.mark.parametrize("lost_after", [1, SHOWS_US - 1, SHOWS_US + S])
def test_after_a_loss_of_power_neither(tmp_path: Path, lost_after: int) -> None:
    """A gateway that lost power right after it can't tell how long ago that was. One that did later
    can: what it reads at once then ends the block."""
    state = tmp_path / "state.json"
    control = make(state)
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    control.tick(2 * S + 1000 + lost_after)
    again = make(state)
    pump = Deaf(again, Registers({BLOCK: FREE}))
    read_at(back(again, 1 * S), pump, 1 * S)
    pump.registers[BLOCK] = BLOCKED
    assert came_to(again, pump) == (LEFT if lost_after > SHOWS_US else RELEASED)


@pytest.mark.parametrize("answer_lost", [False, True])
def test_nor_where_the_pump_had_only_just_taken_it(tmp_path: Path, answer_lost: bool) -> None:
    """Then it may still have been about to do it as the gateway came back."""
    state = tmp_path / "state.json"
    control = make(state)
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    takes(control, nibe.WRITE_TOKEN, 2 * S)
    control.tick(OVER if answer_lost else 3 * S)
    again = make(state)
    pump = Deaf(again, Registers({BLOCK: FREE}))
    whole = DEFAULT_ANSWER_TIMEOUT_US + SHOWS_US
    rig = Client(again, B, 0, client=RIG)
    read_at(rig, pump, whole - 1)
    pump.registers[BLOCK] = BLOCKED
    read_at(rig, pump, whole)
    assert activation(again) == "read"


def test_an_ordinary_setting_isnt_restored_after_any_other_value() -> None:
    """What was said too soon counts there: leaving it is what was chosen for those."""
    control = make()
    client = Client(control, A, 0, asking(300))
    pump = Pump(control, {BLOCK: FREE})
    assert answered(client, arm(0, BLOCK, BLOCKED, FREE), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    pump.registers[BLOCK] = FREE
    read_at(client, pump, 3 * S)
    pump.registers[BLOCK] = BLOCKED
    pump.writes.clear()
    assert came_to(control, pump) == LEFT


# --- While it can't be read what there is --------------------------------------------------------


MEANWHILE: dict[str, tuple[tuple[tuple[int, int], ...], bool, bool]] = {
    "read as the block": (((20, BLOCKED),), False, True),
    "read as the block, and too soon": (((14, BLOCKED),), False, False),
    "said too soon to be as before, and then the block": (((3, FREE), (20, BLOCKED)), False, True),
    "read as something else": (((20, ELSE),), False, False),
    "the block, and then something else": (((20, BLOCKED), (21, ELSE)), False, False),
    "read as the block only after another write": (((30, BLOCKED),), False, False),
    "too soon, long after it was activated": (((3, BLOCKED),), True, True),
    "ended, long after it was activated": (((3, FREE), (20, BLOCKED)), True, False),
}


@pytest.mark.parametrize("name", MEANWHILE)
def test_what_is_said_meanwhile_counts_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Up to a release of its client's at 25 s, which comes to nothing."""
    said, settled, released = MEANWHILE[name]
    state = tmp_path / "state.json"
    control, _, _ = unheard(state)
    if settled:
        control.tick(SHOWN)
    with monkeypatch.context() as during:
        unreadable(during)
        control = make(state)
        pump = Deaf(control, Registers({BLOCK: BLOCKED}))
        client, rig = Client(control, A, 0), Client(control, B, 0, client=RIG)
        for at, value in (*said, (25, None)):
            if at > 25 or value is None:
                continue
            pump.registers[BLOCK] = value
            read_at(rig, pump, at * S)
        pump.registers[BLOCK] = BLOCKED
        not_released(client, pump, 25 * S)
        for at, value in said:
            if at > 25:
                pump.registers[BLOCK] = value
                read_at(rig, pump, at * S)
        pump.registers[BLOCK] = BLOCKED
    control.tick(40 * S)
    assert control.failsafe is not None
    assert control.failsafe.established
    assert came_to(control, pump) == (RELEASED if released else LEFT)


def test_nor_what_is_read_meanwhile_while_the_pump_has_anothers_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block may be theirs by then."""
    state = tmp_path / "state.json"
    unheard(state)
    with monkeypatch.context() as during:
        unreadable(during)
        control = make(state)
        pump = Deaf(control, Registers({BLOCK: BLOCKED}))
        rig = Client(control, B, 0, client=RIG)
        rig.send(write(BLOCKED, BLOCK), 19 * S)
        takes(control, nibe.WRITE_TOKEN, 19 * S)
        read_at(rig, pump, 20 * S)
        answers(control, nibe.WRITE_ANSWER, b"\x01", 21 * S)
    control.tick(40 * S)
    assert activation(control) == "no"
    assert came_to(control, pump) == LEFT


@pytest.mark.parametrize("whole", [False, True])
def test_nor_half_of_a_value_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, whole: bool
) -> None:
    state = tmp_path / "state.json"
    unheard(state, msg=replace(block(), width=4))
    with monkeypatch.context() as during:
        unreadable(during)
        control = make(state)
        pump = Deaf(control, Registers({BLOCK: BLOCKED}))
        if whole:
            read_at(Client(control, B, 0, client=RIG), pump, 20 * S)
        else:
            says(pump, BLOCKED, 20 * S, BLOCK)
    control.tick(40 * S)
    assert activation(control) == ("read" if whole else "no")


# --- When its own release was over ---------------------------------------------------------------


def release_under_way() -> tuple[Control, Deaf]:
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    control.tick(GONE)
    pump.cycle(GONE, (nibe.READ_TOKEN,))
    takes(control, nibe.WRITE_TOKEN, GONE + S)
    return control, pump


@pytest.mark.parametrize(
    ("answer", "over"), [(b"\x01", 4 * S), (b"\x00", 4 * S), (None, S + DEFAULT_ANSWER_TIMEOUT_US)]
)
@pytest.mark.parametrize("here", [True, False])
def test_the_report_is_of_when_its_write_was_over(
    answer: bytes | None, over: int, here: bool
) -> None:
    """Not of when the pump took it: what was read in between says nothing of what came of it.
    Accepted, refused, or never answered; told at once, or in a session that comes later."""
    control, _ = release_under_way()
    if here:
        back(control, GONE + 2 * S)
    if answer is not None:
        answers(control, nibe.WRITE_ANSWER, answer, GONE + over)
    else:
        control.tick(GONE + over)
    if here:
        assert control.failsafe is not None
        (report,) = control.failsafe.reports(THERMAESTRO, GONE + 9 * S)
    else:
        (told,) = back(control, GONE + 9 * S).after_welcome
        assert isinstance(told, p.Triggered)
        report = told
    assert (report.outcome, report.triggered_us) == (UNVERIFIED, GONE + over)


def test_a_reading_that_came_too_soon_never_has_it_written_again_at_once() -> None:
    """It looks again only once its own release would show."""
    control, pump = release_under_way()
    answers(control, nibe.WRITE_ANSWER, b"\x01", GONE + 2 * S)
    pump.run(GONE + 3 * S, GONE + 2 * S + SHOWS_US - 1, S)  # not done yet
    assert pump.writes == [(BLOCK, BLOCKED)]
    pump.registers[BLOCK] = FREE
    pump.run(GONE + 2 * S + SHOWS_US, GONE + 30 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([(BLOCK, BLOCKED)], [RESTORED])


# --- Another's change that doesn't show yet ------------------------------------------------------


@pytest.mark.parametrize("register", [BLOCK, BLOCK + 1])
def test_a_change_that_doesnt_show_yet_isnt_written_over(register: int) -> None:
    """Another program's, accepted right before the gateway reads that the block is there."""
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    pump.writes.clear()
    rig = Client(control, B, GONE - 2 * S, client=RIG)
    rig.send(write(ELSE, register), GONE - 2 * S)
    pump.registers.lost = 1  # type: ignore[attr-defined]
    pump.cycle(GONE - 2 * S)
    pump.writes.clear()
    pump.run(GONE - S, GONE + 5 * S)
    assert pump.writes == []
    pump.registers[BLOCK] = ELSE
    pump.run(GONE + 6 * S, GONE + 60 * S)
    assert (pump.writes, outcomes(control, GONE)) == ([], [SKIPPED])


def left_with(*writes: tuple[int, int, bool]) -> Deaf:
    """Another program's writes right before the gateway looks: to which register, when, and whether
    the pump refuses it. None shows yet."""
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    rig = Client(control, B, GONE - 5 * S, client=RIG)
    for register, at, refused in writes:
        rig.send(write(ELSE, register), at)
        pump.registers.lost = 0 if refused else 1  # type: ignore[attr-defined]
        pump.refuses = refused
        pump.cycle(at)
    pump.refuses = False
    pump.writes.clear()
    pump.run(GONE - S, GONE + 5 * S)
    return pump


def test_nor_where_another_register_was_written_after_it() -> None:
    there, elsewhere = (BLOCK, GONE - 3 * S, False), (BLOCK + 9, GONE - 2 * S, False)
    assert left_with(there, elsewhere).writes == []
    assert left_with(elsewhere).writes == [(BLOCK, FREE)]


@pytest.mark.parametrize("elsewhere", [BLOCK - 2, BLOCK + 2, 47011])
@pytest.mark.parametrize("beside", [-1, 0, 1])
@pytest.mark.parametrize("asked", [-S, -1, 0, 1])
@pytest.mark.parametrize("meanwhile", [1, 2, S, None])
def test_nor_where_another_is_written_while_it_is_being_read(
    elsewhere: int, beside: int, asked: int, meanwhile: int | None
) -> None:
    """Whether a reading counts is a matter of when it was asked for, and not of what has happened
    elsewhere since: `meanwhile` after the other's change can't but show, or not at all."""
    control = make()
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump = Deaf(control, Registers({BLOCK: FREE}))
    pump.cycle(2 * S)
    rig = Client(control, B, GONE - S, client=RIG)
    rig.send(write(ELSE, BLOCK + beside), GONE - S)
    takes(control, nibe.WRITE_TOKEN, GONE - S)
    answers(control, nibe.WRITE_ANSWER, b"\x01", GONE)
    shows = GONE + SHOWS_US
    control.tick(shows - 2 * S)
    takes(control, nibe.READ_TOKEN, shows + asked)
    if meanwhile is not None:
        rig.send(write(8, elsewhere), shows + asked + 1)
        takes(control, nibe.WRITE_TOKEN, shows + asked + 1)
        answers(control, nibe.WRITE_ANSWER, b"\x01", shows + asked + 1 + meanwhile)
    payload = BLOCK.to_bytes(2, "little") + BLOCKED.to_bytes(4, "little")
    answers(control, nibe.READ_ANSWER, payload, shows + asked + 2 * S)
    depths = control.engine.depths()
    writes = depths[nibe.MODBUS40, nibe.WRITE_TOKEN]
    reads_again = depths[nibe.MODBUS40, nibe.READ_TOKEN]
    assert (writes, reads_again) == ((1, 0) if asked >= 0 else (0, 1))


def test_one_that_was_refused_doesnt_hold_it_up() -> None:
    assert left_with((BLOCK, GONE - 2 * S, True)).writes == [(BLOCK, FREE)]


def test_nor_does_one_that_came_to_nothing_hold_it_up_for_long() -> None:
    control = make()
    pump = Deaf(control, Registers({BLOCK: FREE}))
    client = Client(control, A, 0, asking(300))
    assert answered(client, block(), S) == ARMED
    client.send(write(BLOCKED, BLOCK), 2 * S)
    pump.cycle(2 * S)
    rig = Client(control, B, GONE - 2 * S, client=RIG)
    rig.send(write(ELSE, BLOCK), GONE - 2 * S)
    pump.registers.lost = 1  # type: ignore[attr-defined]
    pump.cycle(GONE - 2 * S)
    pump.writes.clear()
    pump.run(GONE - S, GONE + SHOWS_US)
    assert pump.writes == [(BLOCK, FREE)]
