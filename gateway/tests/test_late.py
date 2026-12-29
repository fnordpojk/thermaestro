"""What a client can be sure of after it has given a request up, and as it comes back: which of its
earlier datagrams can still be carried out, and whether an entry of its own is being triggered.

A request's time counts from its arrival, so no time to live says when it can't arrive any more. A
signed answer to a later message of the same session does: whatever was sent before that is refused
from then on. What only looks like such a sign is tried here too."""

from collections.abc import Callable

import pytest
from test_failsafe import (
    FOUND,
    OFFSET,
    RIG,
    SET,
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
from thermaestro_gateway.failsafe import WITHIN_US

LAST = 0xFFFF_FFFF
"""The highest number a message can have: none comes after it."""


def request(id: int = 50, value: int = 7, ttl_ms: int = 1000) -> p.Request:
    return p.Request(
        id=id,
        address=nibe.MODBUS40,
        token=nibe.WRITE_TOKEN,
        flags=p.RequestFlag.EXPECT_ANSWER,
        ttl_ms=ttl_ms,
        answer_timeout_ms=5000,
        frame=nibe.write_request(OFFSET, value),
    )


def on_its_way(client: Client, msg: p.Message) -> bytes:
    """Sent by the client, and not there yet."""
    client.seq += 1
    return p.encode(msg, key=client.key, seq=client.seq)


def arrives(
    control: Control, datagram: bytes, now_us: int, addr: tuple[str, int] = A
) -> list[p.Message]:
    return [p.decode(d).message for to, d in control.handle(datagram, addr, now_us) if to == addr]


def signed_answer(client: Client, msg: p.Message, now_us: int, seq: int | None = None) -> p.Message:
    """The gateway's answer, which only this session's key can have signed."""
    if seq is None:
        client.seq += 1
        seq = client.seq
    out = client.control.handle(p.encode(msg, key=client.key, seq=seq), client.addr, now_us)
    (answer,) = [d for to, d in out if to == client.addr]
    p.verify(answer, client.key)
    return p.decode(answer).message


def carried_out(control: Control, datagram: bytes, now_us: int) -> bool:
    """Whether the pump is sent what arrives now, half a second later: well within its time."""
    arrives(control, datagram, now_us)
    pump = Pump(control, {OFFSET: SET})
    pump.cycle(now_us + S // 2)
    return bool(pump.writes)


# --- What can still come ------------------------------------------------------------------


def test_a_requests_time_counts_from_when_it_arrives() -> None:
    """Sent at 19 s with 1 s to live, and a minute on its way: carried out at 79.5 s."""
    control = make()
    late = on_its_way(Client(control, A, 0), request())
    assert carried_out(control, late, 79 * S)


def test_without_a_key_nothing_ever_refuses_one() -> None:
    """Neither a later message, answered, nor a new session: nothing in it says which it was of."""
    control = make(psk=None)
    hello = p.encode(p.Hello(id=1))
    late = p.encode(request())
    arrives(control, hello, 0)
    arrives(control, p.encode(p.Cancel(id=50)), 20 * S)
    arrives(control, hello, 30 * S)
    assert carried_out(control, late, 79 * S)
    assert carried_out(control, late, 81 * S)  # and again: a network may deliver it twice


# --- What rules it out --------------------------------------------------------------------


def test_once_a_later_message_is_answered_nothing_sent_before_it_is_taken() -> None:
    control = make()
    client = Client(control, A, 0)
    late = on_its_way(client, request())
    answer = signed_answer(client, p.Cancel(id=50), 20 * S)
    assert isinstance(answer, p.Error)
    assert (answer.id, answer.code) == (50, p.ErrorCode.UNKNOWN_REQUEST)  # not there: yet, or ever
    assert not carried_out(control, late, 79 * S)
    assert control.stats.replays_rejected == 1


def test_one_that_waits_there_is_canceled_and_doesnt_come_twice() -> None:
    control = make()
    client = Client(control, A, 0)
    sent = on_its_way(client, request(ttl_ms=60_000))
    arrives(control, sent, 1 * S)
    answer = signed_answer(client, p.Cancel(id=50), 2 * S)
    assert isinstance(answer, p.Fate)
    assert (answer.stage, answer.detail) == (p.Stage.DROPPED, p.DropReason.CANCELED)
    assert not carried_out(control, sent, 3 * S)


def test_one_the_pump_has_taken_isnt_ruled_out_by_canceling_it() -> None:
    """The answer is the same as for one that never came: only that no more will is said."""
    control = make()
    client = Client(control, A, 0)
    assert carried_out(control, on_its_way(client, request()), 1 * S)
    answer = signed_answer(client, p.Cancel(id=50), 3 * S)
    assert isinstance(answer, p.Error)
    assert answer.code == p.ErrorCode.UNKNOWN_REQUEST


def test_a_message_still_unanswered_rules_nothing_out() -> None:
    """Sent isn't enough: both may be on their way, and come in the order they were sent."""
    control = make()
    client = Client(control, A, 0)
    late = on_its_way(client, request())
    on_its_way(client, p.Cancel(id=50))  # lost
    assert carried_out(control, late, 79 * S)


# --- How late it can come -----------------------------------------------------------------


def with_a_lease(seconds: int) -> tuple[Control, Client, bytes]:
    """A write sent right after an answered message, at 20 s."""
    control = make()
    client = Client(control, A, 15 * S, p.Option.u16(p.Tag.LEASE_S, seconds))
    client.earlier = on_its_way(client, p.Keepalive())  # type: ignore[attr-defined]
    signed_answer(client, p.Cancel(id=9), 20 * S)
    return control, client, on_its_way(client, request())


@pytest.mark.parametrize(("arrives_s", "taken"), [(29, True), (31, False)])
def test_sent_right_after_an_answer_it_comes_within_the_lease_or_never(
    arrives_s: int, taken: bool
) -> None:
    """Whatever was sent before that answer is refused, and renews nothing: only the write itself
    could have."""
    control, client, late = with_a_lease(10)
    for t in range(21, arrives_s):
        arrives(control, client.earlier, t * S)  # type: ignore[attr-defined]
        control.tick(t * S)
    control.tick(arrives_s * S)
    assert carried_out(control, late, arrives_s * S) is taken


def test_nor_where_the_gateway_was_held_up_meanwhile() -> None:
    """It comes in time, waits in a gateway that does nothing for a minute, and is the first thing
    that is looked at then."""
    control, _, late = with_a_lease(10)
    assert not carried_out(control, late, 80 * S)


# --- A client that starts again -----------------------------------------------------------


def test_a_new_session_from_the_same_address_ends_the_one_before() -> None:
    control = make()
    late = on_its_way(Client(control, A, 0), request())
    Client(control, A, 20 * S)
    assert not carried_out(control, late, 79 * S)


def test_nor_is_what_waits_in_the_earlier_one_carried_out() -> None:
    control = make()
    before = Client(control, A, 0)
    arrives(control, on_its_way(before, request(ttl_ms=60_000)), 1 * S)
    Client(control, A, 20 * S)
    pump = Pump(control, {OFFSET: SET})
    pump.cycle(21 * S)
    assert pump.writes == []


def test_one_from_another_address_doesnt() -> None:
    """A client started again sends from another port, where it doesn't ask for the same one: its
    earlier session goes on, and what was sent in it is taken."""
    control = make()
    before = Client(control, A, 0)
    late = on_its_way(before, request())
    again = Client(control, B, 20 * S)
    signed_answer(again, p.Cancel(id=50), 21 * S)
    assert carried_out(control, late, 79 * S)


def test_a_late_datagram_keeps_the_earlier_session_going() -> None:
    """So that a lease has passed since the client stopped doesn't say it is over."""
    control = make()
    before = Client(control, A, 0)
    first, second = on_its_way(before, p.Keepalive()), on_its_way(before, request())
    arrives(control, first, 119 * S)
    control.tick(200 * S)
    assert carried_out(control, second, 201 * S)


def test_the_earlier_sessions_own_key_ends_it_whatever_was_sent() -> None:
    """With the highest number, and answered, it is the last message that session takes: also by a
    client that kept its key and not how far it had counted."""
    control = make()
    before = Client(control, A, 0)
    late = [on_its_way(before, request(id=50 + n)) for n in range(3)]
    signed_answer(before, p.Cancel(id=1), 20 * S, seq=LAST)
    for n, datagram in enumerate(late):
        assert not carried_out(control, datagram, (79 + n) * S)


def test_a_gateway_started_again_takes_nothing_from_before() -> None:
    late = on_its_way(Client(make(), A, 0), request())
    control = make()  # with no session, whatever its boot id
    assert not carried_out(control, late, 1 * S)
    Client(control, B, 2 * S)
    assert not carried_out(control, late, 3 * S)


def clients(control: Control, client: Client, now_us: int) -> int:
    """How many sessions the gateway has, by its own signed word."""
    for to, d in control.tick(now_us):
        msg = p.decode(d).message
        if to == client.addr and isinstance(msg, p.Health):
            option = p.find(msg.options, p.Tag.CLIENTS)
            assert option is not None
            return option.as_int()
    raise AssertionError("no health came")


def test_the_only_session_there_is_has_none_before_it() -> None:
    control = make()
    late = on_its_way(Client(control, A, 0), request())
    subscribe = p.Option.pack(p.Tag.SUBSCRIBE, int(p.Subscription.HEALTH))
    again = Client(control, B, 20 * S, subscribe)
    assert clients(control, again, 40 * S) == 2
    for t in (60, 80, 100, 119):
        signed_answer(again, p.Cancel(id=9), t * S)
    control.tick(121 * S)
    assert clients(control, again, 160 * S) == 1
    assert not carried_out(control, late, 161 * S)


# --- An entry being triggered -------------------------------------------------------------


def back_during_the_read(*, client: bytes | None = None) -> tuple[Control, Pump, Client]:
    """Offline for its timeout, its entry's read taken by the pump, and back before the answer."""
    control = make()
    Client(control, A, 0, asking(300)).changes(arm(0), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    control.tick(302 * S)
    kwargs = {} if client is None else {"client": client}
    return control, pump, Client(control, B, 303 * S, asking(300), **kwargs)


def test_the_counts_and_reports_say_nothing_of_one_being_triggered() -> None:
    """Armed: none. Triggered: none. No report. And then it writes, seconds later."""
    control, pump, back = back_during_the_read()
    option = p.find(back.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack()[2:] == (0, 0)
    assert back.after_welcome == []
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    assert pump.writes == []
    pump.cycle(308 * S, (nibe.WRITE_TOKEN,))  # the write waited 4 s for its token
    assert pump.writes == [(OFFSET, FOUND)]
    assert control.failsafe is not None


def test_a_restore_isnt_written_long_after_what_it_rests_on_was_read() -> None:
    """Someone changes the register in between, at the pump: the shorter that is, the less."""
    _, pump, _ = back_during_the_read()
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    pump.registers[OFFSET] = 3
    pump.cycle(363 * S, (nibe.WRITE_TOKEN,))
    assert pump.registers[OFFSET] == 3


WITHIN_S = WITHIN_US // S


def test_that_is_five_seconds() -> None:
    """The time in which a change at the pump's display may be written over: part of what the
    protocol promises (docs/gateway-protocol.md §15), so not to be made longer in passing."""
    assert WITHIN_US == 5 * S


@pytest.mark.parametrize(("after_us", "written"), [(-1, True), (0, False), (1, False)])
def test_a_restore_is_written_within_that_of_asking_for_its_reading(
    after_us: int, written: bool
) -> None:
    """Counted from when the pump is asked: what it answers can't be older than that. The answer
    itself came three seconds later here."""
    control, pump, _ = back_during_the_read()
    read = control.engine.reply_for(nibe.MODBUS40, nibe.READ_TOKEN, 304 * S)
    assert read is not None
    pump.answer(read, 304 * S, 307 * S)
    pump.cycle((304 + WITHIN_S) * S + after_us, (nibe.WRITE_TOKEN,))
    assert bool(pump.writes) is written


def test_an_answer_that_takes_that_long_itself_is_asked_for_again() -> None:
    control, pump, _ = back_during_the_read()
    control.engine.default_answer_timeout_us = 60 * S
    read = control.engine.reply_for(nibe.MODBUS40, nibe.READ_TOKEN, 304 * S)
    assert read is not None
    pump.answer(read, 304 * S, 304 * S + WITHIN_US - 1000)
    pump.registers[OFFSET] = 3
    pump.run(310 * S, 320 * S)
    assert pump.writes == []


def test_read_again_as_often_as_it_takes_and_then_restored() -> None:
    """The pump asks for a write only every seven seconds: too late each time, until it isn't."""
    _, pump, _ = back_during_the_read()
    for t in (304, 311, 318):
        pump.control.tick(t * S)
        pump.cycle(t * S, (nibe.READ_TOKEN,))
        pump.cycle((t + 6) * S, (nibe.WRITE_TOKEN,))
    assert pump.writes == []
    pump.cycle(325 * S, (nibe.READ_TOKEN, nibe.WRITE_TOKEN))
    assert pump.writes == [(OFFSET, FOUND)]


def test_given_up_on_after_a_minute_with_nothing_written() -> None:
    _, pump, _ = back_during_the_read()
    for t in range(304, 380, 7):
        pump.sent += pump.control.tick(t * S)
        pump.cycle(t * S, (nibe.READ_TOKEN,))
    assert pump.writes == []
    said = [p.decode(d).message for _, d in pump.sent]
    outcomes = [m.outcome for m in said if isinstance(m, p.Triggered)]
    assert outcomes == [p.TriggeredOutcome.NO_ANSWER]


ASKS: dict[str, Callable[[], p.Message]] = {
    "disarm": lambda: p.Disarm(id=20, entry=0),
    "arm": lambda: arm(0),
}


@pytest.mark.parametrize("ask", ASKS)
def test_the_entry_itself_says_whether_it_is_being_triggered(ask: str) -> None:
    """Refused, as triggered, from its read until its outcome is acknowledged. Granted, nothing of
    it is under way: nothing is written after that answer, until it triggers anew."""
    control, pump, back = back_during_the_read()

    def asked(now_us: int) -> tuple[int, int]:
        (answer,) = [m for m in back.send(ASKS[ask](), now_us) if isinstance(m, p.Armed)]
        return answer.result, answer.detail

    under_way = (p.ArmResult.REFUSED, p.ArmRefusal.TRIGGERED)
    assert asked(303 * S + 1) == under_way  # its read isn't answered
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    assert asked(305 * S) == under_way  # its write isn't sent
    pump.cycle(306 * S, (nibe.WRITE_TOKEN,))
    assert pump.writes == [(OFFSET, FOUND)]
    assert asked(307 * S) == under_way  # not acknowledged
    back.send(p.AckTriggered(id=21, entry=0), 308 * S)
    granted = p.ArmResult.ARMED if ask == "arm" else p.ArmResult.DISARMED
    assert asked(309 * S)[0] == granted
    pump.run(310 * S, 500 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    assert control.failsafe is not None


@pytest.mark.parametrize("ask", ASKS)
def test_an_entry_never_triggered_is_granted_at_once(ask: str) -> None:
    control = make()
    Client(control, A, 0, asking(300)).changes(arm(0), 1 * S)
    back = Client(control, B, 100 * S, asking(300))
    (answer,) = back.send(ASKS[ask](), 101 * S)
    assert isinstance(answer, p.Armed)
    assert answer.result != p.ArmResult.REFUSED


def test_an_entry_waiting_its_turn_to_trigger_isnt_triggered_once_disarmed() -> None:
    """The first of two is under way; the second, answered as disarmed, never writes."""
    control = make()
    first = Client(control, A, 0, asking(300))
    first.changes(arm(0), 1 * S)
    first.changes(arm(1, 47012, 5, 9), 1 * S)
    pump = Pump(control, {OFFSET: SET, 47012: 5})
    control.tick(302 * S)
    back = Client(control, B, 303 * S, asking(300))
    (answer,) = back.send(p.Disarm(id=20, entry=1), 304 * S)
    assert isinstance(answer, p.Armed)
    assert answer.result == p.ArmResult.DISARMED
    pump.run(305 * S, 400 * S)
    assert pump.writes == [(OFFSET, FOUND)]


def test_a_client_asks_only_of_its_own() -> None:
    """Another client's entry being triggered isn't said to anyone else."""
    control, pump, other = back_during_the_read(client=RIG)
    (answer,) = other.send(p.Disarm(id=20, entry=0), 304 * S)
    assert isinstance(answer, p.Armed)
    assert answer.result == p.ArmResult.DISARMED
    pump.run(305 * S, 310 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    assert control.failsafe is not None


def test_no_answer_to_its_write_doesnt_say_it_wasnt_done() -> None:
    """The pump takes the restore, and its word on that is lost: reported as no answer."""
    control, pump, _ = back_during_the_read()
    pump.cycle(304 * S, (nibe.READ_TOKEN,))
    reply = control.engine.reply_for(nibe.MODBUS40, nibe.WRITE_TOKEN, 305 * S)
    assert reply is not None
    assert reply.frame == nibe.write_request(OFFSET, FOUND)
    token = telegram(nibe.WRITE_TOKEN, b"")
    control.on_exchange(
        Exchange(
            data=token + reply.frame + b"\x06",
            kind=p.FrameKind.TO_GATEWAY,
            telegram=nibe.parse_telegram(token),
            reply=reply,
            trailer=nibe.ACK,
            t_complete_us=305 * S,
            t_reply_us=305 * S,
        )
    )
    sent = [d for t in range(306, 320) for _, d in control.tick(t * S)]
    outcomes = [
        m.outcome for m in (p.decode(d).message for d in sent) if isinstance(m, p.Triggered)
    ]
    assert outcomes == [p.TriggeredOutcome.NO_ANSWER]
