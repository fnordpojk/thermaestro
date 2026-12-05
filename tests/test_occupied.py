"""Whether anyone was home, hour by hour and day by day, as the learners read it: from what
occupancy concluded, and before it, from the draws the tank's learner kept."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from thermaestro.learn import records
from thermaestro.learn.occupied import Row, Timeline, assess, history, line, timeline
from thermaestro.learn.records import DRAW, TANK_DAY, DrawObserved, Gap, TankDay
from thermaestro.occupancy import QUIET_ONE_S, State
from thermaestro.store import Database

TANK = "pump:hp1/dhw"
D0 = date(2026, 10, 5)


def at(day: int, hour: float) -> float:
    """`hour` o'clock on day `day` from `D0`, UTC."""
    start = datetime.combine(D0 + timedelta(days=day), datetime.min.time(), UTC)
    return (start + timedelta(hours=hour)).timestamp()


def on(day: int) -> date:
    return D0 + timedelta(days=day)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with await Database.open(tmp_path / "t.db") as db:
        yield db


async def concluded(db: Database, *rows: tuple[float, float | None, State, str]) -> None:
    await db.run(
        lambda t: t.executemany(
            "INSERT INTO occupancy (concluded, began, state, why, args) VALUES (?, ?, ?, ?, '{}')",
            rows,
        )
    )


async def stored(
    db: Database, read: list[int], draws: list[float], gaps: tuple[int, ...] = ()
) -> None:
    """The tank's learner's days read, as kept: `read` days, the draws in them, and gaps."""
    days = [
        records.row(
            TANK_DAY,
            at(n, 0),
            TankDay(
                day=on(n),
                hourly=[0.0] * 24,
                predicted=None,
                baseline=None,
                draws=0,
                drawn=0.0,
                charges=0,
                k=0.0,
                opens=0.5,
                season=1.0,
            ),
        )
        for n in read
    ]
    days += [records.row(TANK_DAY, at(n, 0), Gap(day=on(n), skipped="gap")) for n in gaps]
    observed = [records.row(DRAW, d, DrawObserved(start=d, end=d + 300, size=4.0)) for d in draws]
    await db.run(lambda t: records.keep(t, TANK, [*days, *observed]))


# --- from what occupancy concluded ---------------------------------------------------------------


async def test_an_absence_counts_from_its_start_once_it_is_concluded(db: Database) -> None:
    """Twelve quiet hours conclude an absence dated from the last activity: read before it
    was concluded, those hours were home, and nothing concluded later is used."""
    await concluded(
        db,
        (at(0, 8.5), at(0, 8), "home", "activity"),
        (at(1, 7), at(0, 19), "away", "quiet"),
    )
    before = await timeline(db, at(0, 23), at(0, 0), [], UTC)
    assert before.at(at(0, 7)) == "unknown"
    assert before.at(at(0, 21)) == "home"
    after = await timeline(db, at(1, 8), at(0, 0), [], UTC)
    assert after.at(at(0, 18)) == "home"
    assert after.at(at(0, 21)) == "away"


def test_a_later_conclusion_overrides_from_when_it_began() -> None:
    rows: list[Row] = [
        (at(0, 8), at(0, 8), "home"),
        (at(2, 8), at(1, 12), "away"),  # put right later: away since the day before
        (at(3, 9), at(3, 9), "home"),
    ]
    observed = line(rows)
    assert [observed.at(at(1, h)) for h in (11, 13)] == ["home", "away"]
    assert observed.at(at(3, 10)) == "home"
    assert observed.starts == (at(0, 8), at(1, 12), at(3, 9))


def test_an_hour_is_what_held_through_most_of_it() -> None:
    observed = Timeline((at(0, 8.25), at(0, 9.75)), ("home", "away"))
    assert observed.hour(at(0, 8)) == "home"  # three quarters home
    assert observed.hour(at(0, 9)) == "home"
    assert observed.hour(at(0, 7)) == "unknown"
    half = Timeline((at(0, 8), at(0, 8.5)), ("home", "away"))
    assert half.hour(at(0, 8)) == "home"  # half each: the earlier


# --- days ----------------------------------------------------------------------------------------


def test_days_are_labeled_by_their_waking_hours() -> None:
    observed = line(
        [
            (at(0, 6), at(0, 6), "home"),
            (at(1, 12), at(1, 12), "away"),  # leaves at noon
            (at(3, 18), at(3, 18), "home"),  # back in the evening
            (at(4, 8), at(4, 8), "away"),  # at work and at school
            (at(4, 16), at(4, 16), "home"),
            (at(5, 23), at(5, 23), "away"),  # leaves at night
            (at(7, 12), at(7, 12), "home"),  # the cat sitter, for an hour
            (at(7, 13), at(7, 13), "away"),
        ]
    )
    days = [observed.day(on(n), UTC) for n in range(9)]
    assert days == [
        "home",
        "departure",
        "away",
        "return",
        "home",  # out between, home at both ends
        "home",
        "away",
        "away",  # a visit leaves the day away
        "away",
    ]
    assert observed.day(on(-1), UTC) == "unknown"


def test_a_day_with_a_waking_hour_not_known_is_not_known() -> None:
    observed = line([(at(0, 12), at(0, 12), "home")])
    assert observed.day(on(0), UTC) == "unknown"
    assert observed.day(on(1), UTC) == "home"


# --- before occupancy was assessed live -------------------------------------------------------


async def test_the_kept_draws_are_assessed_as_a_house_with_one_source(db: Database) -> None:
    """Home from a draw; away once the tank was read and quiet for a day, from the last draw;
    home again at the next."""
    draws = [at(0, 7), at(0, 19), at(1, 8), at(4, 8), at(4, 20), at(5, 8), at(5, 20)]
    await stored(db, list(range(6)), draws)
    observed = await timeline(db, at(6, 1), at(0, 0), [TANK], UTC)
    assert observed.at(at(0, 6)) == "unknown"
    assert observed.at(at(0, 7.5)) == "home"
    assert observed.at(at(1, 8.5)) == "away"  # concluded a day on, from the last draw
    assert observed.at(at(4, 8.5)) == "home"
    assert [observed.day(on(n), UTC) for n in range(6)] == [
        "home",
        "departure",
        "away",
        "away",
        "return",
        "home",
    ]


async def test_a_day_the_tank_wasnt_read_isnt_quiet(db: Database) -> None:
    await stored(db, [0, 2], [at(0, 8), at(2, 20)], gaps=(1,))
    observed = await timeline(db, at(3, 1), at(0, 0), [TANK], UTC)
    assert "away" not in observed.states  # quiet from 08:00, but not for a day with the tank read


async def test_what_the_draws_tell_is_known_once_their_day_was_read(
    db: Database, tmp_path: Path
) -> None:
    """A day is read an hour after it ends. Home until 20:00 on day 11, then quiet: nobody
    home, concluded on day 12 and known once it was read. As at day 14's midnight day 13
    isn't read yet, so whether it was read since, with a draw late in it, or not changes
    nothing known then, whatever minute the draws are assessed from; from 01:00 its draw
    is known, and that it wasn't read."""
    draws = [at(n, h) for n in range(4, 12) for h in (8, 20)]
    await stored(db, list(range(13)), draws)
    async with await Database.open(tmp_path / "later.db") as later:
        await stored(later, list(range(14)), [*draws, at(13, 23)])
        midnight = at(14, 0)
        moments = [at(n, h) for n in range(14) for h in range(0, 24, 3)] + [midnight]
        for minute in (7, 22, 50):  # off the quarter hours
            since = at(0, 0) + minute * 60
            off = (
                (await history(db, since, at(15, 1), [TANK], UTC)),
                await history(later, since, at(15, 1), [TANK], UTC),
            )
            observed = line(off[0], midnight), line(off[1], midnight)
            assert [observed[0].at(t) for t in moments] == [observed[1].at(t) for t in moments]
            assert observed[0].at(midnight) == "away"
            assert line(off[0], at(14, 1)).starts[-1] == at(13, 0)  # the gap, from its start
        unread = await history(db, at(0, 0), at(15, 1), [TANK], UTC)
        read = await history(later, at(0, 0), at(15, 1), [TANK], UTC)
        then = line(unread, midnight), line(read, midnight)
        assert [then[0].at(t) for t in moments] == [then[1].at(t) for t in moments]
        assert then[1].at(midnight) == "away"
        # Quiet for a day by 20:00 on day 12: known once day 12 was read, not before.
        assert line(read, at(12, 22)).at(at(12, 21)) == "home"
        assert line(read, at(13, 1)).at(at(12, 21)) == "away"
        assert line(read, at(14, 1)).at(at(13, 23.5)) == "home"
        assert line(unread, at(14, 1)).at(at(13, 12)) == "unknown"


async def test_an_absence_concluded_late_in_a_day_is_known_once_that_day_was_read(
    db: Database,
) -> None:
    """The last draw at 23:55 on day 1: quiet for a day by 23:55 on day 2, so known once
    day 2 was read, whatever minute the draws are assessed from (read since before then)."""
    await stored(db, list(range(-8, 4)), [at(1, 8), at(1, 23 + 55 / 60)])
    for minute in (0, 7, 22, 50):
        rows = await history(db, at(0, 0) + minute * 60, at(4, 1), [TANK], UTC)
        assert line(rows, at(3, 0.99)).at(at(2, 12)) == "home"
        assert line(rows, at(3, 1)).at(at(2, 12)) == "away"


def test_a_gap_is_dated_and_known_from_its_first_moment_not_read() -> None:
    """No step spans where reading stops or starts again, wherever that is."""
    read = [(0.0, 1000.0), (5000.0, 99_999.0)]
    rows = assess([10.0], read, 0.0, 9000.0, lambda t: False, lambda t: t + 1)
    assert rows == [(11.0, 10.0, "home"), (1001.0, 1000.0, "unknown")]
    later = assess([], read, 0.0, 99_999.0, lambda t: False, lambda t: t)
    assert later[-1] == (5000.0 + QUIET_ONE_S, 5000.0, "away")


async def test_a_day_not_read_stays_not_known_after_a_later_absence(db: Database) -> None:
    """A draw on day 0, day 1 not read, then two quiet days: day 1 isn't known before the
    absence is concluded or after, and the absence is dated from when reading began again,
    not from the draw before the gap."""
    await stored(db, [0, 2, 3], [at(0, 8)], gaps=(1,))
    before = await timeline(db, at(2, 8), at(0, 0), [TANK], UTC)
    after = await timeline(db, at(3, 1), at(0, 0), [TANK], UTC)
    for observed in (before, after):
        assert observed.day(on(1), UTC) == "unknown"
        assert observed.share(at(1, 12)) is None
        assert observed.at(at(0, 12)) == "home"
    assert before.at(at(2, 7)) == "unknown"  # read again, but not quiet for a day yet
    assert after.at(at(2, 0.5)) == "away"
    assert after.starts[after.states.index("away")] == at(2, 0)


@dataclass
class Bound:
    value: object


class Force:
    def __init__(self, at: datetime) -> None:
        self._at = at

    def bound(self, target: str, scope: str) -> Bound | None:
        night = self._at.hour >= 22 or self._at.hour < 7
        return Bound(True) if target == "quiet" and scope == "house" and night else None


class Quiet:
    """Quiet hours from 22:00 to 07:00 UTC, as the household's intents give them."""

    async def resolver(self) -> "Quiet":
        return self

    def in_force(self, at: datetime) -> Force:
        return Force(at)


async def test_the_households_quiet_hours_are_not_counted(db: Database) -> None:
    """From a draw at 18:00: four hours to 22:00 and fifteen the next day count, nineteen;
    without quiet hours, a day."""
    await stored(db, [0, 1, 2], [at(0, 18)])
    asleep = await timeline(db, at(2, 6), at(0, 0), [TANK], UTC, Quiet())  # type: ignore[arg-type]
    assert "away" not in asleep.states
    awake = await timeline(db, at(2, 6), at(0, 0), [TANK], UTC)
    assert awake.at(at(0, 19)) == "away"


async def test_what_occupancy_concluded_takes_over_from_the_kept_draws(db: Database) -> None:
    """The draws are assessed only until occupancy's first conclusion; from then on, only
    what it concluded counts."""
    await stored(db, list(range(5)), [at(0, 8), at(4, 12)])
    await concluded(
        db,
        (at(3, 10), at(3, 10), "home", "disarmed"),
        (at(4, 8), at(4, 8), "away", "alarm"),
    )
    observed = await timeline(db, at(5, 0), at(0, 0), [TANK], UTC)
    assert observed.at(at(2, 0)) == "away"  # from the draws: a day quiet after 08:00
    assert observed.at(at(3, 11)) == "home"
    assert observed.at(at(4, 13)) == "away"  # the alarm, whatever the draw at noon
