"""Control: what the household wants (intents and presets, and setup's answers about the
house), what Thermaestro may change (each controlled setting Off, Shadow or Active), and
what the planner decided and why. The operations behind the pages and the API.

Asking for an intent needs the right its kind needs; ending someone else's needs
`intent.any.end`. Switching a controlled setting, confirming its competing features off,
keeping a change made elsewhere, or choosing which planner drives needs `settings.control`,
with the password entered again.
"""

import json
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from .. import clock
from ..auth import AccountError, Forbidden
from ..auth.permissions import PERMISSIONS
from ..cap.defaults import assume
from ..core.events import mark
from ..intents import Forbidden as IntentForbidden
from ..intents import Intent, Preset
from ..intents import NotFound as IntentNotFound
from ..intents.requests import Request, build, request_of
from ..store import Control, Home, Rated, steering_rooms
from . import i18n

if TYPE_CHECKING:
    from ..core.audit import AuditLog
    from ..core.executor import Executor
    from ..core.host import PluginHost
    from ..core.sensors import SensorHub
    from ..core.values import Values
    from ..intents import Intents
    from ..planner import Planner
    from ..store import Database
    from .operations import Caller

MODES = ("off", "shadow", "control")
PLANNERS = ("rules", "optimizer")
LEADS = (1, 3, 6)
"""Hours ahead the optimizer's predictions of the rooms are checked at."""
SHADOW_DAYS = 30
"""How far back Shadow's decisions are shown alongside the pump."""
NOT_DESCRIBED = mark("Its plugin isn't describing this setting now: it can only be switched Off.")
STARTED_S = 15 * 60
"""How long a charge Shadow would have started is drawn: the wait for its effect."""


class ControlOperations:
    """Mixed into the services, whose parts it uses."""

    if TYPE_CHECKING:
        db: Database
        audit: AuditLog
        host: PluginHost | None
        intents: Intents | None
        executor: Executor | None
        planner: Planner | None
        sensors: SensorHub | None
        values: Values
        zone: tzinfo

        def _require(self, caller: Caller, permission: str, *, step_up: bool = False) -> None: ...

        def node_label(
            self, caller: Caller, instance: str, node: str, *, built_in: bool = False
        ) -> str: ...

    # --- intents ---------------------------------------------------------------------------

    def _intents(self) -> "Intents":
        if self.intents is None:
            raise AccountError("intents aren't running here")
        return self.intents

    @staticmethod
    def _granted(caller: "Caller") -> frozenset[str]:
        return frozenset(p for p in PERMISSIONS if caller.principal.allows(p))

    @staticmethod
    def _asker(caller: "Caller") -> str:
        """Who an intent is from: the user, whether asking in a session or with a token."""
        return f"user:{caller.principal.user.name}"

    async def intent_list(self, caller: "Caller", *, ended: bool = False) -> list[Intent]:
        caller.principal.require("plan.read")
        return await self._intents().all(open_only=not ended)

    async def ask(self, caller: "Caller", body: dict[str, Any]) -> dict[str, Any]:
        """Ask for an intent in household terms. The answer says whether it was accepted,
        and what it means: when it ends, what it sets aside, what the house can't do."""
        from .operations import _validated

        request = _validated(Request, body, "the request")
        try:
            intent = build(request, principal=self._asker(caller), now=clock.now())
        except ValueError as e:
            raise AccountError(str(e)) from None
        try:
            verdict = await self._intents().create(intent, granted=self._granted(caller))
        except IntentForbidden as e:
            raise Forbidden(e.right) from None
        return {
            "accepted": verdict.accepted,
            "intent": verdict.intent.model_dump(mode="json"),
            "messages": list(verdict.messages),
            "said": [list(s) for s in verdict.said],
        }

    async def edit_intent(self, caller: "Caller", id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Change an intent in place, with the whole request as for asking: answered as
        asking is. Its kind stays; built at its own time, what follows from when it was
        asked (a fireplace's six hours) stays too."""
        from .operations import NotFound, _validated

        intents = self._intents()
        try:
            previous = await intents.get(id)
        except IntentNotFound:
            raise NotFound(f"no intent {id}") from None
        request = _validated(Request, {**body, "kind": previous.kind}, "the request")
        try:
            intent = build(request, principal=previous.principal, now=previous.created)
            verdict = await intents.edit(
                id, intent, who=self._asker(caller), granted=self._granted(caller)
            )
        except ValueError as e:
            raise AccountError(str(e)) from None
        except IntentForbidden as e:
            raise Forbidden(e.right) from None
        return {
            "accepted": verdict.accepted,
            "intent": verdict.intent.model_dump(mode="json"),
            "messages": list(verdict.messages),
            "said": [list(s) for s in verdict.said],
        }

    async def understand(self, caller: "Caller", text: str) -> dict[str, Any]:
        """What the household typed, read as a temporary request, with what it still
        needs. Nothing is asked: the request is shown to be checked first."""
        from ..intents.understand import understand

        scopes = self.intent_scopes(caller)
        found = understand(
            text[:500],
            now=clock.now().astimezone(self.zone),
            systems=scopes["systems"],
            tanks=scopes["tanks"],
            presets=await self.preset_list(caller),
        )
        return {"kind": found.kind, "request": found.request, "missing": list(found.missing)}

    async def end_intent(self, caller: "Caller", id: str) -> Intent:
        from .operations import NotFound

        try:
            return await self._intents().end(
                id, who=self._asker(caller), granted=self._granted(caller)
            )
        except IntentForbidden as e:
            raise Forbidden(e.right) from None
        except IntentNotFound:
            raise NotFound(f"no intent {id}") from None

    async def confirm_intent(self, caller: "Caller", id: str) -> Intent:
        from .operations import NotFound

        try:
            return await self._intents().confirm(
                id, who=self._asker(caller), granted=self._granted(caller)
            )
        except IntentForbidden as e:
            raise Forbidden(e.right) from None
        except IntentNotFound:
            raise NotFound(f"no intent {id}") from None

    async def in_force(self, caller: "Caller", at: datetime | None = None) -> dict[str, Any]:
        """What applies now: each bound with its edges' ranks and the intents behind it,
        what is paused and why, whether control is paused, and whether to shift by price."""
        caller.principal.require("plan.read")
        found = await self._intents().in_force(at)
        return {
            "at": found.at.isoformat(),
            "bounds": [
                {
                    "target": b.target,
                    "scope": b.scope,
                    "low": b.low,
                    "high": b.high,
                    "value": b.value,
                    "low_rank": b.low_rank,
                    "high_rank": b.high_rank,
                    "by": list(b.by),
                    "offset": b.offset,
                }
                for _, b in sorted(found.bounds.items())
            ],
            "paused": found.paused,
            "control_paused_until": (
                found.control_paused_until.isoformat() if found.control_paused_until else None
            ),
            "order": list(found.order),
            "price": found.price,
        }

    async def intent_views(self, caller: "Caller") -> list[dict[str, Any]]:
        """The open intents for a page: temporary ones first, each with its end, whether
        it ends when met, and why it is paused if it is."""
        caller.principal.require("plan.read")
        resolver = await self._intents().resolver()
        force = resolver.in_force(clock.now())
        out = []
        for intent in sorted(
            resolver.intents,
            key=lambda i: (i.tier not in ("temporary", "control_paused"), i.created),
        ):
            end = resolver.end(intent)
            out.append(
                {
                    "intent": intent,
                    "end": end.isoformat() if end else None,
                    "when_met": intent.validity.ends == "when_met",
                    "paused": force.paused.get(intent.id),
                    "request": self._editable(intent),
                }
            )
        return out

    def _editable(self, intent: Intent) -> dict[str, Any] | None:
        """What a form to change an intent starts from, its moments in the house's time;
        None where it can't be put as a request."""
        try:
            found = request_of(intent).model_dump(mode="json", exclude_none=True)
        except (AssertionError, IndexError, ValueError):
            return None
        for name in ("until", "by"):
            if name in found:
                local = datetime.fromisoformat(found[name]).astimezone(self.zone)
                found[name] = local.replace(tzinfo=None).isoformat(timespec="minutes")
        return found

    def intent_scopes(self, caller: "Caller") -> dict[str, list[tuple[str, str]]]:
        """What an intent can name, with each one's name: climate systems, hot-water tanks,
        pools, and rooms."""
        caller.principal.require("plan.read")
        kinds = {"climate_system": "systems", "dhw_tank": "tanks", "pool": "pools"}
        out: dict[str, list[tuple[str, str]]] = {"systems": [], "tanks": [], "pools": []}
        for instance_id, instance in sorted((self.host.instances if self.host else {}).items()):
            for node in instance.described.nodes if instance.described else ():
                if node.kind in kinds:
                    ref = f"{instance_id}:{node.path}"
                    label = self.node_label(caller, instance_id, node.path)
                    out[kinds[node.kind]].append((ref, label))
        rooms = self.sensors.rooms if self.sensors is not None else {}
        out["rooms"] = sorted(
            ((f"room:{id}", r.name) for id, r in rooms.items()), key=lambda x: x[1]
        )
        return out

    async def preset_list(self, caller: "Caller") -> dict[str, Preset]:
        caller.principal.require("plan.read")
        return await self._intents().presets()

    async def put_preset(self, caller: "Caller", id: str, body: dict[str, Any]) -> Preset:
        from .operations import _validated

        preset = _validated(Preset, {**body, "id": id}, "the preset")
        try:
            await self._intents().put_preset(
                preset, who=self._asker(caller), granted=self._granted(caller)
            )
        except IntentForbidden as e:
            raise Forbidden(e.right) from None
        return preset

    async def delete_preset(self, caller: "Caller", id: str) -> None:
        try:
            await self._intents().delete_preset(
                id, who=self._asker(caller), granted=self._granted(caller)
            )
        except IntentForbidden as e:
            raise Forbidden(e.right) from None
        except ValueError as e:
            raise AccountError(str(e)) from None

    # --- setup's answers about the house ---------------------------------------------------

    async def home_config(self, caller: "Caller") -> Home:
        caller.principal.require("config.read")
        return await self.db.get(Home) or Home()

    async def set_home(self, caller: "Caller", body: dict[str, Any]) -> Home:
        """Setup's answers: each climate system's emitter, the house, the water, the
        public holidays, and what to do past a missed deadline."""
        self._require(caller, "config.write")
        from .operations import _validated

        home = _validated(Home, body, "the house")
        await self.db.put(home)
        await self.audit.record(
            caller.principal.name,
            "setting.change",
            source=caller.source,
            details={"kind": "home", **home.model_dump(mode="json")},
        )
        return home

    async def rated_config(self, caller: "Caller") -> Rated:
        caller.principal.require("config.read")
        return await self.db.get(Rated) or Rated()

    async def set_rated(self, caller: "Caller", body: dict[str, Any]) -> Rated:
        """What the household read in its devices' documentation: each tank's volume and
        each compressor's COP, where their plugin doesn't give them."""
        self._require(caller, "config.write")
        from .operations import _validated

        rated = _validated(Rated, body, "the documented figures")
        await self.db.put(rated)
        await self.audit.record(
            caller.principal.name,
            "setting.change",
            source=caller.source,
            details={"kind": "rated", **rated.model_dump(mode="json")},
        )
        return rated

    def rated_parts(self, caller: "Caller") -> list[dict[str, Any]]:
        """Each hot-water tank and compressor, with what its plugin documents about it."""
        caller.principal.require("config.read")
        out = []
        for instance_id, instance in sorted((self.host.instances if self.host else {}).items()):
            described = instance.described
            for node in described.nodes if described else ():
                if node.kind in ("dhw_tank", "compressor"):
                    out.append(
                        {
                            "ref": f"{instance_id}:{node.path}",
                            "kind": node.kind,
                            "label": self.node_label(caller, instance_id, node.path),
                            "rating": node.rating,
                        }
                    )
        return out

    # --- controlled settings ---------------------------------------------------------------

    async def settings(self, caller: "Caller") -> list[dict[str, Any]]:
        """Every controlled setting the plugins offer, with its mode, what it was found at,
        what Thermaestro last set, any change made elsewhere, its competing features and
        whether each is confirmed off, whether a fail-safe timeout in its route restores it,
        how it stands on the device and what that was last read to have, and the day's writes
        against the budget. Then each one no plugin describes now that isn't Off, or that
        Thermaestro has changed: it can still be switched Off."""
        caller.principal.require("config.read")
        control = await self.db.get(Control) or Control()
        executor = self.executor
        out = []
        budgets: dict[str, tuple[int, int]] = {}
        for instance_id, instance in sorted((self.host.instances if self.host else {}).items()):
            if instance.described is None:
                continue
            # Units whose route restores settings by itself should the core go offline.
            covered = {
                n.path
                for n in instance.described.nodes
                if n.transport is not None and n.transport.failsafe == "supported"
            }
            for setting in instance.described.settings:
                ref = f"{instance_id}:{setting.path}"
                claim = executor.claims.get(ref) if executor is not None else None
                if executor is not None and instance_id not in budgets:
                    budgets[instance_id] = await executor.budget(instance_id)
                used, soft = budgets.get(instance_id, (0, control.soft_budget))
                confirmed = set(control.confirmed_off.get(ref, ()))
                limits = assume(setting).ranges.get("value")
                param = setting.params.get("value")
                names = param.enum.value if param is not None and param.enum.trusted else None
                out.append(
                    {
                        "setting": ref,
                        "described": True,
                        "kind": setting.kind,
                        "mode": control.settings.get(ref, "off"),
                        "unavailable": setting.unavailable,
                        "shadow_only": setting.shadow_only,
                        "works": assume(setting).works,
                        "range": None
                        if limits is None
                        else {"min": limits.min, "max": limits.max, "step": limits.step},
                        "choices": list(names) if names else None,
                        "competing": [
                            {"name": f.name, "confirmed_off": f.name in confirmed}
                            for f in setting.competing_features
                        ],
                        "claimed": claim is not None,
                        "baseline": claim.baseline if claim else None,
                        "last": claim.last if claim else None,
                        "active": claim.active if claim else False,
                        "drift": claim.drift if claim else None,
                        "change": executor.change(ref) if executor else None,
                        "standing": executor.standing(ref) if executor is not None else "as_found",
                        "reads": executor.reads(ref) if executor is not None else None,
                        "failsafe": setting.kind in ("setting", "block")
                        and setting.path.split("/")[0] in covered,
                        "writes_today": used,
                        "budget": soft,
                    }
                )
        for ref in sorted(self._kept(control) - {row["setting"] for row in out}):
            claim = executor.claims.get(ref) if executor is not None else None
            instance_id = ref.split(":", 1)[0]
            if executor is not None and instance_id not in budgets:
                budgets[instance_id] = await executor.budget(instance_id)
            used, soft = budgets.get(instance_id, (0, control.soft_budget))
            out.append(
                {
                    "setting": ref,
                    "described": False,
                    "kind": None,
                    "mode": control.settings.get(ref, "off"),
                    "unavailable": None,
                    "shadow_only": None,
                    "works": True,
                    "range": None,
                    "choices": None,
                    "competing": [],
                    "claimed": claim is not None,
                    "baseline": claim.baseline if claim else None,
                    "last": claim.last if claim else None,
                    "active": claim.active if claim else False,
                    "drift": claim.drift if claim else None,
                    "change": executor.change(ref) if executor else None,
                    "standing": executor.standing(ref) if executor is not None else "as_found",
                    "reads": None,
                    "failsafe": False,
                    "writes_today": used,
                    "budget": soft,
                }
            )
        return out

    def _kept(self, control: Control) -> set[str]:
        """The controlled settings Thermaestro is to decide on or still has to restore, by what
        is stored, whether or not a plugin describes them."""
        claims = self.executor.claims if self.executor is not None else {}
        return {ref for ref, mode in control.settings.items() if mode != "off"} | {
            ref for ref, claim in claims.items() if claim.changed
        }

    def _setting(self, ref: str) -> None:
        from .operations import NotFound

        if self.executor is None or self.executor.setting(ref) is None:
            raise NotFound(f"no controlled setting {ref}")

    def _executor(self) -> "Executor":
        if self.executor is None:
            raise AccountError("changing settings isn't running here")
        return self.executor

    async def set_setting_mode(self, caller: "Caller", ref: str, mode: str) -> None:
        """Set a controlled setting Off, Shadow or Active. Leaving Active restores it to its
        original value. One no plugin describes now, its plugin down or removed, can still be
        switched Off, and is restored once its device is back."""
        self._require(caller, "settings.control", step_up=True)
        if mode not in MODES:
            raise AccountError(f"a controlled setting is {', '.join(MODES)}")
        setting = self._executor().setting(ref)
        if setting is None:
            if ref not in self._kept(await self.db.get(Control) or Control()):
                self._setting(ref)
            if mode != "off":
                raise AccountError(NOT_DESCRIBED)
        if mode == "control" and setting is not None and setting.shadow_only:
            raise AccountError(f"this setting can be in Shadow only: {setting.shadow_only}")
        await self._executor().set_mode(ref, mode, who=caller.principal.name)  # type: ignore[arg-type]

    async def confirm_setting_off(self, caller: "Caller", ref: str, features: list[str]) -> None:
        """The household says these competing features of a controlled setting are switched off."""
        self._require(caller, "settings.control", step_up=True)
        self._setting(ref)
        setting = self._executor().setting(ref)
        known = {f.name for f in setting.competing_features} if setting else set()
        unknown = sorted(set(features) - known)
        if unknown:
            raise AccountError(f"{ref} has no competing feature {', '.join(unknown)}")
        await self._executor().confirm_off(ref, features, who=caller.principal.name)

    async def accept_drift(self, caller: "Caller", ref: str, change: str) -> None:
        """Keep a change made elsewhere, `change` as `settings` gave it: the controlled setting
        is released for good, and Thermaestro takes control of it again from how it is now."""
        self._require(caller, "settings.control", step_up=True)
        self._setting(ref)
        refusal = await self._executor().accept_drift(ref, change, who=caller.principal.name)
        if refusal is not None:
            raise AccountError(refusal)

    async def set_baseline(self, caller: "Caller", ref: str, value: Any) -> None:
        """The restore value of a controlled setting of the `setting` kind, chosen by a person:
        a number, or one of the controlled setting's names for its values."""
        self._require(caller, "settings.control", step_up=True)
        self._setting(ref)
        if isinstance(value, str):
            value = form_number(value)
        refusal = await self._executor().set_baseline(ref, value, who=caller.principal.name)
        if refusal is not None:
            raise AccountError(refusal)

    async def write_device(
        self, caller: "Caller", instance: str, point: str, value: float, why: str | None = None
    ) -> dict[str, Any]:
        """A person's change of one of a device's built-in settings, outside the controlled
        settings: sent, read back and recorded. `{outcome, detail}`."""
        self._require(caller, "device.write", step_up=True)
        result = await self._executor().write(
            instance, point, value, who=caller.principal.name, why=why
        )
        return {"outcome": result.outcome, "detail": result.detail}

    # --- which planner drives --------------------------------------------------------------

    def _optimizer_state(self) -> dict[str, Any]:
        """What the optimizer made of the last slot: whether it planned, what it covers,
        what it left to the rules and why. Running, it has every key, also before its first
        slot (just after a start): `ok` is then None and the rest empty."""
        planner = self.planner
        found = planner.optimized if planner is not None else None
        if planner is None or planner.optimizer is None:
            return {"running": False}
        sit = planner.situation
        left_out = list(sit.price_left_out) if sit is not None else []
        if found is None:
            return {
                "running": True,
                "price_left_out": left_out,
                "ok": None,
                "why": None,
                "covered": [],
                "notes": [],
                "stages": {},
                "widened": [],
                "cost": None,
                "seconds": None,
            }
        plan = found.plan
        return {
            "running": True,
            "price_left_out": left_out,
            "ok": found.ok,
            "why": found.why,
            "covered": sorted(found.covered),
            "notes": found.notes,
            "stages": plan.stages if plan is not None and plan.ok else {},
            "widened": plan.widened if plan is not None else [],
            "cost": plan.cost if plan is not None and plan.ok else None,
            "seconds": plan.seconds if plan is not None else None,
        }

    async def planner_choice(self, caller: "Caller") -> dict[str, Any]:
        """Which planner drives, and how the optimizer is doing."""
        caller.principal.require("config.read")
        control = await self.db.get(Control) or Control()
        return {"planner": control.planner, "optimizer": self._optimizer_state()}

    async def set_planner(self, caller: "Caller", planner: str) -> None:
        """Let the rules or the optimizer drive. The optimizer drives only the intents whose
        models have been validated; the rules the rest. Changed on Control as stored then,
        so a change made to it meanwhile (a setting switched Off) stays."""
        self._require(caller, "settings.control", step_up=True)
        if planner not in PLANNERS:
            raise AccountError(f"a planner is {' or '.join(PLANNERS)}")
        stored, _ = await self.db.update(
            Control, lambda c: c.model_copy(update={"planner": planner}), Control()
        )
        if stored.planner == planner:
            return
        await self.audit.record(
            caller.principal.name,
            "planner.choose",
            details={"from": stored.planner, "to": planner},
        )

    async def plan_ahead(self, caller: "Caller") -> dict[str, Any]:
        """The optimizer's last plan, hour by hour over the next two days: the price (and
        whether it is estimated), the outdoor temperature, each climate system's offset,
        rooms and heat, each tank's level and charging, each pool's, and the pump's kW."""
        caller.principal.require("plan.read")

        def read(t: Any) -> tuple[Any, ...] | None:
            row: tuple[Any, ...] | None = t.execute(
                "SELECT t, driving, body FROM plans ORDER BY t DESC LIMIT 1"
            ).fetchone()
            return row

        row = await self.db.run(read)
        if row is None:
            return {"at": None}
        t, driving, body = row
        return {
            "at": datetime.fromtimestamp(t, UTC).isoformat(),
            "driving": bool(driving),
            **json.loads(body),
        }

    async def plan_alongside(self, caller: "Caller", days: int = 7) -> dict[str, Any]:
        """The two planners side by side: what each asked in the last slot planned, how many
        changes each asked in the last `days` (at most 30), and how the optimizer's
        predictions of the rooms came out, one, three and six hours ahead."""
        from ..core import Key
        from ..core.sensors import SITE

        caller.principal.require("plan.read")
        days = max(1, min(days, SHADOW_DAYS))
        since = clock.time() - days * 86_400

        def read(t: Any) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[Any]]:
            last = t.execute("SELECT MAX(t) FROM planned").fetchone()[0]
            latest = (
                list(
                    t.execute(
                        "SELECT planner, driving, setting, op, params, rank, why, said FROM planned"
                        " LEFT JOIN planned_said ON planned_said.planned = planned.id"
                        " WHERE t = ? ORDER BY planner, rank",
                        (last,),
                    )
                )
                if last is not None
                else []
            )
            counts = list(
                t.execute(
                    "SELECT planner, op, COUNT(*) FROM planned WHERE t >= ? GROUP BY planner, op",
                    (since,),
                )
            )
            plans = list(t.execute("SELECT t, body FROM plans WHERE t >= ? ORDER BY t", (since,)))
            return latest, counts, plans

        latest, counts, plans = await self.db.run(read)
        asked: dict[str, dict[str, Any]] = {}
        for planner, driving, setting, op, params, rank, why, said in latest:
            asked.setdefault(setting, {})[planner] = {
                "op": op,
                "params": json.loads(params),
                "rank": rank,
                "why": why,
                "why_text": i18n.reason(json.loads(said or "[]"), why),
                "driving": bool(driving),
            }
        tally: dict[str, int] = {}
        for planner, op, n in counts:
            if op != "restore":
                tally[planner] = tally.get(planner, 0) + n
        # How the rooms came out against what each plan predicted for them.
        # The rooms the plan predicts: those that steer, as the house was learned on.
        rooms_of = steering_rooms(self.sensors.rooms) if self.sensors is not None else {}
        measured: dict[str, dict[float, float]] = {}
        misses: dict[str, dict[int, list[float]]] = {}
        for _, body in plans:
            found = json.loads(body)
            t0 = found.get("t0")
            for system, planned in (found.get("systems") or {}).items():
                if system not in measured:
                    measured[system] = await self._hourly_rooms(
                        [Key(SITE, f"room.{r}/temperature") for r in rooms_of.get(system, [])],
                        since,
                    )
                for lead in LEADS:
                    if t0 is None or lead > len(planned["room"]):
                        continue
                    hour = t0 + 3600 * (lead - 1)
                    came = measured[system].get(hour // 3600 * 3600)
                    if came is not None:
                        miss = abs(planned["room"][lead - 1] - came)
                        misses.setdefault(system, {}).setdefault(lead, []).append(miss)
        return {
            "days": days,
            "asked": asked,
            "changes": tally,
            "came_out": {
                system: {
                    str(lead): {"miss": round(sum(m) / len(m), 2), "n": len(m)}
                    for lead, m in sorted(by_lead.items())
                }
                for system, by_lead in misses.items()
            },
        }

    async def _hourly_rooms(self, keys: list[Any], since: float) -> dict[float, float]:
        """The rooms' mean temperature in each whole hour since `since`."""
        sums: dict[float, list[float]] = {}
        for key in keys:
            per: dict[float, list[float]] = {}
            for s in await self.values.history(key, since, clock.time()):
                if s.quality == "good" and isinstance(s.value, int | float):
                    per.setdefault(s.t // 3600 * 3600, []).append(float(s.value))
            for hour, values in per.items():
                sums.setdefault(hour, []).append(sum(values) / len(values))
        return {hour: sum(v) / len(v) for hour, v in sums.items()}

    # --- the plan --------------------------------------------------------------------------

    async def recent_acts(self, caller: "Caller", hours: float = 24.0) -> list[dict[str, Any]]:
        """Every change asked in the last `hours`, newest first: made, shadowed or refused,
        with who asked, why, and what became of it."""
        caller.principal.require("plan.read")
        since = clock.time() - hours * 3600

        def read(t: Any) -> list[tuple[Any, ...]]:
            return list(
                t.execute(
                    "SELECT t, setting, op, params, who, why, mode, outcome, detail, said FROM acts"
                    " LEFT JOIN act_said ON act_said.act = acts.id"
                    " WHERE t >= ? ORDER BY t DESC LIMIT 500",
                    (since,),
                )
            )

        rows = await self.db.run(read)
        return [
            {
                "t": datetime.fromtimestamp(t, UTC).isoformat(),
                "setting": setting,
                "op": op,
                "params": json.loads(params),
                "who": who,
                "why": why,
                "why_text": i18n.reason(json.loads(said or "[]"), why),
                "mode": mode,
                "outcome": outcome,
                "detail": detail,
            }
            for t, setting, op, params, who, why, mode, outcome, detail, said in rows
        ]

    # --- Shadow alongside the pump ---------------------------------------------------------

    def _shadow_span(self, days: int, day: str | None) -> tuple[float, float]:
        """The last `days` (at most SHADOW_DAYS), or one day (`YYYY-MM-DD`, the house's)."""
        if day:
            try:
                first = datetime.fromisoformat(day).replace(tzinfo=self.zone)
            except ValueError:
                raise AccountError(f"{day!r} is not a day") from None
            first = first.replace(hour=0, minute=0, second=0, microsecond=0)
            return first.timestamp(), (first + timedelta(days=1)).timestamp()
        end = clock.time()
        return end - max(1, min(days, SHADOW_DAYS)) * 86400, end

    async def shadow_log(
        self, caller: "Caller", *, days: int = 7, setting: str | None = None, day: str | None = None
    ) -> list[dict[str, Any]]:
        """What Shadow would have done, newest first, each with what the device showed
        then (`found`: point → value and unit): over the last `days`, at most 30, or one
        day; for one controlled setting or all."""
        caller.principal.require("plan.read")
        start, end = self._shadow_span(days, day)

        def read(t: Any) -> list[tuple[Any, ...]]:
            sql = (
                "SELECT t, setting, op, params, why, found, said FROM acts"
                " LEFT JOIN act_found ON act_found.act = acts.id"
                " LEFT JOIN act_said ON act_said.act = acts.id"
                " WHERE mode = 'shadow' AND outcome = 'shadowed' AND t >= ? AND t < ?"
            )
            args: tuple[Any, ...] = (start, end)
            if setting:
                sql, args = sql + " AND setting = ?", (*args, setting)
            return list(t.execute(sql + " ORDER BY t DESC LIMIT 5000", args))

        return [
            {
                "t": datetime.fromtimestamp(t, UTC).isoformat(),
                "setting": ref,
                "op": op,
                "params": json.loads(params),
                "why": why,
                "why_text": i18n.reason(json.loads(said or "[]"), why),
                "found": json.loads(found) if found else {},
            }
            for t, ref, op, params, why, found, said in await self.db.run(read)
        ]

    async def shadow_series(self, caller: "Caller", setting: str, days: int = 7) -> dict[str, Any]:
        """For a chart: what the device showed at the point the controlled setting is
        checked by, and what Shadow would have had, over the last `days` (at most 30).
        Shadow's are steps: a setting's value; a block's `activated` or `released`; a one-shot
        setting's `started`, drawn for the wait for its effect."""
        from ..core import Key
        from .operations import NotFound

        caller.principal.require("plan.read")
        caller.principal.require("points.read")
        found = self._executor().setting(setting)
        if found is None or found.verify.point is None:
            raise NotFound(f"nothing to compare {setting} with")
        instance, _ = setting.split(":", 1)
        point = found.verify.point
        start, end = self._shadow_span(days, None)

        def read(t: Any) -> list[tuple[Any, ...]]:
            before = t.execute(
                "SELECT t, op, params FROM acts WHERE setting = ? AND mode = 'shadow'"
                " AND outcome = 'shadowed' AND t < ? ORDER BY t DESC LIMIT 1",
                (setting, start),
            ).fetchall()
            during = t.execute(
                "SELECT t, op, params FROM acts WHERE setting = ? AND mode = 'shadow'"
                " AND outcome = 'shadowed' AND t >= ? AND t < ? ORDER BY t",
                (setting, start, end),
            ).fetchall()
            return [*before, *during]

        shadow: list[dict[str, Any]] = []
        for t, op, params in await self.db.run(read):
            at = max(t, start)
            if op == "start":
                shadow += [{"t": at, "value": "started"}, {"t": at + STARTED_S, "value": None}]
            elif op in ("activate", "release"):
                shadow.append({"t": at, "value": "activated" if op == "activate" else "released"})
            else:
                shadow.append({"t": at, "value": json.loads(params).get("value")})
        samples = await self.values.history(Key(instance, point), start, end)
        latest = self.values.latest.get(Key(instance, point))
        return {
            "setting": setting,
            "point": point,
            "unit": latest.unit if latest is not None else None,
            "start": start,
            "end": end,
            "pump": [
                {"t": s.t, "value": s.value, "text": s.text, "quality": s.quality} for s in samples
            ],
            "shadow": [s for s in shadow if s["t"] < end],
        }

    async def shadow_settings(self, caller: "Caller", days: int = SHADOW_DAYS) -> list[str]:
        """The controlled settings in Shadow now, or with Shadow's decisions in the last
        `days`."""
        caller.principal.require("plan.read")
        control = await self.db.get(Control) or Control()
        since = clock.time() - days * 86400

        def read(t: Any) -> list[str]:
            rows = t.execute(
                "SELECT DISTINCT setting FROM acts WHERE mode = 'shadow' AND t >= ?", (since,)
            )
            return [row[0] for row in rows]

        recorded = await self.db.run(read)
        now = [ref for ref, mode in control.settings.items() if mode == "shadow"]
        return sorted(set(recorded) | set(now))

    def _driving(self) -> str:
        """Which planner drove the last round: the optimizer, where chosen and it planned."""
        planner = self.planner
        last = planner.plan if planner is not None else None
        if last is not None and any(a.decision.planner == "optimizer" for a in last.asked):
            return "optimizer"
        found = planner.optimized if planner is not None else None
        chosen = planner.chosen if planner is not None else "rules"
        return "optimizer" if chosen == "optimizer" and found is not None and found.ok else "rules"

    def plan(self, caller: "Caller") -> dict[str, Any]:
        """The planner's last round: each decision with its reason and what became of it;
        in Shadow, what it would have done; the hot-water deadlines ahead with the window
        chosen for each charge; and the house's power against its limit."""
        from ..planner.rules import CHARGE_S, cheapest_start, power_limit

        caller.principal.require("plan.read")
        planner = self.planner
        last = planner.plan if planner is not None else None
        sit = planner.situation if planner is not None else None
        ahead = []
        if sit is not None:
            for d in sit.deadlines:
                if d.t <= sit.now:
                    continue
                charge = sit.memory.charge_s.get(d.scope, CHARGE_S)
                start = cheapest_start(sit.prices, sit.now, d.t, charge)
                ahead.append(
                    {
                        "t": d.t.isoformat(),
                        "scope": d.scope,
                        "at_least": d.at_least,
                        "strength": d.strength,
                        "charge_from": start.isoformat() if start else None,
                    }
                )
        limit = power_limit(sit) if sit is not None else None
        grid = sit.grid_limit if sit is not None else None
        return {
            "planner": self._driving(),
            "optimizer": self._optimizer_state(),
            "ahead": ahead,
            "house_kw": sit.house_kw if sit is not None else None,
            "limit_kw": limit,
            "limit_why": grid.why if grid is not None and limit == grid.kw else None,
            "order": list(sit.force.order) if sit is not None else [],
            "at": last.t.isoformat() if last else None,
            "decisions": [
                {
                    "setting": a.decision.setting,
                    "op": a.decision.op,
                    "params": a.decision.params,
                    "rank": a.decision.rank,
                    "reason": a.decision.reason,
                    "reason_text": i18n.reason(a.decision.said, a.decision.reason),
                    "outcome": a.outcome,
                    "detail": a.detail,
                    "planner": a.decision.planner,
                }
                for a in (last.asked if last else [])
            ],
            "notices": [
                {
                    "t": n.t.isoformat(),
                    "setting": n.setting,
                    "text": n.text,
                    "op": n.op,
                    "params": n.params,
                    "why_text": i18n.reason(n.said, n.text),
                }
                for n in reversed(planner.notices if planner else [])
            ],
        }


def form_number(text: str) -> float | str:
    """A number typed in a form, with a comma or a point; else the text, for a name."""
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        return text.strip()
