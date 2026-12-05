"""What is in force: the intents merged into one bound per target and scope, with the
rank each edge has, who set it, and what is paused and why.

The ladder, highest first: protection (the hot-water minimum temperature), control paused,
temporary, permanent, and the defaults (seeded or learned, not yet confirmed), which apply
only where nothing permanent does. Among temporary intents on the same target the newest
wins; a "warmer" is an offset on whatever comfort range is in force below it, an "away" or
"guests" replaces the comfort range. Compatible intents of one tier intersect: the highest
floor, the lowest ceiling. Deadlines aren't bounds: `deadlines` lists them over a span.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

from .calendar import Calendar
from .model import Context, Intent, Preset, Target, TargetName

PRIORITY_ORDER = (
    "comfort_low",
    "must_deadlines",
    "should_deadlines",
    "comfort_high",
    "power_peak",
    "pools",
    "price",
)
"""The default priority order, from rank 2 down; rank 1 is the protection minimums. The
household may reorder it, with price always below `must` hot water (`BELOW_PRICE_NEVER`)."""
BELOW_PRICE_NEVER = "must_deadlines"
"""What price may never be placed above: `must` items are guarantees."""
ADDED = ("pools", "price")
"""Rows an order stored before they could be placed lacks: they go last, as they were."""
PROTECTION = 1
NEXT_CHANGE_SPAN = timedelta(hours=24)
"""How far ahead an intent that ends at the next change looks for that change: it lasts
at most a day, also where the pattern doesn't change that soon or ever."""
STEP = timedelta(minutes=15)
COMFORT: frozenset[str] = frozenset({"room_temp", "offset_shift"})
REPLACING = frozenset({"guests", "away"})


@dataclass(frozen=True)
class Bound:
    target: TargetName
    scope: str
    low: float | None = None
    high: float | None = None
    value: float | str | bool | None = None
    low_rank: int | None = None
    high_rank: int | None = None
    by: tuple[str, ...] = ()
    """The intents it comes from."""
    offset: float = 0.0
    """A "warmer" or "cooler" on top, already in `low` and `high`."""

    def merged(self, other: "Bound") -> "Bound":
        """Two bounds of one tier together: the highest floor, the lowest ceiling."""
        low = max((x for x in (self.low, other.low) if x is not None), default=None)
        high = min((x for x in (self.high, other.high) if x is not None), default=None)
        return replace(
            self,
            low=low,
            high=high,
            value=other.value if other.value is not None else self.value,
            by=self.by + other.by,
        )


@dataclass(frozen=True)
class Deadline:
    t: datetime
    scope: str
    at_least: float
    strength: str
    rank: int
    by: str


@dataclass
class InForce:
    at: datetime
    bounds: dict[tuple[str, str], Bound] = field(default_factory=dict)
    paused: dict[str, str] = field(default_factory=dict)
    """Intent id to why it doesn't apply now: shadowed, control paused, the heating stop."""
    control_paused_until: datetime | None = None
    fireplace: frozenset[str] = frozenset()
    boost: tuple[str, ...] = ()
    """Boost-now intents still waiting for their charge."""
    order: tuple[str, ...] = PRIORITY_ORDER
    price: bool = False
    """Shifting by price, the switch on price's row: off, nothing is moved by price."""

    def rank(self, item: str) -> int:
        return 2 + self.order.index(item)

    def bound(self, target: str, scope: str) -> Bound | None:
        return self.bounds.get((target, scope))


@dataclass
class Resolver:
    intents: list[Intent]
    presets: Mapping[str, Preset]
    calendar: Calendar = field(default_factory=Calendar)
    rooms: Mapping[str, str] = field(default_factory=dict)
    """Room scope to its climate system's: a room inherits the system's comfort range and its
    temporary intents."""
    _ends: dict[str, datetime] = field(default_factory=dict)

    # --- when -----------------------------------------------------------------------------

    def end(self, intent: Intent) -> datetime | None:
        """When an intent stops applying, by its validity; None: never."""
        v = intent.validity
        if v.ends in ("at", "when_met"):
            return v.at
        if v.ends == "never":
            return None
        if intent.id not in self._ends:
            self._ends[intent.id] = self._next_change(intent)
        return self._ends[intent.id]

    def span(self, intent: Intent) -> tuple[datetime, datetime | None] | None:
        """When an intent applies, from its start to its end (None: never ends); None
        where it is closed."""
        if not intent.open:
            return None
        return intent.validity.starts or intent.created, self.end(intent)

    def live(self, intent: Intent, at: datetime) -> bool:
        found = self.span(intent)
        if found is None:
            return False
        start, end = found
        return start <= at and (end is None or at < end)

    def holds(self, context: Context, at: datetime, outdoor: float | None) -> bool:
        """Whether a context holds at a moment. A deadline's context holds throughout its
        day: what it asks is in force until its time."""
        local = self.calendar.local(at)
        weekday = self.calendar.weekday(local.date())
        if context.at is not None:
            return at <= context.at
        if context.days and weekday not in context.days:
            return False
        if context.season is not None and not _in_season(local.date(), context.season):
            return False
        if context.outdoor_below is not None and (
            outdoor is None or outdoor >= context.outdoor_below
        ):
            return False
        if context.outdoor_above is not None and (
            outdoor is None or outdoor <= context.outdoor_above
        ):
            return False
        if context.start is not None or context.end is not None:
            return _in_span(local.time(), context.start or time(0), context.end or time(0))
        return True

    def applies(self, intent: Intent, at: datetime, outdoor: float | None) -> list[Target]:
        """The targets an intent's expectations ask for at a moment."""
        out: list[Target] = []
        for expectation in intent.expectations:
            spans = [c for c in expectation.contexts if not c.deadline]
            if expectation.contexts and not spans:
                continue  # deadlines only: see `deadlines`
            if not spans or any(self.holds(c, at, outdoor) for c in spans):
                out.extend(expectation.targets)
        return out

    # --- the bounds ------------------------------------------------------------------------

    def in_force(
        self, at: datetime, *, heating: bool = True, outdoor: float | None = None
    ) -> InForce:
        """What applies at `at`. `heating`: whether the pump's heating stop has heating on;
        while off, comfort is scheduled, not in force."""
        result = InForce(at)
        live = [i for i in self.intents if self.live(i, at)]
        result.order, result.price = _priority_order(live)
        for intent in live:
            if intent.kind == "control_paused":
                end = self.end(intent)
                if end is not None and (
                    result.control_paused_until is None or end > result.control_paused_until
                ):
                    result.control_paused_until = end
        result.fireplace = frozenset(i.scope for i in live if i.kind == "fireplace")
        result.boost = tuple(i.id for i in live if i.kind == "boost_now")
        standing = self._standing(live, at, outdoor, result)
        if not heating:
            for key in [k for k in standing if k[0] in COMFORT]:
                for intent_id in standing.pop(key).by:
                    result.paused[intent_id] = "the pump's heating stop has heating off"
        temporary = [i for i in live if i.tier == "temporary" and i.kind in ("warmer", *REPLACING)]
        for key, bound in standing.items():
            if key[0] in COMFORT and heating:
                bound = self._temporary(key, bound, temporary, result, at)
            result.bounds[key] = bound
        return result

    def _standing(
        self, live: list[Intent], at: datetime, outdoor: float | None, result: InForce
    ) -> dict[tuple[str, str], Bound]:
        """The permanent layer: confirmed intents, then the defaults where they leave a gap;
        the protection minimums over both."""
        layers: dict[str, dict[tuple[str, str], Bound]] = {"standing": {}, "default": {}}
        floors: dict[tuple[str, str], Bound] = {}
        for intent in live:
            if intent.tier in ("temporary", "control_paused"):
                continue
            for target in self.applies(intent, at, outdoor):
                bound = self._bound(intent, target, result)
                if bound is None:
                    continue
                key: tuple[str, str] = (target.name, intent.scope)
                if intent.kind == "hot_water_minimum":
                    layer = floors
                else:
                    layer = layers["standing" if intent.confirmed else "default"]
                layer[key] = layer[key].merged(bound) if key in layer else bound
        out = dict(layers["default"])
        out.update(layers["standing"])
        for key, bound in floors.items():
            out[key] = out[key].merged(bound) if key in out else bound
        # A room without a comfort range of its own has its climate system's.
        for room, system in self.rooms.items():
            for name in COMFORT:
                if (name, room) not in out and (name, system) in out:
                    out[(name, room)] = replace(out[(name, system)], scope=room)
        return out

    def _bound(self, intent: Intent, target: Target, result: InForce) -> Bound | None:
        low, high, value = target.low, target.high, target.value
        if target.preset is not None:
            preset = self.presets.get(target.preset)
            if preset is None:
                return None
            low, high = (preset.low, preset.high) if preset.top is None else (preset.top, None)
        if target.condition == "at_least":
            low, high = (float(value) if isinstance(value, int | float) else low), None
        elif target.condition == "at_most":
            low, high = None, (float(value) if isinstance(value, int | float) else high)
        low_rank = high_rank = None
        if intent.kind == "hot_water_minimum":
            low_rank = PROTECTION
        elif target.name in COMFORT:
            low_rank, high_rank = result.rank("comfort_low"), result.rank("comfort_high")
        elif target.name == "house_power":
            high_rank = result.rank("power_peak")
        return Bound(
            target.name,
            intent.scope,
            low=low,
            high=high,
            value=value if target.condition == "equals" else None,
            low_rank=low_rank,
            high_rank=high_rank,
            by=(intent.id,),
        )

    def _covers(self, intent: Intent, scope: str) -> bool:
        return intent.scope in ("house", scope, self.rooms.get(scope))

    def _temporary(
        self,
        key: tuple[str, str],
        bound: Bound,
        temporary: list[Intent],
        result: InForce,
        at: datetime,
    ) -> Bound:
        """The temporary stack on a comfort target: the newest wins."""
        stack = sorted(
            (i for i in temporary if self._covers(i, key[1])),
            key=lambda i: i.created,
            reverse=True,
        )
        if not stack:
            return bound
        newest = stack[0]
        base = bound
        replacing = next((i for i in stack if i.kind in REPLACING), None)
        if replacing is not None:
            preset = self._preset_for(replacing, key[1])
            if preset is not None and preset.low is not None:
                base = replace(bound, low=preset.low, high=preset.high, by=(replacing.id,))
                end = self.end(replacing)
                until = f" until {self.calendar.local(end):%Y-%m-%d %H:%M}" if end else ""
                for standing in bound.by:
                    result.paused[standing] = (
                        f"shadowed by {replacing.kind} ({replacing.principal}){until}"
                    )
        winner = newest
        if newest.kind == "warmer":
            delta = newest.parameters.get("offset")
            shift = float(delta) if isinstance(delta, int | float) else 0.0
            base = replace(
                base,
                low=None if base.low is None else base.low + shift,
                high=None if base.high is None else base.high + shift,
                offset=shift,
                by=(*base.by, newest.id),
            )
        for intent in stack:
            if intent is winner or (newest.kind == "warmer" and intent is replacing):
                continue
            end = self.end(winner)
            until = f" until {self.calendar.local(end):%Y-%m-%d %H:%M}" if end else ""
            result.paused[intent.id] = f"shadowed by {winner.kind} ({winner.principal}){until}"
        return base

    def _preset_for(self, intent: Intent, scope: str) -> Preset | None:
        presets = intent.parameters.get("presets")
        if not isinstance(presets, dict):
            return None
        chosen = presets.get(scope) or presets.get(self.rooms.get(scope, ""))
        return self.presets.get(chosen) if isinstance(chosen, str) else None

    # --- deadlines -------------------------------------------------------------------------

    def deadlines(self, start: datetime, end: datetime) -> list[Deadline]:
        """The hot-water deadlines between `start` and `end`, in time order. During an
        "away" only the minimum temperature holds, and the house is ready by its return."""
        out: list[Deadline] = []
        result = InForce(start)
        result.order, _ = _priority_order([i for i in self.intents if self.live(i, start)])
        aways = [i for i in self.intents if i.kind == "away" and i.open]
        guests = [i for i in self.intents if i.kind == "guests" and i.open]
        for intent in self.intents:
            if not intent.open or intent.kind not in ("hot_water_by", "bath"):
                continue
            strength = intent.strength or ("must" if intent.kind == "bath" else "should")
            rank = result.rank("must_deadlines" if strength == "must" else "should_deadlines")
            for expectation in intent.expectations:
                for context in expectation.contexts:
                    for t in self._moments(context, start, end):
                        if not self.live(intent, t - timedelta(seconds=1)):
                            continue
                        if intent.kind == "hot_water_by" and any(self.live(a, t) for a in aways):
                            continue
                        for target in expectation.targets:
                            least = self._at_least(target)
                            if least is None:
                                continue
                            for guest in guests:
                                if self.live(guest, t):
                                    more = self._guest_hot_water(guest)
                                    least = max(least, more) if more is not None else least
                            out.append(Deadline(t, intent.scope, least, strength, rank, intent.id))
        for away in aways:
            back = self.end(away)
            if back is None or not start <= back < end:
                continue
            tops = [d.at_least for d in self._standing_deadlines_around(back)]
            if tops:
                rank = result.rank("should_deadlines")
                out.append(Deadline(back, "house", max(tops), "should", rank, away.id))
        return sorted(out, key=lambda d: d.t)

    def _standing_deadlines_around(self, t: datetime) -> list[Deadline]:
        """The permanent hot-water deadlines of the day around `t`, ignoring any away."""
        others = Resolver(
            [i for i in self.intents if i.kind == "hot_water_by"], self.presets, self.calendar
        )
        return others.deadlines(t - timedelta(hours=12), t + timedelta(hours=12))

    def _moments(self, context: Context, start: datetime, end: datetime) -> Iterable[datetime]:
        if context.at is not None:
            if start <= context.at < end:
                yield context.at
            return
        if context.by is None:
            return
        day = self.calendar.local(start).date()
        last = self.calendar.local(end).date()
        while day <= last:
            weekday = self.calendar.weekday(day)
            if (not context.days or weekday in context.days) and (
                context.season is None or _in_season(day, context.season)
            ):
                t = datetime.combine(day, context.by, self.calendar.zone)
                if start <= t < end:
                    yield t
            day += timedelta(days=1)

    def _at_least(self, target: Target) -> float | None:
        if target.preset is not None:
            preset = self.presets.get(target.preset)
            return None if preset is None else preset.top if preset.top is not None else preset.low
        return float(target.value) if isinstance(target.value, int | float) else target.low

    def _guest_hot_water(self, guest: Intent) -> float | None:
        preset = self.presets.get(str(guest.parameters.get("hot_water")))
        return None if preset is None else preset.top

    # --- the next change -------------------------------------------------------------------

    def _next_change(self, intent: Intent) -> datetime:
        """When the permanent pattern for the intent's target next changes, after it was
        made; at most NEXT_CHANGE_SPAN later."""
        target = "room_temp"
        scope = intent.scope
        standing = Resolver(
            [i for i in self.intents if i.tier in ("standing", "default", "protection")],
            self.presets,
            self.calendar,
            self.rooms,
        )
        start = intent.validity.starts or intent.created
        t = start
        first = _key_bound(standing, t, target, scope)
        while t < start + NEXT_CHANGE_SPAN:
            t = t + STEP - timedelta(seconds=t.timestamp() % STEP.total_seconds())
            if _key_bound(standing, t, target, scope) != first:
                return t
        return start + NEXT_CHANGE_SPAN


def _key_bound(
    resolver: Resolver, t: datetime, target: str, scope: str
) -> tuple[float | None, float | None] | None:
    found = resolver.in_force(t)
    for key, bound in found.bounds.items():
        if key[0] == target and (scope == "house" or key[1] == scope):
            return bound.low, bound.high
    return None


def _newest(intents: Iterable[Intent]) -> Intent | None:
    return max(intents, key=lambda i: i.created, default=None)


def ordered(order: Iterable[str]) -> tuple[str, ...]:
    """A priority order as given, with the rows an older one lacks (`ADDED`) placed last.
    ValueError where it doesn't order every row once, or puts price above `must` hot
    water."""
    rows = [str(r) for r in order]
    rows += [r for r in ADDED if r not in rows]
    if sorted(rows) != sorted(PRIORITY_ORDER):
        raise ValueError(f"the order ranks these, each once: {', '.join(PRIORITY_ORDER)}")
    if rows.index("price") < rows.index(BELOW_PRICE_NEVER):
        raise ValueError("price can't come before hot water that must be ready")
    return tuple(rows)


def _priority_order(live: list[Intent]) -> tuple[tuple[str, ...], bool]:
    """The priority order and whether to shift by price, of the `priority_order` intent in
    force: a confirmed one before a seeded one. Without one, the default priority order and
    no shifting by price."""
    order_intent = _newest(
        i for i in live if i.kind == "priority_order" and i.confirmed
    ) or _newest(i for i in live if i.kind == "priority_order")
    if order_intent is None:
        return PRIORITY_ORDER, False
    order = order_intent.parameters.get("order")
    found: tuple[str, ...] = PRIORITY_ORDER
    if isinstance(order, list):
        try:
            found = ordered(map(str, order))
        except ValueError:
            found = PRIORITY_ORDER  # checked when entered: only a hand-edited store gets here
    return found, order_intent.parameters.get("price") is True


def _in_span(now: time, start: time, end: time) -> bool:
    if start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


def _in_season(day: date, season: tuple[str, str]) -> bool:
    md = f"{day.month:02d}-{day.day:02d}"
    first, last = season
    return first <= md <= last if first <= last else md >= first or md <= last
