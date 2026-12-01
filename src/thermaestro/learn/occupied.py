"""Whether anyone was home, hour by hour and day by day, as the learners read it.

From what occupancy had concluded by the moment the learner reads for, each conclusion
dated from when what it concluded began: an absence concluded after twelve quiet hours is
away from the last activity, so hours that read as home before it was concluded read as
away once it is. A later conclusion overrides the earlier ones from when it began, so what
was put right later is what is read; nothing concluded after that moment is used.

Before occupancy was assessed live (an installation with history from before it), the draws
the tank's learner stored are assessed by the same rules, as for a house whose only source is
its draws: home from a draw; away once every tank was read and quiet for `QUIET_ONE_S`, the
household's quiet hours not counted, dated from the last draw. A day a tank wasn't read is
not known, and nothing is after it until a draw or the quiet again, an absence then dated
from no earlier than when reading began again: what wasn't read is never read as away.

A day is labeled by its waking hours (`WAKING`, in the house's time): away when nobody was
home at their start and at their end; home when someone was at both, out between or not
(at work, at school); a departure from home to away, and a return from away to home. A day
with a waking hour not known is not known. A visit during an absence (the cat sitter)
leaves the day away.
"""

from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from itertools import pairwise
from typing import TYPE_CHECKING, Literal

from ..occupancy import QUIET_ONE_S, State
from ..store import Database, Transaction
from . import records
from .records import DRAW, TANK_DAY, TankDay
from .tank import READ_AFTER_S, bounds

if TYPE_CHECKING:
    from ..intents import Intents
    from ..intents.resolve import Resolver

DayLabel = Literal["home", "away", "departure", "return", "unknown"]

WAKING = (7, 22)
"""The waking hours a day is labeled by, from and to these hours in the house's time."""
SETTLE_S = 7 * 86_400.0
"""How long before the first hour asked for the stored draws are assessed from, so the state
at that hour comes from the draws before it."""
STEP_S = 900.0
"""The longest step the stored draws are assessed in: shorter up to a midnight, or to where
reading starts or stops."""


@dataclass(frozen=True, slots=True)
class Timeline:
    """Who was home: each state from its start until the next."""

    starts: tuple[float, ...] = ()
    states: tuple[State, ...] = ()

    def at(self, t: float) -> State:
        i = bisect_right(self.starts, t) - 1
        return self.states[i] if i >= 0 else "unknown"

    def _held(self, t: float) -> dict[State, float]:
        edges = [t, *(s for s in self.starts if t < s < t + 3600), t + 3600]
        held: dict[State, float] = {}
        for a, b in pairwise(edges):
            state = self.at(a)
            held[state] = held.get(state, 0.0) + b - a
        return held

    def hour(self, t: float) -> State:
        """The state through most of the hour from `t`; the earlier one where it is half."""
        held = self._held(t)
        return max(held, key=lambda s: held[s])

    def share(self, t: float) -> float | None:
        """The share of the hour from `t` someone was home, of the part known; None where
        most of it isn't known."""
        if self.hour(t) == "unknown":
            return None
        held = self._held(t)
        home, away = held.get("home", 0.0), held.get("away", 0.0)
        return home / (home + away)

    def day(self, day: date, zone: tzinfo) -> DayLabel:
        hours = [
            self.hour(datetime.combine(day, time(h), zone).timestamp())
            for h in range(WAKING[0], WAKING[1])
        ]
        if "unknown" in hours:
            return "unknown"
        first, last = hours[0], hours[-1]
        if first == last:
            return first
        return "departure" if first == "home" else "return"


Row = tuple[float, float | None, State]
"""A conclusion: when it was concluded, when what it concludes began, and the state."""


def line(rows: Sequence[Row], now: float | None = None) -> Timeline:
    """The conclusions reached by `now`, in the order they were reached, each from when what
    it concluded began, over the earlier ones."""
    kept: list[tuple[float, State]] = []
    for concluded, began, state in rows:
        if now is not None and concluded > now:
            continue
        start = min(began, concluded) if began is not None else concluded
        kept = [(t, s) for t, s in kept if t < start]
        kept.append((start, state))
    starts: list[float] = []
    states: list[State] = []
    for t, s in kept:
        if not states or states[-1] != s:
            starts.append(t)
            states.append(s)
    return Timeline(tuple(starts), tuple(states))


def assess(
    draws: Sequence[float],
    read: Sequence[tuple[float, float]],
    start: float,
    until: float,
    quiet: Callable[[float], bool],
    available: Callable[[float], float] = lambda t: t,
    cuts: Sequence[float] = (),
) -> list[Row]:
    """The stored draws from `start` to `until`, assessed as occupancy assesses a house whose
    only source is its draws. `read`: the spans every tank was read in, in order. Each
    conclusion is reached when what it rests on was first known (`available`: when what
    happened at a moment was read), so a line as at a moment has only what was known by
    then. No step spans a moment in `cuts` (the house's midnights, where what is known of
    a day changes) or where reading starts or stops: each lies in one day, read or not as
    a whole, and a gap is dated, and known, from its first moment not read."""
    found: list[Row] = []
    state: State | None = None
    counted = 0.0
    last: float | None = None
    """The last draw, or the moment reading began again since: an absence is dated from it."""
    draws = sorted(d for d in draws if start <= d < until)
    edges = sorted({*cuts, *(e for span in read for e in span)})
    j = k = 0
    t = start
    while t < until:
        while k < len(edges) and edges[k] <= t:
            k += 1
        end = min(t + STEP_S, until, edges[k] if k < len(edges) else until)
        drew = False
        while j < len(draws) and draws[j] < end:
            last, drew, counted = draws[j], True, 0.0
            if state != "home":
                found.append((available(last), last, "home"))
                state = "home"
            j += 1
        if not drew:
            if not any(a <= t and end <= b for a, b in read):
                counted, last = 0.0, None
                if state is not None and state != "unknown":
                    found.append((available(t), t, "unknown"))
                    state = "unknown"
            else:
                if last is None:
                    last = t
                if not quiet(t):
                    counted += end - t
            if counted >= QUIET_ONE_S and state != "away":
                # Quiet up to `end`: known once the moment just before it was read.
                reached = max(end, available(end - 1e-3))
                found.append((reached, last if last is not None else end, "away"))
                state = "away"
        t = end
    return found


Span = tuple[datetime, datetime | None]
"""When a request holds: from its start to its end, None where it doesn't end."""


class Expected:
    """Whether nobody is expected home at a moment, as a plan made at `start` takes it: away
    while an away request holds (`asked`, each from its start to its end), and home once
    one that held from `start` on has ended, however far ahead and however short it was;
    else as last concluded (`last`), home where nothing has been. The heating's plan and
    the tank's take it from here alike, from the same moment."""

    def __init__(self, start: datetime, last: str | None, asked: Sequence[Span]) -> None:
        self._asked = list(asked)
        self._last = last
        held = [max(a, start) for a, b in self._asked if b is None or b > start]
        self._first = min(held) if held else None
        """When an away request first held from `start` on."""

    def __call__(self, at: datetime) -> bool:
        if any(a <= at and (b is None or at < b) for a, b in self._asked):
            return True
        if self._first is not None and self._first <= at:
            return False
        return self._last == "away"


def asked_away(resolver: "Resolver") -> list[Span]:
    """The away requests open now, each from its start to its end."""
    return [
        span
        for i in resolver.intents
        if i.kind == "away" and (span := resolver.span(i)) is not None
    ]


async def timeline(
    db: Database,
    now: float,
    since: float,
    tanks: Sequence[str],
    zone: tzinfo,
    intents: "Intents | None" = None,
) -> Timeline:
    """Who was home from `since`, as concluded by `now`: before occupancy concluded
    anything, from the draws the tanks `tanks` stored."""
    return line(await history(db, since, now, tanks, zone, intents), now)


async def history(
    db: Database,
    since: float,
    until: float,
    tanks: Sequence[str],
    zone: tzinfo,
    intents: "Intents | None" = None,
) -> list[Row]:
    """Every conclusion, each with when it was (or, from the stored draws, would have been)
    reached: `line` gives who was home as known at any moment from them. From the stored
    draws, a conclusion is reached once the day its evidence lies in was read, an hour
    after the day ended (`tank.READ_AFTER_S`), not at the moment of the evidence."""

    def available(t: float) -> float:
        return bounds(datetime.fromtimestamp(t, zone).date(), zone)[1] + READ_AFTER_S

    def concluded(t: Transaction) -> list[Row]:
        return list(t.execute("SELECT concluded, began, state FROM occupancy ORDER BY id"))

    live = await db.run(concluded)
    first = live[0] if live else None
    begun = min(first[0], first[1] if first[1] is not None else first[0]) if first else until
    live_from = min(begun, until)
    start = since - SETTLE_S
    before: list[Row] = []
    if tanks and start < live_from:
        draws, read = await _stored(db, tanks, start, zone)
        first_day = datetime.fromtimestamp(start, zone).date()
        last_day = datetime.fromtimestamp(live_from, zone).date()
        midnights = [
            bounds(first_day + timedelta(days=n), zone)[0]
            for n in range((last_day - first_day).days + 1)
        ]
        quiet = await _quiet(intents)
        before = assess(draws, read, start, live_from, quiet, available, midnights)
    return [*before, *live]


async def _stored(
    db: Database, tanks: Sequence[str], since: float, zone: tzinfo
) -> tuple[list[float], list[tuple[float, float]]]:
    """The draws the tanks stored from `since`, and the spans every one of them was read in."""
    draws: list[float] = []
    read: list[tuple[float, float]] | None = None
    for scope in tanks:
        draws += [at for at, _ in await records.read(db, scope, DRAW, since)]
        days = await records.read(db, scope, TANK_DAY, since - 86_400)
        spans = _merged([bounds(d.day, zone) for _, d in days if isinstance(d, TankDay)])
        read = spans if read is None else _both(read, spans)
    return draws, read or []


def _merged(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _both(
    one: list[tuple[float, float]], other: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    return [(max(a, c), min(b, d)) for a, b in one for c, d in other if max(a, c) < min(b, d)]


async def _quiet(intents: "Intents | None") -> Callable[[float], bool]:
    """Whether the household's quiet hours are in force at a moment, as the intents give
    them now: asked once a quarter hour."""
    if intents is None:
        return lambda t: False
    resolver = await intents.resolver()
    asked: dict[float, bool] = {}

    def quiet(t: float) -> bool:
        slot = t // STEP_S
        if slot not in asked:
            force = resolver.in_force(datetime.fromtimestamp(t, UTC))
            bound = force.bound("quiet", "house")
            asked[slot] = bound is not None and bound.value is True
        return asked[slot]

    return quiet
