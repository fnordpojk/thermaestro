"""The pages for control: what the household wants (the Intents page, and quick requests
on the overview), each controlled setting's mode, its competing features confirmed off, a
change made elsewhere kept; and setup's answers about the house. Each form posts to the same
operations as the API."""

import re
from datetime import datetime, tzinfo
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from starlette.datastructures import FormData

from ..auth import AccountError
from ..intents.resolve import PRIORITY_ORDER
from ..planner.rules import EDGE_MARGIN
from .app import action, caller, local_path, services
from .operations import Caller
from .pages import _message, back, render

router = APIRouter(default_response_class=HTMLResponse)

Logged = Annotated[Caller, Depends(caller)]
Text = Annotated[str, Form()]


@router.post("/settings/{ref:path}/mode")
@action("setting.mode")
async def set_mode(request: Request, who: Logged, ref: str, mode: Text) -> Response:
    from .setup_pages import attempt

    work = services(request).set_setting_mode(who, ref, mode)
    return await attempt(request, who, work, "control")


@router.post("/settings/{ref:path}/confirmed-off")
@action("setting.confirm_off")
async def confirm_off(request: Request, who: Logged, ref: str) -> Response:
    from .setup_pages import attempt

    features = [f for f in (await request.form()).getlist("features") if isinstance(f, str)]
    work = services(request).confirm_setting_off(who, ref, features)
    return await attempt(request, who, work, "control")


@router.post("/settings/{ref:path}/accept-drift")
@action("setting.accept_drift")
async def accept_drift(request: Request, who: Logged, ref: str) -> Response:
    from .setup_pages import attempt

    return await attempt(request, who, services(request).accept_drift(who, ref), "control")


@router.post("/settings/{ref:path}/baseline")
@action("setting.baseline")
async def set_baseline(request: Request, who: Logged, ref: str, value: Text) -> Response:
    from .setup_pages import attempt

    return await attempt(request, who, services(request).set_baseline(who, ref, value), "control")


@router.post("/config/planner")
@action("planner.choose")
async def set_planner(request: Request, who: Logged, planner: Text) -> Response:
    from .setup_pages import attempt

    return await attempt(request, who, services(request).set_planner(who, planner), "control")


@router.post("/config/home")
@action("home.write")
async def set_home(request: Request, who: Logged) -> Response:
    """Setup's answers about the house. A climate system's emitter comes as
    `emitter:<its node>`."""
    from .setup_pages import attempt

    form = await request.form()
    emitters = {
        key.removeprefix("emitter:"): value
        for key, value in form.items()
        if key.startswith("emitter:") and isinstance(value, str)
    }
    body: dict[str, object] = {"emitters": emitters}
    for name in ("house", "water", "past_deadline"):
        value = form.get(name)
        if isinstance(value, str) and value:
            body[name] = value
    holidays = form.get("holidays")
    body["holidays"] = (
        holidays.strip().upper() if isinstance(holidays, str) and holidays.strip() else None
    )
    holidays_as = form.get("holidays_as")
    body["holidays_as"] = (
        int(holidays_as) if isinstance(holidays_as, str) and holidays_as.isdigit() else None
    )
    return await attempt(
        request, who, services(request).set_home(who, body), "house", "/setup/house#home"
    )


@router.post("/config/rated")
@action("rated.write")
async def set_rated(request: Request, who: Logged) -> Response:
    """What the household read in its devices' documentation: a tank's volume as
    `liters:<its node>`, a compressor's COP as `cop:`, `source:` and `supply:<its node>`.
    An empty field leaves it out."""
    from .setup_pages import attempt

    form = await request.form()
    liters: dict[str, object] = {}
    cop: dict[str, object] = {}
    for key, value in form.items():
        if not isinstance(value, str) or not value.strip():
            continue
        if key.startswith("liters:"):
            liters[key.removeprefix("liters:")] = _decimal(value)
        elif key.startswith("cop:"):
            ref = key.removeprefix("cop:")
            point: dict[str, object] = {"cop": _decimal(value)}
            for field, name in (("source_c", "source"), ("supply_c", "supply")):
                given = form.get(f"{name}:{ref}")
                if isinstance(given, str) and given.strip():
                    point[field] = _decimal(given)
            cop[ref] = point
    work = services(request).set_rated(who, {"liters": liters, "cop": cop})
    return await attempt(request, who, work, "house", "/setup/house#rated")


def _decimal(text: str) -> float:
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        raise AccountError(f"{text!r} is not a number") from None


# --- what the household wants -------------------------------------------------------------

PATTERN_ROWS = 4
DEADLINE_ROWS = 3
SPAN_ROWS = 2


def _text(form: FormData, name: str) -> str:
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


def _number(form: FormData, name: str) -> float:
    try:
        return float(_text(form, name).replace(",", "."))
    except ValueError:
        raise AccountError(f"{name} is a number") from None


def _moment(text: str, zone: tzinfo) -> str:
    """A time from a form, in the house's time zone unless it says its own."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise AccountError(f"{text!r} is not a time") from None
    return (moment if moment.tzinfo else moment.replace(tzinfo=zone)).isoformat()


def _days(form: FormData, name: str) -> list[int]:
    return sorted({int(d) for d in form.getlist(name) if isinstance(d, str) and d.isdigit()})


def _rows(form: FormData, prefix: str) -> list[int]:
    """The rows a form has of a repeated group (`p0.preset`, `p1.preset` …), however many."""
    found = (re.match(rf"{re.escape(prefix)}(\d+)\.", key) for key in form)
    return sorted({int(m.group(1)) for m in found if m})


def request_from_form(form: FormData, zone: tzinfo) -> dict[str, Any]:
    """A request from one of the Intents page's forms: only the fields it filled in."""
    body: dict[str, Any] = {"kind": _text(form, "kind")}
    for name in ("scope", "strength", "hot_water", "policy", "preset"):
        if _text(form, name):
            body[name] = _text(form, name)
    for name in ("offset", "at_least", "temp", "kw"):
        if _text(form, name):
            body[name] = _number(form, name)
    if _text(form, "price"):
        body["price"] = _text(form, "price") == "on"
    if _text(form, "steps"):
        body["steps"] = int(_number(form, "steps"))
    if _text(form, "no_sensor"):
        body["no_sensor"] = True
    for name in ("until", "by"):
        if _text(form, name):
            body[name] = _moment(_text(form, name), zone)
    presets = {
        key.removeprefix("presets:"): value
        for key, value in form.items()
        if key.startswith("presets:") and isinstance(value, str) and value
    }
    if presets:
        body["presets"] = presets
    order = [r for i in range(1, len(PRIORITY_ORDER) + 1) if (r := _text(form, f"rank{i}"))]
    if any(order):
        body["order"] = order
    pattern = [
        {
            "preset": _text(form, f"p{i}.preset"),
            "days": _days(form, f"p{i}.days"),
            "start": _text(form, f"p{i}.start") or None,
            "end": _text(form, f"p{i}.end") or None,
        }
        for i in _rows(form, "p")
        if _text(form, f"p{i}.preset")
    ]
    if pattern:
        body["pattern"] = pattern
    deadlines = []
    for i in _rows(form, "d"):
        if not _text(form, f"d{i}.by"):
            continue
        due: dict[str, Any] = {"by": _text(form, f"d{i}.by"), "days": _days(form, f"d{i}.days")}
        if _text(form, f"d{i}.preset"):
            due["preset"] = _text(form, f"d{i}.preset")
        elif _text(form, f"d{i}.temp"):
            due["temp"] = _number(form, f"d{i}.temp")
        deadlines.append(due)
    if deadlines:
        body["deadlines"] = deadlines
    spans = [
        {
            "days": _days(form, f"s{i}.days"),
            "start": _text(form, f"s{i}.start") or None,
            "end": _text(form, f"s{i}.end") or None,
        }
        for i in _rows(form, "s")
        if _text(form, f"s{i}.start") or _text(form, f"s{i}.end") or _days(form, f"s{i}.days")
    ]
    if spans:
        body["spans"] = spans
    if _text(form, "season_from") and _text(form, "season_to"):
        body["season"] = [_text(form, "season_from"), _text(form, "season_to")]
    return body


async def _intents_page(
    request: Request, who: Caller, status_code: int = 200, **extra: Any
) -> Response:
    from . import i18n
    from .labels import KINDS, POLICIES, RANKS, STATES

    s = services(request)
    force = await s.in_force(who)
    order = list(force["order"])
    after_price = [i18n._(RANKS[k]) for k in order[order.index("price") + 1 :]]
    reach = {
        b["scope"]: max(0.0, (b["high"] - b["low"]) / 2 - EDGE_MARGIN)
        for b in force["bounds"]
        if b["target"] == "room_temp" and b["low"] is not None and b["high"] is not None
    }
    return render(
        request,
        "intents.html",
        who,
        status_code=status_code,
        views=await s.intent_views(who),
        force=force,
        after_price=after_price,
        reach=reach,
        presets=await s.preset_list(who),
        scopes=s.intent_scopes(who),
        kinds=KINDS,
        ranks=RANKS,
        policies=POLICIES,
        states=STATES,
        edge=EDGE_MARGIN,
        rows={"pattern": PATTERN_ROWS, "deadlines": DEADLINE_ROWS, "spans": SPAN_ROWS},
        **{"answer": None, "error": None, **extra},
    )


@router.get("/plan")
async def plan_page(request: Request, who: Logged) -> Response:
    from . import i18n
    from .labels import RANKS

    s = services(request)
    plan = s.plan(who)
    technical = who.principal.allows("config.read")
    not_blocked = await s.not_blocked(who) if technical else {}
    return render(
        request,
        "plan.html",
        who,
        plan=plan,
        decided={d["setting"]: d for d in plan["decisions"]},
        not_blocked={ref: i18n.said(m, a) for ref, (m, a) in not_blocked.items()},
        settings=(
            await s.settings(who)
            if technical
            else [
                {"setting": d["setting"], "mode": "", "unavailable": None}
                for d in plan["decisions"]
            ]
        ),
        changes=await s.recent_acts(who),
        scopes=s.intent_scopes(who),
        ranks=RANKS,
        alongside=await s.plan_alongside(who),
        decimal=i18n.decimal_symbol(),
        zone=i18n.zone_name(),
        formats=i18n.formats.get(),
    )


@router.get("/shadow")
async def shadow_page(
    request: Request, who: Logged, days: int = 7, setting: str = "", day: str = ""
) -> Response:
    """Shadow alongside the pump: for each controlled setting, a chart of what the pump
    showed and what Shadow would have had; then each decision with what the pump showed then."""
    from . import i18n, labels

    s = services(request)
    error = None
    try:
        rows = await s.shadow_log(who, days=days, setting=setting or None, day=day or None)
    except AccountError as e:
        rows, error = [], _message(e)
    settings = await s.shadow_settings(who)
    readable = who.principal.allows("points.read")
    point_names: dict[str, str] = {}
    for row in rows:
        instance = row["setting"].split(":", 1)[0]
        for point in row["found"]:
            key = f"{instance}:{point}"
            if key not in point_names:
                point_names[key] = s.point_label(who, instance, point) if readable else point
    query = urlencode({k: v for k, v in (("days", days), ("setting", setting), ("day", day)) if v})
    return render(
        request,
        "shadow.html",
        who,
        rows=rows,
        settings=settings,
        charted=([setting] if setting else settings) if readable else [],
        days=min(max(days, 1), 30),
        chosen=setting,
        day=day,
        point_names=point_names,
        query=query,
        error=error,
        decimal=i18n.decimal_symbol(),
        zone=i18n.zone_name(),
        formats=i18n.formats.get(),
        state_labels={text: labels.value(text) for text in labels.VALUES},
    )


@router.get("/intents")
async def intents_page(request: Request, who: Logged) -> Response:
    return await _intents_page(request, who)


@router.post("/intents")
@action("intent.ask")
async def ask(request: Request, who: Logged) -> Response:
    """Ask from a form. The answer is shown on the Intents page, or, asked from the
    conversation (htmx), as its next line: what it means, or why it was refused."""
    s = services(request)
    form = await request.form()
    chat = "hx-request" in request.headers
    try:
        answer = await s.ask(who, request_from_form(form, s.zone))
    except AccountError as e:
        if chat:
            return _said(request, who, error=_message(e))
        return await _intents_page(request, who, 400, error=_message(e))
    if chat:
        response = _said(request, who, answer=answer)
        if answer["accepted"]:
            response.headers["HX-Trigger"] = "page-changed"  # the list of what applies
        return response
    status = 200 if answer["accepted"] else 400
    return await _intents_page(request, who, status, answer=answer)


@router.post("/intents/{id}/edit")
@action("intent.edit")
async def edit(request: Request, who: Logged, id: str) -> Response:
    """Change what an intent holds, from the form under it in "Asked for"."""
    s = services(request)
    try:
        answer = await s.edit_intent(who, id, request_from_form(await request.form(), s.zone))
    except AccountError as e:
        return await _intents_page(request, who, 400, error=_message(e))
    return await _intents_page(request, who, 200 if answer["accepted"] else 400, answer=answer)


@router.post("/ask")
@action("intent.understand")
async def understand(request: Request, who: Logged, text: Text = "", quiet: Text = "") -> Response:
    """What was typed, read as a request, shown as a form to check before it is asked; or,
    not understood, what can be said. Asked from the conversation (htmx), its next lines;
    else a page of its own."""
    s = services(request)
    found = await s.understand(who, text)
    context: dict[str, Any] = {
        "said": "" if quiet else text.strip(),
        "found": found,
        "scopes": s.intent_scopes(who),
        "presets": await s.preset_list(who),
    }
    if "hx-request" in request.headers:
        return render(request, "ask-reply.html", who, **context)
    return render(request, "ask.html", who, **context)


def _said(request: Request, who: Caller, **context: Any) -> Response:
    """The conversation's answer to asking: accepted with what it means, or refused."""
    return render(request, "ask-answer.html", who, **{"answer": None, "error": None, **context})


@router.post("/intents/{id}/end")
@action("intent.end")
async def end(request: Request, who: Logged, id: str, next: Text = "/intents") -> Response:
    try:
        await services(request).end_intent(who, id)
    except AccountError as e:
        return await _intents_page(request, who, 400, error=_message(e))
    return back(local_path(next, "/intents"))


@router.post("/intents/{id}/confirm")
@action("intent.confirm")
async def confirm(request: Request, who: Logged, id: str) -> Response:
    try:
        await services(request).confirm_intent(who, id)
    except AccountError as e:
        return await _intents_page(request, who, 400, error=_message(e))
    return back("/intents")


@router.post("/presets/{id}")
@action("preset.write")
async def put_preset(request: Request, who: Logged, id: str) -> Response:
    form = await request.form()
    body: dict[str, Any] = {"name": _text(form, "name"), "scope": _text(form, "scope")}
    if id == "new":  # an id from its name, not taken yet
        known = await services(request).preset_list(who)
        stem = re.sub(r"[^a-z0-9]+", "-", body["name"].lower()).strip("-")[:56] or "preset"
        id, n = stem, 2
        while id in known:
            id, n = f"{stem}-{n}", n + 1
    try:
        for name in ("low", "high", "top"):
            if _text(form, name):
                body[name] = _number(form, name)
        await services(request).put_preset(who, id, body)
    except AccountError as e:
        return await _intents_page(request, who, 400, error=_message(e))
    return back("/intents#presets")


@router.post("/presets/{id}/delete")
@action("preset.delete")
async def delete_preset(request: Request, who: Logged, id: str) -> Response:
    try:
        await services(request).delete_preset(who, id)
    except AccountError as e:
        return await _intents_page(request, who, 400, error=_message(e))
    return back("/intents#presets")
