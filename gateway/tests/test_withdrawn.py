"""A restoration rests on what is known until the pump is handed its write: whatever ends that ends
the restoration too, wherever it has come (docs/gateway-protocol.md §15)."""

from collections.abc import Callable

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
from test_last_write import ANOTHER, NO_ANSWER, RESTORED
from test_power_loss import STILL_SET, takes
from test_power_loss import says as answers
from test_seen import SKIPPED, reads, says
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.control import Control

AT = 303 * S


def pushed(pump: Pump, _: Client, at: int) -> None:
    says(pump, pump.registers[OFFSET], at)


def read_by_another(pump: Pump, other: Client, at: int) -> None:
    reads(other, at)
    pump.cycle(at, (nibe.READ_TOKEN,))


def read_by_a_plain_program(pump: Pump, _: Client, at: int) -> None:
    frame = nibe.read_request(OFFSET)
    pump.control.engine.submit_plain(nibe.MODBUS40, nibe.READ_TOKEN, frame, at)
    pump.cycle(at, (nibe.READ_TOKEN,))


ROUTES: dict[str, Callable[[Pump, Client, int], None]] = {
    "pushed": pushed,
    "read by another": read_by_another,
    "read by a plain program": read_by_a_plain_program,
}


@pytest.fixture(params=ROUTES)
def states(request: pytest.FixtureRequest) -> Callable[[Pump, Client, int], None]:
    return ROUTES[request.param]


def triggered() -> tuple[Control, Pump, Client]:
    """The client is gone, and the pump is about to be asked for its register."""
    control = make()
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    other = Client(control, B, 300 * S, LASTING, client=RIG)
    control.tick(302 * S)
    return control, Pump(control, {OFFSET: SET}), other


def queued() -> tuple[Control, Pump, Client]:
    """It was read as the client left it, and the write waits for the pump to ask for it."""
    control, pump, other = triggered()
    pump.cycle(AT, (nibe.READ_TOKEN,))
    assert control.engine.depths()[nibe.MODBUS40, nibe.WRITE_TOKEN] == 1
    return control, pump, other


def outcome(control: Control) -> tuple[p.TriggeredOutcome, int]:
    (report,) = control.failsafe.reports(THERMAESTRO, 400 * S)  # type: ignore[union-attr]
    return p.TriggeredOutcome(report.outcome), report.read


@pytest.mark.parametrize("wait_us", [1, 100_000, 4 * S])
def test_a_write_that_waits_is_withdrawn_once_the_pump_says_another_value(
    states: Callable[[Pump, Client, int], None], wait_us: int
) -> None:
    """However shortly before the pump would have been handed it."""
    control, pump, other = queued()
    pump.registers[OFFSET] = ANOTHER
    states(pump, other, AT + wait_us)
    pump.cycle(AT + wait_us + 1001, (nibe.WRITE_TOKEN,))
    assert pump.writes == []
    pump.run(AT + 5 * S, AT + 70 * S)
    assert (pump.writes, pump.registers[OFFSET]) == ([], ANOTHER)
    assert outcome(control) == (SKIPPED, ANOTHER)


def test_also_where_the_clients_number_is_there_again_by_then(
    states: Callable[[Pump, Client, int], None],
) -> None:
    control, pump, other = queued()
    pump.registers[OFFSET] = ANOTHER
    states(pump, other, AT + S)
    pump.registers[OFFSET] = SET
    pump.run(AT + 2 * S, AT + 70 * S)
    assert pump.writes == []
    assert outcome(control) == (NO_ANSWER, 0)


def test_and_where_it_was_said_while_the_gateways_own_reading_was_on_its_way(
    states: Callable[[Pump, Client, int], None],
) -> None:
    """The answer to that is from before, or from after the number was set again."""
    control, pump, other = triggered()
    takes(control, nibe.READ_TOKEN, AT)
    pump.registers[OFFSET] = ANOTHER
    # Its own is asked for first, so any answer that comes is taken for that one.
    if states is pushed:
        states(pump, other, AT + 100_000)
        answers(control, nibe.READ_ANSWER, STILL_SET, AT + 200_000)
    else:
        states(pump, other, AT + 100_000)
    pump.registers[OFFSET] = SET
    pump.run(AT + S, AT + 70 * S)
    assert pump.writes == []


@pytest.mark.parametrize("route", ROUTES)
def test_what_agrees_withdraws_nothing(route: str) -> None:
    control, pump, other = queued()
    ROUTES[route](pump, other, AT + S)
    pump.cycle(AT + 2 * S, (nibe.WRITE_TOKEN,))
    assert pump.writes == [(OFFSET, FOUND)]
    assert outcome(control)[0] == RESTORED


def test_nor_what_the_pump_says_of_the_register_beside_it() -> None:
    _, pump, _ = queued()
    says(pump, ANOTHER, AT + S, OFFSET + 1)
    pump.cycle(AT + 2 * S, (nibe.WRITE_TOKEN,))
    assert pump.writes == [(OFFSET, FOUND)]


def test_a_write_the_pump_has_taken_isnt_done_twice() -> None:
    """What is said after that comes too late for it, and starts nothing anew."""
    control, pump, _ = queued()
    takes(control, nibe.WRITE_TOKEN, AT + S)
    says(pump, ANOTHER, AT + S + 1)
    answers(control, nibe.WRITE_ANSWER, b"\x01", AT + S + 2)
    pump.run(AT + 2 * S, AT + 70 * S)
    assert pump.writes == []
    assert outcome(control)[0] == RESTORED


def test_what_the_pump_said_after_the_change_counts_whatever_it_refused_since() -> None:
    """A write it refused has set nothing: what it says right after that is no older for it."""
    control, pump, other = triggered()
    pump.registers[OFFSET] = ANOTHER
    pump.refuses = True
    other.send(
        p.Request(
            id=50,
            address=nibe.MODBUS40,
            token=nibe.WRITE_TOKEN,
            frame=nibe.write_request(OFFSET, 7),
        ),
        AT,
    )
    pump.cycle(AT, (nibe.WRITE_TOKEN,))
    pump.refuses = False
    says(pump, ANOTHER, AT + S)
    pump.registers[OFFSET] = SET
    pump.run(AT + 2 * S, AT + 70 * S)
    assert pump.writes == []
    assert outcome(control)[0] == NO_ANSWER
