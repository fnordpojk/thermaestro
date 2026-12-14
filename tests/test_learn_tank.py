"""The hot-water tank learned from its two temperatures and the pump's demand: against the
simulated house's tank, whose draws and standing loss are known, and piece by piece."""

from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from plant import begin, draw

from thermaestro.core import AuditLog, Values
from thermaestro.core.values import Key, Sample
from thermaestro.learn import Learned, Learnings, water
from thermaestro.learn import tank as t
from thermaestro.learn.hotwater import DEMAND, LOSS, HotWater, expected
from thermaestro.learn.inputs import Check, States
from thermaestro.learn.records import Gap, TankDay
from thermaestro.learn.service import BEHAVED, _still_validated
from thermaestro.planner.model import Tank
from thermaestro.planner.rules import TANK_LOSS_C_H, expected_top
from thermaestro.store import Database

UTC_ZONE = ZoneInfo("UTC")
DAYS = 9


@cache
def recorded(seed: int = 3, days: int = DAYS) -> tuple[Any, dict[str, list[Sample]]]:
    """The plant's tank, a reading a minute, as the pump would show it."""
    scenario = draw(seed, start=datetime(2026, 1, 12, tzinfo=UTC))
    plant = begin(scenario)
    out: dict[str, list[Sample]] = {"top": [], "low": [], "demand": []}
    for _ in range(days * 24 * 60):
        out["top"].append(Sample(plant.t, round(plant.top, 1), None, "good"))
        out["low"].append(Sample(plant.t, round(plant.bottom, 1), None, "good"))
        out["demand"].append(Sample(plant.t, None, plant.demand, "good"))
        plant.run(60)
    return scenario, out


def truth(scenario: Any, day: date) -> list[tuple[datetime, float]]:
    """The scenario's draws on a day: when, and how many liters."""
    start = datetime.combine(day, datetime.min.time(), UTC)
    return [(start + timedelta(hours=d.hour), d.liters) for d in scenario.draws]


def heard(samples: list[Sample], end: float) -> States:
    """The samples, their plugin heard from throughout."""
    return States(samples, [(samples[0].t, end)])


def read(scenario: Any, series: dict[str, list[Sample]], day: date) -> t.Day:
    top, low = t.Series(series["top"]), t.Series(series["low"])
    start, end = t.bounds(day, UTC_ZONE)
    found = t.charges(heard(series["demand"], end + 3600), end + 3600, top)
    hours = t.steps(top, low, found, start - 7 * 86_400, end, step=3600)
    k = t.loss_rate(hours) or 0.0
    quarters = t.steps(top, low, found, start - 7 * 86_400, end)
    return t.read_day(day, UTC_ZONE, top, low, found, k, t.threshold(quarters, k), 1.0)


def test_the_standing_loss_is_found() -> None:
    scenario, series = recorded()
    top, low = t.Series(series["top"]), t.Series(series["low"])
    end = series["top"][-1].t
    found = t.charges(heard(series["demand"], end), end, top)
    k = t.loss_rate(t.steps(top, low, found, series["top"][0].t, end, step=3600))
    assert k is not None
    # The plant: 1.5 W/K over 180 l of water, about 0.0072 an hour; the room is 18 °C.
    assert k == pytest.approx(scenario.tank.loss_w_k * 3600 / (180 * 4186), rel=0.1)


def _hours(fall: Any, n: int, start: int = 0) -> list[tuple[float, float, float, float]]:
    """`n` quiet hours from hour `start`, the tank 25 to 40 K above the room, each falling by
    `fall(i, height)`."""
    out = []
    for i in range(start, start + n):
        height = 25 + 15 * (i % 7) / 6
        f = fall(i, height)
        m0 = t.ROOM_C + height + f / 2
        out.append((i * 3600.0, (i + 1) * 3600.0, m0, m0 - f))
    return out


def _small_draws(i: int) -> float:
    """A little more than the loss in most hours, as small draws make it."""
    return ((i * 37) % 11) / 40


def test_the_small_falls_of_most_hours_are_counted_in_the_loss() -> None:
    def fall(i: int, height: float) -> float:
        return 0.02 * height + _small_draws(i)

    hours = _hours(fall, 200)
    k = t.loss_rate(hours) or 0.0
    predicted = sum(k * ((m0 + m1) / 2 - t.ROOM_C) for _, _, m0, m1 in hours)
    fell = sum(m0 - m1 for _, _, m0, m1 in hours)
    # The quietest hours alone would leave out a tenth of a degree an hour: the tank would be
    # expected to last longer than it does.
    assert abs(predicted - fell) / len(hours) < 0.03


def test_the_standing_loss_is_tested_against_the_planners_guess() -> None:
    assert t.LOSS_GUESS_C_H == TANK_LOSS_C_H

    def by_height(i: int, height: float) -> float:
        return 0.02 * height + _small_draws(i)

    def steady(i: int, height: float) -> float:
        return 0.8 + _small_draws(i)

    for fall in (by_height, steady):
        verdict = t.evaluate_loss(_hours(fall, 200), _hours(fall, 48, start=200))
        assert verdict is not None
        # A steady fall the guess misses is still predicted better by what was learned.
        assert verdict.validated, (fall.__name__, verdict)


def test_a_tank_that_cools_as_the_planner_guesses_isnt_validated() -> None:
    def fall(i: int, height: float) -> float:
        return t.LOSS_GUESS_C_H + _small_draws(i) - 0.125

    verdict = t.evaluate_loss(_hours(fall, 200), _hours(fall, 48, start=200))
    assert verdict is not None
    assert not verdict.validated
    assert t.evaluate_loss(_hours(fall, 10), _hours(fall, 48, start=10)) is None  # too few


def test_the_draws_are_found_where_they_were() -> None:
    scenario, series = recorded()
    found = missed = extra = 0
    for n in range(2, DAYS - 1):
        day = date(2026, 1, 12) + timedelta(days=n)
        observed = read(scenario, series, day).draws
        real = [(w, liters) for w, liters in truth(scenario, day) if liters >= 12]
        for when, _ in real:
            near = [d for d in observed if abs(d.at - when.timestamp()) <= 3600]
            found += bool(near)
            missed += not near
        extra += sum(
            1
            for d in observed
            if all(abs(d.at - w.timestamp()) > 3600 for w, _ in truth(scenario, day))
        )
    assert found >= 0.8 * (found + missed), (found, missed)
    assert extra <= DAYS, extra


def test_a_bigger_draw_counts_for_more() -> None:
    scenario, series = recorded()
    sizes: dict[float, list[float]] = {}
    for n in range(2, DAYS - 1):
        day = date(2026, 1, 12) + timedelta(days=n)
        observed = read(scenario, series, day).draws
        for when, liters in truth(scenario, day):
            near = [d.size for d in observed if abs(d.at - when.timestamp()) <= 3600]
            if near:
                sizes.setdefault(liters, []).append(max(near))
    small = [s for liters, found in sizes.items() if liters < 20 for s in found]
    large = [s for liters, found in sizes.items() if liters > 35 for s in found]
    assert small, "no small draw found"
    assert large, "no large draw found"
    assert sum(large) / len(large) > 1.5 * sum(small) / len(small)


def test_a_draw_that_starts_a_charge_counts_up_to_it() -> None:
    q = 900.0
    quarters = [(0.0, q, 50.0, 49.9), (q, 2 * q, 49.9, 47.0), (2 * q, 2 * q + 300, 47.0, 44.0)]
    found = t.draws(quarters, 0.0, 0.5)
    assert len(found) == 1
    assert found[0].size == pytest.approx(5.9, abs=0.01)
    assert found[0].end == 2 * q + 300
    after = [*quarters, (3 * q, 4 * q, 47.0, 44.0)]  # after the charge: another draw
    assert len(t.draws(after, 0.0, 0.5)) == 2


def test_the_week_learns_day_by_day() -> None:
    week = t.Demand()
    week.learn(0, [1.0] * 24)
    week.learn(0, [3.0] * 24)
    assert week.day(0)[0] == pytest.approx(2.0)  # a running mean at first
    for _ in range(20):
        week.learn(0, [0.0] * 24)
    assert week.day(0)[0] < 0.3  # then a weight of a tenth, so it forgets
    again = t.Demand.from_value(week.to_value())
    assert again.hours == pytest.approx(week.hours, abs=1e-3)
    assert again.observed == week.observed


def test_what_is_expected_follows_the_week_and_the_holidays() -> None:
    week = t.Demand()
    week.learn(6, [0.0] * 7 + [4.0] + [0.0] * 16)  # Sunday 07:00
    monday = datetime(2026, 12, 21, tzinfo=UTC)
    christmas = date(2026, 12, 25)

    def weekday(d: date) -> int:
        return 6 if d == christmas else d.weekday()

    ahead = t.expected(week, weekday, UTC_ZONE, lambda d: 1.0, monday, 5 * 24)
    assert ahead[4 * 24 + 7] == 4.0  # Friday the 25th counts as a Sunday
    assert sum(ahead) == 4.0
    doubled = t.expected(week, weekday, UTC_ZONE, lambda d: 2.0, monday, 5 * 24)
    assert sum(doubled) == 8.0


def test_the_cold_water_follows_the_seasons() -> None:
    assert water.inlet(date(2026, 2, 1), 7.0, 18.0, well=True) == 7.0
    winter = water.inlet(date(2026, 2, 15), 7.0, 18.0, well=False)
    summer = water.inlet(date(2026, 8, 15), 7.0, 18.0, well=False)
    assert winter < 8 < summer
    assert water.season(date(2026, 2, 15), 7.0, 18.0, well=False) > 1
    assert water.season(date(2026, 8, 15), 7.0, 18.0, well=False) < 1
    south = water.season(date(2026, 8, 15), 7.0, 18.0, well=False, south=True)
    assert south > 1


def test_a_validation_is_kept_through_a_quiet_week() -> None:
    validated = Check("dev", "hp1/auxiliary/power", "usable", "Behaved as it should.", 100.0)
    quiet = Check("dev", "hp1/auxiliary/power", "not_yet", "Not seen.", 200.0)
    stored = _still_validated(quiet, validated)
    assert (stored.verdict, stored.why, stored.args) == ("usable", BEHAVED, {"observed": 100.0})
    later = _still_validated(Check("dev", "hp1/auxiliary/power", "not_yet", "x", 300.0), stored)
    assert later.args == {"observed": 100.0}  # still when it was last seen
    wrong = Check("dev", "hp1/auxiliary/power", "not_usable", "Never 0.", 300.0)
    assert _still_validated(wrong, stored).verdict == "not_usable"


def test_the_rules_use_the_tank_once_it_has_validated_itself() -> None:
    now = datetime(2026, 1, 12, 5, 30, tzinfo=UTC)
    then = now + timedelta(hours=2)
    guessed = Tank("dev:hp1/dhw", 50.0, 45.0)
    assert expected_top(guessed, now, then) == 50.0 - 2 * TANK_LOSS_C_H
    draws = (0.0, 6.0, 0.0)  # 05:00, 06:00, 07:00
    learned = Tank("dev:hp1/dhw", 50.0, 45.0, loss_per_h=0.01, draws=draws)
    top = expected_top(learned, now, then)
    assert top == pytest.approx(50.0 - 0.01 * 30 * 2 - 6.0)


async def test_the_tank_is_learned_day_by_day_and_kept(tmp_path: Path) -> None:
    n = 12  # each weekday seen, and then a few more days
    _, series = recorded(days=n)
    node = SimpleNamespace
    described = node(
        nodes=[node(path="hp1", kind="unit"), node(path="hp1/dhw", kind="dhw_tank")],
        points=[],
    )
    host = cast(Any, node(instances={"dev": node(described=described)}))
    keys = {
        "top": Key("dev", "hp1/dhw/temp.top"),
        "low": Key("dev", "hp1/dhw/temp.charge"),
        "demand": Key("dev", "hp1/demand"),
    }
    async with await Database.open(tmp_path / "t.db") as db:
        await db.run(
            lambda tr: tr.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (k.instance, k.point, s.t, s.value, s.text, s.quality)
                    for name, k in keys.items()
                    for s in series[name]
                ],
            )
        )
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()
        usable = {"yes": True}
        hot = HotWater(db, Values(db), host, learnings, lambda key: usable["yes"])
        end = series["top"][-1].t
        await hot.run(end)
        week = learnings.get(DEMAND, "dev:hp1/dhw")
        assert week is not None
        assert week.n == n - 1  # every whole day but today, which isn't over
        loss = learnings.get(LOSS, "dev:hp1/dhw")
        assert loss is not None
        assert isinstance(loss.value, float)
        days = [d for _, d in await hot.days("dev:hp1/dhw", 0.0)]
        assert len(days) == n - 1
        assert sum(d.draws for d in days if isinstance(d, TankDay)) >= 2 * (n - 1)
        # Each day keeps the week's next two days as it stood at the next midnight: what
        # each of them was then predicted when it was read itself.
        read = {d.day: d for d in days if isinstance(d, TankDay)}
        compared = 0
        for day, observed in read.items():
            later = [read.get(day + timedelta(days=i)) for i in (1, 2)]
            if observed.ahead is None or any(x is None or x.predicted is None for x in later):
                continue
            assert observed.ahead == [v for x in later for v in x.predicted or ()]  # type: ignore[union-attr]
            compared += 1
        assert compared >= 2
        await hot.run(end)  # nothing new to read
        assert len(await hot.days("dev:hp1/dhw", 0.0)) == n - 1
        # Not used until validated: the loss alone, or a week not yet evaluated, isn't enough.
        calendar = SimpleNamespace(weekday=lambda d: d.weekday(), zone=UTC_ZONE)
        start = datetime.fromtimestamp(end, UTC)
        assert expected(learnings, "dev:hp1/dhw", cast(Any, calendar), lambda d: 1.0, start) is None
        validated = week.model_copy(update={"state": "validated"})
        await learnings.put(validated)
        await learnings.pin(loss.key, 0.007, "user:admin")
        found = expected(learnings, "dev:hp1/dhw", cast(Any, calendar), lambda d: 1.0, start)
        assert found is not None
        assert found[0] == 0.007
        assert len(found[1]) == 48


async def test_a_tank_without_usable_inputs_says_why(tmp_path: Path) -> None:
    node = SimpleNamespace
    described = node(
        nodes=[node(path="hp1", kind="unit"), node(path="hp1/dhw", kind="dhw_tank")],
        points=[],
    )
    host = cast(Any, node(instances={"dev": node(described=described)}))
    async with await Database.open(tmp_path / "t.db") as db:
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()
        hot = HotWater(
            db, Values(db), host, learnings, lambda key: key.point != "hp1/dhw/temp.charge"
        )
        await hot.run(2_000_000_000.0)
        found = learnings.get(DEMAND, "dev:hp1/dhw")
        assert found is not None
        assert found.why == "Not learned: %(what)s isn't usable on this pump yet."
        assert found.args == {"what": "the tank's charge sensor"}
        assert found.used is None


def test_a_learned_value_carries_its_reasons_values() -> None:
    x = Learned(name="tank.demand", scope="s", kind="model", why="%(n)s days", args={"n": 3})
    assert x.args == {"n": 3}


async def test_a_day_not_seen_is_not_learned_as_one_without_use(tmp_path: Path) -> None:
    """Thermaestro down for a day: that day is marked read, not learned as no hot water."""
    _, series = recorded()
    node = SimpleNamespace
    described = node(
        nodes=[node(path="hp1", kind="unit"), node(path="hp1/dhw", kind="dhw_tank")],
        points=[],
    )
    host = cast(Any, node(instances={"dev": node(described=described)}))
    keys = {
        "top": Key("dev", "hp1/dhw/temp.top"),
        "low": Key("dev", "hp1/dhw/temp.charge"),
        "demand": Key("dev", "hp1/demand"),
    }
    gone = series["top"][0].t + 5 * 86_400  # the sixth day, give or take its edges
    async with await Database.open(tmp_path / "t.db") as db:
        await db.run(
            lambda tr: tr.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (k.instance, k.point, s.t, s.value, s.text, s.quality)
                    for name, k in keys.items()
                    for s in series[name]
                    if name == "demand" or not gone <= s.t < gone + 86_400
                ],
            )
        )
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()
        hot = HotWater(db, Values(db), host, learnings, lambda key: True)
        await hot.run(series["top"][-1].t)
        days = await hot.days("dev:hp1/dhw", 0.0)
        skipped = [d for _, d in days if isinstance(d, Gap)]
        assert 1 <= len(skipped) <= 2  # the day the readings stopped in, and any after
        week = learnings.get(DEMAND, "dev:hp1/dhw")
        assert week is not None
        assert week.n == len(days) - len(skipped)


async def test_the_ceiling_leaves_out_the_periodic_increase_after_a_restart(
    tmp_path: Path,
) -> None:
    """Just restarted, the tank's stop temperature isn't read again yet: the last one kept
    tells the periodic increase from a charge."""
    import json as json_
    from types import SimpleNamespace
    from typing import Any, cast

    from thermaestro.core import AuditLog
    from thermaestro.core.values import Key, Values
    from thermaestro.learn import Learnings
    from thermaestro.learn.hotwater import CEILING, HotWater, TankKeys
    from thermaestro.store import Database

    now = 2_000_000_000.0
    keys = TankKeys(
        "dev:hp1/dhw",
        Key("dev", "hp1/dhw/temp.top"),
        Key("dev", "hp1/dhw/temp.charge"),
        Key("dev", "hp1/demand"),
        Key("dev", "hp1/dhw/temp.stop"),
    )
    async with await Database.open(tmp_path / "t.db") as db:
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()

        def stock(t: Any) -> None:
            t.execute(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES ('dev', 'hp1/dhw/temp.stop', ?, 50.0, NULL, 'good')",
                (now - 7200,),
            )
            t.executemany(
                "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, 'charge', ?, ?)",
                [
                    (
                        keys.scope,
                        now - 86_400,
                        json_.dumps({"end": now - 86_400 + 1800, "top0": 45.0, "top1": 51.0}),
                    ),
                    (
                        keys.scope,
                        now - 3600,
                        json_.dumps({"end": now - 3600 + 1800, "top0": 45.0, "top1": 65.0}),
                    ),  # periodic
                ],
            )

        await db.run(stock)
        host = cast(Any, SimpleNamespace(instances={}))
        hot = HotWater(db, Values(db), host, learnings, lambda key: True)
        await hot._ceiling(keys, now)
        found = learnings.get(CEILING, keys.scope)
        assert found is not None
        assert found.value == 51.0


async def test_the_ceiling_tells_the_periodic_increase_by_its_own_stop(tmp_path: Path) -> None:
    """The mode is economy now, its stop 45 °C, after charges in luxury that ended near
    55 °C at the top: those count. Only the periodic increase, above its own stop of 55 °C,
    is left out."""
    import json as json_
    from types import SimpleNamespace
    from typing import Any, cast

    from thermaestro.core import AuditLog
    from thermaestro.core.values import Key, Values
    from thermaestro.learn import Learnings
    from thermaestro.learn.hotwater import CEILING, HotWater, TankKeys
    from thermaestro.store import Database

    now = 2_000_000_000.0
    keys = TankKeys(
        "dev:hp1/dhw",
        Key("dev", "hp1/dhw/temp.top"),
        Key("dev", "hp1/dhw/temp.charge"),
        Key("dev", "hp1/demand"),
        Key("dev", "hp1/dhw/temp.stop"),
        Key("dev", "hp1/dhw/temp.stop.periodic"),
    )
    async with await Database.open(tmp_path / "t.db") as db:
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()

        def stock(t: Any) -> None:
            t.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES ('dev', ?, ?, ?, NULL, 'good')",
                [
                    ("hp1/dhw/temp.stop", now - 7200, 45.0),
                    ("hp1/dhw/temp.stop.periodic", now - 7200, 55.0),
                ],
            )
            t.executemany(
                "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, 'charge', ?, ?)",
                [
                    (
                        keys.scope,
                        now - 86_400,
                        json_.dumps({"end": now - 86_400 + 1800, "top0": 45.0, "top1": 55.6}),
                    ),  # luxury
                    (
                        keys.scope,
                        now - 7200,
                        json_.dumps({"end": now - 7200 + 1800, "top0": 45.0, "top1": 52.1}),
                    ),  # normal
                    (
                        keys.scope,
                        now - 3600,
                        json_.dumps({"end": now - 3600 + 1800, "top0": 45.0, "top1": 60.2}),
                    ),  # periodic
                    (
                        keys.scope,
                        now - 1800,
                        json_.dumps(
                            {"end": now - 900, "top0": 45.0, "top1": 57.0, "stopped": False}
                        ),
                    ),  # its stop not observed: where its readings broke off
                ],
            )

        await db.run(stock)
        host = cast(Any, SimpleNamespace(instances={}))
        hot = HotWater(db, Values(db), host, learnings, lambda key: True)
        await hot._ceiling(keys, now)
        found = learnings.get(CEILING, keys.scope)
        assert found is not None
        assert found.value == 55.6


async def _read_days(
    tmp_path: Path,
    changes: list[tuple[float, str]],
    nows: list[float],
    cut: tuple[float, float] | None = None,
) -> list[tuple[int, list[tuple[float, float, float | None, bool]]]]:
    """A day of the tank, a reading a minute from just before 2026-01-13 to the 14th's
    noon except within `cut`, the demand as `changes` (hours from the 13th's midnight); the
    learner run at each of `nows` (hours from it). After each: the days stored, and each
    charge's start, end, top at its end and whether its stop was observed. The top is 50 °C,
    rising a degree every 25 minutes while charging."""
    from thermaestro.learn import records

    day0 = t.bounds(date(2026, 1, 13), UTC_ZONE)[0]
    h = 3600.0
    node = SimpleNamespace
    described = node(
        nodes=[node(path="hp1", kind="unit"), node(path="hp1/dhw", kind="dhw_tank")],
        points=[],
    )
    host = cast(Any, node(instances={"dev": node(described=described)}))

    def kept(at: float) -> bool:
        return cut is None or not cut[0] <= at < cut[1]

    rows: list[tuple[str, float, float | None, str | None]] = [
        ("hp1/demand", day0 + at * h, None, text) for at, text in changes if kept(at)
    ]
    top, now = 50.0, day0 - 60
    while now < day0 + 36 * h:
        before = [x for at, x in changes if day0 + at * h <= now]
        top += 1 / 25 if before and before[-1] == "dhw" else 0.0
        if kept((now - day0) / h):
            rows += [("hp1/dhw/temp.top", now, round(top, 2), None)]
            rows += [("hp1/dhw/temp.charge", now, 45.0, None)]
        now += 60
    out = []
    tmp_path.mkdir(exist_ok=True)
    async with await Database.open(tmp_path / "t.db") as db:
        await db.run(
            lambda tr: tr.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES ('dev', ?, ?, ?, ?, 'good')",
                rows,
            )
        )
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()
        hot = HotWater(db, Values(db), host, learnings, lambda key: True)
        for at in nows:
            await hot.run(day0 + at * h)
            days = await hot.days("dev:hp1/dhw", 0.0)
            found = await records.read(db, "dev:hp1/dhw", records.CHARGE, 0.0)
            charged = [((s - day0) / h, (c.end - day0) / h, c.top1, c.stopped) for s, c in found]
            out.append((len(days), charged))
    return out


async def test_a_charge_across_midnight_is_read_once_it_has_ended(tmp_path: Path) -> None:
    """A charge from 23:40 to 01:20: an hour after the day, still under way, so the day
    waits; and at 01:25, while the tank settles. Read once it has, the charge is whole,
    with the top it reached."""
    changes = [(-0.5, "idle"), (23 + 40 / 60, "dhw"), (25 + 20 / 60, "idle")]
    first, settling, read = await _read_days(tmp_path, changes, [25 + 5 / 60, 25 + 25 / 60, 26])
    assert first == (0, [])  # the 13th not read yet
    assert settling == (0, [])
    days, charged = read
    assert days == 1
    [(start, end, top1, stopped)] = charged
    assert (start, end) == pytest.approx((23 + 40 / 60, 25 + 20 / 60))
    assert top1 == pytest.approx(50.0 + 100 / 25, abs=0.1)  # 100 minutes of charging
    assert stopped


async def test_a_charge_whose_readings_broke_off_is_kept_as_not_stopped(tmp_path: Path) -> None:
    """The readings break off at 01:00 while a charge runs and come back at 03:00, the
    demand idle by then: the day is read, the charge kept to where its readings stopped,
    marked as its stop not observed (so the ceiling isn't taken from it)."""
    changes = [(-0.5, "idle"), (23 + 40 / 60, "dhw"), (25 + 20 / 60, "idle"), (27.0, "idle")]
    [(days, charged)] = await _read_days(tmp_path, changes, [28.0], cut=(25.0, 27.0))
    assert days == 1
    [(start, end, _, stopped)] = charged
    assert (start, end) == pytest.approx((23 + 40 / 60, 25.0), abs=2 / 60)
    assert not stopped


def test_the_first_reading_is_one_taken_in_the_stretch() -> None:
    """A reading taken in the stretch, the first good one; never one held from before it,
    nor one taken at its end, where what comes next has begun."""
    series = t.Series(
        [
            Sample(0.0, 40.0, None, "good"),
            Sample(100.0, 41.0, None, "bad"),
            Sample(200.0, 42.0, None, "good"),
        ]
    )
    assert series.first(50.0, 300.0) == 42.0  # not 40, held; not 41, bad
    assert series.first(200.0, 201.0) == 42.0
    assert series.first(50.0, 200.0) is None
    assert series.first(50.0, 150.0) is None
    assert series.first(250.0, 900.0) is None


def _minutes(start: float, end: float, low: Any) -> tuple[t.Series, t.Series]:
    """A top at 50 °C and a charge sensor at `low(t)`, a reading a minute."""
    times = [start + 60 * i for i in range(int((end - start) // 60))]
    top = t.Series([Sample(x, 50.0, None, "good") for x in times])
    return top, t.Series([Sample(x, low(x), None, "good") for x in times])


def test_a_draw_just_after_a_charge_has_settled_is_found() -> None:
    """A charge stops at 18:20 and the tank has settled at 18:35. A draw at 18:36 takes the
    charge sensor from 45 to 35 °C: the quarter from 18:30 is read from 18:35, so the draw
    is found there, not lost in a quarter skipped whole."""
    day = date(2026, 1, 13)
    day0 = t.bounds(day, UTC_ZONE)[0]
    h = 3600.0
    top, low = _minutes(day0, day0 + 24 * h, lambda x: 35.0 if x >= day0 + 18.6 * h else 45.0)
    charge = t.Charge(day0 + 18 * h, day0 + (18 + 20 / 60) * h, 50.0, 50.0)
    read = t.read_day(day, UTC_ZONE, top, low, [charge], 0.0, 0.3, 1.0)
    assert [(d.start - day0) / h for d in read.draws] == pytest.approx([18 + 35 / 60])


def test_draws_are_looked_for_from_the_settling_up_to_a_break() -> None:
    """From when the tank settled after a charge, the quarters the draws are found in run on
    to the end asked for, or to where the readings stop for longer than they hold."""
    h = 3600.0
    top, low = _minutes(0.0, 4 * h, lambda x: 45.0)
    charge = t.Charge(0.0, 600.0, 50.0, 50.0)
    assert t.examined(top, low, [charge], 1500.0, 3 * h) == 3 * h
    assert t.examined(top, low, [charge], 1500.0, 1700.0) == 1700.0
    assert t.examined(top, low, [charge], 2 * h, 1.5 * h) == 1.5 * h  # nothing: none past
    broken = t.Series([*top.samples, Sample(9 * h, 50.0, None, "good")])
    broken_low = t.Series([*low.samples, Sample(9 * h, 45.0, None, "good")])
    reach = t.examined(broken, broken_low, [charge], 1500.0, 10 * h)
    # The last reading at 03:59 holds an hour, to 04:59: the last whole quarter ends 04:45.
    assert reach == pytest.approx(4.75 * h)


def test_a_charge_stops_at_a_good_reading_of_another_demand() -> None:
    """A charge's stop is observed only where a good reading says the demand went elsewhere:
    not a reading gone bad, not the end of what was read, and not the last reading before
    its plugin fell silent."""

    def stopped(*after: Sample, heard: float = 5000.0) -> list[bool]:
        demand = States([Sample(0.0, None, "dhw", "good"), *after], [(0.0, heard)])
        return [c.stopped for c in t.charges(demand, 5000.0, t.Series([]))]

    assert stopped(Sample(1200.0, None, "heating", "good")) == [True]
    assert stopped(Sample(1200.0, None, "heating", "bad")) == [False]
    assert stopped(Sample(1200.0, None, "dhw", "good")) == [False]  # still on: to the end
    assert stopped() == [False]
    assert stopped(Sample(1200.0, None, "dhw", "good"), heard=1200.0) == [False]


async def test_a_day_waits_only_on_a_charge_begun_in_it_and_not_forever(tmp_path: Path) -> None:
    """A charge begun after midnight doesn't hold the day before back. One that never ends,
    as a stuck demand would show, holds it back only `CHARGE_WAIT_S`: then the day is read
    with the charge as far as it went."""
    after = [(-0.5, "idle"), (24.5, "dhw")]
    [(days, charged)] = await _read_days(tmp_path / "a", after, [25 + 5 / 60])
    assert (days, charged) == (1, [])
    stuck = [(-0.5, "idle"), (23.0, "dhw")]
    waited, read = await _read_days(tmp_path / "b", stuck, [24 + 11.9, 24 + 12.1])
    assert waited == (0, [])
    assert read[0] == 1
    [(start, end, _, stopped)] = read[1]
    assert (start, end) == pytest.approx((23.0, 36.0))
    assert not stopped  # read as far as it went, not to where it stopped


def test_the_week_is_evaluated_by_the_hours_around_a_draw() -> None:
    """A shower the week puts at 07 that comes at 06 or 08 is missed hour by hour, but is
    where the plan needs it: drawn by 09."""
    predicted = [0.0] * 24
    predicted[7] = 3.0
    flat = [3.0 / 24] * 24
    days = []
    for i in range(7):
        actual = [0.0] * 24
        actual[6 if i % 2 else 8] = 3.0
        days.append((predicted, flat, actual))
    verdict = t.evaluate(days)
    assert verdict.validated, verdict
    assert verdict.n == 7 * 8
