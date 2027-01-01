"""`core/registers.py` and the gateway's own code together: two entries for one register, one of
them triggered, and the triggering cut short. What the gateway says of the one is learned as it says
it, and the other still stands. Nothing in production does this yet."""

from pathlib import Path

import pytest
from test_failsafe import FOUND, OFFSET, THERMAESTRO, A, Client, Pump, S, arm, asking, make
from test_power_loss import answered, takes, told_now
from test_power_loss import says as answers
from test_releasing import ARMED as SAYS_ARMED
from test_releasing import BLOCK, BLOCKED, BUSY, FREE, GONE, Registers, back, block
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.engine import DEFAULT_ANSWER_TIMEOUT_US
from thermaestro_gateway.failsafe import SHOWS_US
from writepath.told import shows

from thermaestro.core import registers as r
from thermaestro.core.registers import (
    By,
    Outcome,
    Record,
    There,
    Unlisted,
    Waits,
    Word,
    learn,
    shows_from,
)

FIRST, SECOND = 0xFFFE, 0  # -2 and 0, as the register has them
OUTCOMES = {
    p.TriggeredOutcome.RESTORED: Outcome.RESTORED,
    p.TriggeredOutcome.SKIPPED: Outcome.SKIPPED,
    p.TriggeredOutcome.NO_ANSWER: Outcome.UNCLEAR,
    p.TriggeredOutcome.UNVERIFIED: Outcome.UNVERIFIED,
}


def after(now: Record, *events: r.Event) -> Record:
    for event in events:
        now = learn(now, event)
    return now


def lasting() -> p.Option:
    return p.Option.pack(p.Tag.LEASE_S, 20)


class Both:
    """Thermaestro's record, and the gateway it speaks to. Entry `n` is for `values[n]`. The pump
    takes the first change, and the second unless it `holds` the first after it: it refused the
    second then, or, by `second`, accepted it and didn't keep it."""

    def __init__(
        self, state: Path, values: tuple[int, int], holds: int, second: Word | None = None
    ) -> None:
        self.state, self.outcomes = state, dict[int, Outcome]()
        self.control = make(state)
        self.pump = Pump(self.control, {OFFSET: FOUND})
        self.client = Client(self.control, A, 0, asking(300), lasting())
        self.record = after(Record(), r.Read(FOUND, 0.1))
        for n in (0, 1):
            self.record = after(self.record, r.Arming(n, values[n], FOUND))
            (said,) = self.client.send(arm(n, expected=values[n]), n + 1)
            assert isinstance(said, p.Armed)
            assert said.result == p.ArmResult.ARMED
            self.record = after(self.record, r.Armed(n))
        word = second or (Word.ACCEPTED if holds == SECOND else Word.REFUSED)
        for n, value in enumerate((FIRST, SECOND)):
            at = float(2 * n + 1)
            self.pump.refuses = n == 1 and word is Word.REFUSED
            self.writes(value, 10 + n)
            self.record = after(
                self.record,
                r.Reserved(f"{n}", By.SETTING, value, "offset"),
                r.HandedOver(f"{n}"),
                r.Answered(f"{n}", word if n else Word.ACCEPTED, shows(at)),
                *([r.Read(value, at + 0.5)] if n == 0 else []),
            )
        self.pump.refuses = False
        self.pump.registers[OFFSET] = holds

    def writes(self, value: int, at_us: int) -> None:
        """A request of this client's, Thermaestro's own or a person's."""
        frame = nibe.write_request(OFFSET, value)
        asked = p.Request(
            address=nibe.MODBUS40, token=nibe.WRITE_TOKEN, frame=frame, id=1000 + at_us % 1000
        )
        self.client.send(asked, at_us)
        self.pump.cycle(at_us)

    def one_is_triggered(self, *, answers: bool) -> None:
        """The first of them, as Thermaestro is silent."""
        self.control.tick(301 * S)
        if answers:
            self.pump.cycle(302 * S)
        else:
            self.control.tick(302 * S)
            takes(self.control, nibe.READ_TOKEN, 302 * S)
            self.control.tick(308 * S)

    def comes_back(self, *, power_lost: bool) -> None:
        """Before the gateway is done with the other one. Having lost power, it has that armed."""
        now_us = 309 * S
        if power_lost:
            self.control = make(self.state)
            self.pump = Pump(self.control, self.pump.registers)
            now_us = 1 * S
        self.record = after(self.record, r.Reconnected(400))
        self.client = Client(self.control, A, now_us, asking(300), lasting())
        for said in self.client.after_welcome:
            assert isinstance(said, p.Triggered)
            outcome = OUTCOMES[p.TriggeredOutcome(said.outcome)]
            self.outcomes[said.entry] = outcome
            self.record = after(self.record, r.Reported(said.entry, outcome, shows(350)))
        self.now_us = now_us

    def counted(self) -> int:
        option = p.find(self.client.welcome.options, p.Tag.FAILSAFE)
        assert option is not None
        _, _, armed, _ = option.unpack()
        return int(armed)

    def acknowledges(self, entry: int) -> None:
        (said,) = self.client.send(p.AckTriggered(id=90, entry=entry), self.now_us)
        assert isinstance(said, p.Armed)
        assert said.result == p.ArmResult.DISARMED
        self.record = after(self.record, r.Acknowledged(entry))


CASES = [
    pytest.param((FIRST, SECOND), SECOND, True, Outcome.SKIPPED, id="skipped, the second there"),
    pytest.param((SECOND, FIRST), FIRST, True, Outcome.SKIPPED, id="skipped, the first there"),
    pytest.param((FIRST, SECOND), FIRST, True, Outcome.RESTORED, id="restored, the first"),
    pytest.param((SECOND, FIRST), SECOND, True, Outcome.RESTORED, id="restored, the second"),
    pytest.param((FIRST, SECOND), SECOND, False, Outcome.UNCLEAR, id="no answer for the first"),
    pytest.param((SECOND, FIRST), FIRST, False, Outcome.UNCLEAR, id="no answer for the second"),
]


@pytest.mark.parametrize(("values", "holds", "answers", "outcome"), CASES)
def test_the_other_entry_stands_and_a_person_cant_have_its_value(
    tmp_path: Path, values: tuple[int, int], holds: int, answers: bool, outcome: Outcome
) -> None:
    both = Both(tmp_path / "failsafe.json", values, holds)
    both.one_is_triggered(answers=answers)
    both.comes_back(power_lost=True)
    assert both.outcomes == {0: outcome}
    both.acknowledges(0)
    left = [held for held in both.record.entries if held.there is not There.REPORTED]
    assert [held.value for held in left] == [values[1]]
    assert both.counted() == len(left)
    record = after(both.record, r.AllArmed(401))
    with pytest.raises(Unlisted, match="disarmed first"):
        learn(record, r.Reserved("p", By.PERSON, values[1]))

    # It is as well: the gateway would undo it.
    both.writes(values[1], both.now_us + 1)
    both.pump.writes.clear()
    start = both.now_us + 301 * S
    both.pump.run(start, start + 20 * S)
    assert both.pump.writes == [(OFFSET, FOUND)]


@pytest.mark.parametrize(("values", "holds", "answers", "outcome"), CASES)
def test_while_the_gateway_is_at_the_other_nothing_is_sent(
    tmp_path: Path, values: tuple[int, int], holds: int, answers: bool, outcome: Outcome
) -> None:
    """It counts none as armed then, and has said nothing of that one yet."""
    both = Both(tmp_path / "failsafe.json", values, holds)
    both.one_is_triggered(answers=answers)
    both.comes_back(power_lost=False)
    assert both.outcomes == {0: outcome}
    both.acknowledges(0)
    assert [held.there for held in both.record.entries] == [There.UNSURE]
    assert both.counted() == 0
    for value in (values[1], 3):
        with pytest.raises(Unlisted, match="may be restoring"):
            learn(both.record, r.Reserved("p", By.PERSON, value))


def test_started_again_in_between_it_is_the_same(tmp_path: Path) -> None:
    both = Both(tmp_path / "failsafe.json", (FIRST, SECOND), SECOND)
    both.one_is_triggered(answers=True)
    both.record = after(both.record, r.Started(390))
    both.comes_back(power_lost=True)
    both.acknowledges(0)
    record = after(both.record, r.AllArmed(401), r.Read(SECOND, 402), r.Due(r.Reason.STOP))
    assert record.owed is not None
    assert record.owed.ours == {SECOND}
    after(record, r.Reserved("z", By.RESTORE, FOUND))


def test_one_that_wasnt_kept_leaves_the_earlier_one_to_a_person(tmp_path: Path) -> None:
    """The pump accepted the second and holds the first: the gateway can't tell that from someone
    who chose the first since. It restores nothing, and a person is asked."""
    both = Both(tmp_path / "failsafe.json", (FIRST, SECOND), FIRST, Word.ACCEPTED)
    both.pump.writes.clear()
    both.one_is_triggered(answers=True)
    both.comes_back(power_lost=False)
    both.pump.run(both.now_us + 1, both.now_us + 5 * S)
    assert both.outcomes == {0: Outcome.UNCLEAR}
    assert both.pump.writes == []
    assert both.pump.registers[OFFSET] == FIRST
    assert both.record.ask
    assert both.record.owed is not None
    assert FIRST in both.record.owed.ours


# --- A block handed back -------------------------------------------------------------------------


class Block:
    """Thermaestro has activated a block, and then hasn't been heard for its timeout."""

    def __init__(self, state: Path | None = None) -> None:
        self.control = make(state)
        self.registers = Registers({BLOCK: FREE})
        self.pump = Pump(self.control, self.registers)
        client = Client(self.control, A, 0, asking(300))
        assert answered(client, block(), 2 * S) == SAYS_ARMED
        self.writes(client, BLOCKED, 2 * S)
        self.pump.writes.clear()
        self.record = after(
            Record(),
            r.Read(FREE, 1),
            r.Arming(0, BLOCKED, FREE),
            r.Armed(0),
            r.Reserved("a", By.SETTING, BLOCKED, "block", block=True),
            r.HandedOver("a"),
            r.Answered("a", Word.ACCEPTED, shows(2)),
            r.Read(BLOCKED, 3),
            r.Due(r.Reason.MINIMUM),
        )

    def writes(self, client: Client, value: int, at_us: int) -> None:
        frame = nibe.write_request(BLOCK, value)
        asked = p.Request(
            address=nibe.MODBUS40, token=nibe.WRITE_TOKEN, frame=frame, id=at_us // S + 1000
        )
        client.send(asked, at_us)
        self.pump.cycle(at_us)

    def comes_back(self, at_us: int) -> Client:
        """What it is told as it comes, it learns: the reports, and, with nothing else there to
        speak for it, whether its one entry is counted as armed."""
        self.record = after(self.record, r.Reconnected(at_us / S))
        client = back(self.control, at_us)
        for said in client.after_welcome:
            assert isinstance(said, p.Triggered)
            self.hears(said, at_us)
        if told_now(self.control) == (1, 0):
            self.record = after(self.record, r.AllArmed(at_us / S))
        return client

    def hears(self, said: p.Triggered, at_us: int) -> None:
        outcome = OUTCOMES[p.TriggeredOutcome(said.outcome)]
        over = said.triggered_us / S if said.triggered_us else None
        at = shows_from(over, at_us / S, SHOWS_US / S)
        self.record = after(self.record, r.Reported(said.entry, outcome, at))

    def acknowledges(self, client: Client, at_us: int) -> None:
        result, _ = answered(client, p.AckTriggered(entry=0, id=90), at_us)
        assert result in (p.ArmResult.ARMED, p.ArmResult.DISARMED)
        armed = result == p.ArmResult.ARMED
        self.record = after(self.record, r.Acknowledged(0, armed=armed))

    @property
    def may_release(self) -> bool:
        try:
            learn(self.record, r.Reserved("z", By.RELEASE, FREE))
        except Unlisted:
            return False
        return True


def test_a_block_goes_to_the_gateway_and_back_and_one_of_them_at_a_time_releases_it() -> None:
    both = Block()
    both.registers.lost = 2
    both.pump.run(GONE, GONE + 4 * S)
    assert both.pump.writes == [(BLOCK, FREE)]  # and nothing came of it
    client = both.comes_back(GONE + 5 * S)
    assert not both.may_release
    both.acknowledges(client, GONE + 6 * S)
    assert [held.there for held in both.record.entries] == [There.ARMED]
    assert not both.may_release  # not before it is read
    both.record = after(both.record, r.Read(both.registers[BLOCK], 407))
    assert not both.may_release  # nor by what the gateway's own may not show in yet
    both.record = after(both.record, r.Read(both.registers[BLOCK], 415))
    assert both.may_release
    both.pump.writes.clear()
    both.pump.run(GONE + 7 * S, GONE + 300 * S)
    assert both.pump.writes == []  # Thermaestro is there: the gateway leaves it be

    # Its own is lost as well, and it is gone again: the entry is as good as before.
    both.record = after(both.record, r.Reserved("z", By.RELEASE, FREE), r.HandedOver("z"))
    both.writes(client, FREE, GONE + 301 * S)
    both.record = after(both.record, r.Answered("z", Word.ACCEPTED, shows(701)))
    assert both.registers[BLOCK] == BLOCKED
    both.pump.run(GONE + 302 * S, GONE + 620 * S)
    assert both.registers[BLOCK] == FREE


def test_while_the_pump_has_the_gateways_release_thermaestro_sends_none() -> None:
    """It is told neither that the entry is armed nor what came of it, until that is over."""
    both = Block()
    both.control.tick(GONE)
    both.pump.cycle(GONE, (nibe.READ_TOKEN,))
    takes(both.control, nibe.WRITE_TOKEN, GONE + S)
    client = both.comes_back(GONE + 2 * S)
    assert [held.there for held in both.record.entries] == [There.UNSURE]
    both.record = after(both.record, r.Read(BLOCKED, 403))
    assert not both.may_release
    assert answered(client, p.AckTriggered(entry=0, id=9), GONE + 3 * S) == BUSY
    answers(both.control, nibe.WRITE_ANSWER, b"\x01", GONE + 4 * S)
    assert both.control.failsafe is not None
    (said,) = both.control.failsafe.reports(THERMAESTRO, GONE + 5 * S)
    both.hears(said, GONE + 5 * S)
    assert not both.may_release
    both.acknowledges(client, GONE + 6 * S)
    assert not both.may_release  # by what was read at 403, while the pump had it
    assert both.record.release_waits_for is Waits.READING
    both.record = after(both.record, r.Read(BLOCKED, 407))
    assert not both.may_release  # it may not show yet
    both.record = after(both.record, r.Read(BLOCKED, 404 + SHOWS_US / S + 1))
    assert both.may_release


@pytest.mark.parametrize("told", ["at once", "in the next session", "after a loss of power"])
@pytest.mark.parametrize("answer", [b"\x01", b"\x00", None])
def test_what_is_read_before_its_release_can_show_permits_none(
    tmp_path: Path, answer: bytes | None, told: str
) -> None:
    """Accepted, refused or never answered; and however late Thermaestro is told. Each reading is
    taken when it is said to be, and only one from after that time permits another release."""
    both = Block(tmp_path / "state.json")
    both.control.tick(GONE)
    both.pump.cycle(GONE, (nibe.READ_TOKEN,))
    takes(both.control, nibe.WRITE_TOKEN, GONE + S)
    now_us, over = GONE + 2 * S, GONE + 4 * S
    if told == "after a loss of power":
        both.control = make(tmp_path / "state.json")
        now_us = 2 * S  # by its own clock; Thermaestro goes by its own as well
        both.record = after(both.record, r.Read(BLOCKED, 401.5))
        client = back(both.control, now_us)
        both.record = after(both.record, r.Reconnected(402))
        (said,) = client.after_welcome
        assert isinstance(said, p.Triggered)
        assert said.triggered_us == 0
        from_then = 402 + (DEFAULT_ANSWER_TIMEOUT_US + SHOWS_US) / S
        event = r.Reported(0, Outcome.UNVERIFIED, shows_from(None, 402, SHOWS_US / S))
        both.record = after(both.record, event)
    else:
        client = both.comes_back(now_us)
        both.record = after(both.record, r.Read(BLOCKED, 403))
        if answer is None:
            over = GONE + S + DEFAULT_ANSWER_TIMEOUT_US
            both.control.tick(over)
        else:
            answers(both.control, nibe.WRITE_ANSWER, answer, over)
        now_us = over + S
        if told == "at once":
            assert both.control.failsafe is not None
            (said,) = both.control.failsafe.reports(THERMAESTRO, now_us)
            both.hears(said, now_us)
        else:  # what it was told was lost with its session
            client = both.comes_back(now_us)
        from_then = (over + SHOWS_US) / S
    assert not both.may_release
    both.acknowledges(client, now_us + S)
    assert not both.may_release
    for at in (from_then - 5, from_then - 1e-6):
        both.record = after(both.record, r.Read(BLOCKED, at))
        assert (both.may_release, both.record.release_waits_for) == (False, Waits.READING)
    both.record = after(both.record, r.Read(BLOCKED, from_then))
    assert both.may_release


def test_where_the_pump_hadnt_taken_it_thermaestro_may_at_once() -> None:
    both = Block()
    both.control.tick(GONE)
    both.pump.cycle(GONE, (nibe.READ_TOKEN,))  # its write waits
    both.comes_back(GONE + S)
    assert [held.there for held in both.record.entries] == [There.QUIET]
    both.record = after(both.record, r.Read(BLOCKED, 403))
    assert both.may_release
    both.pump.run(GONE + 2 * S, GONE + 20 * S)
    assert both.pump.writes == []
