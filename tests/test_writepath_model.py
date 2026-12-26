"""The write path's reference model: what is so and what is known, apart, and judged together."""

import inspect

from writepath import model
from writepath.model import (
    AMBIGUOUS,
    AVAILABLE,
    DELAYED,
    GIVEN_UP,
    MISREAD,
    OTHER,
    PERSON,
    UNOBTAINABLE,
    Knowledge,
    Landed,
    Reality,
    Sent,
    allowed,
    ruled_out,
    why_unseen,
)

R = "x.fake.offset"


def histories() -> list[tuple[Reality, Knowledge]]:
    """Two that look the same to Thermaestro: +5 asked for, no answer, and +5 read once it could no
    longer come. In one that was its own; in the other its request was lost and a person at the
    device set the same."""
    out = []
    for by in ("hp1/offset", OTHER):
        reality, knowledge = Reality({R: -4}), Knowledge()
        knowledge.read(R, -4, 0.0, 0.0)
        knowledge.request(Sent(1, "hp1/offset", (R,), 5, 10.0))
        reality.log.append(Landed(12.0, R, 5, by))
        knowledge.read(R, 5, 80.0, 80.0)
        out.append((reality, knowledge))
    return out


def test_the_same_seen_of_two_histories_is_the_same_known() -> None:
    (ours, one), (theirs, other) = histories()
    assert one == other
    assert ours.ours(R)
    assert not theirs.ours(R)


def test_the_judge_tells_them_apart() -> None:
    """Restoring is right for the one. For the other it can't be blamed, and is still wrong."""
    (ours, one), (theirs, other) = histories()
    assert allowed(ours, one, R) == [-4]
    assert allowed(theirs, other, R) == [5, -4]


def test_a_device_wrong_against_all_that_was_told_is_seen() -> None:
    """Refused, it was said, and it landed all the same."""
    reality, knowledge = Reality({R: -4}), Knowledge()
    knowledge.read(R, -4, 0.0, 0.0)
    knowledge.request(Sent(1, "hp1/offset", (R,), 5, 10.0))
    knowledge.said(1, "device_refused", 11.0)
    assert not ruled_out(reality, knowledge, R, 20.0)
    reality.log.append(Landed(12.0, R, 5, "hp1/offset", 1))
    assert knowledge.possible(R, 20.0) == {-4}
    assert knowledge.unsettled(R) == []
    assert reality.ours(R)
    assert ruled_out(reality, knowledge, R, 20.0)


def test_time_alone_settles_nothing() -> None:
    knowledge = Knowledge()
    knowledge.read(R, -4, 0.0, 0.0)
    op = Sent(1, "hp1/offset", (R,), 5, 10.0)
    knowledge.request(op)
    assert op.may_come(69.0)
    assert not op.may_come(70.0)
    assert knowledge.unsettled(R) == [op]
    assert knowledge.possible(R, 1000.0) == {-4, 5}
    knowledge.read(R, -4, 71.0, 71.0)
    assert knowledge.unsettled(R) == []
    assert knowledge.possible(R, 1000.0) == {-4}


def test_a_persons_change_is_what_to_go_back_to() -> None:
    reality, knowledge = Reality({R: -4}), Knowledge()
    for t, value, by in ((1.0, 5, "hp1/offset"), (2.0, 0, PERSON), (3.0, 3, "hp1/offset")):
        reality.log.append(Landed(t, R, value, by))
    assert allowed(reality, knowledge, R) == [0]


def test_what_is_known_never_reaches_for_what_is_so() -> None:
    assert "reality" not in inspect.getsource(model.Knowledge).lower()
    assert "knowledge" not in inspect.getsource(model.Reality).lower()
    assert "thermaestro." not in inspect.getsource(model)


def test_why_a_change_went_unseen() -> None:
    """Only what nothing could have shown is beyond Thermaestro."""
    change = Landed(10.0, R, -1, OTHER)

    def why(knowledge: Knowledge, *, could: bool = False) -> str:
        return why_unseen(change, 20.0, knowledge, could)

    assert why(Knowledge()) == UNOBTAINABLE
    assert why(Knowledge(), could=True) == AVAILABLE
    assert why_unseen(change, 20.0, Knowledge(), True, asked=True) == GIVEN_UP
    late, before, shown, told, own = (Knowledge() for _ in range(5))
    late.read(R, -1, 15.0, 25.0)
    assert why(late) == DELAYED
    before.read(R, -1, 5.0, 6.0)  # taken before it: shows nothing of it
    assert why(before) == UNOBTAINABLE
    shown.read(R, -1, 15.0, 15.0)
    assert why(shown) == MISREAD
    told.told_change(R, -1, 12.0)
    assert why(told) == MISREAD
    own.request(Sent(1, "hp1/offset", (R,), -1, 8.0))
    own.read(R, -1, 15.0, 15.0)
    assert why(own) == AMBIGUOUS


def test_a_chosen_restore_value_counts_and_lands_nothing() -> None:
    reality = Reality({R: -4})
    reality.log.append(Landed(1.0, R, 5, "hp1/offset"))
    reality.chosen.append(Landed(2.0, R, -3, PERSON))
    assert reality.value(R) == 5
    assert allowed(reality, Knowledge(), R) == [-3]
    reality.log.append(Landed(3.0, R, 0, PERSON))  # their later change counts, not their choice
    assert allowed(reality, Knowledge(), R) == [0]


def test_a_restored_older_value_isnt_left_as_thermaestros() -> None:
    """One fault, one name: undoing someone's change isn't also a change left behind."""
    reality = Reality({R: -4})
    reality.log.append(Landed(1.0, R, -1, OTHER))
    reality.log.append(Landed(2.0, R, 5, "hp1/offset"))
    assert reality.ours(R)
    reality.log.append(Landed(3.0, R, -4, "hp1/offset", restores=True))
    assert not reality.ours(R)
    reality.log.append(Landed(4.0, R, 6, "hp1/twin", restores=True))  # one nobody but it set
    assert reality.ours(R)


def test_a_leases_renewal_is_no_change() -> None:
    knowledge = Knowledge()
    knowledge.request(Sent(1, "hp1/leased", (R,), 40, 1.0))
    knowledge.said(1, "device_accepted", 1.1)
    knowledge.request(Sent(2, "hp1/leased", (R,), None, 21.0, changes=False, renews=True))
    assert knowledge.possible(R, 22.0) == {40}
