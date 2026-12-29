"""`core/registers.py` and the gateway's own code together: two entries for one register, one of
them triggered, and the triggering cut short. What the gateway says of the one is learned as it says
it, and the other still stands. Nothing in production does this yet."""

from pathlib import Path

import pytest
from test_failsafe import FOUND, OFFSET, A, Client, Pump, S, arm, asking, make
from test_power_loss import takes
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p

from thermaestro.core import registers as r
from thermaestro.core.registers import By, Outcome, Record, There, Unlisted, Word, learn

FIRST, SECOND = 0xFFFE, 0  # -2 and 0, as the register has them
OUTCOMES = {
    p.TriggeredOutcome.RESTORED: Outcome.RESTORED,
    p.TriggeredOutcome.SKIPPED: Outcome.SKIPPED,
    p.TriggeredOutcome.NO_ANSWER: Outcome.UNCLEAR,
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
                r.Answered(f"{n}", word if n else Word.ACCEPTED, at),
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
            self.record = after(self.record, r.Reported(said.entry, outcome, 350, 400))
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
