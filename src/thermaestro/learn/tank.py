"""The hot-water tank, learned from its two temperatures and the pump's demand.

Heat is counted in degrees of the tank: how far something takes the mean of its two
sensors (the top, and the charge sensor low in the tank). It becomes kWh once the tank's
volume is known; the planner works in these degrees directly.

- **Charges:** the demand on hot water for ten minutes or more. During a charge, and for
  15 minutes after, the charge sensor shows the charge, not the tank (when the charge
  pump starts, the water from the bottom of the tank plunges it by tens of degrees), so
  nothing else is read then. A charge whose stop wasn't observed (the readings broke off
  while it ran) is kept as one, but where it ended and how warm it left the tank aren't
  learned from.
- **Standing loss:** `k` per hour, times how far the tank's mean is above the room it
  stands in. From the typical (median) hour outside charges: the small falls the taps make
  in most hours are part of what the tank loses between charges, and the larger falls of
  draws, in a few of the hours, barely move it.
- **Draws:** a fall faster than the standing loss, by more than the tank's own quiet
  noise. A draw that makes the pump start a charge counts up to the charge's start: that
  fall is the draw. A draw is booked to the hour with most of its fall.
- **Demand:** what is drawn per hour of the week (Monday 00:00 is hour 0), learned day by
  day: each day's hours blended into the week's, a public holiday as the weekday it
  counts as. A draw is compared across seasons at the year's mean cold-water temperature.
- **Ceiling:** the highest the top has reached at the end of a charge other than the
  periodic increase: what the compressor gives on its own, about.

Every day is evaluated before it is learned from: the demand the week predicted for it,
against a flat guess (the mean hour so far). That is the demand's validation.
"""

import bisect
import itertools
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo

from ..core.values import Sample
from .inputs import HOLD_S, States, spans
from .validate import Verdict, held_out

STEP_S = 900.0
SETTLE_S = 900.0
FRESH_S = 600.0
"""How soon a sensor still reporting has a reading stored: twice the value store's heartbeat
(`Values.heartbeat_s`), which stores a value unchanged at least that often."""
CHARGE_LEAST_S = 600.0
ROOM_C = 20.0
"""Where a tank stands, about: what its standing loss is reckoned against."""
LOSS_GUESS_C_H = 0.5
"""How fast the planner assumes a tank cools until its standing loss is validated: what the
learned loss is tested against (the planner's `TANK_LOSS_C_H`)."""
LOSS_LEAST = 24
"""How many quiet hours the standing loss needs."""
OPEN_LEAST = 0.3
"""The least fall beyond the standing loss, °C of the tank in a quarter, that opens a draw."""
NOISE_TIMES = 4.0
"""A draw opens at this many times the tank's quiet noise, when that is more."""
ALPHA = 0.1
"""How much a new day is weighted in the week's demand, once a weekday has been observed often."""
PERIODIC_ABOVE = 3.0
HOURS = 168


@dataclass(frozen=True, slots=True)
class Charge:
    start: float
    end: float
    top0: float | None
    top1: float | None
    ended: bool = True
    """False for one still under way where the stretch read ends: its end is that of the
    stretch, not the charge's."""
    stopped: bool = True
    """Whether its stop was observed: a good reading of another demand at its end. Not for
    one cut short by a silence of its plugin or by the end of the stretch read: its end and
    the top there are where the readings stop, not where the charge did."""


@dataclass(frozen=True, slots=True)
class Draw:
    start: float
    end: float
    size: float
    """°C of the tank, beyond the standing loss."""
    at: float
    """The start of the quarter with most of its fall."""


@dataclass(frozen=True, slots=True)
class Day:
    day: date
    draws: tuple[Draw, ...]
    charges: tuple[Charge, ...]
    hourly: tuple[float, ...]
    """What was drawn in each of the day's 24 local hours, at the year's mean inlet."""


@dataclass
class Demand:
    """What is drawn per hour of the week, at the year's mean inlet temperature."""

    hours: list[float] = field(default_factory=lambda: [0.0] * HOURS)
    observed: list[int] = field(default_factory=lambda: [0] * 7)
    """How many of each weekday have been learned from."""

    def to_value(self) -> dict[str, float]:
        out = {str(i): round(v, 4) for i, v in enumerate(self.hours)}
        out |= {f"n{d}": float(n) for d, n in enumerate(self.observed)}
        return out

    @classmethod
    def from_value(cls, value: object) -> "Demand":
        if not isinstance(value, dict):
            return cls()
        hours = [float(value.get(str(i), 0.0)) for i in range(HOURS)]
        observed = [int(value.get(f"n{d}", 0)) for d in range(7)]
        return cls(hours, observed)

    def day(self, weekday: int) -> list[float]:
        return self.hours[weekday * 24 : weekday * 24 + 24]

    def learn(self, weekday: int, hourly: Sequence[float]) -> None:
        """Blend a day's 24 hours in: a running mean until the weekday has been observed
        often, then a weight of `ALPHA`."""
        self.observed[weekday] += 1
        weight = max(ALPHA, 1 / self.observed[weekday])
        for h, drawn in enumerate(hourly):
            i = weekday * 24 + h
            self.hours[i] += weight * (drawn - self.hours[i])

    @property
    def days(self) -> int:
        return sum(self.observed)


# --- reading a stretch of the tank ------------------------------------------------------------


class Series:
    """A point's samples in time order, read at any moment."""

    def __init__(self, samples: Sequence[Sample]) -> None:
        self.samples = list(samples)
        self._times = [s.t for s in self.samples]

    def first(self, t0: float, t1: float) -> float | None:
        """The first good reading taken from `t0` and before `t1`: one taken then, not held."""
        i = bisect.bisect_left(self._times, t0)
        for s in self.samples[i:]:
            if s.t >= t1:
                break
            if s.quality == "good" and s.value is not None:
                return s.value
        return None

    def at(self, t: float) -> float | None:
        """The good reading in force at `t`, if it is at most `HOLD_S` old."""
        i = bisect.bisect_right(self._times, t) - 1
        if i < 0:
            return None
        s = self.samples[i]
        if s.quality != "good" or s.value is None or t - s.t > HOLD_S:
            return None
        return s.value


def charges(demand: States, end: float, top: Series) -> list[Charge]:
    found = []
    times = [s.t for s in demand.samples]
    for t0, t1 in spans(demand, end, lambda s: s.text == "dhw"):
        if t1 - t0 >= CHARGE_LEAST_S:
            i = bisect.bisect_left(times, t1)
            after = demand.samples[i] if i < len(times) else None
            stopped = (
                after is not None
                and after.t == t1
                and after.quality == "good"
                and after.text != "dhw"  # the last heard before a silence
            )
            found.append(
                Charge(t0, t1, top.at(t0 - 1), top.at(t1), ended=t1 < end, stopped=stopped)
            )
    return found


def unsettled(found: Sequence[Charge], before: float, until: float) -> bool:
    """Whether a charge begun before `before` was still under way where its stretch was
    read to (`until`), or ended too shortly before it for the settled tank to have been
    read (`SETTLE_S`, then `FRESH_S`)."""
    return any(
        c.start < before and (not c.ended or c.end + SETTLE_S + FRESH_S > until) for c in found
    )


def settled_mean(top: Series, low: Series, settled: float, stop: float) -> float | None:
    """The mean of the two sensors once the tank has settled: each one's first reading
    within `FRESH_S` after `settled`, and before `stop` (what comes next: another charge, a
    draw). None where either sent none then: a reading held from before is the tank still
    settling, and one after `stop` is something else's."""
    end = min(settled + FRESH_S, stop)
    a, b = top.first(settled, end), low.first(settled, end)
    return None if a is None or b is None else (a + b) / 2


def _busy(t: float, found: Sequence[Charge]) -> bool:
    return any(c.start <= t < c.end + SETTLE_S for c in found)


def _mean(top: Series, low: Series, t: float) -> float | None:
    a, b = top.at(t), low.at(t)
    return None if a is None or b is None else (a + b) / 2


def steps(
    top: Series,
    low: Series,
    found: Sequence[Charge],
    start: float,
    end: float,
    step: float = STEP_S,
    *,
    from_settled: bool = False,
) -> list[tuple[float, float, float, float]]:
    """The quarters outside charges, each `(t0, t1, mean at t0, mean at t1)`. A quarter a
    charge starts in ends at the charge's start, read just before it. `from_settled`: a
    quarter the tank settles in after a charge begins once it has, so a draw just after
    settling is looked for too."""
    out = []
    t = start - start % step
    while t < end:
        t1 = t + step
        begin = t
        if from_settled:
            begin = max([t, *(c.end + SETTLE_S for c in found if c.start <= t < c.end + SETTLE_S)])
        if begin < t1 and not _busy(begin, found):
            cut = next((c.start for c in found if begin < c.start < t1), None)
            stop = t1 if cut is None else cut
            m0 = _mean(top, low, begin)
            m1 = _mean(top, low, stop - 1 if cut is not None else stop)
            if m0 is not None and m1 is not None and not _busy(stop - 1, found) and stop > begin:
                out.append((begin, stop, m0, m1))
        t = t1
    return out


def examined(top: Series, low: Series, found: Sequence[Charge], start: float, end: float) -> float:
    """How far from `start`, up to `end`, draws were looked for without a break: the end of
    the quarters read from `start` on (`steps`, `from_settled`), as the day's draws are
    found: `start` itself where none begins there, and never past `end`."""
    reach = start
    for t0, t1, _, _ in steps(top, low, found, start, end, from_settled=True):
        if t0 > reach:
            break
        reach = t1
    return min(reach, end)


def loss_rate(hours: Sequence[tuple[float, float, float, float]]) -> float | None:
    """`k`, per hour, from the hours outside charges: the median fall over the mean's height
    above the room."""
    rates = []
    for t0, t1, m0, m1 in hours:
        above = (m0 + m1) / 2 - ROOM_C
        if above > 5 and t1 - t0 >= 0.9 * 3600:
            rates.append((m0 - m1) / ((t1 - t0) / 3600) / above)
    if len(rates) < LOSS_LEAST:
        return None
    return max(0.0, statistics.median(rates))


def evaluate_loss(
    train: Sequence[tuple[float, float, float, float]],
    test: Sequence[tuple[float, float, float, float]],
) -> Verdict | None:
    """The standing loss fitted on `train` and tested on `test`'s quiet hours against what
    the planner assumes without it (`LOSS_GUESS_C_H`): it is used only where it predicts the
    falls better. Each hour counts for its length, as one a charge cut short is shorter.
    None until it can be worked out."""
    k = loss_rate(train)
    if k is None or not test:
        return None
    falls = sorted(m0 - m1 for _, _, m0, m1 in train)
    typical = falls[len(falls) // 2]
    # Quiet hours only: a draw is no standing loss, and is left out of the test.
    quiet = [h for h in test if h[2] - h[3] <= 3 * max(typical, 0.1)]
    length = [(t1 - t0) / 3600 for t0, t1, _, _ in quiet]
    predicted = [
        k * ((m0 + m1) / 2 - ROOM_C) * n for (_, _, m0, m1), n in zip(quiet, length, strict=True)
    ]
    guess = [LOSS_GUESS_C_H * n for n in length]
    return held_out(predicted, guess, [m0 - m1 for _, _, m0, m1 in quiet])


def excess(step: tuple[float, float, float, float], k: float) -> float:
    t0, t1, m0, m1 = step
    lost = k * ((m0 + m1) / 2 - ROOM_C) * (t1 - t0) / 3600
    return (m0 - m1) - lost


def threshold(quarters: Sequence[tuple[float, float, float, float]], k: float) -> float:
    """What opens a draw: the tank's quiet noise, many times over, and at least
    `OPEN_LEAST`."""
    values = [abs(excess(q, k)) for q in quarters if q[1] - q[0] >= 0.9 * STEP_S]
    noise = statistics.median(values) if values else 0.0
    return max(OPEN_LEAST, NOISE_TIMES * noise)


def draws(
    quarters: Sequence[tuple[float, float, float, float]], k: float, opens: float
) -> list[Draw]:
    """Runs of quarters falling faster than the standing loss by at least half of `opens`,
    a quarter's pause allowed, that somewhere fall by `opens`. A charge ends a run."""
    out: list[Draw] = []
    run: list[tuple[tuple[float, float, float, float], float]] = []

    def close() -> None:
        while run and run[-1][1] < opens / 2:
            run.pop()  # a pause at the end isn't part of it
        if run and max(e for _, e in run) >= opens:
            size = sum(max(0.0, e) for _, e in run)
            peak = max(run, key=lambda r: r[1])[0][0]
            out.append(Draw(run[0][0][0], run[-1][0][1], round(size, 3), peak))
        run.clear()

    for q in quarters:
        e = excess(q, k)
        if run and abs(run[-1][0][1] - q[0]) >= 1:
            close()  # a charge or a gap came between
        if e >= opens / 2:
            run.append((q, e))
        elif run and run[-1][1] >= opens / 2:
            run.append((q, e))  # a pause of one quarter
        else:
            close()
    close()
    return out


# --- the days ---------------------------------------------------------------------------------


COVER_GAP_S = 3600.0
"""The longest a day's readings may pause and still count as having covered it."""
READ_AFTER_S = 3600.0
"""A day is read this long after it ends, so a charge or draw across midnight is observed: what
happened in it is known only from then."""
CHARGE_WAIT_S = 12 * 3600.0
"""A charge begun in a day and still under way an hour after it is waited for to end and the
tank to settle (`SETTLE_S`), up to this long after the day: then the day is read with the
charge as far as it has gone, its stop not observed. Less
than a day, so the day is still known by the next midnight (`learn.occupied`)."""


def first_day(first: float, done: date | None, zone: tzinfo) -> date:
    """The first day to read: the one after the last read, but never one that began before
    the first raw reading stored (pruned, or recorded only in part)."""
    day = done + timedelta(days=1) if done else datetime.fromtimestamp(first, zone).date()
    while bounds(day, zone)[0] < first:
        day += timedelta(days=1)
    return day


def covers(samples: Sequence[Sample], start: float, end: float, gap_s: float = COVER_GAP_S) -> bool:
    """Whether a frequently stored point's good readings cover a day: from near its start to
    near its end, never pausing longer than `gap_s`. A day without is a day not observed, not
    a day with nothing in it."""
    times = [
        s.t
        for s in samples
        if s.quality == "good" and s.value is not None and start - gap_s <= s.t <= end
    ]
    if not times or times[0] > start + gap_s or end - times[-1] > gap_s:
        return False
    return all(b - a <= gap_s for a, b in itertools.pairwise(times))


def bounds(day: date, zone: tzinfo) -> tuple[float, float]:
    start = datetime.combine(day, time(), zone)
    return start.timestamp(), datetime.combine(day + timedelta(days=1), time(), zone).timestamp()


def hourly(found: Sequence[Draw], day: date, zone: tzinfo, scale: float) -> tuple[float, ...]:
    """A day's draws by local hour, divided by `scale` (the season)."""
    out = [0.0] * 24
    for d in found:
        when = datetime.fromtimestamp(d.at, zone)
        if when.date() == day:
            out[when.hour] += d.size / scale
    return tuple(round(v, 4) for v in out)


def read_day(
    day: date,
    zone: tzinfo,
    top: Series,
    low: Series,
    found: Sequence[Charge],
    k: float,
    opens: float,
    scale: float,
) -> Day:
    """One local day: its charges and draws, and what was drawn hour by hour."""
    start, end = bounds(day, zone)
    quarters = steps(top, low, found, start - 2 * 3600, end, from_settled=True)
    observed = [d for d in draws(quarters, k, opens) if start <= d.at < end]
    in_day = tuple(c for c in found if start <= c.start < end)
    return Day(day, tuple(observed), in_day, hourly(observed, day, zone, scale))


EVALUATED_HOURS = 3
"""The week is evaluated on what is drawn in blocks of this many hours: a household's times
move by an hour or so from day to day, and the plan needs how much by when, not the hour."""


def evaluate(days: Sequence[tuple[Sequence[float], Sequence[float], Sequence[float]]]) -> Verdict:
    """The demand's validation: each day's draws in blocks of `EVALUATED_HOURS`, as predicted, as
    the flat guess had them, and as drawn."""

    def blocks(hours: Sequence[float]) -> list[float]:
        return [sum(hours[i : i + EVALUATED_HOURS]) for i in range(0, len(hours), EVALUATED_HOURS)]

    predicted = [p for d in days for p in blocks(d[0])]
    baseline = [b for d in days for b in blocks(d[1])]
    actual = [a for d in days for a in blocks(d[2])]
    return held_out(predicted, baseline, actual, least=7 * 24 // EVALUATED_HOURS)


def expected(
    demand: Demand,
    weekday: Callable[[date], int],
    zone: tzinfo,
    season: Callable[[date], float],
    start: datetime,
    hours: int,
) -> tuple[float, ...]:
    """What the household is expected to draw in each of the `hours` from `start`'s hour."""
    first = start.timestamp() // 3600 * 3600
    out = []
    for i in range(hours):
        when = datetime.fromtimestamp(first + i * 3600, zone)
        day = when.date()
        out.append(demand.hours[weekday(day) * 24 + when.hour] * season(day))
    return tuple(out)
