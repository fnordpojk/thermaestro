"""Intents managed: asked for, checked, stored, ended, confirmed, and moved along with time.

Rights decide who may ask for what (the kind, and for `priority_order`, which part of it);
they don't decide what wins. Every change is in the audit log.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, Protocol

from pydantic import JsonValue

from .. import clock
from ..auth.permissions import allows
from ..core.events import mark
from ..core.failures import failures
from ..store import Database, Home, Location, Transaction
from .calendar import Calendar
from .entry import Capabilities, Said, Verdict, check
from .model import OPEN, Intent, Preset, State
from .resolve import InForce, Resolver
from .seed import SEED, Found, seed

log = logging.getLogger(__name__)
ANSWERING = mark("Saying what the plan does for a request")


class Audit(Protocol):
    async def record(
        self,
        who: str,
        what: str,
        *,
        outcome: str = "ok",
        why: str | None = None,
        source: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None: ...


class Forbidden(Exception):
    def __init__(self, right: str) -> None:
        super().__init__(f"needs the right {right}")
        self.right = right


class NotFound(Exception):
    pass


TEMPORARY_RIGHTS = {
    "warmer": "intent.temporary.create",
    "bath": "intent.temporary.create",
    "boost_now": "intent.temporary.create",
    "fireplace": "intent.temporary.create",
    "away": "intent.temporary.create.away",
    "guests": "intent.temporary.create.guests",
    "control_paused": "intent.pause.create",
}


def rights_for(intent: Intent, previous: Intent | None = None) -> set[str]:
    """What it takes to ask for an intent, or to change `previous` into it."""
    if intent.kind in TEMPORARY_RIGHTS:
        return {TEMPORARY_RIGHTS[intent.kind]}
    if intent.kind == "priority_order":
        needed = set()
        before = previous.parameters if previous is not None else {}
        if before.get("order") != intent.parameters.get("order"):
            needed.add("intent.order.write")
        if before.get("price") != intent.parameters.get("price"):
            needed.add("intent.price.write")
        return needed or {"intent.price.write"}
    return {"intent.standing.write"}


Answer = Callable[[Intent], Awaitable[list[Said]]]
"""More of the answer to an intent just stored: what the plan says of it."""
Final = Callable[[Intent, State], Awaitable[tuple[str, dict[str, JsonValue]] | None]]
"""An intent's final report as it ends, as it will be: a message marked for translation and
its values; None for none."""


class Intents:
    def __init__(
        self,
        db: Database,
        audit: Audit,
        *,
        capabilities: Callable[[], Capabilities] = Capabilities,
    ) -> None:
        self._db = db
        self._audit = audit
        self._capabilities = capabilities
        self.final: Final | None = None
        """Gives an intent's final report as it ends: what came of it."""
        self.answer: Answer | None = None
        """Gives more of the answer to an intent just stored: what the plan says of it."""

    # --- reading ---------------------------------------------------------------------------

    async def all(self, *, open_only: bool = True) -> list[Intent]:
        def read(t: Transaction) -> list[Intent]:
            sql = "SELECT body FROM intents"
            if open_only:
                sql += " WHERE ended IS NULL"
            return [
                Intent.model_validate_json(body) for (body,) in t.execute(sql + " ORDER BY created")
            ]

        return await self._db.run(read)

    async def get(self, id: str) -> Intent:
        def read(t: Transaction) -> Intent | None:
            row = t.execute("SELECT body FROM intents WHERE id = ?", (id,)).fetchone()
            return None if row is None else Intent.model_validate_json(row[0])

        found = await self._db.run(read)
        if found is None:
            raise NotFound(id)
        return found

    async def presets(self) -> dict[str, Preset]:
        def read(t: Transaction) -> dict[str, Preset]:
            rows = t.execute("SELECT body FROM presets ORDER BY id")
            return {
                preset.id: preset for preset in (Preset.model_validate_json(b) for (b,) in rows)
            }

        return await self._db.run(read)

    async def calendar(self) -> Calendar:
        location = await self._db.get(Location)
        home = await self._db.get(Home) or Home()
        zone = location.timezone if location is not None else "UTC"
        return Calendar(zone, home.holidays, home.holidays_as)

    async def resolver(self) -> Resolver:
        return Resolver(
            await self.all(),
            await self.presets(),
            await self.calendar(),
            dict(self._capabilities().rooms),
        )

    async def in_force(
        self, at: datetime | None = None, *, heating: bool = True, outdoor: float | None = None
    ) -> InForce:
        return (await self.resolver()).in_force(at or clock.now(), heating=heating, outdoor=outdoor)

    # --- asking ----------------------------------------------------------------------------

    async def create(
        self, intent: Intent, *, granted: frozenset[str], now: datetime | None = None
    ) -> Verdict:
        """Check an intent and store it if it passes. `granted`: the asker's rights; the
        asker is the intent's principal."""
        for right in rights_for(intent):
            _require(granted, right)
        now = now or clock.now()
        others = await self.all()
        verdict = check(
            intent, others, await self.presets(), self._capabilities(), await self.calendar(), now
        )
        if verdict.accepted:
            await self._db.run(lambda t: _store(t, verdict.intent, now))
            verdict = await self._answered(verdict)
        await self._audit.record(
            intent.principal,
            "intent.create",
            outcome="ok" if verdict.accepted else "failed",
            why=None if verdict.accepted else verdict.intent.why,
            details={
                "id": intent.id,
                "kind": intent.kind,
                "scope": intent.scope,
                "messages": list(verdict.messages),
            },
        )
        return verdict

    async def edit(
        self,
        id: str,
        intent: Intent,
        *,
        who: str,
        granted: frozenset[str],
        now: datetime | None = None,
    ) -> Verdict:
        """Change an open intent in place: the same id, asker and time asked, with new
        contents, checked as asking for them would be. Whoever may end it may change it,
        with the rights its new contents need; once changed, it is the household's own."""
        previous = await self.get(id)
        if not previous.open:
            raise ValueError("it has ended: ask for it again")
        if intent.kind != previous.kind:
            raise ValueError(f"a {previous.kind.replace('_', ' ')} stays one")
        if not allows(granted, "intent.any.end") and previous.principal != who:
            raise Forbidden("intent.any.end")
        for right in rights_for(intent, previous):
            _require(granted, right)
        changed = intent.model_copy(
            update={"id": previous.id, "principal": previous.principal, "created": previous.created}
        )
        now = now or clock.now()
        others = [i for i in await self.all() if i.id != id]
        verdict = check(
            changed, others, await self.presets(), self._capabilities(), await self.calendar(), now
        )
        if verdict.accepted:
            await self._db.run(lambda t: _store(t, verdict.intent, now))
            verdict = await self._answered(verdict)
        await self._audit.record(
            who,
            "intent.edit",
            outcome="ok" if verdict.accepted else "failed",
            why=None if verdict.accepted else verdict.intent.why,
            details={
                "id": id,
                "kind": previous.kind,
                "before": previous.model_dump(mode="json"),
                "after": verdict.intent.model_dump(mode="json"),
                "messages": list(verdict.messages),
            },
        )
        return verdict

    async def _answered(self, verdict: Verdict) -> Verdict:
        """The verdict with what the plan says of the intent, where something can say it; a
        failing answer leaves the verdict as it was, the intent stored."""
        if self.answer is None:
            return verdict
        try:
            more = await self.answer(verdict.intent)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed(
                "intents.answer", ANSWERING, e, where=verdict.intent.id, logger=log, moment=True
            )
            return verdict
        return replace(verdict, said=(*verdict.said, *more))

    async def end(
        self, id: str, *, who: str, granted: frozenset[str], why: str | None = None
    ) -> Intent:
        """End an intent early: one's own with the right to ask for it, anyone's with
        `intent.any.end`."""
        intent = await self.get(id)
        if not allows(granted, "intent.any.end"):
            if intent.principal != who:
                raise Forbidden("intent.any.end")
            for right in rights_for(intent):
                _require(granted, right)
        return await self._change(intent, "finished", why or f"ended by {who}", who)

    async def confirm(self, id: str, *, who: str, granted: frozenset[str]) -> Intent:
        """A seeded or learned intent becomes the household's own."""
        _require(granted, "intent.standing.write")
        intent = await self.get(id)
        tier = "standing" if intent.tier == "default" else intent.tier
        confirmed = intent.model_copy(update={"confirmed": True, "tier": tier})
        now = clock.now()
        await self._db.run(lambda t: _store(t, confirmed, now))
        await self._audit.record(who, "intent.confirm", details={"id": id, "kind": intent.kind})
        return confirmed

    async def report(
        self,
        id: str,
        state: State,
        why: str | None = None,
        *,
        message: str | None = None,
        args: dict[str, JsonValue] | None = None,
    ) -> Intent:
        """What the planner finds: at risk, yielding, met, missed; `why` from `message`
        and its `args` where it was made from one."""
        found = await self.get(id)
        return await self._change(found, state, why, "planner", message=message, args=args)

    async def put_preset(self, preset: Preset, *, who: str, granted: frozenset[str]) -> None:
        _require(granted, "intent.presets.write")
        await self._db.run(
            lambda t: t.execute(
                "INSERT INTO presets (id, body) VALUES (?, ?)"
                " ON CONFLICT (id) DO UPDATE SET body = excluded.body",
                (preset.id, preset.model_dump_json()),
            )
        )
        await self._audit.record(who, "intent.preset", details=preset.model_dump(mode="json"))

    async def delete_preset(self, id: str, *, who: str, granted: frozenset[str]) -> None:
        _require(granted, "intent.presets.write")
        using = [i.id for i in await self.all() if _names(i, id)]
        if using:
            raise ValueError(f"preset {id!r} is used by {', '.join(using)}")
        await self._db.run(lambda t: t.execute("DELETE FROM presets WHERE id = ?", (id,)))
        await self._audit.record(who, "intent.preset.delete", details={"id": id})

    async def seed(self, found: Found, now: datetime | None = None) -> list[Intent]:
        """Seed defaults from how the house runs now, where nothing of the kind is there;
        they apply until confirmed or replaced."""
        now = now or clock.now()
        known = await self.presets()
        new_presets, drafts = seed(found, await self.all(), now)
        new_presets = [preset for preset in new_presets if preset.id not in known]
        active = [d.model_copy(update={"state": "active"}) for d in drafts]

        def write(t: Transaction) -> None:
            for preset in new_presets:
                t.execute(
                    "INSERT OR IGNORE INTO presets (id, body) VALUES (?, ?)",
                    (preset.id, preset.model_dump_json()),
                )
            for intent in active:
                _store(t, intent, now)

        await self._db.run(write)
        if active or new_presets:
            await self._audit.record(
                SEED,
                "intent.seed",
                details={
                    "presets": [preset.model_dump(mode="json") for preset in new_presets],
                    "intents": [{"id": i.id, "kind": i.kind, "scope": i.scope} for i in active],
                },
            )
        return active

    # --- with time -------------------------------------------------------------------------

    async def advance(self, now: datetime | None = None) -> list[Intent]:
        """Move intents along: scheduled ones start, ended ones finish. A deadline that
        ends unmet is missed. Each one that ends gets its final report, where `final` gives
        one. Returns the ones that changed."""
        now = now or clock.now()
        resolver = await self.resolver()
        changed = []
        for intent in resolver.intents:
            end = resolver.end(intent)
            start = intent.validity.starts or intent.created
            if end is not None and end <= now:
                state: State = "missed" if intent.validity.ends == "when_met" else "finished"
                why = "not met by its latest" if state == "missed" else None
                message, args = None, None
                report = await self.final(intent, state) if self.final is not None else None
                if report is not None:
                    message, args = report
                    why = message % args if args else message
                changed.append(
                    await self._change(intent, state, why, "core", now, message=message, args=args)
                )
            elif intent.state == "scheduled" and start <= now:
                changed.append(await self._change(intent, "active", None, "core", now))
        return changed

    async def _change(
        self,
        intent: Intent,
        state: State,
        why: str | None,
        who: str,
        now: datetime | None = None,
        *,
        message: str | None = None,
        args: dict[str, JsonValue] | None = None,
    ) -> Intent:
        now = now or clock.now()
        update = {"state": state, "why": why, "why_message": message, "why_args": args or {}}
        changed = intent.model_copy(update=update)
        await self._db.run(lambda t: _store(t, changed, now))
        await self._audit.record(
            who,
            "intent.state",
            why=why,
            details={"id": intent.id, "kind": intent.kind, "from": intent.state, "to": state},
        )
        return changed


def _require(granted: frozenset[str], right: str) -> None:
    if not allows(granted, right):
        raise Forbidden(right)


def _names(intent: Intent, preset: str) -> bool:
    if any(t.preset == preset for e in intent.expectations for t in e.targets):
        return True
    chosen = intent.parameters.get("presets")
    in_chosen = isinstance(chosen, dict) and preset in chosen.values()
    return in_chosen or intent.parameters.get("hot_water") == preset


def _store(t: Transaction, intent: Intent, now: datetime) -> None:
    ended = None if intent.state in OPEN else now.timestamp()
    t.execute(
        "INSERT INTO intents (id, body, state, created, ended) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (id) DO UPDATE SET body = excluded.body, state = excluded.state,"
        " ended = excluded.ended",
        (intent.id, intent.model_dump_json(), intent.state, intent.created.timestamp(), ended),
    )
