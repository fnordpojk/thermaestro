"""What the planner observes in one round, what it decides, and what it stores between rounds.

The rules (`rules.py`) are pure: a `Situation` in, decisions out, so each can be tested
without a pump. The planner (`service.py`) gathers the situation from the running core,
asks the executor for each decision, and follows up on what became of it.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any, Literal

from ..cap.messages import Op
from ..cap.model import Value
from ..core.executor import OFFSET_REACH as OFFSET_REACH  # the write path's, for the planners
from ..core.executor import ROUND_STEPS as ROUND_STEPS  # a restore walks by as much
from ..core.gridrules import GridLimit
from ..intents import Capabilities, Deadline, InForce

SLOT = timedelta(minutes=15)

PRICE_RANK = 8
"""Price's rank in the default priority order, last; a decision for price takes price's
place in the order in force (`InForce.rank("price")`)."""
AUXILIARY_OFF_C = -15.0
"""The auxiliary heater's stop temperature the planners set to keep it off, and no lower:
left there by a Thermaestro that stopped, it still lets the auxiliary heater help in real
cold."""


@dataclass(frozen=True)
class Price:
    start: datetime
    value: float
    estimated: bool = False
    """Not published yet: from the same quarter of recent weeks. The rules don't use it."""


@dataclass(frozen=True)
class RoomReading:
    scope: str
    """`room:<id>`."""
    system: str
    """Its climate system's node: `pump:hp1/cs1`."""
    temp: float | None
    """None where the room has no good value: every sensor in it stale or offline."""
    age_s: float
    limit_s: float
    """How long its sensors may stay quiet before they are stale."""
    name: str = ""
    """What the household calls it."""
    airing: bool = False
    """A window open, or a sudden drop that looks like one: heat isn't raised for it."""
    steers: bool = True
    """False for a room that is watched only: reported below its comfort range, but never
    steering its climate system's heat."""

    @property
    def weight(self) -> float:
        """How much the reading counts: fully for half an hour, then less as it ages, and
        nothing once it is stale."""
        if self.temp is None:
            return 0.0
        fresh = min(1800.0, self.limit_s / 2)
        if self.age_s <= fresh:
            return 1.0
        return max(0.0, 1.0 - (self.age_s - fresh) / max(1.0, self.limit_s - fresh))


@dataclass(frozen=True)
class SettingState:
    ref: str
    """`<instance>:<path>`."""
    kind: str
    """`setting`, `block` or `one_shot`."""
    low: float | None = None
    high: float | None = None
    step: float | None = None
    current: Value | None = None
    """What it reads now: what Thermaestro set, or the value set on the device."""
    baseline: Value | None = None
    """What it was found at; the device's value before Thermaestro takes control of it."""
    active: bool = False
    changed: bool = False
    """Whether the device may differ from how it was found because of Thermaestro, by what the
    write path stored: also while a change's result isn't known, whatever `current` reads."""
    maybe_gone: bool = False
    """An active block that may not be in place, with nothing to read it by: activated again
    where it is wanted, released where it isn't."""
    hold_until: datetime | None = None
    """Until when a new value would be refused: the least time between two changes."""
    failsafe: bool = False
    """Whether the gateway's fail-safe timeout restores it should Thermaestro go offline."""
    unmet: tuple[str, ...] = ()
    """Its preconditions the device shows don't hold, such as the pump's built-in room control
    on for the heating offset: a change would be refused."""

    def fit(self, value: float) -> float:
        """A value the controlled setting takes: within its range, on its steps."""
        if self.step:
            base = self.low or 0.0
            value = base + round((value - base) / self.step) * self.step
        if self.low is not None:
            value = max(self.low, value)
        if self.high is not None:
            value = min(self.high, value)
        return round(value, 3)

    def paced(self, current: float, value: float) -> float:
        """`value`, or as far toward it from `current` as one round moves the setting
        (`ROUND_STEPS`): within its range, on its steps."""
        most = ROUND_STEPS * (self.step or 1.0)
        return self.fit(max(current - most, min(current + most, value)))


@dataclass(frozen=True)
class Tank:
    scope: str
    top: float | None
    """The top's temperature (BT7)."""
    start: float | None
    """The pump's built-in start temperature, as the household has it."""
    stop: float | None = None
    """Its stop temperature."""
    loss_per_h: float | None = None
    """The learned standing loss, per hour, times how far the tank is above its room; None
    until it and the demand are validated."""
    draws: tuple[float, ...] = ()
    """What the household is expected to draw in each hour from now's, in degrees of the
    tank: with `loss_per_h`, from the learned week."""
    charge: float | None = None
    """The charge sensor's temperature (BT6), where the stop temperatures apply."""
    periodic_stop: float | None = None
    """The periodic increase's own stop temperature, where the pump says."""
    periodic_days: float | None = None
    """How many days apart it runs, where the pump says."""
    periodic_on: bool | None = None
    """Whether it runs at all, where the pump says."""


@dataclass
class Effect:
    """A change whose effect is waited for: the pump starting a charge (a boost), or no
    charge starting while it is active (a block)."""

    setting: str
    reason: str
    since: datetime
    wait_s: float
    expects: Literal["charge", "none"] = "charge"


@dataclass
class Memory:
    """What the planner stores between rounds. Stored in the database too, so a restart
    carries on from it: all of it within `FRESH_S`; after a longer stop, what still holds
    (the loop's integral, the optimizer's drift, the periodic increase last observed, how
    long charges take, how long a block has been active, the boosts asked for, when the
    compressor stopped, rooms aired, changes not kept), not the price blocks, a charge under
    way or effects waited for, which a stop has ended."""

    integral: dict[str, float] = field(default_factory=dict)
    """Per climate system: the PI loop's integral, in offset steps."""
    last_round: datetime | None = None
    periodic: dict[str, datetime] = field(default_factory=dict)
    """Per tank: when the pump's periodic increase was last observed."""
    charge_s: dict[str, float] = field(default_factory=dict)
    """Per tank: how long a charge has taken, as observed."""
    blocked: dict[str, bool] = field(default_factory=dict)
    """Per tank: whether price blocks its charges, for the hysteresis."""
    blocked_since: dict[str, datetime] = field(default_factory=dict)
    """Per tank: since when price has blocked its charges, for the longest block."""
    active_since: dict[str, datetime] = field(default_factory=dict)
    """Per tank: since when its block has been observed active, whichever planner activated
    it. Stored through a stop of any length: a block a stopped Thermaestro left active is
    released once it has been active the longest, not activated that long again."""
    spent: dict[str, datetime] = field(default_factory=dict)
    """Per tank: when its block had been active the longest. No new block until a charge is
    observed."""
    triggered: dict[str, datetime] = field(default_factory=dict)
    """Boost-now intents whose charge was asked for, by id: so a restart doesn't ask again."""
    charging_since: dict[str, datetime] = field(default_factory=dict)
    """Per tank: since when the pump has been charging it, as observed."""
    drift: dict[str, float] = field(default_factory=dict)
    """Per climate system: the optimizer's learned correction of the house model, °C an
    hour."""
    watch: dict[str, dict[str, float | None]] = field(default_factory=dict)
    """The watch's timers: when each condition began, each room's comfort range and when it
    rose."""
    stopped: float | None = None
    """When the compressor last stopped, for the optimizer's guard against short cycles."""
    aired: dict[str, float] = field(default_factory=dict)
    """Rooms observed aired, by point: when."""
    not_retained: dict[str, float] = field(default_factory=dict)
    """Changes the device accepted but didn't keep, by what was asked: until when they
    aren't asked again."""
    effects: list[Effect] = field(default_factory=list)
    """Changes whose effect is waited for."""

    def body(self) -> dict[str, Any]:
        return {
            "integral": self.integral,
            "last_round": self.last_round.isoformat() if self.last_round else None,
            "periodic": {k: v.isoformat() for k, v in self.periodic.items()},
            "charge_s": self.charge_s,
            "blocked": self.blocked,
            "blocked_since": {k: v.isoformat() for k, v in self.blocked_since.items()},
            "active_since": {k: v.isoformat() for k, v in self.active_since.items()},
            "spent": {k: v.isoformat() for k, v in self.spent.items()},
            "triggered": {k: v.isoformat() for k, v in self.triggered.items()},
            "charging_since": {k: v.isoformat() for k, v in self.charging_since.items()},
            "drift": self.drift,
            "watch": self.watch,
            "stopped": self.stopped,
            "aired": self.aired,
            "not_retained": self.not_retained,
            "effects": [
                {
                    "setting": e.setting,
                    "reason": e.reason,
                    "since": e.since.isoformat(),
                    "wait_s": e.wait_s,
                    "expects": e.expects,
                }
                for e in self.effects
            ],
        }

    @classmethod
    def from_body(cls, body: Mapping[str, Any], *, fresh: bool) -> "Memory":
        """As stored; the price blocks and the last round only if it was stored `fresh`."""
        last = body.get("last_round")
        return cls(
            integral={k: float(v) for k, v in (body.get("integral") or {}).items()},
            last_round=datetime.fromisoformat(last) if fresh and last else None,
            periodic={
                k: datetime.fromisoformat(v) for k, v in (body.get("periodic") or {}).items()
            },
            charge_s={k: float(v) for k, v in (body.get("charge_s") or {}).items()},
            blocked={k: bool(v) for k, v in (body.get("blocked") or {}).items()} if fresh else {},
            blocked_since={
                k: datetime.fromisoformat(v) for k, v in (body.get("blocked_since") or {}).items()
            }
            if fresh
            else {},
            active_since={
                k: datetime.fromisoformat(v) for k, v in (body.get("active_since") or {}).items()
            },
            spent={k: datetime.fromisoformat(v) for k, v in (body.get("spent") or {}).items()},
            triggered={
                k: datetime.fromisoformat(v) for k, v in (body.get("triggered") or {}).items()
            },
            charging_since={
                k: datetime.fromisoformat(v) for k, v in (body.get("charging_since") or {}).items()
            }
            if fresh
            else {},
            drift={k: float(v) for k, v in (body.get("drift") or {}).items()},
            watch=dict(body.get("watch") or {}),
            stopped=body.get("stopped"),
            aired={k: float(v) for k, v in (body.get("aired") or {}).items()},
            not_retained={k: float(v) for k, v in (body.get("not_retained") or {}).items()},
            effects=[
                Effect(
                    e["setting"],
                    e["reason"],
                    datetime.fromisoformat(e["since"]),
                    e["wait_s"],
                    "none" if e.get("expects") == "none" else "charge",
                )
                for e in body.get("effects") or ()
            ]
            if fresh
            else [],
        )


FRESH_S = 3600.0
"""How recently the planner's memory must have been stored to be taken up whole."""


@dataclass(frozen=True)
class Situation:
    now: datetime
    zone: tzinfo
    force: InForce
    """What the intents ask now."""
    ahead: dict[str, tuple[float | None, float | None]]
    """Per room: its comfort range one response time from now, for pre-heating."""
    deadlines: list[Deadline]
    caps: Capabilities
    prices: list[Price]
    """From about half a day back to the last price known."""
    rooms: list[RoomReading]
    tanks: dict[str, Tank]
    settings: dict[str, SettingState]
    """The controlled settings the planner may ask for, by reference."""
    heating: bool = True
    """Whether the pump's heating stop has heating on."""
    house_kw: float | None = None
    charge_kw: float | None = None
    """What a hot-water charge draws, where learned and validated; else the rules' guess."""
    grid_limit: GridLimit | None = None
    """By a subscribed power, or a power charge in its window."""
    demand: str | None = None
    pools: dict[str, float | None] = field(default_factory=dict)
    """Per pool: its temperature."""
    budget: tuple[int, int] | None = None
    """Writes in the last day, and the soft budget."""
    boost_scopes: frozenset[str] = frozenset()
    """Tanks a "boost now" asks a charge of, not yet given."""
    away: bool = False
    """An "away" holds now: nobody home to use what a cheap hour would charge."""
    quiet_ahead: frozenset[datetime] = frozenset()
    """The hours ahead (each by its start) in quiet hours, over the next two days: a charge
    is planned outside them."""
    slot: bool = True
    """A round at the start of a slot. Between slots only hot water is planned: the
    heating, the auxiliary heater and the pool change at most once a slot."""
    memory: Memory = field(default_factory=Memory)
    response_h: dict[str, float] = field(default_factory=dict)
    """Per climate system, how long its heat takes to show, where learned and validated."""
    lead: dict[str, tuple[int, float, float]] = field(default_factory=dict)
    """Per climate system without a room sensor: offset steps that heat now for the
    weather one response ahead, the outdoor temperature expected then, and the hours
    ahead; where the pump's curve is learned and validated."""
    price_left_out: tuple[str, ...] = ()
    """The parts of a kWh's price no layer gives (an energy tax, a grid fee): the prices
    planned with are too low by them."""


def mark(message: str) -> str:
    """Marks a reason for the web UI's catalog: said in the reader's language, kept in
    English here."""
    return message


Part = tuple[str, dict[str, Any]]
"""One part of a reason: a message marked for translation, and the values put in it. A
value named `…_label` is itself a message, said in the reader's language too."""


def part(message: str, **values: Any) -> Part:
    """A part of a reason. A whole number stays whole and any other number is kept to a
    tenth, as both are shown in every language."""
    shown: dict[str, Any] = {}
    for name, value in values.items():
        if isinstance(value, float):
            value = int(value) if value.is_integer() else round(value, 1)
        shown[name] = value
    return message, shown


def english(parts: tuple[Part, ...]) -> str:
    """The reason in English: its parts, each with its values, joined by semicolons."""
    out = []
    for message, values in parts:
        if values:
            out.append(
                message
                % {k: (f"{v:.1f}" if isinstance(v, float) else v) for k, v in values.items()}
            )
        else:
            out.append(message)
    return "; ".join(out)


def said(*parts: Part) -> dict[str, Any]:
    """A decision's reason from its parts: in English as `reason` (for the audit log and the
    program's log), and the parts as `said`, for each reader's language."""
    return {"reason": english(parts), "said": parts}


@dataclass(frozen=True)
class Decision:
    setting: str
    op: Op | str
    """An operation, or `restore`: restore it to its original value."""
    params: dict[str, Value] = field(default_factory=dict)
    rank: int = PRICE_RANK
    """What it serves: 1 a protection minimum, then the place in the priority order (2 to 6),
    7 price."""
    reason: str = ""
    """In English, as `said` puts it together."""
    planner: str = "rules"
    """Which planner made it: the rules or the optimizer."""
    said: tuple[Part, ...] = ()
    """The reason's parts, for each reader's language (`model.said`)."""
