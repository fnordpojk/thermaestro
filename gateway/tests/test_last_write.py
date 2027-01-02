"""The gateway restores only what the last write it passed on has set (docs/gateway-protocol.md
§15). The number an entry is armed for, found there without that, may be anyone's."""

import json
import shutil
from pathlib import Path

import pytest
from test_failsafe import (
    FOUND,
    LASTING,
    OFFSET,
    RIG,
    SET,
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
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.control import Control
from thermaestro_gateway.failsafe import SAVE_AGAIN_US, StateFileError

ANOTHER = 0x0003
RESTORED, NO_ANSWER = p.TriggeredOutcome.RESTORED, p.TriggeredOutcome.NO_ANSWER


def write(value: int, register: int = OFFSET, id: int = 50) -> p.Request:
    return p.Request(
        address=nibe.MODBUS40,
        token=nibe.WRITE_TOKEN,
        flags=p.RequestFlag.EXPECT_ANSWER,
        frame=nibe.write_request(register, value),
        id=id,
    )


def read(register: int = OFFSET, id: int = 51) -> p.Request:
    return p.Request(
        address=nibe.MODBUS40,
        token=nibe.READ_TOKEN,
        flags=p.RequestFlag.EXPECT_ANSWER,
        frame=nibe.read_request(register),
        id=id,
    )


def armed(path: Path | None = None) -> tuple[Control, Client, Pump]:
    """Thermaestro's entry is armed, and its change isn't sent yet."""
    control = make(path)
    client = Client(control, A, 0, asking(), LASTING)
    client.send(arm(), 1 * S)
    return control, client, Pump(control, {OFFSET: FOUND})


def sent(client: Client, pump: Pump, value: int, at: int, register: int = OFFSET) -> None:
    client.send(write(value, register), at)
    pump.cycle(at)


def came_to(control: Control, pump: Pump, at: int = 1000 * S) -> tuple[p.TriggeredOutcome, int]:
    """What the gateway says, once Thermaestro is gone, and what is there then."""
    pump.run(at, at + 20 * S)
    pump.run(at + 900 * S, at + 920 * S)
    (report,) = control.failsafe.reports(THERMAESTRO, at + 921 * S)  # type: ignore[union-attr]
    return p.TriggeredOutcome(report.outcome), pump.registers[OFFSET]


def test_what_its_client_has_set_is_restored() -> None:
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_a_change_that_was_never_sent_isnt_restored() -> None:
    """Thermaestro was gone between the two, and someone chose that very number."""
    control, _, pump = armed()
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_nor_what_someone_sets_once_it_has_been_restored() -> None:
    """Restored by Thermaestro, which was gone before it had disarmed the entry."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    sent(client, pump, FOUND, 3 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_nor_once_the_gateway_has_restored_it_and_lost_power_before_its_report(
    tmp_path: Path,
) -> None:
    """The pump had taken the write, and its answer wasn't there yet."""
    state, copy = tmp_path / "state.json", tmp_path / "copy.json"
    control, client, pump = armed(state)
    sent(client, pump, SET, 2 * S)
    stored: list[str] = []
    save = control.failsafe.save  # type: ignore[union-attr]

    def saved(now_us: int) -> bool:
        ok = save(now_us)
        stored.append(state.read_text())
        return ok

    control.failsafe.save = saved  # type: ignore[union-attr, method-assign]
    pump.run(1000 * S, 1005 * S)
    assert pump.writes[-1] == (OFFSET, FOUND)
    before_the_report = [x for x in stored if json.loads(x)["clients"][0]["armed"]]
    copy.write_text(before_the_report[-1])
    again = make(copy)
    assert came_to(again, Pump(again, {OFFSET: SET})) == (NO_ANSWER, SET)


@pytest.mark.parametrize("value", [SET, ANOTHER])
@pytest.mark.parametrize("plain", [False, True])
def test_nor_what_another_program_has_sent(value: int, plain: bool) -> None:
    """The same number, or another before someone chose the same at the display."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    if plain:
        frame = nibe.write_request(OFFSET, value)
        control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 3 * S)
        pump.cycle(3 * S)
    else:
        sent(Client(control, B, 3 * S, client=RIG), pump, value, 3 * S)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_what_another_program_sent_before_its_clients_is_written_over() -> None:
    """Accepted: with its client gone, there is nobody to ask which of the two is to be restored.
    Not where the pump has said since that something else is there."""
    for said in (False, True):
        control, client, pump = armed()
        rig = Client(control, B, 2 * S, client=RIG)
        sent(rig, pump, ANOTHER, 2 * S)
        sent(client, pump, SET, 3 * S)
        if said:
            pump.registers[OFFSET] = ANOTHER
            rig.send(read(), 20 * S)
            pump.cycle(20 * S)
            pump.registers[OFFSET] = SET
        assert came_to(control, pump) == ((NO_ANSWER, SET) if said else (RESTORED, FOUND))


def test_another_session_of_the_same_client_is_the_same() -> None:
    control, _, pump = armed()
    sent(Client(control, B, 2 * S, asking()), pump, SET, 3 * S)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_it_is_remembered_through_a_loss_of_power(tmp_path: Path) -> None:
    state, copy = tmp_path / "state.json", tmp_path / "copy.json"
    _, client, pump = armed(state)
    sent(client, pump, SET, 2 * S)
    shutil.copy(state, copy)
    again = make(copy)
    assert came_to(again, Pump(again, {OFFSET: SET})) == (RESTORED, FOUND)


def test_what_the_pump_refused_has_set_nothing() -> None:
    control, client, pump = armed()
    pump.refuses = True
    sent(client, pump, SET, 2 * S)
    pump.refuses = False
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


@pytest.mark.parametrize("value", [FOUND, ANOTHER])
def test_and_what_was_there_before_it_is_still_its_clients(value: int) -> None:
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    pump.refuses = True
    sent(client, pump, value, 3 * S)
    pump.refuses = False
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_a_refusal_of_one_of_two_writes_under_way_leaves_it_open_whose_it_is() -> None:
    """Two that overlap, by plain programs: which one an answer is for is a guess."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    pump.silent = True
    for value in (ANOTHER, ANOTHER + 1):
        frame = nibe.write_request(OFFSET, value)
        control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 3 * S)
        pump.cycle(3 * S)
    pump.silent = False
    pump.says(nibe.WRITE_ANSWER, b"\x00", 3 * S + 1)
    pump.says(nibe.WRITE_ANSWER, b"\x00", 3 * S + 2)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


@pytest.mark.parametrize("second", [b"\x00", b"\x01"])
def test_a_change_that_may_have_been_refused_isnt_taken_for_done(second: bytes) -> None:
    """Refused, but a plain program's write overlapped it, so that wasn't certain."""
    control, client, pump = armed()
    pump.silent = True
    sent(client, pump, SET, 2 * S)
    frame = nibe.write_request(OFFSET, ANOTHER)
    control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 2 * S)
    pump.cycle(2 * S)
    pump.silent = False
    pump.says(nibe.WRITE_ANSWER, b"\x00", 2 * S + 1)
    pump.says(nibe.WRITE_ANSWER, second, 2 * S + 2)
    pump.registers[OFFSET] = SET
    assert came_to(control, pump) == (NO_ANSWER, SET)


def test_what_passes_while_an_entry_waits_its_turn_counts() -> None:
    """Both are to be triggered, and the pump is asked of the other one first."""
    other = 47376
    control = make()
    client = Client(control, A, 0, asking(), LASTING)
    pump = Pump(control, {other: SET})
    client.changes(arm(0, register=other), 1 * S)
    client.changes(arm(1), 1 * S)
    control.tick(1000 * S)
    frame = nibe.write_request(OFFSET, ANOTHER)
    control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 1000 * S)
    pump.cycle(1000 * S, (nibe.WRITE_TOKEN,))
    pump.registers[OFFSET] = SET
    pump.run(1001 * S, 1020 * S)
    outcomes = [r.outcome for r in control.failsafe.reports(THERMAESTRO, 1021 * S)]  # type: ignore[union-attr]
    assert outcomes == [RESTORED, NO_ANSWER]
    assert pump.registers[OFFSET] == SET


def test_an_entry_armed_again_for_the_same_number_keeps_what_it_knows() -> None:
    """In a new session, or to restore another value."""
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    client.send(arm(), 3 * S)
    client.send(arm(put=ANOTHER), 4 * S)
    assert came_to(control, pump) == (RESTORED, ANOTHER)


def test_armed_for_another_number_it_knows_nothing() -> None:
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    client.send(arm(expected=ANOTHER), 3 * S)
    pump.registers[OFFSET] = ANOTHER
    assert came_to(control, pump) == (NO_ANSWER, ANOTHER)


def test_of_two_entries_only_the_one_written_last_is_restored() -> None:
    control, client, pump = armed()
    client.send(arm(1, expected=ANOTHER), 1 * S)
    sent(client, pump, SET, 2 * S)
    sent(client, pump, ANOTHER, 3 * S)
    pump.run(1000 * S, 1020 * S)
    outcomes = [r.outcome for r in control.failsafe.reports(THERMAESTRO, 1021 * S)]  # type: ignore[union-attr]
    assert outcomes == [p.TriggeredOutcome.SKIPPED, RESTORED]
    assert pump.registers[OFFSET] == FOUND


def test_a_write_to_the_register_beside_it_says_nothing_of_it() -> None:
    control, client, pump = armed()
    sent(client, pump, SET, 2 * S)
    sent(client, pump, ANOTHER, 3 * S, register=OFFSET + 1)
    sent(client, pump, ANOTHER, 4 * S, register=OFFSET - 1)
    assert came_to(control, pump) == (RESTORED, FOUND)


def test_what_it_couldnt_store_of_it_is_stored_soon(tmp_path: Path) -> None:
    folder = tmp_path / "state"
    folder.mkdir()
    state, copy = folder / "state.json", tmp_path / "copy.json"
    control, client, pump = armed(state)
    folder.rename(tmp_path / "away")
    sent(client, pump, SET, 2 * S)
    (tmp_path / "away").rename(folder)
    assert not json.loads(state.read_text())["clients"][0]["armed"][0]["wrote"]
    control.tick(2 * S + SAVE_AGAIN_US)
    assert json.loads(state.read_text())["clients"][0]["armed"][0]["wrote"]
    shutil.copy(state, copy)
    again = make(copy)
    assert came_to(again, Pump(again, {OFFSET: SET})) == (RESTORED, FOUND)


def test_nothing_is_stored_for_a_write_that_says_nothing_new(tmp_path: Path) -> None:
    """A register no entry is for, or the same again: a disk isn't worn for that."""
    control, client, pump = armed(tmp_path / "state.json")
    sent(client, pump, SET, 2 * S)
    saves: list[int] = []
    save = control.failsafe.save  # type: ignore[union-attr]
    control.failsafe.save = lambda now: (saves.append(now), save(now))[1]  # type: ignore[union-attr, method-assign, func-returns-value]
    sent(client, pump, SET, 3 * S)
    sent(client, pump, ANOTHER, 4 * S, register=47376)
    assert saves == []


@pytest.mark.parametrize("wrote", [None, 1, "yes"])
def test_a_state_file_that_doesnt_say_it_is_refused(tmp_path: Path, wrote: object) -> None:
    state = tmp_path / "state.json"
    armed(state)
    body = json.loads(state.read_text())
    entry = body["clients"][0]["armed"][0]
    assert entry.pop("wrote") is False
    if wrote is not None:
        entry["wrote"] = wrote
    state.write_text(json.dumps(body))
    with pytest.raises(StateFileError, match="wrote"):
        make(state)
