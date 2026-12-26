"""The planner in the running core: it gathers what the rules need, asks the executor for
what they decide, and follows up on what became of it.

A round runs at every 15-minute slot, and at once when the open intents change. When the
pump's demand changes or the hot water nears its minimum temperature, a round between slots
plans hot water only: the heating, the auxiliary heater and the pool change at most once a
slot, from what the slot's start shows. Between rounds the planner sends the executor a
heartbeat every minute; one whose heartbeat stops has everything restored.

A window open, or a room's temperature dropping a degree within ten minutes, pauses the
heat being raised for that room for fifteen minutes: it is airing, not cold.

Following up:
- a value accepted but not kept isn't asked for again for six hours;
- a charge started is evaluated by its effect: the demand going to hot water within the
  controlled setting's effect delay;
- a "boost now" is met once its charge has run, a bath once the tank reaches it;
- in Shadow, what it would have done is stored as a notice, only when that changes.
"""

import asyncio
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from .. import clock, durations
from ..cap.defaults import assume
from ..cap.model import ControlledSetting, Envelope, Value
from ..core.audit import AuditLog
from ..core.events import Events, Raise
from ..core.executor import GONE, HOLD_SLACK_S, Executor, Result, reading, split
from ..core.failures import failures
from ..core.gridrules import GridLimits, household
from ..core.host import PluginHost, State
from ..core.house import House
from ..core.prices import assemble, estimate
from ..core.sensors import DEFAULT_FRESHNESS_S, SITE, SensorHub
from ..core.series import Series
from ..core.values import Key, Values
from ..core.weather import value_at
from ..intents import Capabilities, Intent, Intents
from ..intents.entry import RESPONSE_H, Said, named
from ..intents.resolve import Resolver
from ..learn import Learned, Learnings, mark
from ..learn.energy import charge_kw
from ..learn.forecast import correction
from ..learn.heating import PUMP, RESPONSE
from ..learn.hotwater import house, planned
from ..learn.occupied import Expected, asked_away
from ..learn.pump import Response, lead
from ..optimize import Problem
from ..optimize import plan as solve
from ..store import Control, Database, Location, PriceLayer, Transaction, Vat
from . import answers, rules
from . import optimizer as optimizing
from .assurance import Finding, evaluate
from .model import (
    FRESH_S,
    OFFSET_REACH,
    SLOT,
    Decision,
    Effect,
    Memory,
    Part,
    Price,
    RoomReading,
    SettingState,
    Situation,
    Tank,
)
from .optimizer import OVER, TIME_LIMIT_S, Optimized, Optimizer, retrieved
from .summary import Pump, Summaries
from .watch import MISSED_S, Watch

if TYPE_CHECKING:
    from ..core.weather import Weather

log = logging.getLogger(__name__)
PLANNING = mark("Planning")
SUMMING_UP = mark("Making the daily summary")
WATCHING = mark("Watching for events")
CONFIRMING = mark("Checking the blocks against the devices")
EVALUATING = mark("Evaluating the requests in the plan")
STORING = mark("Storing the round's decisions")
READING_AHEAD = mark("Reading the temperature forecast for heating ahead")
PRICING = mark("Working out the prices")
EXPLAIN_BUDGET_S = 30.0
"""The longest evaluating the intents in a plan may take, its solves again included."""
EVALUATE = ThreadPoolExecutor(max_workers=1, thread_name_prefix="thermaestro-evaluate")
"""Evaluated one plan at a time, on a thread of its own, apart from the plans' solves."""

READY_S = 300.0
"""The longest a start waits for the plugins before it plans with what there is."""
CHECK_S = 60.0
"""How often the planner sends its heartbeat, and looks for a reason to plan at once."""
NOT_RETAINED_S = 6 * 3600.0
"""How long a value the device accepted but didn't keep isn't asked for again."""
EFFECT_S = 900.0
"""How long a charge's effect is waited for, where the controlled setting names no delay."""
RELEASED = frozenset({"verified", "unverifiable", "awaiting_effect", "unchanged"})
"""A block's release or restore the device took, or found already so: what it blocked is
evaluated up to then. Not one whose fate isn't known (`timeout`, `lost`, or a connection
gone before a reading): the block may still be active, and what it waits for continues."""
PRICES_S = 300.0
"""How often the prices are worked out again."""
DEADLINES_AHEAD = timedelta(hours=36)
NOTICES = 50
AIRING_DROP = 1.0
AIRING_WITHIN_S = 600.0
AIRING_S = 900.0
"""A room that drops this much this fast is being aired: for this long after, it isn't
heated harder for it."""
SMOOTH_S = 1800.0
"""A room's temperature is steered on by its mean over this long: the air swings with
each run of the compressor, the room doesn't."""
LEAD_LEAST_H = 2.0
"""A system that answers faster isn't led by the forecast: the pump's curve keeps up."""
LEAD_MOST = 3
"""The most offset steps heating ahead of the weather may add or take."""
PLANNED = ("heating.offset", "block", "boost_once", "stop_temp", "max_power", "start_temp")
"""The controlled settings the rules use, by name."""
CHARGE = "tank.charge_s"
"""How long a tank's charges take, as stored."""
PERIODIC = "tank.periodic"
"""When a tank's periodic increase was last observed, and the time before, as stored."""
HELD_APART = ("setting", "block", "one_shot")
"""The kinds of controlled setting the shortest time between two changes holds for: a
setting, a block and a one-shot setting (a boost) alike."""
PLANNED_KEEP_S = 90 * 86_400.0
"""How long both planners' decisions are stored."""
PLANS_KEEP_S = 14 * 86_400.0
"""How long the optimizer's plans are stored: two weeks of looking back at its predictions."""

Prices = Callable[[datetime], Awaitable[list[Price]]]


@dataclass(frozen=True)
class Asked:
    decision: Decision
    outcome: str
    detail: str | None = None


@dataclass(frozen=True)
class Notice:
    """In Shadow: what Thermaestro would have done, and why."""

    t: datetime
    setting: str
    text: str
    """In English."""
    op: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    said: tuple[Part, ...] = ()
    """Why, in parts, for each reader's language (`model.said`)."""


@dataclass
class Plan:
    t: datetime
    decisions: list[Decision]
    asked: list[Asked] = field(default_factory=list)


MISSED_WATER = mark("The hot water was %(top)s °C at its latest, short of %(least)s °C")
STAYED_IN_RANGE = mark("Its rooms stayed in their comfort range throughout")
BELOW_COMFORT_RANGE = mark(
    "Its rooms were below their comfort range for %(minutes)s minutes in all"
)
INTENT_MISSED = mark("%(name_label)s was missed")
INTENT_MISSED_WATER = mark(
    "%(name_label)s was missed: the hot water was %(top)s °C at its latest, short of %(least)s °C"
)
COMFORT_KINDS = frozenset({"warmer", "guests", "away"})
ANSWERED = frozenset({"bath", "hot_water_by", "warmer", "guests", "away", "comfort_range"})
"""The kinds the optimizer's plan can answer for as they are asked."""


class Planner:
    def __init__(
        self,
        db: Database,
        values: Values,
        host: PluginHost,
        executor: Executor,
        intents: Intents,
        house: House,
        audit: AuditLog,
        *,
        sensors: SensorHub | None = None,
        series: Series | None = None,
        prices: Prices | None = None,
        learnings: Learnings | None = None,
        weather: "Weather | None" = None,
        events: Events | None = None,
        check_s: float = CHECK_S,
    ) -> None:
        self._weather = weather
        self.events = events
        self._watch = Watch(events, executor, host) if events is not None else None
        self._planning = asyncio.Lock()
        """One plan at a time: a slot's, or one for an answer."""
        self.summaries = Summaries(
            db, values, events, learnings, self._pump_units, self._day_prices
        )
        self._db = db
        self._learnings = learnings
        """Where what the planner observes is stored, so a restart keeps it; in memory only
        without."""
        self._values = values
        self._host = host
        self._executor = executor
        self._intents = intents
        self._house = house
        self._audit = audit
        self._sensors = sensors
        self._series = series
        self._prices = prices or self._stack
        self._given_prices = prices
        self._check_s = check_s
        self.memory = Memory()
        self._memory_stored: str | None = None
        """The memory as last stored, so an unchanged one isn't written again."""
        self._memory_restored = False
        self._began: float | None = None
        """When this planner's first round came: the bound on waiting for the house."""
        self.plan: Plan | None = None
        self.situation: Situation | None = None
        """What the last full round observed: for the plan page."""
        self.notices: list[Notice] = []
        self._last_slot: float | None = None
        self._last_intents: frozenset[str] = frozenset()
        self._last_demand: str | None = None
        self._last_notice: dict[str, str] = {}
        self._minimums: dict[str, float] = {}
        """Each tank's minimum temperature as the last round observed it."""
        self._near: dict[str, bool] = {}
        """Whether the last round observed the tank near it."""
        self._priced: tuple[float, list[Price]] | None = None
        self._price_left_out: tuple[str, ...] = ()
        """What the price stack last left out."""
        self._task: asyncio.Task[None] | None = None
        self._evaluating: asyncio.Future[Any] | None = None
        self._situation_settings: dict[str, SettingState] = {}
        self._recent: dict[str, deque[tuple[float, float]]] = {}
        self._grid = GridLimits(db, values)
        self.optimizer = (
            Optimizer(db, values, host, learnings, weather) if learnings is not None else None
        )
        if self.optimizer is not None:
            self.optimizer.drift = self.memory.drift
            self.optimizer.memory = self.memory
        """Plans alongside the rules every slot; drives where the household chose it."""
        self.optimized: Optimized | None = None
        self.chosen = "rules"
        """The planner the household chose to drive, as the last round read it."""
        self._resolver: Resolver | None = None
        """Each room's temperatures of the last hour, by point."""
        self.occupied: Callable[[], str | None] | None = None
        """Whether anyone is home as last known (`occupancy`): home, away, or None."""
        values.listeners.append(self._heard)

    # --- running ---------------------------------------------------------------------------

    def start(self) -> None:
        self._task = asyncio.create_task(self.run())

    def readiness(self, now: float) -> dict[str, Any]:
        """How planning stands: the seconds since its last whole round (None before one),
        and whether it runs."""
        last = self.memory.last_round
        return {
            "round_age_s": None if last is None else now - last.timestamp(),
            "running": self._task is not None and not self._task.done(),
        }

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed("planning", PLANNING, e, logger=log)
            else:
                failures.worked("planning")
            await asyncio.sleep(self._check_s)

    async def check(self) -> Plan | None:
        """Send a heartbeat, and plan if a slot began or something it plans for changed."""
        now = clock.now()
        slot = now.timestamp() // SLOT.total_seconds()
        open_ids = frozenset(i.id for i in await self._intents.all())
        demand = self._value(self._pump_point("demand"))
        # A tank come or gone (its plugin up, or down): the blocks it manages change.
        retanked = self.situation is not None and set(self.situation.tanks) != set(
            self._house.capabilities.tanks
        )
        due = (
            slot != self._last_slot
            or open_ids != self._last_intents
            or demand != self._last_demand
            or retanked
            or self._near_minimum()
        )
        planned = None
        if due:
            full = slot != self._last_slot or open_ids != self._last_intents or retanked
            planned = await self.round(slot=full)
            if planned is not None:
                # Planned: not again until something changes. Not planned (the plugins still
                # coming up), the next check tries again, so the first round, and with it the
                # heartbeat that takes control of a block left active, comes as soon as they
                # are up, not at the next slot, after the watchdog has released the block.
                self._last_slot, self._last_intents = slot, open_ids
                self._last_demand = demand if isinstance(demand, str) else None
        else:
            await self._follow_up(now)
        if self.situation is not None:
            # Each tank's block, which both planners activate or release, and each climate
            # system's heating offset, which both set: nothing else, and only those the round
            # had to decide on (in Shadow or Active, and not released).
            sit = self.situation
            blocks = {f"{scope}/block" for scope in sit.tanks}
            offsets = {f"{system}/heating.offset" for system in sit.caps.systems}
            self._executor.manages(
                (blocks | offsets) & set(sit.settings), observed=sit.now.timestamp()
            )
        self._executor.heartbeat()
        if self.situation is not None:
            try:
                await self.summaries.due(now, self.situation.zone)
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed("summary", SUMMING_UP, e, logger=log)
            else:
                failures.worked("summary")
        return planned

    def _pump_units(self) -> list[Pump]:
        """The pump units the summary reads: their compressor's state, and its electrical
        power as the maker documents it."""
        if self.optimizer is None:
            return []
        return [
            Pump(unit, info["compressor"], _rated_kw(info["rating"]))
            for unit, info in self.optimizer._units().items()
        ]

    async def round(self, *, slot: bool = True) -> Plan | None:
        """Gather, decide, ask; the whole of one plan. `slot`: everything is planned, as at
        the start of a slot; else hot water only. None while the plugins are still coming
        up: nothing was planned."""
        if not self._memory_restored:
            await self.restore_memory(clock.time())
        if self._began is None:
            self._began = clock.time()
        await self._house.refresh()
        if not await self._ready():
            # The plugins are still coming up: deciding, evaluating or reporting now would go
            # by an empty or partial house (rooms not yet read, a pump not yet described).
            return None
        try:
            # Decided from what the devices have: a block that didn't take is activated again.
            await self._executor.confirm_blocks()
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("planning.confirm", CONFIRMING, e, logger=log)
        else:
            failures.worked("planning.confirm")
        sit = replace(await self.gather(), slot=slot)
        await self._observe(sit)
        if self._watch is not None:
            try:
                await self._watch.look(sit)
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed("planning.watch", WATCHING, e, logger=log)
            else:
                failures.worked("planning.watch")
        for scope, tank in sit.tanks.items():
            minimum = sit.force.bound("tank_top_temp", scope)
            if minimum is not None and minimum.low is not None:
                self._minimums[scope] = minimum.low
                near = tank.top is not None and tank.top <= minimum.low + rules.MINIMUM_MARGIN
                self._near[scope] = near
        decisions, after = await self._decide(sit, slot)
        self._situation_settings = sit.settings
        if slot:
            self.memory.last_round = sit.now
            self.situation = sit
        plan = Plan(sit.now, decisions)
        for decision in decisions:
            plan.asked.append(await self._ask(decision, sit.now))
        if after is not None:
            await after()  # this round's own: a round that failed asking takes it with it
        await self._follow_up(sit.now)
        self.plan = plan
        await self.keep_memory(sit.now.timestamp())
        return plan

    async def _ready(self) -> bool:
        """Whether the house is known well enough to plan and evaluate: every plugin has come
        up and described itself, or failed and is being started again (a plugin truly
        missing is notified as such), and the readings the plan rests on have come
        (`_rests_on`); or `READY_S` has passed since this planner began. A plugin is
        described before its first readings: deciding then would release the hot water's
        block for a top not yet read."""
        if self._began is not None and clock.time() - self._began >= READY_S:
            return True
        instances = self._host.instances.values() if self._host is not None else ()
        for instance in instances:
            if instance.state is State.STARTING:
                return False
            if instance.state is State.UP and instance.described is None:
                return False
        control = await self._db.get(Control) or Control()
        return all(self._known(key) for key in self._rests_on(control))

    def _rests_on(self, control: Control) -> list[Key]:
        """The readings a round rests on: each tank's top, and for each planned setting of a
        plugin that is up, in Shadow or Active, the point it is read back by and those its
        preconditions read. A setting that is Off isn't in the round (`_settings`)."""
        keys = []
        for scope in sorted(self._house.capabilities.tanks):
            instance_id, path = split(scope)
            keys.append(Key(instance_id, f"{path}/temp.top"))
        instances = self._host.instances if self._host is not None else {}
        for instance_id, instance in sorted(instances.items()):
            if instance.state is not State.UP or instance.described is None:
                continue
            for setting in instance.described.settings:
                if setting.path.rpartition("/")[2] not in PLANNED or setting.unavailable:
                    continue
                if control.settings.get(f"{instance_id}:{setting.path}", "off") == "off":
                    continue
                if setting.verify.kind == "readback" and setting.verify.point is not None:
                    keys.append(Key(instance_id, setting.verify.point))
                for condition in setting.preconditions.value or ():
                    keys.append(Key(instance_id, condition.split()[0]))
        return keys

    def _known(self, key: Key) -> bool:
        found = self._values.latest.get(key)
        return found is not None and found.quality == "good"

    async def keep_memory(self, now: float) -> None:
        """The memory, stored where a restart finds it; only when it changed."""
        if self._watch is not None:
            self.memory.watch = self._watch.state()
        body = json.dumps(self.memory.body(), sort_keys=True)
        if body == self._memory_stored:
            return
        await self._db.run(
            lambda t: t.execute(
                "INSERT OR REPLACE INTO planner_memory (id, stored, body) VALUES (1, ?, ?)",
                (now, body),
            )
        )
        self._memory_stored = body

    async def restore_memory(self, now: float) -> None:
        """The memory as stored before a restart: whole if stored within `FRESH_S`, else what
        still holds after a stop."""
        self._memory_restored = True
        row = await self._db.run(
            lambda t: t.execute("SELECT stored, body FROM planner_memory WHERE id = 1").fetchone()
        )
        if row is None:
            if self._watch is not None:
                await self._watch.resume()
            return
        stored, body = row
        fresh = now - float(stored) <= FRESH_S
        self.memory = Memory.from_body(json.loads(body), fresh=fresh)
        if self.optimizer is not None:
            self.optimizer.drift = self.memory.drift
            self.optimizer.memory = self.memory
        if self._watch is not None:
            self._watch.load(self.memory.watch, fresh=fresh)
            await self._watch.resume()
        self._memory_stored = body if fresh else None
        log.info(
            "the planner's memory taken up from %s ago%s",
            durations.text(max(0.0, now - float(stored))),
            "" if fresh else ", without its price holds",
        )

    async def _decide(
        self, sit: Situation, slot: bool
    ) -> tuple[list[Decision], Callable[[], Awaitable[None]] | None]:
        """Both planners plan; the one the household chose drives. The optimizer drives
        only the controlled settings whose intents it could plan; the rules the rest, and
        everything when a solve fails. At a slot's start, both planners' decisions are
        stored. With them, what the round does once it has asked them, if anything: a
        paused slot's plan."""
        ruled = rules.plan(sit)
        if self.optimizer is None:
            return ruled, None
        control = await self._db.get(Control) or Control()
        self.chosen = control.planner
        control_paused = (
            sit.force.control_paused_until is not None and sit.now < sit.force.control_paused_until
        )
        if control_paused:
            # The rules restore everything, whichever planner drives, and the restores are
            # asked first: the optimizer's plan, made at a slot for the record, comes after
            # them, not ahead of them with its solve and evaluation.
            return ruled, partial(self._paused_slot, sit, ruled) if slot else None
        optimized: Optimized | None = None
        theirs: list[Decision] = []
        if slot:
            if self._resolver is not None:
                optimized = await self._optimize(sit, self.optimizer, self._resolver)
                theirs = optimized.decisions
        elif self.optimizer.last is not None and self.optimizer.last.ok:
            optimized = self.optimizer.last
            theirs = await self.optimizer.between(sit)
        if sit.budget is not None and sit.budget[0] >= sit.budget[1]:
            theirs = [d for d in theirs if d.rank <= rules.WEAR_RANK]
        driving = control.planner == "optimizer" and optimized is not None and optimized.ok
        chosen = ruled
        if driving and optimized is not None:
            chosen = [d for d in ruled if d.setting not in optimized.covered] + theirs
            chosen.sort(key=lambda d: d.rank)
            self._follow(sit, optimized.covered, theirs)
        if slot:
            await self._keep_slot(sit, ruled, theirs, optimized, control.planner)
        return chosen, None

    async def _optimize(
        self, sit: Situation, optimizer: Optimizer, resolver: Resolver
    ) -> Optimized:
        """The optimizer's plan for a slot, within its budget, and how each intent stands in
        it. The budget includes waiting for the lock an answer may hold."""
        try:
            async with asyncio.timeout(optimizing.PLAN_BUDGET_S):
                async with self._planning:
                    optimized = await optimizer.run(sit, resolver)
        except TimeoutError:
            log.warning(
                "the plan, waiting included, took over %s s: the rules drive",
                optimizing.PLAN_BUDGET_S,
            )
            optimized = optimizer.last = Optimized(False, OVER)
        self.optimized = optimized
        try:
            await self._assure(optimized, sit)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("planning.assure", EVALUATING, e, logger=log)
        else:
            failures.worked("planning.assure")
        return optimized

    async def _keep_slot(
        self,
        sit: Situation,
        ruled: list[Decision],
        theirs: list[Decision],
        optimized: Optimized | None,
        planner: str,
    ) -> None:
        try:
            await self._keep(sit, ruled, theirs, optimized, planner)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("planning.keep", STORING, e, logger=log)
        else:
            failures.worked("planning.keep")

    async def _paused_slot(self, sit: Situation, ruled: list[Decision]) -> None:
        """A slot while control is paused, once the rules' restores are asked: the optimizer
        plans for the record (the Plan page, how each intent stands), and drives nothing.
        Stored with the rules as the planner that drove, whichever the household chose."""
        optimized = None
        if self.optimizer is not None and self._resolver is not None:
            optimized = await self._optimize(sit, self.optimizer, self._resolver)
        await self._keep_slot(sit, ruled, [], optimized, "rules")

    async def _assure(self, optimized: Optimized, sit: Situation) -> None:
        """How each intent stands in the optimizer's plan, stored as its state and notified
        as an event: at risk, yielding, or back to active once planned met. An intent is
        changed only when its state, or what it yields to, changes: the plan's figures
        move every slot, and an intent isn't notified again for that."""
        if not optimized.ok or optimized.problem is None or optimized.plan is None:
            return  # no plan says anything new: every intent stays as it stands
        if self._evaluating is not None and not self._evaluating.done():
            log.info("the intents weren't evaluated in this plan: the evaluation before still runs")
            return
        deadline = clock.monotonic() + EXPLAIN_BUDGET_S

        def again(problem: Problem) -> Any:
            left = deadline - clock.monotonic()
            if left <= 0:
                raise TimeoutError("evaluating the intents took too long")
            return solve(problem, min(TIME_LIMIT_S, max(1.0, left)))

        watched = optimized.watched
        loop = asyncio.get_running_loop()
        self._evaluating = loop.run_in_executor(
            EVALUATE, evaluate, watched, optimized.problem, optimized.plan, sit.zone, again
        )
        self._evaluating.add_done_callback(retrieved)
        async with asyncio.timeout(EXPLAIN_BUDGET_S):
            found: dict[str, Finding] = await asyncio.shield(self._evaluating)
        evaluated = {d.by for d in watched.deadlines} | {
            i for asked in watched.rooms.values() for hour in asked.by for i in hour
        }
        for intent in await self._intents.all():
            if intent.state not in ("active", "at_risk", "giving_way"):
                continue
            key = f"intent.state:{intent.id}"
            finding = found.get(intent.id)
            if finding is None:
                if intent.id not in evaluated:
                    continue  # not in this plan (its rooms airing or stale): as it stands
                if intent.state != "active":
                    await self._intents.report(intent.id, "active")
                    if self.events is not None:
                        await self.events.clear(key)
                continue
            yields_to = intent.why_args.get("what_label")
            if intent.state == finding.state and yields_to == finding.args.get("what_label"):
                continue
            await self._intents.report(
                intent.id, finding.state, finding.text(), message=finding.message, args=finding.args
            )
            if self.events is not None:
                what = Raise(
                    f"intent.{finding.state}",
                    intent.scope,
                    finding.message,
                    finding.args,
                    audience="household",
                    principal=intent.principal,
                )
                await self.events.clear(key)
                await self.events.raise_(key, what)
        if self.events is not None:
            # However an intent ended (its time, met, or ended by someone), what was notified
            # of it in the plan is over.
            still = {f"intent.state:{i.id}" for i in await self._intents.all()}
            for event in await self.events.open("intent.state:"):
                if event.key not in still:
                    await self.events.clear(event.key)

    async def answer(self, intent: Intent) -> list[Said]:
        """What the optimizer's plan says of an intent just asked for, from a plan made
        with it and stored nowhere: when it will be ready, or how short, and what yields
        to it."""
        if self.optimizer is None or intent.kind not in ANSWERED:
            return []
        # Within a plan's budget, waiting for the lock and gathering included: the answer
        # then is the request's own messages, without the plan's.
        try:
            async with asyncio.timeout(optimizing.PLAN_BUDGET_S):
                async with self._planning:
                    sit = await self.gather()
                    resolver = self._resolver
                    if resolver is None:
                        return []
                    preview = await self.optimizer.preview(sit, resolver)
        except TimeoutError:
            log.warning("the plan for an answer took over %s s", optimizing.PLAN_BUDGET_S)
            return []
        others = {i.id: i for i in await self._intents.all()}
        return answers.answer(intent, preview, self.optimized, others, sit.zone)

    async def final_report(self, intent: Intent, state: str) -> tuple[str, dict[str, Any]] | None:
        """What came of an intent as it ends: for a bath missed, how warm the hot water was
        against what it asked; for a temporary comfort intent, whether its rooms kept their
        comfort range, and if not, for how long they didn't (a miss counts from its start,
        half an hour before it is raised). One missed is sent as an event too."""
        report = await self._final(intent, state)
        if state == "missed" and self.events is not None:
            args: dict[str, Any] = {**named(intent), **(report[1] if report else {})}
            water = report is not None and report[0] == MISSED_WATER
            what = Raise(
                "intent.missed",
                intent.scope,
                INTENT_MISSED_WATER if water else INTENT_MISSED,
                args,
                audience="household",
                principal=intent.principal,
            )
            await self.events.moment(f"intent.missed:{intent.id}", what)
        return report

    async def _final(self, intent: Intent, state: str) -> tuple[str, dict[str, Any]] | None:
        sit = self.situation
        if sit is None:
            return None
        if intent.kind == "bath" and state == "missed":
            least = _asked_top(intent)
            tank = sit.tanks.get(intent.scope)
            if least is None or tank is None or tank.top is None:
                return None
            return MISSED_WATER, {"top": round(tank.top, 1), "least": round(least, 1)}
        if intent.kind not in COMFORT_KINDS or state != "finished" or self.events is None:
            return None
        start = (intent.validity.starts or intent.created).timestamp()
        now = clock.time()
        rooms = {r.scope for r in sit.rooms if intent.scope in ("house", r.scope, r.system)}
        seconds = 0.0
        for event in await self.events.since(start, "comfort.missed:"):
            if event.scope not in rooms:
                continue
            began = max(event.raised - MISSED_S, start)
            ended = min(event.cleared if event.cleared is not None else now, now)
            seconds += max(0.0, ended - began)
        if seconds <= 0:
            return STAYED_IN_RANGE, {}
        return BELOW_COMFORT_RANGE, {"minutes": round(seconds / 60)}

    def _follow(self, sit: Situation, covered: frozenset[str], theirs: list[Decision]) -> None:
        """While the optimizer drives a climate system's offset, the rules' loop follows
        where it leaves the offset, so that a slot the rules drive again picks up from there
        rather than from what the loop would have wound up to."""
        asked = {d.setting: d.params.get("value") for d in theirs if d.op == "set"}
        for system in sit.caps.systems:
            ref = f"{system}/heating.offset"
            setting = sit.settings.get(ref)
            if ref not in covered or setting is None:
                continue
            value = asked.get(ref, setting.current)
            base = rules._number(setting.baseline, rules._number(setting.current))
            if isinstance(value, int | float):
                self.memory.integral[system] = float(value) - base

    async def _keep(
        self,
        sit: Situation,
        ruled: list[Decision],
        theirs: list[Decision],
        optimized: Optimized | None,
        chosen: str,
    ) -> None:
        """Both planners' decisions, with what the devices showed; and the optimizer's
        plan, for the plan ahead and to check against what came."""
        t = sit.now.timestamp()
        ok = optimized is not None and optimized.ok
        covered = optimized.covered if ok and optimized is not None else frozenset()
        rows = []
        said: list[list[list[Any]]] = []
        for planner, decisions in (("rules", ruled), ("optimizer", theirs)):
            for d in decisions:
                if planner == "rules":
                    driving = chosen == "rules" or not ok or d.setting not in covered
                else:
                    driving = chosen == "optimizer" and ok
                rows.append(
                    (
                        t,
                        planner,
                        int(driving),
                        d.setting,
                        str(d.op),
                        json.dumps(d.params),
                        d.rank,
                        d.reason,
                        json.dumps(self._executor.found(d.setting)),
                    )
                )
                said.append([[message, values] for message, values in d.said])
        body = plan_body(optimized, sit) if optimized is not None else None

        def write(tx: Transaction) -> None:
            for row, parts in zip(rows, said, strict=True):
                planned = tx.execute(
                    "INSERT INTO planned"
                    " (t, planner, driving, setting, op, params, rank, why, found)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                ).lastrowid
                if parts:
                    tx.execute(
                        "INSERT INTO planned_said (planned, said) VALUES (?, ?)",
                        (planned, json.dumps(parts)),
                    )
            if body is not None:
                tx.execute(
                    "INSERT OR REPLACE INTO plans (t, driving, body) VALUES (?, ?, ?)",
                    (t, int(chosen == "optimizer" and ok), json.dumps(body)),
                )
            tx.execute("DELETE FROM planned WHERE t < ?", (t - PLANNED_KEEP_S,))
            tx.execute("DELETE FROM plans WHERE t < ?", (t - PLANS_KEEP_S,))

        await self._db.run(write)

    # --- what the rules need ---------------------------------------------------------------

    async def gather(self) -> Situation:
        now = clock.now()
        resolver = await self._intents.resolver()
        self._resolver = resolver
        calendar = resolver.calendar
        caps = self._house.capabilities
        heating = self._heating()
        outdoor = self._number(self._values.latest.get(Key(SITE, "outdoor/temperature")))
        force = resolver.in_force(now, heating=heating, outdoor=outdoor)
        rooms, ahead = self._readings(caps, now), {}
        for scope, system in sorted(caps.rooms.items()):
            later = now + timedelta(hours=self._response(system, caps.emitters))
            then = resolver.in_force(later, heating=heating, outdoor=outdoor)
            bound = then.bound("room_temp", scope) or then.bound("room_temp", system)
            ahead[scope] = (bound.low, bound.high) if bound is not None else (None, None)
        tanks = {}
        days = await house(self._db) if self._learnings is not None and caps.tanks else None
        aways = asked_away(resolver)
        for scope in sorted(caps.tanks):
            self._remembered(scope)
            instance, path = split(scope)
            learned = None
            if self._learnings is not None and days is not None:
                learned = await planned(
                    self._db,
                    self._learnings,
                    scope,
                    days[0],
                    days[1],
                    now,
                    Expected(now, self.occupied() if self.occupied is not None else None, aways),
                )
            tanks[scope] = Tank(
                scope,
                self._number(self._values.latest.get(Key(instance, f"{path}/temp.top"))),
                self._number(self._values.latest.get(Key(instance, f"{path}/temp.start"))),
                self._number(self._values.latest.get(Key(instance, f"{path}/temp.stop"))),
                loss_per_h=learned[0] if learned else None,
                draws=learned[1] if learned else (),
                charge=self._number(self._values.latest.get(Key(instance, f"{path}/temp.charge"))),
                periodic_stop=self._number(
                    self._values.latest.get(Key(instance, f"{path}/temp.stop.periodic"))
                ),
                periodic_days=self._number(
                    self._values.latest.get(Key(instance, f"{path}/periodic.interval"))
                ),
                periodic_on=self._switch(
                    self._values.latest.get(Key(instance, f"{path}/periodic.on"))
                ),
            )
        pools = {}
        for scope in sorted(caps.pools):
            instance, path = split(scope)
            pools[scope] = self._number(self._values.latest.get(Key(instance, f"{path}/temp")))
        settings = await self._settings()
        budget = None
        for instance in sorted({split(ref)[0] for ref in settings}):
            used, soft = await self._executor.budget(instance)
            if budget is None or used / soft > budget[0] / budget[1]:
                budget = (used, soft)
        boosts = frozenset(
            i.scope
            for i in resolver.intents
            if i.kind == "boost_now" and i.id in force.boost and i.id not in self.memory.triggered
        )
        demand = self._value(self._pump_point("demand"))
        return Situation(
            now=now,
            zone=calendar.zone,
            force=force,
            ahead=ahead,
            deadlines=resolver.deadlines(now, now + DEADLINES_AHEAD),
            caps=caps,
            prices=await self._cached_prices(now),
            rooms=rooms,
            tanks=tanks,
            settings=settings,
            heating=heating,
            house_kw=self._house_kw(),
            charge_kw=charge_kw(self._learnings) if self._learnings else None,
            grid_limit=await self._grid.now(now, _zone(calendar.zone)),
            demand=demand if isinstance(demand, str) else None,
            pools=pools,
            budget=budget,
            boost_scopes=boosts,
            away=any(start <= now and (end is None or now < end) for start, end in aways),
            quiet_ahead=rules.quiet_hours(resolver, now, heating),
            memory=self.memory,
            response_h=self._responses(caps.systems),
            lead=await self._leads(caps, now, outdoor),
            price_left_out=self._price_left_out,
        )

    def _response(self, system: str, emitters: Mapping[str, str]) -> float:
        """How long a system's heat takes to show: learned once validated, else from setup."""
        learned = self._learnings.used(RESPONSE, system) if self._learnings else None
        if isinstance(learned, int | float):
            return float(learned)
        return RESPONSE_H.get(emitters.get(system, "unknown"), RESPONSE_H["unknown"])

    def _responses(self, systems: Iterable[str]) -> dict[str, float]:
        if self._learnings is None:
            return {}
        found = {s: self._learnings.used(RESPONSE, s) for s in systems}
        return {s: float(v) for s, v in found.items() if isinstance(v, int | float)}

    async def _leads(
        self, caps: "Capabilities", now: datetime, outdoor: float | None
    ) -> dict[str, tuple[int, float, float]]:
        """For each climate system without a room sensor, whose pump's curve is learned and
        validated: the offset steps that heat now for the weather one response ahead."""
        if self._learnings is None or self._weather is None:
            return {}
        if outdoor is None:
            outdoor = self._number(self._pump_point("outdoor.temp"))
        if outdoor is None:
            return {}
        sensed = set(caps.steering.values())
        out = {}
        for system in sorted(caps.systems - sensed):
            curve = self._learnings.used(PUMP, system)
            if not isinstance(curve, dict):
                continue
            hours = self._response(system, caps.emitters)
            if hours < LEAD_LEAST_H:
                continue
            then = now + timedelta(hours=hours)
            try:
                found = await self._weather.forecast("temperature", then, then + timedelta(hours=1))
            except Exception as e:  # noqa: BLE001 - logged and raised as an event
                failures.failed("planning.ahead", READING_AHEAD, e, logger=log)
                continue
            failures.worked("planning.ahead")
            ahead = value_at(found.spans, then, True)
            if ahead is None:
                continue
            ahead -= correction(self._learnings, found.source, hours)
            response = Response(curve.get("c0", 0.0), curve.get("c1", 0.0), curve.get("c2", 1.0), 0)
            if response.c2 <= 0:
                continue
            steps = lead(response, outdoor, ahead, LEAD_MOST)
            out[system] = (steps, ahead, hours)
        return out

    def _heard(self, instance: str, envelope: Envelope) -> None:
        point = envelope.point
        if instance != SITE or not point.startswith("room.") or not point.endswith("/temperature"):
            return
        value = self._number(envelope)
        if value is None:
            return
        t = (envelope.t_observed or envelope.t_received).timestamp()
        recent = self._recent.setdefault(point, deque())
        if recent and t <= recent[-1][0]:
            return
        recent.append((t, value))
        while recent and recent[0][0] < t - 2 * SMOOTH_S:
            recent.popleft()
        before = [v for s, v in recent if t - AIRING_WITHIN_S <= s < t]
        if before and max(before) - value >= AIRING_DROP:
            self.memory.aired[point] = t

    def _mean(self, point: str, now: datetime) -> float | None:
        """A room's temperature over the last half hour, each reading counted for as long
        as it held."""
        samples = list(self._recent.get(point, ()))
        if not samples:
            return None
        end, start = now.timestamp(), now.timestamp() - SMOOTH_S
        total = weight = 0.0
        for i, (t, value) in enumerate(samples):
            until = samples[i + 1][0] if i + 1 < len(samples) else end
            held = min(until, end) - max(t, start)
            if held > 0:
                total += value * held
                weight += held
        return total / weight if weight > 0 else samples[-1][1]

    def _readings(self, caps: Capabilities, now: datetime) -> list[RoomReading]:
        """Each room's reading, those watched only marked so: they never steer."""
        return [
            replace(self._room(scope, system, now), steers=scope not in caps.watched)
            for scope, system in sorted(caps.rooms.items())
        ]

    def _room(self, scope: str, system: str, now: datetime) -> RoomReading:
        room_id = scope.removeprefix("room:")
        point = f"room.{room_id}/temperature"
        envelope = self._values.latest.get(Key(SITE, point))
        temp = self._mean(point, now) if self._number(envelope) is not None else None
        age = 0.0
        if envelope is not None:
            age = (now - (envelope.t_observed or envelope.t_received)).total_seconds()
        limit = DEFAULT_FRESHNESS_S
        if self._sensors is not None:
            limits = [
                self._sensors.freshness(id)[0]
                for id, s in self._sensors.sensors.items()
                if s.room == room_id and s.quantity == "temperature"
            ]
            limit = max(limits, default=limit)
        name = (
            self._sensors.rooms[room_id].name
            if self._sensors and room_id in self._sensors.rooms
            else ""
        )
        aired = self.memory.aired.get(point)
        window = self._values.latest.get(Key(SITE, f"room.{room_id}/window.open"))
        airing = (aired is not None and now.timestamp() - aired < AIRING_S) or (
            window is not None and window.quality == "good" and window.value is True
        )
        return RoomReading(scope, system, temp, max(0.0, age), limit, name, airing)

    async def _settings(self) -> dict[str, SettingState]:
        """The controlled settings the rules use that are in Shadow or Active, and not
        released."""
        control = await self._db.get(Control) or Control()
        out = {}
        for instance_id, instance in sorted(self._host.instances.items()):
            if instance.described is None:
                continue
            covered = {
                n.path
                for n in instance.described.nodes
                if n.transport is not None and n.transport.failsafe == "supported"
            }
            for setting in instance.described.settings:
                ref = f"{instance_id}:{setting.path}"
                if setting.path.rpartition("/")[2] not in PLANNED or setting.unavailable:
                    continue
                if control.settings.get(ref, "off") == "off":
                    continue
                claim = self._executor.claims.get(ref)
                if claim is not None and claim.drift is not None:
                    continue
                failsafe = (
                    setting.kind in ("setting", "block") and setting.path.split("/")[0] in covered
                )
                state = self._setting_state(instance_id, ref, setting, control, failsafe)
                out[ref] = replace(state, unmet=self._executor.unmet(ref))
        return out

    def _setting_state(
        self,
        instance: str,
        ref: str,
        setting: ControlledSetting,
        control: Control,
        failsafe: bool = False,
    ) -> SettingState:
        limits = assume(setting).ranges.get("value")
        device: Value | None = None
        if setting.verify.kind == "readback" and setting.verify.point is not None:
            found = self._values.latest.get(Key(instance, setting.verify.point))
            if found is not None and found.quality == "good":
                device = reading(found, setting.params.get("value"))
        claim = self._executor.claims.get(ref)
        current: Value | None
        if claim is not None and claim.last is not None:
            current = claim.last
        elif claim is not None and claim.mode == "shadow" and claim.baseline is not None:
            # Shadow has its value as found until it would have changed it; what the device
            # shows meanwhile may be another program's, which Shadow never had in place.
            current = claim.baseline
        else:
            current = device
        baseline = claim.baseline if claim is not None else device
        hold_until = None
        if claim is not None and claim.last_t is not None and setting.kind in HELD_APART:
            hold = control.min_hold_s
            if setting.min_interval_s.trusted:
                hold = max(hold, setting.min_interval_s.value or 0.0)
            hold_until = datetime.fromtimestamp(claim.last_t + hold, UTC)
        low = limits.min if limits else None
        high = limits.max if limits else None
        around = (
            float(baseline)
            if isinstance(baseline, int | float) and not isinstance(baseline, bool)
            else None
        )
        offset = setting.path.rpartition("/")[2] == "heating.offset"
        if offset and around is not None and not failsafe:
            # Left behind by a Thermaestro that stopped, with nothing to restore it, an offset
            # stays near the household's.
            low = around - OFFSET_REACH if low is None else max(low, around - OFFSET_REACH)
            high = around + OFFSET_REACH if high is None else min(high, around + OFFSET_REACH)
        return SettingState(
            ref,
            setting.kind,
            low=low,
            high=high,
            step=limits.step if limits else None,
            current=current,
            baseline=baseline,
            active=claim.active if claim is not None else False,
            changed=claim.changed if claim is not None else False,
            maybe_gone=claim.maybe_gone if claim is not None else False,
            hold_until=hold_until,
            failsafe=failsafe,
        )

    def _heating(self) -> bool:
        """Whether the pump's heating stop lets it heat: its mean outdoor temperature below
        its stop. True where it doesn't say."""
        for key, envelope in self._values.latest.items():
            if not key.point.endswith("/heating.stop_temp") or envelope.quality != "good":
                continue
            unit = key.point.rpartition("/")[0]
            mean = self._number(
                self._values.latest.get(Key(key.instance, f"{unit}/outdoor.temp.mean"))
            )
            stop = self._number(envelope)
            if mean is not None and stop is not None and mean >= stop:
                return False
        return True

    def _house_kw(self) -> float | None:
        found = self._grid.house_power()
        if found is None:
            return None
        value = self._number(self._values.latest.get(found[0]))
        return None if value is None else value * found[1]

    def _pump_point(self, name: str) -> Envelope | None:
        for key, envelope in sorted(self._values.latest.items(), key=lambda kv: kv[0].instance):
            if (
                key.instance != SITE
                and key.point.endswith(f"/{name}")
                and key.point.count("/") == 1
            ):
                return envelope
        return None

    @staticmethod
    def _value(envelope: Envelope | None) -> Value | None:
        return envelope.value if envelope is not None and envelope.quality == "good" else None

    @classmethod
    def _number(cls, envelope: Envelope | None) -> float | None:
        value = cls._value(envelope)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        return None

    @classmethod
    def _switch(cls, envelope: Envelope | None) -> bool | None:
        """An on/off point: on, off, or not known."""
        value = cls._value(envelope)
        if isinstance(value, bool):
            return value
        if isinstance(value, int | float):
            return value != 0
        return None

    def _near_minimum(self) -> bool:
        """Whether a tank's top has come near the minimum temperature the last round
        observed, since that round: plan at once."""
        for scope, least in self._minimums.items():
            instance, path = split(scope)
            top = self._number(self._values.latest.get(Key(instance, f"{path}/temp.top")))
            near = top is not None and top <= least + rules.MINIMUM_MARGIN
            if near and not self._near.get(scope, False):
                return True
        return False

    # --- prices ----------------------------------------------------------------------------

    async def _cached_prices(self, now: datetime) -> list[Price]:
        if self._priced is not None and now.timestamp() - self._priced[0] < PRICES_S:
            return self._priced[1]
        try:
            prices = await self._prices(now)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("planning.prices", PRICING, e, logger=log)
            prices = []
        else:
            failures.worked("planning.prices")
        self._priced = (now.timestamp(), prices)
        return prices

    async def _stack(self, now: datetime) -> list[Price]:
        """The price stack from yesterday to the day after tomorrow, slot by slot, where it
        has totals; what isn't published yet estimated, and marked so."""
        if self._series is None:
            return []
        location = await self._db.get(Location)
        layers = await self._db.all(PriceLayer)
        if location is None or not layers:
            return []
        zone = ZoneInfo(location.timezone)
        vat = await self._db.get(Vat)
        today: date = now.astimezone(zone).date()
        out = []
        for days in range(-1, 3):
            day = today + timedelta(days=days)
            out += await self._day_stack(day, zone, layers, vat, estimated=days >= 0)
        return out

    async def _day_stack(
        self,
        day: date,
        zone: ZoneInfo,
        layers: Mapping[str, PriceLayer],
        vat: Vat | None,
        *,
        estimated: bool,
    ) -> list[Price]:
        assert self._series is not None  # noqa: S101 - the caller checked
        rules, holiday = await household(self._db, zone)
        stack = await assemble(layers, vat, self._series, day, zone, rules, holiday)
        self._price_left_out = tuple(stack.left_out)
        if estimated:
            stack = await estimate(layers, vat, self._series, stack, zone)
        return [Price(s.start, s.total, s.estimated) for s in stack.slots if s.total is not None]

    async def _day_prices(self, day: date, zone: tzinfo) -> list[Price]:
        """A past day's prices, as published, for its summary."""
        start = datetime.combine(day, time(0), zone)
        end = start + timedelta(days=1)
        if self._given_prices is not None:
            return [p for p in await self._prices(clock.now()) if start <= p.start < end]
        location = await self._db.get(Location)
        if self._series is None or location is None:
            return []
        layers = await self._db.all(PriceLayer)
        if not layers:
            return []
        vat = await self._db.get(Vat)
        house = ZoneInfo(location.timezone)
        return await self._day_stack(day, house, layers, vat, estimated=False)

    # --- asking and following up -----------------------------------------------------------

    async def _ask(self, decision: Decision, now: datetime) -> Asked:
        if decision.op == "restore":
            results = await self._executor.restore(
                decision.reason, [decision.setting], said=decision.said
            )
            result = results.get(decision.setting, Result("unchanged"))
            if _released(result):
                await self._block_released(decision.setting, _took_effect(result, now))
            return Asked(decision, result.outcome, result.detail)
        state = self._situation_settings.get(decision.setting)
        changes = state is not None and (
            not _same(state.current, decision.params.get("value"))
            if decision.op == "set"
            else decision.op in ("activate", "release", "start")
        )
        if (
            changes
            and decision.rank > 1  # protection never waits
            and state is not None
            and state.hold_until is not None
            and now < state.hold_until - timedelta(seconds=HOLD_SLACK_S)
        ):
            return Asked(decision, "skipped", "changed too recently; asked again next slot")
        key = f"{decision.setting} {decision.op} {json.dumps(decision.params, sort_keys=True)}"
        until = self.memory.not_retained.get(key)
        if until is not None and now.timestamp() < until:
            return Asked(decision, "skipped", "accepted but not kept earlier")
        result = await self._executor.act(
            decision.setting,
            decision.op,  # type: ignore[arg-type]
            dict(decision.params),
            who="planner",
            why=decision.reason,
            said=decision.said,
            protecting=decision.rank == 1,
        )
        if decision.op == "release" and _released(result):
            # A release ends the effect of `activate`, from when the device took it.
            await self._block_released(decision.setting, _took_effect(result, now))
        if result.outcome == "not_retained" and decision.op != "release":
            # A block's release not kept is asked again next round, not held off: what it
            # lets the pump do may be the minimum temperature's.
            self.memory.not_retained[key] = now.timestamp() + NOT_RETAINED_S
        elif result.outcome == "awaiting_effect":
            setting = self._executor.setting(decision.setting)
            is_block = setting is not None and setting.kind == "block"
            if not (is_block and decision.op == "release"):  # it waits for nothing of its own
                wait = assume(setting).effect_delay_s if setting is not None else None
                expects: Literal["charge", "none"] = "none" if is_block else "charge"
                effect = Effect(decision.setting, decision.reason, now, wait or EFFECT_S, expects)
                self.memory.effects.append(effect)
        elif result.outcome == "shadowed":
            self._notice(decision, now)
        if decision.op == "start" and result.outcome in ("awaiting_effect", "shadowed", "verified"):
            for intent in await self._intents.all():
                if intent.kind == "boost_now" and decision.setting.startswith(f"{intent.scope}/"):
                    self.memory.triggered.setdefault(intent.id, now)
        return Asked(decision, result.outcome, result.detail)

    async def _block_released(self, setting: str, at: datetime) -> None:
        """A block released: what it blocked is evaluated now, up to `at`, when the release
        took effect (`_took_effect`). A charge observed starting from then on is the
        release's, as a cheap hour's, and isn't put down to the block, even when it is
        observed before the release has returned; one that started while the release waited
        to be taken is the block's, and so is one seen in a reading that doesn't say when the
        device took it, which may be from before."""
        envelope = self._pump_point("demand")
        demand = self._value(envelope)
        if (
            demand == "dhw"
            and envelope is not None
            and envelope.t_observed is not None
            and envelope.t_observed >= at
        ):
            demand = None  # started as the release took effect
        for effect in list(self.memory.effects):
            if effect.setting == setting and effect.expects == "none":
                await self._evaluate(effect, at, demand, released=True)

    async def _evaluate(
        self, effect: Effect, now: datetime, demand: object, *, released: bool = False
    ) -> None:
        """Evaluate an effect, once its time has come, or something was observed; a block's at
        once where it was `released`."""
        waited = (now - effect.since).total_seconds()
        details: dict[str, Any] = {"setting": effect.setting, "expects": effect.expects}
        if effect.expects == "none":
            tank = effect.setting.rpartition("/")[0]
            started = self.memory.charging_since.get(tank)
            observed = demand == "dhw" or (started is not None and effect.since <= started < now)
            if not observed and not released and waited <= effect.wait_s:
                return
            outcome = "charged" if observed else "ok"
            if observed:
                instance, path = split(effect.setting)
                node = path.rpartition("/")[0]
                charge = self._values.latest.get(Key(instance, f"{node}/temp.charge"))
                details["charge_sensor"] = self._number(charge)
            if released:
                details["released"] = True
        else:
            observed = demand == "dhw"
            if not observed and waited <= effect.wait_s:
                return
            outcome = "ok" if observed else "failed"
        self.memory.effects.remove(effect)
        await self._audit.record(
            "planner",
            "setting.effect",
            outcome=outcome,
            why=effect.reason,
            details={**details, "observed": observed, "after_s": round(waited)},
        )

    def _notice(self, decision: Decision, now: datetime) -> None:
        value = decision.params.get("value")
        what = f"{decision.op} {value:g}" if isinstance(value, int | float) else decision.op
        text = f"would {what} now: {decision.reason}; nothing was changed"
        if self._last_notice.get(decision.setting) == text:
            return
        self._last_notice[decision.setting] = text
        self.notices.append(
            Notice(
                now, decision.setting, text, str(decision.op), dict(decision.params), decision.said
            )
        )
        del self.notices[:-NOTICES]

    async def _follow_up(self, now: datetime) -> None:
        """Evaluate the effects waited for, and report intents met. A boost's is a charge
        started: `ok` once one is, `failed` if none has by its time. A block's is no charge
        while it is active: `ok` if none started by its time; `charged` as soon as one has,
        with the charge sensor's reading, as the block lets one through at its minimum
        temperature."""
        demand = self._value(self._pump_point("demand"))
        for effect in list(self.memory.effects):
            await self._evaluate(effect, now, demand)
        for intent in await self._intents.all():
            if intent.kind == "boost_now" and intent.id in self.memory.triggered:
                since = self.memory.triggered[intent.id]
                charged = self.memory.charging_since.get(intent.scope)
                if demand != "dhw" and charged is not None and charged >= since:
                    await self._intents.report(intent.id, "met", "its charge has run")
                    self.memory.triggered.pop(intent.id, None)
            elif intent.kind == "bath" and intent.state == "active":
                by = next(
                    (c.at for e in intent.expectations for c in e.contexts if c.at is not None),
                    None,
                )
                if by is not None and now < by:
                    continue  # open until its time, so the plan keeps the water hot for it
                instance, path = split(intent.scope)
                top = self._number(self._values.latest.get(Key(instance, f"{path}/temp.top")))
                least = next(
                    (
                        float(t.value)
                        for e in intent.expectations
                        for t in e.targets
                        if isinstance(t.value, int | float)
                    ),
                    None,
                )
                if top is not None and least is not None and top >= least:
                    await self._intents.report(intent.id, "met", f"the hot water is {top:.1f} °C")

    async def _observe(self, sit: Situation) -> None:
        """Learn from what the pump does: how long its charges take, and when it runs its
        periodic increase. And store how long each tank's block has been active, for both
        planners' longest block."""
        for scope, tank in sit.tanks.items():
            charging = sit.demand == "dhw"
            block = sit.settings.get(f"{scope}/block")
            if charging:
                self.memory.spent.pop(scope, None)
            if block is not None and block.active:
                active_at = self.memory.active_since.setdefault(scope, sit.now)
                # Only where nothing releases the block while Thermaestro is away.
                if sit.now - active_at >= rules.BLOCK_MOST and not block.failsafe:
                    self.memory.spent.setdefault(scope, sit.now)
            else:
                self.memory.active_since.pop(scope, None)
            since = self.memory.charging_since.get(f"{scope}#on")
            if charging and since is None:
                self.memory.charging_since[f"{scope}#on"] = sit.now
            elif not charging and since is not None:
                del self.memory.charging_since[f"{scope}#on"]
                self.memory.charging_since[scope] = since
                took = (sit.now - since).total_seconds()
                if 600 <= took <= 4 * 3600:
                    await self._charged(scope, took, since)
            if rules.periodic_observed(tank):
                last = self.memory.periodic.get(scope)
                if last is None or (sit.now - last) > timedelta(days=1):
                    if last is not None:
                        self.memory.periodic[f"{scope}#before"] = last
                    self.memory.periodic[scope] = sit.now
                    await self._keep_periodic(scope)

    async def _charged(self, scope: str, took: float, since: datetime) -> None:
        """A charge ran for `took` seconds: blend it into how long the tank's charges take."""
        found = self._learnings.get(CHARGE, scope) if self._learnings is not None else None
        if found is None or not isinstance(found.value, int | float):
            old = self.memory.charge_s.get(scope, took) if found is None else took
            n, first = 0, since.timestamp()
        else:
            old, n, first = float(found.value), found.n, found.since or since.timestamp()
        learned = round(0.7 * old + 0.3 * took)
        self.memory.charge_s[scope] = learned
        if self._learnings is None:
            return
        stored = await self._learnings.put(
            Learned(
                name=CHARGE,
                scope=scope,
                kind="observed",
                value=float(learned),
                unit="s",
                state="learning",
                why=mark("The mean of the charges observed, the newest weighted most."),
                n=n + 1,
                since=first,
            )
        )
        used = stored.used
        if isinstance(used, int | float):
            self.memory.charge_s[scope] = float(used)

    async def _keep_periodic(self, scope: str) -> None:
        if self._learnings is None:
            return
        observed = {
            k: self.memory.periodic[f"{scope}{suffix}"].timestamp()
            for k, suffix in (("last", ""), ("before", "#before"))
            if f"{scope}{suffix}" in self.memory.periodic
        }
        await self._learnings.put(
            Learned(
                name=PERIODIC,
                scope=scope,
                kind="observed",
                value=observed,
                state="learning",
                why=mark(
                    "When the charge sensor was last observed at the periodic increase's stop."
                ),
                n=len(observed),
                since=min(observed.values()),
            )
        )

    def _remembered(self, scope: str) -> None:
        """What is stored of a tank, into the memory the rules read: the household may have
        started it over or pinned it since."""
        if self._learnings is None:
            return
        used = self._learnings.used(CHARGE, scope)
        if isinstance(used, int | float):
            self.memory.charge_s[scope] = float(used)
        else:
            self.memory.charge_s.pop(scope, None)
        periodic = self._learnings.used(PERIODIC, scope)
        for k, suffix in (("last", ""), ("before", "#before")):
            if isinstance(periodic, dict) and k in periodic:
                self.memory.periodic[f"{scope}{suffix}"] = datetime.fromtimestamp(periodic[k], UTC)
            else:
                self.memory.periodic.pop(f"{scope}{suffix}", None)


def _released(result: Result) -> bool:
    """Whether a block's release or restore was taken, or found already so (`RELEASED`)."""
    return result.outcome in RELEASED and not (
        result.outcome == "unverifiable" and result.detail == GONE
    )


def _took_effect(result: Result, asked: datetime) -> datetime:
    """When a release took effect: when the device accepted it, where its plugin said, and
    never before it was asked; else when it was asked."""
    return max(asked, result.accepted) if result.accepted is not None else asked


def _asked_top(intent: Intent) -> float | None:
    """The hot water an intent asks for, at the top of the tank."""
    for expectation in intent.expectations:
        for target in expectation.targets:
            if target.name == "tank_top_temp" and isinstance(target.value, int | float):
                return float(target.value)
    return None


def _same(a: Value | None, b: Value | None) -> bool:
    if isinstance(a, int | float) and isinstance(b, int | float):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


def _zone(found: tzinfo) -> ZoneInfo:
    return found if isinstance(found, ZoneInfo) else ZoneInfo("UTC")


def plan_body(optimized: Optimized, sit: Situation) -> dict[str, Any]:
    """The optimizer's plan, hour by hour, compact: stored for the plan ahead and to check its
    predictions against what came."""
    out: dict[str, Any] = {
        "ok": optimized.ok,
        "why": optimized.why,
        "notes": optimized.notes,
        "covered": sorted(optimized.covered),
    }
    problem, found = optimized.problem, optimized.plan
    if problem is None or found is None or not found.ok:
        return out
    slots = problem.slots
    hours = len(slots) // 4

    def hourly(values: list[float], digits: int = 2) -> list[float]:
        return [round(sum(values[4 * h : 4 * h + 4]) / 4, digits) for h in range(hours)]

    def ends(values: list[float]) -> list[float]:
        return [round(values[4 * h + 3], 2) for h in range(hours)]

    prices = [s.price for s in slots]
    out.update(
        {
            "t0": slots[0].t,
            "cost": round(found.cost, 3),
            "stages": found.stages,
            "widened": found.widened,
            "seconds": round(found.seconds, 3),
            "price": [
                None
                if any(p is None for p in prices[4 * h : 4 * h + 4])
                else round(sum(p or 0.0 for p in prices[4 * h : 4 * h + 4]) / 4, 4)
                for h in range(hours)
            ],
            "estimated": [any(s.estimated for s in slots[4 * h : 4 * h + 4]) for h in range(hours)],
            "outdoor": hourly([s.outdoor for s in slots], 1),
            "kw": hourly(found.kw),
            "systems": {
                scope: {
                    "offset": [round(v, 2) for v in sp.offset],
                    "room": [round(v, 2) for v in sp.room],
                    "heat": [round(v, 2) for v in sp.heat_kw],
                }
                for scope, sp in found.systems.items()
            },
            "tanks": {
                scope: {"level": ends(tp.level), "charge": hourly(tp.share)}
                for scope, tp in found.tanks.items()
            },
            "pools": {
                scope: {"temp": ends(pp.temp), "heat": hourly(pp.share)}
                for scope, pp in found.pools.items()
            },
        }
    )
    return out


def _rated_kw(rating: Any) -> dict[str, float] | None:
    """The compressor's electrical power by its maker's figures: heating at the lowest
    supply temperature documented, hot water at the highest."""
    points = [p for p in getattr(rating, "heating", ()) if p.elec_kw]
    if not points:
        return None
    low = min(points, key=lambda p: p.supply_c)
    high = max(points, key=lambda p: p.supply_c)
    return {"heating": float(low.elec_kw), "dhw": float(high.elec_kw)}
