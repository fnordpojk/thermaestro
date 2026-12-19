"""The pump test tool's checks: one controlled setting each (the pool's two together),
tried on the pump.

Each says what it will write, takes control of the controlled setting through the executor,
watches what the pump does where there is something to see, restores the setting, and, where
a person must evaluate, asks. In a read-only run each goes as far as the executor's Shadow
goes.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ... import clock, durations
from ...cap.defaults import assume
from ...core.executor import same
from ...store import NibeGateway
from .. import profile
from ..transport import connect
from ..transport.base import Transport
from .bench import FINE, READY_S, Ask, Bench, Declined, Options, Report, RigError, Say

EFFECT_S = 900.0
"""How long the pump may take to answer a change: a charge starting, the auxiliary heater
stopping."""
HELD_S = 900.0
"""How long the block must keep a charge off, once the charge sensor is below the start,
to count."""

HOT_WATER = {
    "charge sensor": "dhw/temp.charge",
    "top": "dhw/temp.top",
    "start": "dhw/temp.start",
    "demand": "demand",
}
AUXILIARY = {
    "auxiliary": "auxiliary/power",
    "demand": "demand",
    "outdoor mean": "outdoor.temp.mean",
}
NEIGHBOR = {"eco": "normal", "normal": "eco", "lux": "normal", "smart": "eco"}
"""The mode `mode` tries by default: a lower one where there is one, so no charge starts."""


@dataclass(frozen=True)
class Check:
    about: str
    settings: Callable[[Options], tuple[str, ...]]
    """Below the unit."""
    points: Callable[[Options], tuple[str, ...]]
    """The values it watches, besides what its controlled settings read back and rest on."""
    run: Callable[[Bench, Options], Awaitable[None]]


def _charging(bench: Bench) -> bool:
    return bool(bench.value("demand") == "dhw")


async def _no_charge_running(bench: Bench, o: Options) -> bool:
    """Wait for a running charge to end, so a check starts from a quiet tank."""
    if not bench.write or not _charging(bench):
        return True
    bench.say("A hot-water charge is running: waiting for it to end.")
    took = await bench.watch(lambda: not _charging(bench), minutes=o.minutes, show=HOT_WATER)
    if took is None:
        span = durations.text(o.minutes * 60)
        bench.step(f"a charge was still running after {span}", "not observed")
        return False
    return True


def _register(path: str, bench: Bench) -> str:
    return ", ".join(t.removeprefix("x.nibe.") for t in bench.need(path).touches)


# --- offset ---------------------------------------------------------------------------------


async def offset(bench: Bench, o: Options) -> None:
    path = f"cs{o.system}/heating.offset"
    found = bench.register(path)
    if not isinstance(found, int | float):
        raise RigError(f"{path} can't be read now")
    target = found + 1 if found < 10 else found - 1
    await bench.consent(
        [
            f"the heating offset of climate system {o.system} ({_register(path, bench)}):"
            f" from {found:g} to {target:g}, then back to {found:g}"
        ],
        [path],
    )
    result = await bench.act(path, "set", {"value": target}, why="the pump test tool: a new offset")
    if result.outcome in FINE:
        await bench.restore([path])


# --- mode -----------------------------------------------------------------------------------


async def mode(bench: Bench, o: Options) -> None:
    path = "dhw/mode"
    found = bench.register(path)
    if isinstance(found, int | float):  # one the controlled setting doesn't offer: Smart Control
        found = {v: k for k, v in profile.MODES.items()}.get(int(found), found)
    target = o.mode or NEIGHBOR.get(str(found), "normal")
    if target == found:
        raise RigError(f"the hot-water mode is {found} already: name another with --mode")
    await bench.consent(
        [
            f"the hot-water mode ({_register(path, bench)}): from {found} to {target},"
            f" then back to {found}"
        ],
        [path],
    )
    result = await bench.act(path, "set", {"value": target}, why="the pump test tool: another mode")
    if result.outcome not in FINE:
        return
    if bench.write:
        start = bench.value("dhw/temp.start")
        shown = "-" if start is None else f"{start:g} °C"
        bench.step(f"the start temperature now: {shown}, {target}'s", "observed")
    await bench.restore([path])


# --- block ----------------------------------------------------------------------------------


async def block(bench: Bench, o: Options) -> None:
    path = "dhw/block"
    setting = bench.need(path)
    mode_now = bench.envelope(f"dhw/x.nibe.{profile.HOT_WATER_MODE}")
    raw = None if mode_now is None else mode_now.raw
    register = None if not isinstance(raw, int | float) else profile.MODE_STARTS.get(int(raw))
    if register is None:
        raise RigError(setting.implementation.how or "the hot-water mode can't be blocked")
    start = bench.value(f"dhw/x.nibe.{register}")
    if not isinstance(start, int | float):
        raise RigError(f"the start temperature ({register}) can't be read now")
    await bench.consent(
        [f"{setting.implementation.how}, then back to {start:g} °C"],
        [path],
    )
    if not await _no_charge_running(bench, o):
        return
    activated = await bench.act(
        path, "activate", why="the pump test tool: block the pump's charges"
    )
    if activated.outcome not in FINE:
        return
    if not bench.write:
        await bench.restore([path])
        return
    lowered = await bench.fresh(f"dhw/x.nibe.{register}")
    # As far as the route says: lower behind the gateway's fail-safe timeout.
    lowered_to = profile.block_start(bench.plugin is not None and bench.plugin._timeout())
    bench.step(
        f"the start temperature ({register}) reads {lowered_to:.1f} °C",
        "observed",
        f"it reads {lowered}",
        same(lowered, lowered_to),
    )

    def below() -> bool:
        charge = bench.value("dhw/temp.charge")
        return isinstance(charge, int | float) and charge < start

    span = durations.text(o.minutes * 60)
    bench.say(
        f"Watching for up to {span}: the charge sensor falling below {start:g} °C, where the"
        " pump would start a charge. Ctrl-C ends the check and restores everything."
    )
    held = False
    took = await bench.watch(lambda: below() or _charging(bench), minutes=o.minutes, show=HOT_WATER)
    if took is None:
        bench.step(
            f"the charge sensor stayed at or above {start:g} °C for {span}: nothing to block",
            "not observed",
        )
    elif _charging(bench):
        _started_anyway(bench)
    else:
        bench.say(
            f"The charge sensor is below {start:g} °C. Watching {durations.text(HELD_S)} more"
            " for a charge."
        )
        if await bench.watch(lambda: _charging(bench), minutes=HELD_S / 60, show=HOT_WATER):
            _started_anyway(bench)
        else:
            charge = bench.value("dhw/temp.charge")
            bench.step(
                f"blocked: the charge sensor at {charge} °C, below the start {start:g} °C,"
                f" for {durations.text(HELD_S)} with no charge",
                "observed",
                passed=True,
            )
            held = True
    await bench.restore([path])
    back = await bench.fresh(f"dhw/x.nibe.{register}")
    bench.step(
        f"the start temperature ({register}) is back at {start:g} °C",
        "observed",
        f"it reads {back}",
        same(back, start),
    )
    summary = "The block was released."
    if held:
        after = await bench.watch(lambda: _charging(bench), minutes=EFFECT_S / 60, show=HOT_WATER)
        if after is None:
            bench.step(
                f"no charge within {durations.text(EFFECT_S)} of the release", "not observed"
            )
        else:
            bench.step(f"a charge started {durations.text(after)} after the release", "observed")
        summary = "The pump didn't charge while the start was lowered" + (
            ", and charged once it was restored." if after is not None else "."
        )
    await bench.evaluate(summary)


def _started_anyway(bench: Bench) -> None:
    charge = bench.value("dhw/temp.charge")
    bench.step(
        f"a charge started while the block was active, the charge sensor at {charge} °C",
        "observed",
        "the periodic increase or the pump's own schedule may start one",
        False,
    )


# --- boost ----------------------------------------------------------------------------------


async def boost(bench: Bench, o: Options) -> None:
    path = "dhw/boost_once"
    await bench.consent(
        [f"{_register(path, bench)} = {profile.BOOST_ONCE}: one extra charge of hot water now"],
        [path],
    )
    if not await _no_charge_running(bench, o):
        return
    top = bench.value("dhw/temp.top")
    triggered = await bench.act(path, "start", why="the pump test tool: one extra charge")
    if triggered.outcome not in FINE or not bench.write:
        return
    took = await bench.watch(lambda: _charging(bench), minutes=EFFECT_S / 60, show=HOT_WATER)
    if took is None:
        bench.step(f"no charge within {durations.text(EFFECT_S)}", "not observed", passed=False)
        await bench.act(path, "cancel", why="the pump test tool: no charge came")
        await bench.evaluate("No charge started.")
        return
    bench.step(f"a charge started {durations.text(took)} after", "observed", passed=True)
    ended = await bench.watch(lambda: not _charging(bench), minutes=o.minutes, show=HOT_WATER)
    after = bench.value("dhw/temp.top")
    if ended is None:
        span = durations.text(o.minutes * 60)
        bench.step(f"the charge was still running after {span}", "observed")
        await bench.act(path, "cancel", why="the pump test tool: the check's time is up")
    else:
        bench.step(
            f"the charge ended after {durations.text(ended)}; the top went from {top} to"
            f" {after} °C",
            "observed",
            passed=True,
        )
    flag = await bench.fresh(f"dhw/x.nibe.{profile.BOOST}")
    bench.step(f"{profile.BOOST} reads {flag} afterward", "observed")
    await bench.evaluate(f"One extra charge: the top from {top} to {after} °C.")


# --- auxiliary -------------------------------------------------------------------------------


def _auxiliary_running(bench: Bench) -> bool:
    power = bench.value("auxiliary/power")
    return isinstance(power, int | float) and power > 0


async def auxiliary(bench: Bench, o: Options) -> None:
    path = f"auxiliary/{o.setting}"
    setting = bench.need(path)
    found = bench.register(path)
    limits = assume(setting).ranges.get("value")
    if not isinstance(found, int | float) or limits is None or limits.min is None:
        raise RigError(f"{path} can't be read now")
    target = limits.min
    what = {
        "stop_temp": "the auxiliary heater's stop temperature",
        "max_power": "the auxiliary heater's most power",
    }[o.setting]
    await bench.consent(
        [
            f"{what} ({_register(path, bench)}): from {found:g} to {target:g}, which keeps the"
            f" auxiliary heater off, then back to {found:g}"
        ],
        [path],
    )
    if bench.write and not _auxiliary_running(bench):
        span = durations.text(o.minutes * 60)
        bench.say(f"The auxiliary heater isn't running. Waiting up to {span} for it to start.")
        ran = await bench.watch(
            lambda: _auxiliary_running(bench), minutes=o.minutes, show=AUXILIARY
        )
        if ran is None:
            bench.step(f"the auxiliary heater didn't run in {span}: nothing to see", "not observed")
            return
    demand = bench.value("demand")
    result = await bench.act(
        path, "set", {"value": target}, why="the pump test tool: keep the auxiliary heater off"
    )
    if result.outcome not in FINE:
        return
    if not bench.write:
        await bench.restore([path])
        return
    took = await bench.watch(
        lambda: not _auxiliary_running(bench), minutes=EFFECT_S / 60, show=AUXILIARY
    )
    if took is None:
        bench.step(
            f"the auxiliary heater still ran after {durations.text(EFFECT_S)}",
            "observed",
            f"demand: {demand}",
            False,
        )
    else:
        bench.step(
            f"the auxiliary heater stopped {durations.text(took)} after",
            "observed",
            f"demand: {demand}",
            True,
        )
    await bench.restore([path])
    again = await bench.watch(
        lambda: _auxiliary_running(bench), minutes=EFFECT_S / 60, show=AUXILIARY
    )
    if again is None:
        bench.step(
            f"the auxiliary heater didn't run again within {durations.text(EFFECT_S)}",
            "not observed",
        )
    else:
        bench.step(
            f"the auxiliary heater ran again {durations.text(again)} after the restore", "observed"
        )
    await bench.evaluate(
        f"The auxiliary heater with {what} at {target:g}, then at {found:g} again."
    )


# --- pool -----------------------------------------------------------------------------------


async def pool(bench: Bench, o: Options) -> None:
    node = f"pool{o.pool}"
    start_path, stop_path = (f"{node}/{n}" for n in ("start_temp", "stop_temp"))
    start, stop = bench.register(start_path), bench.register(stop_path)
    if not isinstance(start, int | float) or not isinstance(stop, int | float):
        raise RigError(f"{node}'s start and stop can't be read now")
    new_start = start - 1 if start - 1 >= 5 else start + 1
    new_stop = stop + 1 if stop + 1 <= 80 else stop - 1
    if not new_start < stop or not start < new_stop:
        raise RigError(f"{node}'s start ({start:g}) and stop ({stop:g}) are too close to try")
    await bench.consent(
        [
            f"{node}'s start temperature ({_register(start_path, bench)}): from {start:g} to"
            f" {new_start:g}, then back",
            f"{node}'s stop temperature ({_register(stop_path, bench)}): from {stop:g} to"
            f" {new_stop:g}, then back",
        ],
        [start_path, stop_path],
    )
    for path, value in ((start_path, new_start), (stop_path, new_stop)):
        result = await bench.act(
            path, "set", {"value": value}, why="the pump test tool: a new pool setting"
        )
        if result.outcome not in FINE:
            return
        await bench.restore([path])
    await bench.evaluate(f"{node}'s start and stop, each changed and restored.")


# --- periodic -------------------------------------------------------------------------------


LEAD_S = 1800.0
"""How long before the periodic increase is due the block is activated."""
PERIODIC_WAIT_S = 3600.0
"""How long after it is due the check waits for the periodic increase, and after the
release, for one that was blocked."""
PERIODIC_MARGIN = 1.0
"""How close below its stop the charge sensor must come for the periodic increase to count."""


def due_at(text: str, now: datetime) -> datetime:
    """When the periodic increase is due, by the real clock in the time zone of `now`:
    `YYYY-MM-DD HH:MM`, or `HH:MM` for the next time the clock shows it. Menu 2.9.1 shows
    it by the pump's built-in clock, which may be wrong."""
    try:
        if " " in text.strip():
            found = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
            return found.replace(tzinfo=now.tzinfo)
        clock_time = datetime.strptime(text.strip(), "%H:%M").time()
    except ValueError:
        raise RigError(f"--due {text!r}: give it as HH:MM or YYYY-MM-DD HH:MM") from None
    at = datetime.combine(now.date(), clock_time, now.tzinfo)
    return at if at > now else at + timedelta(days=1)


async def periodic(bench: Bench, o: Options) -> None:
    """Whether the pump runs its periodic increase while the block is activated."""
    if o.due is None:
        raise RigError("--due is needed: when the periodic increase is due, by the real clock")
    if not bench.value(f"dhw/x.nibe.{profile.PERIODIC_ON}"):
        raise RigError("the periodic increase is off on this pump (menu 2.9.1)")
    stop = bench.value(f"dhw/x.nibe.{profile.PERIODIC_STOP}")
    if not isinstance(stop, int | float):
        raise RigError(f"the periodic increase's stop ({profile.PERIODIC_STOP}) can't be read now")
    mode_stop = bench.value("dhw/temp.stop")
    if isinstance(mode_stop, int | float) and mode_stop >= stop - PERIODIC_MARGIN:
        raise RigError(
            f"the hot-water mode's own stop ({mode_stop:g} °C) reaches the periodic increase's"
            f" ({stop:g} °C): an ordinary charge couldn't be told from it. Choose a lower mode"
        )
    path = "dhw/block"
    setting = bench.need(path)
    now = clock.now().astimezone()
    due = due_at(o.due, now)
    activate_at = due - timedelta(seconds=LEAD_S)
    until = due + timedelta(seconds=PERIODIC_WAIT_S)
    if until <= now:
        raise RigError(
            f"the periodic increase was due at {due:%Y-%m-%d %H:%M %Z}: give the next one"
        )
    start = max(activate_at, now)
    await bench.consent(
        [
            f"{setting.implementation.how} at {start:%Y-%m-%d %H:%M %Z}, until the periodic"
            f" increase due at {due:%H:%M} is observed or {until:%H:%M} has passed, then restored"
        ],
        [path],
    )
    if activate_at > now:
        wait = (activate_at - now).total_seconds()
        bench.say(f"Waiting {durations.text(wait)}, until {activate_at:%H:%M %Z}. Ctrl-C ends it.")
        await bench.watch(lambda: clock.now() >= activate_at, minutes=wait / 60 + 1, show=HOT_WATER)
    if not await _no_charge_running(bench, o):
        return
    activated = await bench.act(
        path, "activate", why="the pump test tool: the periodic increase under a block"
    )
    if activated.outcome not in FINE:
        return
    if not bench.write:
        await bench.restore([path])
        return

    left = (until - clock.now()).total_seconds()
    threshold = stop - PERIODIC_MARGIN
    bench.say(
        f"Watching until {until:%H:%M} for a charge that takes the charge sensor to"
        f" {threshold:g} °C, the periodic increase's stop less {PERIODIC_MARGIN:g}."
    )
    # One watcher for both phases: a charge begun under the block is still known as such
    # when it finishes after the release.
    increase = _Increase(bench, threshold)
    took = await bench.watch(increase, minutes=max(0.0, left) / 60, show=HOT_WATER)
    if took is not None:
        charge = bench.value("dhw/temp.charge")
        bench.step(
            f"the periodic increase ran while the block was active: the charge sensor at"
            f" {charge} °C",
            "observed",
            passed=True,
        )
    elif increase.under:
        bench.step(
            f"a charge began while the block was active, but hadn't taken the charge sensor to"
            f" {threshold:g} °C by {until:%H:%M}",
            "not finished",
        )
    else:
        bench.step(
            f"no periodic increase while the block was active, up to"
            f" {PERIODIC_WAIT_S / 60:g} minutes after it was due",
            "not observed",
        )
    await bench.restore([path])
    summary = "The periodic increase ran while the block was active."
    if took is None:
        increase.released()
        after = await bench.watch(increase, minutes=PERIODIC_WAIT_S / 60, show=HOT_WATER)
        if after is None:
            bench.step(
                f"nor within {durations.text(PERIODIC_WAIT_S)} of the release", "not observed"
            )
            summary = (
                "A charge began while the block was active, but no periodic increase was"
                " observed to finish, during the block or after."
                if increase.under
                else "No periodic increase was observed, during the block or after."
            )
        elif increase.began_active:
            bench.step(
                f"the charge that began while the block was active reached {threshold:g} °C"
                f" {durations.text(after)} after the release",
                "observed",
            )
            summary = (
                "The periodic increase began while the block was active and finished after the"
                " release: the block didn't keep it from starting."
            )
        elif increase.under:
            bench.step(
                f"a charge begun after the release reached {threshold:g} °C"
                f" {durations.text(after)} after it",
                "observed",
            )
            summary = (
                "A charge began while the block was active without finishing the periodic"
                " increase; one begun after the release did. Whether the block blocked the"
                " increase can't be told from this run."
            )
        else:
            bench.step(f"it ran {durations.text(after)} after the release", "observed")
            summary = (
                "The block kept the periodic increase from running; it ran once the block was"
                " released."
            )
    await bench.evaluate(summary)


class _Increase:
    """Whether a periodic increase has run since this began watching: a charge that
    started since then, and took the charge sensor to `threshold`. A tank that was already
    that warm, with no charge since, shows none. Watching the block activated, then released:
    whether a charge was observed while it was activated, and whether the latest began then."""

    def __init__(self, bench: Bench, threshold: float) -> None:
        self.bench = bench
        self.threshold = threshold
        self.charged = False
        self.active = True
        self.under = False
        """A charge was observed while the block was activated."""
        self.began_active = False
        """The charge running, or the last one, began while the block was activated."""
        self._was = False

    def released(self) -> None:
        self.active = False

    def __call__(self) -> bool:
        charging = _charging(self.bench)
        if charging:
            if not self._was:
                self.began_active = self.active
            self.charged = True
            self.under = self.under or self.active
        self._was = charging
        charge = self.bench.value("dhw/temp.charge")
        return self.charged and isinstance(charge, int | float) and charge >= self.threshold


CHECKS: dict[str, Check] = {
    "offset": Check(
        "the heating offset: +1 (or -1 at the top), read back, restored",
        lambda o: (f"cs{o.system}/heating.offset",),
        lambda o: (),
        offset,
    ),
    "mode": Check(
        "the hot-water mode: another mode, read back, restored",
        lambda o: ("dhw/mode",),
        lambda o: ("dhw/temp.start",),
        mode,
    ),
    "block": Check(
        "the hot-water block: activated until the pump would have charged, then released",
        lambda o: ("dhw/block",),
        lambda o: (
            *HOT_WATER.values(),
            f"dhw/x.nibe.{profile.HOT_WATER_MODE}",
            *(f"dhw/x.nibe.{r}" for r in profile.MODE_STARTS.values()),
        ),
        block,
    ),
    "boost": Check(
        "one extra charge of hot water, watched until it ends",
        lambda o: ("dhw/boost_once",),
        lambda o: tuple(HOT_WATER.values()),
        boost,
    ),
    "auxiliary": Check(
        "the auxiliary heater's stop temperature (or --setting max_power) set to keep it off"
        " while it runs, then restored",
        lambda o: (f"auxiliary/{o.setting}",),
        lambda o: tuple(AUXILIARY.values()),
        auxiliary,
    ),
    "pool": Check(
        "a pool's start and stop, each changed and restored",
        lambda o: tuple(f"pool{o.pool}/{n}" for n in ("start_temp", "stop_temp")),
        lambda o: (f"pool{o.pool}/temp",),
        pool,
    ),
    "periodic": Check(
        "whether the periodic increase runs while the block is active: the block activated"
        " before it is due (--due), until it is observed or an hour after, then released",
        lambda o: ("dhw/block",),
        lambda o: (
            *HOT_WATER.values(),
            f"dhw/x.nibe.{profile.HOT_WATER_MODE}",
            *(f"dhw/x.nibe.{r}" for r in profile.MODE_STARTS.values()),
            f"dhw/x.nibe.{profile.PERIODIC_STOP}",
            f"dhw/x.nibe.{profile.PERIODIC_ON}",
            "dhw/temp.stop",
            *(f"dhw/x.nibe.{r}" for r in profile.MODE_STOPS.values()),
        ),
        periodic,
    ),
}


async def run(
    name: str,
    gateway: NibeGateway,
    *,
    state: Path,
    write: bool,
    options: Options,
    say: Say,
    ask: Ask,
    psk: bytes | None = None,
    connect_fn: Callable[..., Awaitable[Transport]] = connect,
    transport_config: dict[str, Any] | None = None,
    identify_timeout_s: float = 40.0,
    ready_s: float = READY_S,
    plugin_options: Mapping[str, Any] | None = None,
    interrupt: asyncio.Event | None = None,
) -> Report:
    """Run a check, or `restore`, and report what happened. `interrupt` ends a check early;
    what it changed is restored either way."""
    bench = Bench(
        gateway,
        state=state,
        write=write,
        say=say,
        ask=ask,
        psk=psk,
        connect_fn=connect_fn,
        transport_config=transport_config,
        identify_timeout_s=identify_timeout_s,
        ready_s=ready_s,
        plugin_options=plugin_options,
    )
    check = CHECKS.get(name)
    settings = check.settings(options) if check is not None else ()
    try:
        left = await bench.open()
        pump = bench.pump()
        say(f"Identified the pump: {pump['model']}, firmware {pump['firmware']}.")
        if check is None:
            await _restore(bench, left)
        else:
            if left:
                raise RigError(
                    f"an earlier run left {', '.join(left)} changed: restore it first with"
                    " `thermaestro rig restore --write`"
                )
            for path in settings:
                bench.need(path)
            await bench.ready(settings, check.points(options))
            await _until_interrupted(bench, check.run(bench, options), interrupt)
    except Declined:
        bench.step("go ahead", "declined: nothing was written")
    finally:
        await bench.close()
    return bench.report(name, options, settings)


async def _until_interrupted(
    bench: Bench, work: Awaitable[None], interrupt: asyncio.Event | None
) -> None:
    task = asyncio.ensure_future(work)
    waiting = asyncio.ensure_future(interrupt.wait()) if interrupt is not None else None
    try:
        await asyncio.wait(
            {task} | ({waiting} if waiting else set()), return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        if waiting is not None:
            waiting.cancel()
    if task.done():
        task.result()
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    bench.step("stopped", "stopped by the person", "what was changed is restored")


async def _restore(bench: Bench, left: list[str]) -> None:
    """Restore what an earlier run left changed: with `write`; else say what that is."""
    if not left:
        bench.step("anything left changed by an earlier run", "nothing")
        return
    if not bench.write:
        for ref in left:
            bench.step(f"would restore {ref}", "shadowed", "run with --write to restore it")
        return
    await bench.start_executor()
    results = await bench.executor.restore(
        "an earlier run of the pump test tool left it changed", left, walk=False
    )
    for ref in left:
        result = results.get(ref)
        if result is not None:
            bench.restore_step(ref, result)
