"""What a tank's household will draw by kind of day: the line nine days in ten stay within,
evaluated against the week and simpler guesses, and planned with once it beats them."""

import itertools
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from thermaestro.core import AuditLog, Values
from thermaestro.core.values import Key
from thermaestro.intents import kinds
from thermaestro.intents.calendar import Calendar
from thermaestro.intents.resolve import Resolver
from thermaestro.learn import Learned, Learnings, drawn, occupied, records
from thermaestro.learn.hotwater import DRAWS, LOSS, HotWater, TankKeys, evaluated_at, planned
from thermaestro.learn.records import DAY_KIND, DRAW, TANK_DAY, DrawObserved, Gap, TankDay
from thermaestro.planner.optimizer import Optimizer
from thermaestro.store import Database

D0 = date(2026, 9, 28)  # a Monday
TANK = "dev:hp1/dhw"


def day(n: int) -> date:
    return D0 + timedelta(days=n)


def shower(size: float, hour: int = 7) -> tuple[float, ...]:
    return tuple(size if h == hour else 0.0 for h in range(24))


def past(n: int, size: float, kind: str = "home", free: bool = False) -> drawn.Past:
    return drawn.Past(day(n), shower(size), kind, free)  # type: ignore[arg-type]


# --- the line ------------------------------------------------------------------------------


def test_the_line_is_what_nine_days_in_ten_stay_within() -> None:
    days = [past(n, float(n + 1)) for n in range(10)]  # showers of 1 to 10
    hours = [(day(20), h) for h in range(24)]
    found = drawn.line(hours, {day(20): drawn.Ahead(day(20), "home", False)}, days, False)
    assert found is not None
    assert found[:2] == [0.0, 0.0]  # nothing before 07:00
    assert found[2] == 9.0  # by 09:00: nine of the ten stay within 9
    assert found[-1] == 9.0
    assert sum(drawn.hourly(found)) == pytest.approx(9.0)
    assert all(a <= b for a, b in itertools.pairwise(found))
    assert min(drawn.hourly(found)) >= 0.0


def test_two_days_ahead_are_any_two_past_days() -> None:
    days = [past(n, 2.0) for n in range(5)] + [past(5, 10.0)]
    hours = [(day(20), h) for h in range(24)] + [(day(21), h) for h in range(24)]
    ahead = {d: drawn.Ahead(d, "home", False) for d in (day(20), day(21))}
    found = drawn.line(hours, ahead, days, False)
    assert found is not None
    # 36 combinations: 25 of 2 + 2, 10 with one 10, one of 10 + 10; nine in ten within 12.
    assert found[-1] == 12.0
    seasoned = {d: drawn.Ahead(d, "home", False, 1.5) for d in (day(20), day(21))}
    assert drawn.line(hours, seasoned, days, False)[-1] == pytest.approx(18.0)  # type: ignore[index]


def test_the_draws_are_shown_in_words() -> None:
    from thermaestro.web.learn_operations import _shown

    def shown(value: dict[str, float]) -> str:
        return _shown(Learned(name=DRAWS, scope=TANK, kind="model", value=value))

    assert shown({"by_class": 0.0}) == "working days and free days together"
    assert shown({"by_class": 1.0, "recent": 1.0}) == (
        "working days and free days apart, from the last two weeks"
    )


def test_a_kind_seen_too_little_takes_more_days() -> None:
    days = [past(n, 5.0) for n in range(6)] + [past(6, 0.0, "away"), past(7, 0.0, "away")]
    assert len(drawn.pool(days, "away", False, False)) == 8  # two days away: every day
    days.append(past(8, 0.0, "away"))
    assert {d.kind for d in drawn.pool(days, "away", False, False)} == {"away"}
    days += [past(9, 9.0, free=True), past(10, 9.0, free=True)]
    assert len(drawn.pool(days, "home", True, True)) == 8  # two free days: all home ones
    days.append(past(11, 9.0, free=True))
    assert {d.free for d in drawn.pool(days, "home", True, True)} == {True}
    assert drawn.pool([past(0, 1.0, "unknown")], "home", False, False) == []


def test_the_recent_version_takes_the_last_two_weeks_where_it_has_enough() -> None:
    older = [past(n, 5.0) for n in range(20)]
    recent = [past(n, 9.0) for n in range(40, 45)]
    since = day(45) - timedelta(days=drawn.RECENT_DAYS)
    found = drawn.pool(older + recent, "home", False, False, since)
    assert {d.hourly[7] for d in found} == {9.0}
    few = drawn.pool(older + recent[:2], "home", False, False, since)
    assert len(few) == 22  # two days in the last two weeks: all eight weeks' days


def test_each_day_ahead_takes_its_kind() -> None:
    """Away while a request holds, a return the day it ends, home after; else as last
    concluded."""
    start = datetime.combine(day(0), datetime.min.time(), UTC)
    back = start + timedelta(days=1, hours=12)
    days = [day(0), day(1), day(2)]

    def expected(last: str | None, asked: list[occupied.Span]) -> occupied.Expected:
        return occupied.Expected(start, last, asked)

    gone: list[occupied.Span] = [(start - timedelta(days=1), back)]
    found = drawn.kinds_ahead(days, UTC, expected("home", gone), lambda d: d.weekday() >= 5)
    assert [found[d][0] for d in days] == ["away", "return", "home"]
    leaving = drawn.kinds_ahead(days, UTC, expected("home", [(back, None)]), lambda d: False)
    assert [leaving[d][0] for d in days] == ["home", "departure", "away"]
    nobody = drawn.kinds_ahead(days, UTC, expected("away", []), lambda d: False)
    assert {k for k, _ in nobody.values()} == {"away"}
    unknown = drawn.kinds_ahead(days, UTC, expected(None, []), lambda d: False)
    assert unknown[day(0)][0] == "home"


def ahead_of(
    start: datetime, made: datetime, back: datetime
) -> tuple[list[str], tuple[float, ...], occupied.Expected]:
    """With nobody home last concluded, an away request made at `made` until `back`,
    planned at `start`: the tank's three days, the heating's 48 hours, and the policy."""
    request = kinds.away(back, {}, principal="u:1", created=made)
    resolver = Resolver([request], {})
    away = occupied.Expected(start, "away", occupied.asked_away(resolver))
    days = [start.date() + timedelta(days=i) for i in range(3)]
    found = drawn.kinds_ahead(days, UTC, away, lambda d: False)
    planner = Optimizer(cast(Any, None), cast(Any, None), cast(Any, None), cast(Any, None))
    planner.occupied = lambda: "away"
    slot = start.timestamp() // 900 * 900  # the heating's hours begin at the slot's start
    heating = planner._home_ahead(resolver, [slot], start)
    hours = [datetime.fromtimestamp(slot, UTC) + timedelta(hours=h, minutes=30) for h in range(48)]
    assert [0.0 if away(at) else 1.0 for at in hours] == list(heating)  # one policy
    return [found[d][0] for d in days], heating, away


def test_after_a_return_ahead_the_days_are_home_as_the_heating_expects() -> None:
    """Planned at noon on a Friday with nobody home, an away request ending at 18:00 on
    Saturday: Sunday is home for the tank, as for the heating, not away again."""
    start = datetime.combine(day(4), datetime.min.time(), UTC) + timedelta(hours=12)
    days, heating, _ = ahead_of(start, start - timedelta(days=5), start + timedelta(hours=30))
    assert days == ["away", "return", "home"]
    assert heating == (0.0,) * 30 + (1.0,) * 18


def test_a_short_away_between_the_heatings_hours_counts_for_both() -> None:
    """Asked at 12:05, planned at 12:08, back at 12:10: the request ended between the
    heating's quarter hours, and both plans expect the household home after it."""
    noon = datetime.combine(day(4), datetime.min.time(), UTC) + timedelta(hours=12)
    start = noon + timedelta(minutes=8)
    made, back = noon + timedelta(minutes=5), noon + timedelta(minutes=10)
    days, heating, away = ahead_of(start, made, back)
    assert days == ["return", "home", "home"]
    assert heating == (1.0,) * 48
    assert away(noon + timedelta(minutes=9))
    assert not away(back)
    # Ended at 12:03, before the plan at 12:08 though after its slot began: for both, as
    # last concluded, from the plan's moment, not the slot's.
    days, heating, _ = ahead_of(start, noon - timedelta(hours=1), noon + timedelta(minutes=3))
    assert days == ["away", "away", "away"]
    assert heating == (0.0,) * 48


# --- evaluating it ----------------------------------------------------------------------------


def moment(
    actual: list[float], mine: list[float], other: list[float], recent: list[float] | None = None
) -> drawn.Moment:
    guesses = {g: other for g in drawn.OTHERS} | {m: mine for m in drawn.MODELS}
    if recent is not None:
        guesses |= {"recent": recent, "recent_by_class": recent}
    return drawn.Moment(tuple(actual), "home", guesses)


def test_the_version_that_scores_best_is_kept() -> None:
    """The last two weeks only, where they predict better; the plain line where nothing
    scores better than it."""
    better = [moment([9.0] * 16, [5.0] * 16, [3.0] * 16, recent=[9.5] * 16) for _ in range(7)]
    found = drawn.score(better)
    assert (found.recent, found.by_class) == (True, False)
    same = [moment([9.0] * 16, [9.5] * 16, [3.0] * 16) for _ in range(7)]
    found = drawn.score(same)
    assert (found.recent, found.by_class) == (False, False)


def test_it_is_evaluated_by_its_quantile_loss_against_the_others() -> None:
    near = [moment([5.0] * 16, [5.5] * 16, [3.0] * 16) for _ in range(7)]
    found = drawn.score(near)
    assert found.validated
    assert found.why == drawn.VALIDATED
    assert (found.args["within"], found.args["blocks"]) == (7 * 16, 7 * 16)
    assert found.args["within_home"] == 1.0
    assert found.args["days_home"] == 7
    # A line far too high: always within, but it costs more than a guess a little low.
    high = [moment([5.0] * 16, [50.0] * 16, [4.0] * 16) for _ in range(7)]
    assert not drawn.score(high).validated
    assert drawn.score(near[:6]).why == drawn.FEW


def test_the_quantile_loss_weights_too_low_nine_times_too_high() -> None:
    assert drawn.pinball(10.0, 9.0) == pytest.approx(0.9)
    assert drawn.pinball(9.0, 10.0) == pytest.approx(0.1)


# --- the learner and the planner -------------------------------------------------------------


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with await Database.open(tmp_path / "t.db") as db:
        yield db


TRIPS = (range(20, 24), range(33, 37))
DAYS = 40


def drawn_on(n: int) -> tuple[float, ...]:
    """A shower at 07:00 and the dishes at 19:00 at home, a little more on some days;
    nothing while away."""
    if any(n in t for t in TRIPS):
        return (0.0,) * 24
    out = [0.0] * 24
    out[7] = 6.0 + (n % 3)
    out[19] = 3.0
    return tuple(out)


async def recorded(db: Database) -> None:
    week = [0.0] * 24
    week[7], week[19] = 6.0, 3.0
    rows = [
        records.row(
            TANK_DAY,
            datetime.combine(day(n), datetime.min.time(), UTC).timestamp(),
            TankDay(
                day=day(n),
                hourly=list(drawn_on(n)),
                predicted=week,  # the week: a day at home, every day
                baseline=[9.0 / 24] * 24,
                draws=2,
                drawn=9.0,
                charges=1,
                k=0.01,
                opens=0.5,
                season=1.0,
                ahead=week * 2,
            ),
        )
        for n in range(DAYS)
    ]
    await db.run(lambda t: records.keep(t, TANK, rows))
    conclusions = [(datetime.combine(day(0), datetime.min.time(), UTC).timestamp(), "home")]
    for trip in TRIPS:
        # Gone at 20:00 the evening before, back at 18:00 on the trip's last day.
        left = datetime.combine(day(trip[0]), datetime.min.time(), UTC) - timedelta(hours=4)
        back = datetime.combine(day(trip[-1]), datetime.min.time(), UTC) + timedelta(hours=18)
        conclusions += [(left.timestamp(), "away"), (back.timestamp(), "home")]
    await db.run(
        lambda t: t.executemany(
            "INSERT INTO occupancy (concluded, began, state, why, args)"
            " VALUES (?, ?, ?, 'x', '{}')",
            [(at, at, state) for at, state in conclusions],
        )
    )


async def learned(db: Database, tmp_path: Path) -> tuple[Learnings, float]:
    learnings = Learnings(db, AuditLog(tmp_path / "audit"))
    await learnings.load()
    tank = HotWater(
        db, Values(db), cast(Any, SimpleNamespace(instances={})), learnings, lambda k: True
    )
    now = datetime.combine(day(DAYS), datetime.min.time(), UTC).timestamp() + 3600
    point = Key("dev", "hp1/dhw/temp.top")
    keys = TankKeys(TANK, point, point, point, point)
    await tank._by_kind(keys, Calendar(UTC), now)
    return learnings, now


async def test_the_learner_proves_it_where_the_household_comes_and_goes(
    db: Database, tmp_path: Path
) -> None:
    await recorded(db)
    learnings, _ = await learned(db, tmp_path)
    found = learnings.get(DRAWS, TANK)
    assert found is not None
    assert (found.state, found.why) == ("validated", drawn.VALIDATED), found.args
    assert int(found.args["days_away"]) >= 2
    kinds = {k.day: k.kind for _, k in await records.read(db, TANK, DAY_KIND)}
    assert [kinds[day(n)] for n in (19, 20, 22, 23, 24)] == [
        "departure",
        "away",
        "away",
        "return",
        "home",
    ]


def test_a_midnight_is_evaluated_with_what_was_concluded_by_then() -> None:
    """Away for three days, nothing drawn; later, nobody home concluded at 10:00 from twelve
    quiet hours, dated from 22:00 the evening before: at that midnight it wasn't known, so
    the line was two days at home's, not two days away's."""
    away = (1, 2, 3, 7, 8, 9)
    read = {day(n): (0.0,) * 24 if n in away else drawn_on(n) for n in range(10)}
    issued: dict[date, tuple[list[float] | None, list[float] | None]] = {
        d: (None, None) for d in read
    }

    def at(n: int, hour: float = 0.0) -> float:
        return datetime.combine(day(n), datetime.min.time(), UTC).timestamp() + hour * 3600

    rows: list[occupied.Row] = [
        (at(0), at(0), "home"),
        (at(1), at(1), "away"),  # the alarm, at once
        (at(4), at(4), "home"),
        (at(7, 10), at(6, 22), "away"),
    ]
    found = evaluated_at(day(7), "away", read, issued, rows, UTC, lambda d: False)
    assert found.kind == "away"
    assert found.guesses["plain"][-1] >= 2 * 9.0
    later = evaluated_at(day(8), "away", read, issued, rows, UTC, lambda d: False)
    assert later.guesses["plain"][-1] == 0.0  # by then it was known: two days away


def test_a_midnight_is_evaluated_only_with_what_was_known_then() -> None:
    """Nothing first known after the midnight changes a guess made at it: the day just
    ended (read only after midnight), the week as it stood once it had learned from that
    day or later, what was concluded later, and the two days evaluated themselves."""
    week = [0.25] * 48
    read: dict[date, tuple[float, ...]] = {day(n): (0.25,) * 24 for n in range(12)}
    issued: dict[date, tuple[list[float] | None, list[float] | None]] = {
        d: (week, [0.25] * 24) for d in read
    }
    rows: list[occupied.Row] = [(day_at(0), day_at(0), "home")]
    evaluated = day(10)
    found = evaluated_at(evaluated, "home", read, issued, rows, UTC, lambda d: False)
    assert set(found.guesses) == {*drawn.MODELS, *drawn.OTHERS}
    later = dict(read)
    for n in (9, 10, 11):  # the day just ended, and the two evaluated
        later[day(n)] = (1.25,) * 24
    later_issued = dict(issued)
    for n in (10, 11):  # the week once it had learned from the day just ended, and later
        later_issued[day(n)] = ([1.25] * 48, [1.25] * 24)
    later_rows = [*rows, (day_at(10, 1), day_at(8), "away")]
    changed = evaluated_at(evaluated, "home", later, later_issued, later_rows, UTC, lambda d: False)
    assert changed.guesses == found.guesses
    assert changed.actual != found.actual


def day_at(n: int, hour: float = 0.0) -> float:
    return datetime.combine(day(n), datetime.min.time(), UTC).timestamp() + hour * 3600


def with_tank(unit: str) -> SimpleNamespace:
    return SimpleNamespace(
        described=SimpleNamespace(
            nodes=[
                SimpleNamespace(path=unit, kind="unit"),
                SimpleNamespace(path=f"{unit}/dhw", kind="dhw_tank"),
            ]
        )
    )


async def test_another_tanks_gap_changes_no_guess_made_before_it_was_known(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two tanks, home until day 11, then nobody: whether the second was read on day 13
    is known only after day 14's midnight, so its gap then changes no guess made at that
    midnight or before, evaluated at whatever minute (off the assessment's quarter hours too)."""
    home = range(4, 12)
    second = "dev2:hp2/dhw"

    def stored(n: int, gap: bool = False) -> records.Row:
        if gap:
            return records.row(TANK_DAY, day_at(n), Gap(day=day(n), skipped="gap"))
        amount = 12.0 if n in home else 0.0
        return records.row(
            TANK_DAY,
            day_at(n),
            TankDay(
                day=day(n),
                hourly=[amount / 24] * 24,
                predicted=None,
                baseline=[0.25] * 24,
                drawn=amount,
                draws=0,
                charges=0,
                k=0.01,
                opens=0.5,
                season=1.0,
                ahead=[0.25] * 48,
            ),
        )

    observed = [
        records.row(DRAW, t, DrawObserved(start=t, end=t + 300, size=6.0))
        for t in (day_at(n, h) for n in home for h in (8, 20))
    ]
    host = cast(Any, SimpleNamespace(instances={"dev": with_tank("hp1"), "dev2": with_tank("hp2")}))
    evaluated: list[Sequence[drawn.Moment]] = []
    score = drawn.score

    def stored_score(moments: Sequence[drawn.Moment]) -> drawn.Scored:
        evaluated.append(moments)
        return score(moments)

    monkeypatch.setattr(drawn, "score", stored_score)

    async def guesses(store: Database, minute: int) -> list[Mapping[str, Sequence[float]]]:
        learnings = Learnings(store, AuditLog(tmp_path / "audit"))
        await learnings.load()
        tank = HotWater(store, Values(store), host, learnings, lambda k: True)
        first, _ = tank.tanks()
        evaluated.clear()
        await tank._by_kind(first, Calendar(UTC), day_at(16, 1) + minute * 60)
        assert set(evaluated[-1][-1].guesses) == {*drawn.MODELS, *drawn.OTHERS}
        return [m.guesses for m in evaluated[-1]]

    async with await Database.open(tmp_path / "gap.db") as gap:
        first = [*(stored(n) for n in range(16)), *observed]
        whole = [stored(n) for n in range(16)]
        missed = [stored(n, n == 13) for n in range(16)]
        await db.run(lambda t: records.keep(t, TANK, first))
        await db.run(lambda t: records.keep(t, second, whole))
        await gap.run(lambda t: records.keep(t, TANK, first))
        await gap.run(lambda t: records.keep(t, second, missed))
        for minute in (0, 7, 22, 50):
            assert await guesses(gap, minute) == await guesses(db, minute)


async def test_the_plan_gets_the_line_for_who_is_home(db: Database, tmp_path: Path) -> None:
    await recorded(db)
    learnings, now = await learned(db, tmp_path)
    await learnings.put(Learned(name=LOSS, scope=TANK, kind="model", value=0.01, state="validated"))
    start = datetime.fromtimestamp(now, UTC)
    calendar = Calendar(UTC)
    home = await planned(db, learnings, TANK, calendar, lambda d: 1.0, start, nobody(start, "home"))
    away = await planned(db, learnings, TANK, calendar, lambda d: 1.0, start, nobody(start, "away"))
    assert home is not None
    assert away is not None
    assert home[0] == pytest.approx(0.01)
    assert len(home[1]) == drawn.HORIZON_H
    assert sum(home[1]) >= 2 * 9.0  # two days at home, the heavier ones
    assert sum(away[1]) == pytest.approx(0.0)


def nobody(start: datetime, last: str) -> occupied.Expected:
    """Whoever was last concluded home or away, with nothing asked."""
    return occupied.Expected(start, last, [])


async def test_the_tank_plans_a_day_at_home_after_a_return_ahead(
    db: Database, tmp_path: Path
) -> None:
    """Nobody home at noon, back at 18:00 the day after: the morning after that is planned
    as at home, with its shower, not as another day away."""
    await recorded(db)
    learnings, now = await learned(db, tmp_path)
    await learnings.put(Learned(name=LOSS, scope=TANK, kind="model", value=0.01, state="validated"))
    start = datetime.fromtimestamp(now, UTC) + timedelta(hours=11)
    back = start + timedelta(hours=30)
    request = kinds.away(back, {}, principal="u:1", created=start - timedelta(days=5))
    resolver = Resolver([request], {})
    away = occupied.Expected(start, "away", occupied.asked_away(resolver))
    found = await planned(db, learnings, TANK, Calendar(UTC), lambda d: 1.0, start, away)
    assert found is not None
    assert sum(found[1][:12]) == pytest.approx(0.0)  # the rest of a day away
    assert sum(found[1][36:]) >= 6.0  # the morning at home: its shower


async def test_a_household_that_draws_more_now_is_followed(db: Database, tmp_path: Path) -> None:
    """Six weeks at 6 a day, then two at 10, children home from school: the last two
    weeks' version is kept, and the plan's line follows the 10."""
    week = [0.0] * 24
    week[7], week[19] = 4.0, 2.0
    rows = []
    for n in range(DAYS + 16):
        drawn_day = [0.0] * 24
        drawn_day[7], drawn_day[19] = (4.0, 2.0) if n < DAYS else (7.0, 3.0)
        rows.append(
            records.row(
                TANK_DAY,
                datetime.combine(day(n), datetime.min.time(), UTC).timestamp(),
                TankDay(
                    day=day(n),
                    hourly=drawn_day,
                    predicted=week,
                    baseline=[6.0 / 24] * 24,
                    draws=2,
                    drawn=sum(drawn_day),
                    charges=1,
                    k=0.01,
                    opens=0.5,
                    season=1.0,
                    ahead=week * 2,
                ),
            )
        )
    await db.run(lambda t: records.keep(t, TANK, rows))
    home = datetime.combine(day(0), datetime.min.time(), UTC).timestamp()
    await db.run(
        lambda t: t.execute(
            "INSERT INTO occupancy (concluded, began, state, why, args)"
            " VALUES (?, ?, 'home', 'x', '{}')",
            (home, home),
        )
    )
    learnings = Learnings(db, AuditLog(tmp_path / "audit"))
    await learnings.load()
    tank = HotWater(
        db, Values(db), cast(Any, SimpleNamespace(instances={})), learnings, lambda k: True
    )
    now = datetime.combine(day(DAYS + 16), datetime.min.time(), UTC).timestamp() + 3600
    point = Key("dev", "hp1/dhw/temp.top")
    await tank._by_kind(TankKeys(TANK, point, point, point, point), Calendar(UTC), now)
    found = learnings.get(DRAWS, TANK)
    assert found is not None
    assert isinstance(found.value, dict)
    assert found.value["recent"] == 1.0, found.args
    await learnings.put(Learned(name=LOSS, scope=TANK, kind="model", value=0.01, state="validated"))
    start = datetime.fromtimestamp(now, UTC)
    planned_now = await planned(
        db, learnings, TANK, Calendar(UTC), lambda d: 1.0, start, nobody(start, "home")
    )
    assert planned_now is not None
    assert sum(planned_now[1]) == pytest.approx(2 * 10.0)


async def test_until_validated_the_plan_keeps_the_week(db: Database, tmp_path: Path) -> None:
    learnings = Learnings(db, AuditLog(tmp_path / "audit"))
    await learnings.load()
    start = datetime(2026, 11, 9, tzinfo=UTC)
    assert await planned(db, learnings, TANK, Calendar(UTC), lambda d: 1.0, start) is None
