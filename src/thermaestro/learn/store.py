"""Learned values in the database, with a copy in memory so decisions read them without
waiting on the disk. Starting a value over and pinning one are the household's, and
audited; learning itself isn't, as it changes values all the time."""

import json

from .. import clock
from ..core.audit import AuditLog
from ..store import Database, Transaction
from .model import Learned, Number, key, mark
from .validate import UNEVALUATED

STILL_VALIDATED = mark(
    "Validated when last evaluated, %(observed)s; too little data since to evaluate it again."
)
SET_ASIDE = mark(
    "An earlier version stored this validation for values it may not have tested: it is"
    " evaluated again."
)
"""Why a validation stored by an earlier version no longer holds: it used values added since
it was validated (database migration 31)."""


class NotLearned(KeyError):
    pass


def _validation_holds(now: Learned, before: Learned) -> bool:
    """A model validated before (and still so while frozen), now only not evaluated for too
    little to evaluate it by, and learned from the same inputs."""
    return (
        before.state in ("validated", "frozen")
        and now.kind == "model"
        and now.state == "learning"
        and now.why in UNEVALUATED
        and now.fingerprint == before.fingerprint
    )


class Learnings:
    def __init__(self, db: Database, audit: AuditLog) -> None:
        self._db = db
        self._audit = audit
        self._stored: dict[str, Learned] = {}

    async def load(self) -> None:
        def read(t: Transaction) -> dict[str, Learned]:
            rows = t.execute("SELECT key, body FROM learned")
            return {k: Learned.model_validate_json(body) for k, body in rows}

        self._stored = await self._db.run(read)
        for found in list(self._stored.values()):
            if found.why == STILL_VALIDATED and found.validated is None:
                # Stored by an earlier version, which used values added since (migration 31
                # does this on upgrade; a row written so afterward is set aside here).
                await self._write(
                    found.model_copy(update={"state": "learning", "why": SET_ASIDE, "args": {}})
                )

    def all(self) -> list[Learned]:
        return sorted(self._stored.values(), key=lambda x: (x.scope, x.name))

    def get(self, name: str, scope: str) -> Learned | None:
        return self._stored.get(key(name, scope))

    def used(self, name: str, scope: str) -> Number | None:
        found = self.get(name, scope)
        return None if found is None else found.used

    async def put(self, learned: Learned) -> Learned:
        """Store what a learner found. A pin stays: only the household sets or lifts it. A
        validation remains valid until a test with enough to evaluate by fails (`validate`)."""
        before = self._stored.get(learned.key)
        pinned = before.pinned if before is not None else None
        stored = learned.model_copy(update={"pinned": pinned, "updated": clock.time()})
        if before is not None and _validation_holds(stored, before):
            # What was validated stays in use; the newest value continues learning alongside
            # it (a model learned day by day, the tank's week, learns from it), and is used
            # once a test with enough to evaluate by validates it.
            observed = (
                before.args.get("observed") if before.why == STILL_VALIDATED else before.updated
            )
            stored = stored.model_copy(
                update={
                    "value": stored.value if stored.value is not None else before.value,
                    "validated": before.validated if before.validated is not None else before.value,
                    "state": "validated",
                    "why": STILL_VALIDATED,
                    "args": {"observed": observed if observed is not None else clock.time()},
                    "n": max(stored.n, before.n),
                    "since": before.since or stored.since,
                }
            )
        elif before is not None and stored.state == "frozen":
            # Frozen isn't evaluated: what was in use stays in use.
            stored = stored.model_copy(update={"validated": before.validated})
        else:
            stored = stored.model_copy(
                update={"validated": None}
            )  # evaluated now, or not validated
        await self._write(stored)
        return stored

    async def start_over(self, name_key: str, who: str) -> Learned:
        """Forget what was learned; the starting value remains in use until it is learned again. A
        pin stays."""
        before = self._find(name_key)
        stored = before.model_copy(
            update={
                "value": None,
                "validated": None,
                "state": "starting",
                "why": mark("Started over."),
                "args": {},
                "n": 0,
                "since": None,
                "updated": clock.time(),
            }
        )
        await self._write(stored)
        await self._audit.record(
            who, "learned.start_over", details={"learned": name_key, "was": _shown(before.value)}
        )
        return stored

    async def pin(self, name_key: str, value: float | None, who: str) -> Learned:
        """Use `value` instead of what was learned; None lifts the pin."""
        before = self._find(name_key)
        if value is not None and isinstance(before.value, dict):
            raise ValueError("this can't be pinned: it isn't one number")
        stored = before.model_copy(update={"pinned": value, "updated": clock.time()})
        await self._write(stored)
        await self._audit.record(
            who,
            "learned.pin",
            details={"learned": name_key, "pinned": value, "was": before.pinned},
        )
        return stored

    def _find(self, name_key: str) -> Learned:
        found = self._stored.get(name_key)
        if found is None:
            raise NotLearned(name_key)
        return found

    async def _write(self, learned: Learned) -> None:
        body = learned.model_dump_json()

        def write(t: Transaction) -> None:
            t.execute(
                "INSERT INTO learned (key, body, updated) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET body = excluded.body, updated = excluded.updated",
                (learned.key, body, learned.updated or clock.time()),
            )

        await self._db.run(write)
        self._stored[learned.key] = learned


def _shown(value: Number | None) -> str | None:
    return None if value is None else json.dumps(value)
