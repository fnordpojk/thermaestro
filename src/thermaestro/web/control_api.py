"""The API for control: intents and presets, setup's answers about the house, the
controlled settings and their modes, and the plan."""

import csv
import dataclasses
import io
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from .app import action, caller, services
from .operations import Caller

router = APIRouter(prefix="/api/v1")

Logged = Annotated[Caller, Depends(caller)]


class Mode(BaseModel):
    mode: str


class Features(BaseModel):
    features: list[str]


# --- intents ------------------------------------------------------------------------------


@router.get("/intents")
@action("intents.read")
async def intents(request: Request, who: Logged, ended: bool = False) -> list[dict[str, Any]]:
    """The open intents; with `ended`, the finished ones too."""
    found = await services(request).intent_list(who, ended=ended)
    return [i.model_dump(mode="json") for i in found]


@router.post("/intents", status_code=201)
@action("intent.ask")
async def ask(body: dict[str, Any], request: Request, who: Logged) -> dict[str, Any]:
    """Ask for something in household terms, such as `{"kind": "warmer", "scope":
    "pump:hp1/cs1", "offset": 1}` or `{"kind": "bath", "scope": "pump:hp1/dhw",
    "at_least": 50, "by": "2026-10-10T19:30:00+02:00"}`. The answer says whether it was
    accepted, with the intent as stored and what it means."""
    return await services(request).ask(who, body)


class Said(BaseModel):
    text: str


@router.post("/intents/understand")
@action("intent.understand")
async def understand(body: Said, request: Request, who: Logged) -> dict[str, Any]:
    """Read what was typed ("a bath at 19:30", "borta till söndag", "Gäste bis morgen") as a
    temporary request, in English, Swedish or German. Nothing is asked: the answer is
    `{kind, request, missing}`, the request to check and send to `POST /intents` once
    `missing` (`until`, `by`, `presets`) is filled in. `kind` is null when it wasn't
    understood."""
    return await services(request).understand(who, body.text)


@router.put("/intents/{id}")
@action("intent.edit")
async def edit(id: str, body: dict[str, Any], request: Request, who: Logged) -> dict[str, Any]:
    """Change an open intent in place, with the whole request as for asking (its `kind`
    may be left out; it can't change). Answered as asking is."""
    return await services(request).edit_intent(who, id, body)


@router.delete("/intents/{id}")
@action("intent.end")
async def end(id: str, request: Request, who: Logged) -> dict[str, Any]:
    return (await services(request).end_intent(who, id)).model_dump(mode="json")


@router.post("/intents/{id}/confirm")
@action("intent.confirm")
async def confirm(id: str, request: Request, who: Logged) -> dict[str, Any]:
    """A seeded intent becomes the household's own."""
    return (await services(request).confirm_intent(who, id)).model_dump(mode="json")


@router.get("/intents/in-force")
@action("intents_in_force.read")
async def in_force(request: Request, who: Logged) -> dict[str, Any]:
    return await services(request).in_force(who)


@router.get("/presets")
@action("presets.read")
async def presets(request: Request, who: Logged) -> list[dict[str, Any]]:
    found = await services(request).preset_list(who)
    return [preset.model_dump(mode="json") for preset in found.values()]


@router.put("/presets/{id}")
@action("preset.write")
async def put_preset(
    id: str, body: dict[str, Any], request: Request, who: Logged
) -> dict[str, Any]:
    """`{"name": "Day", "scope": "pump:hp1/cs1", "low": 20.5, "high": 22}`, or a tank's
    `{"name": "Normal", "scope": "pump:hp1/dhw", "top": 50}`."""
    return (await services(request).put_preset(who, id, body)).model_dump(mode="json")


@router.delete("/presets/{id}")
@action("preset.delete")
async def delete_preset(id: str, request: Request, who: Logged) -> dict[str, str]:
    await services(request).delete_preset(who, id)
    return {"status": "ok"}


# --- setup's answers about the house ------------------------------------------------------


@router.get("/home")
@action("home.read")
async def home(request: Request, who: Logged) -> dict[str, Any]:
    return (await services(request).home_config(who)).model_dump(mode="json")


@router.put("/home")
@action("home.write")
async def set_home(body: dict[str, Any], request: Request, who: Logged) -> dict[str, Any]:
    """`{"emitters": {"pump:hp1/cs1": "slab"}, "house": "average", "water": "well",
    "holidays": "SE", "holidays_as": 6, "past_deadline": "keep_heating"}`."""
    return (await services(request).set_home(who, body)).model_dump(mode="json")


@router.get("/rated")
@action("rated.read")
async def rated(request: Request, who: Logged) -> dict[str, Any]:
    return (await services(request).rated_config(who)).model_dump(mode="json")


@router.put("/rated")
@action("rated.write")
async def set_rated(body: dict[str, Any], request: Request, who: Logged) -> dict[str, Any]:
    """`{"liters": {"pump:hp1/dhw": 178}, "cop": {"pump:hp1/compressor.ep14": {"cop": 4.47,
    "source_c": 0, "supply_c": 35}}}`: what the household read in its devices'
    documentation, where their plugin doesn't give it."""
    return (await services(request).set_rated(who, body)).model_dump(mode="json")


# --- controlled settings ------------------------------------------------------------------


@router.get("/settings")
@action("settings.read")
async def settings(request: Request, who: Logged) -> list[dict[str, Any]]:
    return await services(request).settings(who)


@router.put("/settings/{ref:path}/mode")
@action("setting.mode")
async def set_mode(ref: str, body: Mode, request: Request, who: Logged) -> dict[str, str]:
    """`{"mode": "shadow"}`: `off`, `shadow` or `control`. Leaving `control` restores the
    setting to its original value."""
    await services(request).set_setting_mode(who, ref, body.mode)
    return {"status": "ok"}


@router.put("/settings/{ref:path}/confirmed-off")
@action("setting.confirm_off")
async def confirm_off(ref: str, body: Features, request: Request, who: Logged) -> dict[str, str]:
    """`{"features": ["Smart Price Adaption"]}`: these competing features are switched off."""
    await services(request).confirm_setting_off(who, ref, body.features)
    return {"status": "ok"}


class Baseline(BaseModel):
    value: float | str


@router.put("/settings/{ref:path}/baseline")
@action("setting.baseline")
async def set_baseline(ref: str, body: Baseline, request: Request, who: Logged) -> dict[str, str]:
    """`{"value": 0}`: what a setting is restored to, instead of what it was found at."""
    await services(request).set_baseline(who, ref, body.value)
    return {"status": "ok"}


class DeviceWrite(BaseModel):
    point: str
    value: float
    why: str | None = None


@router.post("/devices/{instance}/write")
@action("device.write")
async def write_device(
    instance: str, body: DeviceWrite, request: Request, who: Logged
) -> dict[str, Any]:
    """`{"point": "hp1/x.nibe.47134", "value": 30}`: one of the device's built-in settings,
    changed by a person, read back and recorded → `{outcome, detail}`."""
    return await services(request).write_device(who, instance, body.point, body.value, body.why)


class Kept(BaseModel):
    change: str
    """The change to keep, as `GET /settings` gave its `change`."""


@router.post("/settings/{ref:path}/accept-drift")
@action("setting.accept_drift")
async def accept_drift(ref: str, body: Kept, request: Request, who: Logged) -> dict[str, str]:
    """Keep the change made elsewhere, that one only, as the device still has it."""
    await services(request).accept_drift(who, ref, body.change)
    return {"status": "ok"}


# --- which planner drives -----------------------------------------------------------------


class Chosen(BaseModel):
    planner: str


@router.get("/control/planner")
@action("planner.read")
async def planner_choice(request: Request, who: Logged) -> dict[str, Any]:
    """Which planner drives (`rules` or `optimizer`), and how the optimizer is doing: whether
    it planned the last slot, the controlled settings it covers, what it left to the rules
    and why."""
    return await services(request).planner_choice(who)


@router.put("/control/planner")
@action("planner.choose")
async def set_planner(body: Chosen, request: Request, who: Logged) -> dict[str, str]:
    """`{"planner": "optimizer"}`: which planner drives. The optimizer drives only the intents
    whose models have been validated; the rules the rest."""
    await services(request).set_planner(who, body.planner)
    return {"status": "ok"}


# --- the plan -----------------------------------------------------------------------------


@router.get("/plan")
@action("plan.read")
async def plan(request: Request, who: Logged) -> dict[str, Any]:
    """The planner's last round, each decision with its reason and outcome; and in Shadow,
    what it would have done."""
    return services(request).plan(who)


@router.get("/plan/ahead")
@action("plan_ahead.read")
async def plan_ahead(request: Request, who: Logged) -> dict[str, Any]:
    """The optimizer's last plan, hour by hour over the next two days."""
    return await services(request).plan_ahead(who)


@router.get("/plan/alongside")
@action("plan_alongside.read")
async def plan_alongside(request: Request, who: Logged, days: int = 7) -> dict[str, Any]:
    """The rules and the optimizer side by side: what each asked in the last slot, how
    many changes each asked in the last `days` (at most 30), and how the optimizer's
    predictions of the rooms came out."""
    return await services(request).plan_alongside(who, days)


@router.get("/plan/changes")
@action("plan_changes.read")
async def changes(request: Request, who: Logged, hours: float = 24.0) -> list[dict[str, Any]]:
    """Every change asked in the last `hours` (at most a week), newest first: made, shadowed
    or refused, with who asked, why, and what became of it."""
    return await services(request).recent_acts(who, min(max(hours, 0.0), 168.0))


@router.get("/shadow")
@action("shadow.read")
async def shadow(
    request: Request, who: Logged, days: int = 7, setting: str = "", day: str = ""
) -> list[dict[str, Any]]:
    """What Shadow would have done, newest first, each with what the device showed then
    (`found`: point → `{value, unit}`): over the last `days` (at most 30), or one `day`
    (`YYYY-MM-DD`, the house's), for one `setting` or all."""
    return await services(request).shadow_log(
        who, days=days, setting=setting or None, day=day or None
    )


@router.get("/shadow/series")
@action("shadow.series")
async def shadow_series(
    request: Request, who: Logged, setting: str, days: int = 7
) -> dict[str, Any]:
    """For a chart of a controlled setting in Shadow: `pump`, the history of the point it is
    checked by, and `shadow`, what Shadow would have had as steps `{t, value}` (a setting's
    value; a block's `activated` or `released`; a one-shot setting's `started`)."""
    return await services(request).shadow_series(who, setting, days)


@router.get("/shadow.csv")
@action("shadow.export")
async def shadow_csv(
    request: Request, who: Logged, days: int = 7, setting: str = "", day: str = ""
) -> Response:
    """The same as `GET /shadow`, as CSV: one row per decision, the time in the house's
    zone, what the device showed as `point=value unit` pairs."""
    s = services(request)
    rows = await s.shadow_log(who, days=days, setting=setting or None, day=day or None)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["time", "setting", "asked", "value", "the device showed", "why"])
    for row in rows:
        local = datetime.fromisoformat(row["t"]).astimezone(s.zone)
        shown = "; ".join(
            f"{point}={observed.get('value')}"
            + (f" {observed['unit']}" if observed.get("unit") else "")
            for point, observed in row["found"].items()
        )
        value = row["params"].get("value")
        writer.writerow(
            [
                local.isoformat(timespec="seconds"),
                row["setting"],
                row["op"],
                "" if value is None else value,
                shown,
                row["why"] or "",
            ]
        )
    return Response(
        out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="thermaestro-shadow.csv"'},
    )


# --- from NibePi ---------------------------------------------------------------------------


class NibePiFile(BaseModel):
    config: str
    """The file's text."""


class NibePiChoice(BaseModel):
    items: list[str]
    """The parts to make, as `<kind>:<id>` from the draft."""
    timezone: str | None = None
    model: str | None = None


@router.post("/import/nibepi")
@action("nibepi_import.read")
async def read_nibepi(body: NibePiFile, request: Request, who: Logged) -> dict[str, Any]:
    """Read NibePi's config.json into a draft, stored half an hour for this user: the
    parts it would make (`items`, each `{key, kind, id, body, what, optional}`), the secrets
    it would store (by name only), every key's fate (`rows`), and notes. Nothing is made."""
    token, stored = await services(request).read_nibepi(who, body.config)
    draft = stored.draft
    return {
        "token": token,
        "line": draft.line,
        "items": [
            {
                "key": f"{i.kind}:{i.id}",
                "kind": i.kind,
                "id": i.id,
                "body": i.body,
                "what": i.what,
                "optional": i.optional,
            }
            for i in draft.items
        ],
        "secrets": sorted(draft.secrets),
        "rows": [{"key": r.key, "outcome": r.outcome, "note": r.note} for r in draft.rows],
        "notes": draft.notes,
        "timezone": draft.timezone,
        "localhost_broker": draft.localhost_broker,
        "broker_answers": stored.broker,
    }


@router.get("/import/nibepi/review")
@action("nibepi_import.review")
async def nibepi_review(request: Request, who: Logged) -> dict[str, Any]:
    """The review of the pump's settings after NibePi: `{pump, why, stopped, rows, reading,
    compared, settings}`."""
    found = await services(request).nibepi_review(who)
    return {
        **found,
        "stopped": found["stopped"].isoformat() if found["stopped"] else None,
        "rows": [dataclasses.asdict(r) for r in found["rows"]],
        "compared": None
        if found["compared"] is None
        else {
            **found["compared"],
            "rows": [dataclasses.asdict(r) for r in found["compared"]["rows"]],
        },
    }


@router.post("/import/nibepi/review/stopped")
@action("nibepi_import.stopped")
async def nibepi_stopped(request: Request, who: Logged) -> dict[str, str]:
    """NibePi is stopped: its values are final, and can be reviewed."""
    await services(request).nibepi_stopped(who)
    return {"status": "ok"}


class ReadRegisters(BaseModel):
    everything: bool = False


@router.post("/import/nibepi/review/read")
@action("nibepi_import.review_read")
async def read_pump_registers(body: ReadRegisters, request: Request, who: Logged) -> dict[str, str]:
    """Start reading the listed settings, or with `everything` every one, in the background."""
    await services(request).read_pump_registers(who, everything=body.everything)
    return {"status": "ok"}


class ReviewWrite(BaseModel):
    number: int = Field(alias="register")
    """The register."""
    value: float


@router.post("/import/nibepi/review/write")
@action("nibepi_import.review_write")
async def review_write(body: ReviewWrite, request: Request, who: Logged) -> dict[str, str]:
    """Change one of the pump's settings, by its register, and read it again."""
    await services(request).review_write(who, body.number, body.value)
    return {"status": "ok"}


@router.post("/import/nibepi/{token}")
@action("nibepi_import.apply")
async def apply_nibepi(
    token: str, body: NibePiChoice, request: Request, who: Logged
) -> dict[str, list[str]]:
    """Make the chosen parts of a draft, as setup would: `{done, problems}`."""
    return await services(request).apply_nibepi(
        who, token, body.items, timezone=body.timezone, model=body.model
    )
