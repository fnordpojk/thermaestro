"""What the gateway has confirmed, after it lost power: gone without a word, and back with only what
was on its disk. And what a client can tell of its entries then."""

import os
from collections.abc import Callable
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
    telegram,
)
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.bus import Exchange
from thermaestro_gateway.control import Control

OTHER = 47012


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "failsafe.json"


def answered(client: Client, msg: p.Message, now_us: int) -> tuple[int, int]:
    (answer,) = client.send(msg, now_us)
    assert isinstance(answer, p.Armed)
    return answer.result, answer.detail


def full(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on nothing more can be written to the disk."""

    def fails(_: int) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(os, "fsync", fails)


def writes(client: Client, value: int, now_us: int, register: int = OFFSET) -> None:
    client.send(
        p.Request(
            id=50,
            address=nibe.MODBUS40,
            token=nibe.WRITE_TOKEN,
            flags=p.RequestFlag.EXPECT_ANSWER,
            ttl_ms=10_000,
            frame=nibe.write_request(register, value),
        ),
        now_us,
    )


def told(client: Client) -> tuple[int, int, list[p.Message]]:
    """All a client is told of its entries as it comes: armed, triggered, and the reports."""
    option = p.find(client.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    _, _, armed, triggered = option.unpack()
    return armed, triggered, client.after_welcome


def told_now(control: Control) -> tuple[int, int]:
    assert control.failsafe is not None
    return control.failsafe.counts(THERMAESTRO)


def restored(control: Control) -> Client:
    """Its entry triggered, and the client back to hear of it."""
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    Pump(control, {OFFSET: SET}).run(302 * S, 304 * S)
    return Client(control, A, 310 * S, asking(300))


# --- What was confirmed -------------------------------------------------------------------


def test_a_disarmed_entry_doesnt_come_back(state: Path) -> None:
    """A person chooses the very value the entry was armed for, once it is disarmed."""
    control = make(state)
    client = Client(control, A, 0, asking())
    client.changes(arm(), 1 * S)
    assert answered(client, p.Disarm(id=20, entry=0), 2 * S)[0] == p.ArmResult.DISARMED
    pump = Pump(control, {OFFSET: FOUND})
    writes(client, SET, 3 * S)
    pump.cycle(4 * S)
    assert pump.registers[OFFSET] == SET
    Pump(make(state), pump.registers).run(0, 910 * S)
    assert pump.registers[OFFSET] == SET


def test_nor_after_the_gateway_was_stopped_or_ten_minutes_passed(state: Path) -> None:
    control = make(state)
    client = Client(control, A, 0, asking())
    client.changes(arm(), 1 * S)
    client.send(p.Disarm(id=20, entry=0), 2 * S)
    control.shutdown(3 * S)
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])
    control = make(state)
    client = Client(control, A, 0, asking())
    client.changes(arm(), 1 * S)
    client.send(p.Disarm(id=20, entry=0), 2 * S)
    control.tick(602 * S)
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])


def test_an_acknowledged_report_doesnt_come_back(state: Path) -> None:
    """It would say of what is long over that it was so, and no longer when."""
    client = restored(make(state))
    assert told(client)[1] == 1
    client.send(p.AckTriggered(id=21, entry=0), 311 * S)
    assert told(Client(make(state), A, 0, asking())) == (0, 0, [])


def test_an_entry_armed_after_it_takes_the_acknowledgment_along(state: Path) -> None:
    client = restored(make(state))
    client.send(p.AckTriggered(id=21, entry=0), 311 * S)
    client.changes(arm(1, OTHER), 312 * S)
    assert told(Client(make(state), A, 0, asking())) == (1, 0, [])


def test_a_granted_timeout_is_kept(state: Path) -> None:
    Client(make(state), A, 0, asking(300)).changes(arm(), 1 * S)
    longer = Client(make(state), A, 0, asking(7200))
    option = p.find(longer.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack()[0] == 7200
    pump = Pump(make(state), {OFFSET: SET})
    pump.run(0, 1000 * S)
    assert pump.writes == []


# --- With a full disk ---------------------------------------------------------------------

CONFIRMS: dict[str, Callable[[], p.Message]] = {
    "disarm": lambda: p.Disarm(id=20, entry=0),
    "acknowledge": lambda: p.AckTriggered(id=21, entry=0),
}


@pytest.mark.parametrize("what", CONFIRMS)
def test_what_cant_be_stored_isnt_confirmed(
    state: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    control = make(state)
    if what == "disarm":
        client = Client(control, A, 0, asking(), LASTING)
        client.changes(arm(), 1 * S)
    else:
        client = restored(control)
    full(monkeypatch)
    refused = (p.ArmResult.REFUSED, p.ArmRefusal.NOT_STORED)
    held = told_now(control)
    assert answered(client, CONFIRMS[what](), 320 * S) == refused
    assert told_now(control) == held  # and it goes on as before


def test_a_timeout_that_cant_be_stored_isnt_granted(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one before goes on, and is what the client is told."""
    control = make(state)
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    full(monkeypatch)
    option = p.find(Client(control, A, 2 * S, asking(7200)).welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack() == (300, 16, 1, 0)


def test_and_isnt_what_the_gateway_goes_by(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control = make(state)
    Client(control, A, 0, asking(300), lease(20)).changes(arm(), 1 * S)
    full(monkeypatch)
    Client(control, A, 2 * S, asking(7200), lease(20))
    pump = Pump(control, {OFFSET: SET})
    pump.run(303 * S, 310 * S)
    assert pump.writes == [(OFFSET, FOUND)]


def test_what_couldnt_be_stored_is_tried_again_soon(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outcome of a restore: until it is on the disk, a loss of power has it done again."""
    control = make(state)
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    with monkeypatch.context() as during:
        full(during)
        Pump(control, {OFFSET: SET}).run(302 * S, 304 * S)
    control.tick(315 * S)
    assert told(Client(make(state), A, 0, asking()))[:2] == (0, 1)


def test_a_restore_that_couldnt_be_stored_isnt_done_again_once_acknowledged(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry is still armed on the disk. Once the client has been told that its report is gone,
    a person's choice of the same value isn't to be undone."""
    control = make(state)
    Client(control, A, 0, asking(300)).changes(arm(), 1 * S)
    with monkeypatch.context() as during:
        full(during)
        Pump(control, {OFFSET: SET}).run(302 * S, 304 * S)
    client = Client(control, A, 310 * S, asking(300))
    assert told(client)[1] == 1
    confirmed = answered(client, p.AckTriggered(id=21, entry=0), 311 * S)
    assert confirmed[0] == p.ArmResult.DISARMED
    pump = Pump(make(state), {OFFSET: SET})  # a person's by now
    pump.run(0, 310 * S)
    assert pump.writes == []


def arm_half_stored(state: Path, monkeypatch: pytest.MonkeyPatch) -> Client:
    """The file is there, and that it will stay couldn't be made sure of: the arming is refused."""
    client = Client(make(state), A, 0, asking())
    real, calls = os.fsync, iter((True, False))

    def second_fails(fd: int) -> None:
        if not next(calls):
            raise OSError("input/output error")
        real(fd)

    with monkeypatch.context() as during:
        during.setattr(os, "fsync", second_fails)
        refused = (p.ArmResult.REFUSED, p.ArmRefusal.NOT_STORED)
        assert answered(client, arm(), 1 * S) == refused
    return client


def test_an_arming_refused_as_not_stored_may_be_there_after_all(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So the client is to take its entry for one that may be armed, until it is disarmed."""
    arm_half_stored(state, monkeypatch)
    assert told(Client(make(state), A, 0, asking()))[0] == 1


def test_and_isnt_once_it_is_disarmed(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = arm_half_stored(state, monkeypatch)
    assert answered(client, p.Disarm(id=20, entry=0), 2 * S)[0] == p.ArmResult.DISARMED
    assert told(Client(make(state), A, 0, asking()))[0] == 0


# --- What a client can tell ---------------------------------------------------------------


def with_only(entry: int, state: Path) -> Client:
    """Two were armed, and one is gone with nothing said of it."""
    client = Client(make(state), A, 0, asking())
    client.changes(arm(0), 1 * S)
    client.changes(arm(1, OTHER), 1 * S)
    client.send(p.Disarm(id=20, entry=1 - entry), 2 * S)
    client.control.shutdown(3 * S)
    return Client(make(state), A, 0, asking())


@pytest.mark.parametrize("ask", ["arm", "disarm"])
def test_which_entry_is_missing_isnt_told(tmp_path: Path, ask: str) -> None:
    """Neither by what it says as the client comes, nor by its answers."""
    heard = []
    for missing in (0, 1):
        client = with_only(1 - missing, tmp_path / f"{missing}.json")
        asks: list[p.Message] = [arm(0), arm(1, OTHER)]
        if ask == "disarm":
            asks = [p.Disarm(id=20 + n, entry=n) for n in (0, 1)]
        heard.append((told(client), [answered(client, a, 1 * S) for a in asks]))
    assert heard[0] == heard[1]
    assert heard[0][0] == (1, 0, [])


def test_that_all_are_there_or_none_is_told(tmp_path: Path) -> None:
    """To a client that has stored each entry before it was armed: there are none it doesn't
    know of."""
    control = make(tmp_path / "all.json")
    client = Client(control, A, 0, asking())
    client.changes(arm(0), 1 * S)
    client.changes(arm(1, OTHER), 1 * S)
    assert told(Client(make(tmp_path / "all.json"), A, 0, asking()))[0] == 2
    assert told(Client(make(tmp_path / "none.json"), A, 0, asking()))[0] == 0


# --- When it restores ---------------------------------------------------------------------


def lease(seconds: int) -> p.Option:
    return p.Option.u16(p.Tag.LEASE_S, seconds)


@pytest.mark.parametrize("held_up", [False, True])
def test_it_restores_only_once_the_clients_sessions_are_over(held_up: bool) -> None:
    """Given a lease shorter than the timeout: so nothing sent before can come in between, neither
    where the gateway stood still until then."""
    control = make()
    client = Client(control, A, 0, asking(300), lease(20))
    client.changes(arm(), 1 * S)
    for t in (302,) if held_up else range(2, 303):
        control.tick(t * S)
    pump = Pump(control, {OFFSET: SET})
    pump.cycle(303 * S, (nibe.READ_TOKEN,))
    writes(client, 7, 303 * S)
    pump.cycle(304 * S)
    assert pump.writes == [(OFFSET, FOUND)]


def test_with_a_longer_lease_it_restores_while_one_lasts() -> None:
    control = make()
    client = Client(control, A, 0, asking(300), lease(600))
    client.changes(arm(), 1 * S)
    control.tick(302 * S)
    pump = Pump(control, {OFFSET: SET})
    writes(client, 7, 303 * S)
    pump.cycle(303 * S, (nibe.READ_TOKEN,))
    pump.cycle(304 * S)
    pump.cycle(305 * S)
    assert (OFFSET, 7) in pump.writes


@pytest.fixture
def restoring() -> tuple[Control, Pump, Client]:
    """Another client is there, and the entry's register is about to be read."""
    control = make()
    Client(control, A, 0, asking(300), lease(20)).changes(arm(), 1 * S)
    control.tick(302 * S)
    return control, Pump(control, {OFFSET: SET}), Client(control, B, 303 * S, client=RIG)


def test_a_change_sent_through_it_meanwhile_isnt_written_over(
    restoring: tuple[Control, Pump, Client],
) -> None:
    """Between its reading and its write: this one the gateway itself hands to the pump."""
    _, pump, other = restoring
    writes(other, 7, 303 * S)
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    pump.cycle(305 * S, (nibe.WRITE_TOKEN,))
    assert pump.writes == [(OFFSET, 7)]
    pump.run(306 * S, 312 * S)
    assert pump.registers[OFFSET] == 7


@pytest.mark.parametrize("register", [OFFSET - 1, OFFSET + 1])
def test_nor_one_to_the_register_beside_it(
    restoring: tuple[Control, Pump, Client], register: int
) -> None:
    """A write carries two registers' worth: what it does to this one, only a reading tells."""
    _, pump, other = restoring
    writes(other, 7, 303 * S, register)
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    pump.cycle(305 * S, (nibe.WRITE_TOKEN, nibe.WRITE_TOKEN))
    assert pump.writes == [(register, 7)]
    pump.registers[OFFSET] = 7
    pump.run(306 * S, 312 * S)
    assert pump.registers[OFFSET] == 7


def test_a_plain_program_counts_as_any_other(restoring: tuple[Control, Pump, Client]) -> None:
    control, pump, _ = restoring
    frame = nibe.write_request(OFFSET, 7)
    control.engine.submit_plain(nibe.MODBUS40, nibe.WRITE_TOKEN, frame, 303 * S)
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    pump.run(305 * S, 312 * S)
    assert pump.writes == [(OFFSET, 7)]


def test_one_to_another_register_is_nothing_to_it(
    restoring: tuple[Control, Pump, Client],
) -> None:
    _, pump, other = restoring
    writes(other, 7, 303 * S, OFFSET + 2)
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    pump.cycle(305 * S, (nibe.WRITE_TOKEN, nibe.WRITE_TOKEN))
    assert pump.writes == [(OFFSET + 2, 7), (OFFSET, FOUND)]


def test_one_sent_before_its_reading_stands(restoring: tuple[Control, Pump, Client]) -> None:
    _, pump, other = restoring
    writes(other, 7, 303 * S)
    pump.cycle(304 * S, (nibe.WRITE_TOKEN,))
    pump.run(305 * S, 312 * S)
    assert pump.writes == [(OFFSET, 7)]


def takes(control: Control, token: int, at_us: int) -> None:
    """The pump takes what waits for this token, and says nothing of it yet."""
    reply = control.engine.reply_for(nibe.MODBUS40, token, at_us)
    assert reply is not None
    data = telegram(token, b"")
    control.on_exchange(
        Exchange(
            data=data + reply.frame + b"\x06",
            kind=p.FrameKind.TO_GATEWAY,
            telegram=nibe.parse_telegram(data),
            reply=reply,
            trailer=nibe.ACK,
            t_complete_us=at_us,
            t_reply_us=at_us,
        )
    )


def says(control: Control, command: int, payload: bytes, at_us: int) -> None:
    data = telegram(command, payload)
    control.on_exchange(
        Exchange(
            data=data + b"\x06",
            kind=p.FrameKind.TO_GATEWAY,
            telegram=nibe.parse_telegram(data),
            reply=None,
            trailer=nibe.ACK,
            t_complete_us=at_us,
        )
    )


STILL_SET = OFFSET.to_bytes(2, "little") + SET.to_bytes(4, "little")


@pytest.mark.parametrize("register", [OFFSET, OFFSET + 1])
def test_nor_one_that_passed_while_the_pump_was_being_asked(
    restoring: tuple[Control, Pump, Client], register: int
) -> None:
    """It answers with what it held when it was asked. One to the register beside it carries this
    one's worth too."""
    control, pump, other = restoring
    writes(other, 7, 303 * S, register)
    takes(control, nibe.READ_TOKEN, 304 * S)
    takes(control, nibe.WRITE_TOKEN, 304 * S + 100_000)
    says(control, nibe.WRITE_ANSWER, b"\x01", 304 * S + 200_000)
    pump.registers[OFFSET] = 7
    says(control, nibe.READ_ANSWER, STILL_SET, 304 * S + 300_000)
    pump.run(305 * S, 312 * S)
    assert pump.writes == []
    (report,) = control.failsafe.reports(THERMAESTRO, 313 * S)  # type: ignore[union-attr]
    assert (report.outcome, report.read) == (p.TriggeredOutcome.SKIPPED, 7)  # it asked again


@pytest.mark.parametrize("register", [OFFSET, OFFSET + 1])
@pytest.mark.parametrize("answered", [True, False])
def test_nor_one_the_pump_took_before_and_does_only_after(answered: bool, register: int) -> None:
    """Until it is answered, or given up on, it may still be about to change the register."""
    control = make()
    Client(control, A, 0, asking(300), lease(20)).changes(arm(), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    writes(Client(control, B, 300 * S, client=RIG), 7, 300 * S, register)
    takes(control, nibe.WRITE_TOKEN, 300 * S + 500_000)
    control.tick(302 * S)
    takes(control, nibe.READ_TOKEN, 303 * S)
    says(control, nibe.READ_ANSWER, STILL_SET, 303 * S + 100_000)
    pump.registers[OFFSET] = 7
    if answered:
        says(control, nibe.WRITE_ANSWER, b"\x01", 303 * S + 200_000)
    else:
        control.tick(305 * S + 500_000)
    pump.cycle(305 * S + 600_000, (nibe.WRITE_TOKEN,))
    pump.run(306 * S, 320 * S)
    assert pump.writes == []
