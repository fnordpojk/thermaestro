"""Names for people: the standard point names, their qualifiers and values, and the nodes
they sit on, in the request's language. A point outside the vocabulary shows the label
its plugin gives (a register's title), else its path."""

import re
from collections.abc import Mapping
from typing import Any

from . import i18n
from .i18n import mark

POINTS = {
    "outdoor.temp": mark("Outdoor temperature"),
    "outdoor.temp.mean": mark("Outdoor temperature, mean"),
    "heating.stop_temp": mark("Heating stop"),
    "supply.temp": mark("Supply temperature"),
    "supply.temp.target": mark("Calculated supply temperature"),
    "return.temp": mark("Return temperature"),
    "temp.top": mark("Top temperature"),
    "temp.mid": mark("Middle temperature"),
    "temp.charge": mark("Charging temperature"),
    "temp.start": mark("Start temperature"),
    "temp.stop": mark("Stop temperature"),
    "temp.stop.periodic": mark("Stop temperature, periodic increase"),
    "periodic.on": mark("Periodic increase"),
    "periodic.interval": mark("Periodic increase, interval"),
    "room.temp": mark("Room temperature"),
    "pool.temp": mark("Pool temperature"),
    "brine.in.temp": mark("Brine in"),
    "brine.delta_t": mark("Brine delta-T"),
    "heat.extracted.power": mark("Heat from the ground"),
    "heat.extracted": mark("Heat from the ground, total"),
    "brine.out.temp": mark("Brine out"),
    "demand": mark("Demand"),
    "diverter": mark("Diverter valve"),
    "state": mark("State"),
    "speed": mark("Speed"),
    "pump.state": mark("Circulation pump"),
    "pump.speed": mark("Circulation pump speed"),
    "power": mark("Power"),
    "degree_minutes": mark("Degree minutes"),
    "flow": mark("Heating medium flow"),
    "heat.produced": mark("Heat produced"),
    "elec.used": mark("Electricity used"),
    "elec.power": mark("Electrical power"),
    "grid.import.power": mark("Power from the grid"),
    "grid.export.power": mark("Power to the grid"),
    "alarm": mark("Alarm"),
    "airflow": mark("Airflow"),
    "fan.speed": mark("Fan speed"),
    "exhaust.temp": mark("Exhaust air temperature"),
}

QUALIFIERS = {
    "dhw": mark("hot water"),
    "heating": mark("heating"),
    "cooling": mark("cooling"),
    "pool": mark("pool"),
    "total": mark("total"),
    "compressor": mark("compressor"),
    "auxiliary": mark("auxiliary heater"),
}

VALUES = {
    "idle": mark("idle"),
    "dhw": mark("hot water"),
    "heating": mark("heating"),
    "pool": mark("pool"),
    "cooling": mark("cooling"),
    "transfer": mark("transfer"),
    "stopped": mark("stopped"),
    "starting": mark("starting"),
    "running": mark("running"),
    "stopping": mark("stopping"),
    "on": mark("on"),
    "off": mark("off"),
    "yes": mark("yes"),
    "no": mark("no"),
    # a burglar alarm's states, as Home Assistant gives them
    "disarmed": mark("disarmed"),
    "armed_home": mark("armed, someone home"),
    "armed_away": mark("armed, away"),
    "armed_night": mark("armed for the night"),
    "armed_vacation": mark("armed, vacation"),
    "armed_custom_bypass": mark("armed, partly"),
    "pending": mark("about to sound"),
    "arming": mark("arming"),
    "disarming": mark("disarming"),
    "triggered": mark("triggered"),
}

NODES = {
    "climate_system": mark("Climate system %(n)s"),
    "dhw_tank": mark("Hot water"),
    "compressor": mark("Compressor"),
    "brine_circuit": mark("Brine circuit"),
    "auxiliary": mark("Auxiliary heater"),
    "ventilation": mark("Ventilation"),
    "room": mark("Room"),
    "pool": mark("Pool"),
}

_PATH = re.compile(r"^(?P<name>[^{#]+)(?:\{(?P<qualifiers>[^}]*)\})?(?:#(?P<n>\d+))?$")


def point(name_part: str, plugin_label: str | None) -> str:
    """The point's own name: `heat.produced{purpose=dhw,by=total}` is "Heat produced,
    hot water (total)"."""
    match = _PATH.match(name_part)
    if match is None or match.group("name") not in POINTS:
        return plugin_label or name_part
    text = i18n._(POINTS[match.group("name")])
    qualifiers = dict(
        q.split("=", 1) for q in (match.group("qualifiers") or "").split(",") if "=" in q
    )
    purpose, by = qualifiers.get("purpose"), qualifiers.get("by")
    if purpose:
        text += ", " + i18n._(QUALIFIERS.get(purpose, purpose))
    if by:
        text += f" ({i18n._(QUALIFIERS.get(by, by))})"
    if match.group("n"):
        text += f" #{match.group('n')}"
    return text


def node(kind: str | None, path: str, label: str | None) -> str | None:
    """The node's name, or None for the device itself."""
    if kind is None or kind in ("unit", "site"):
        return None
    if label:
        return label
    if kind not in NODES:
        return kind
    number = re.search(r"(\d+)$", path)
    return i18n._(NODES[kind], n=number.group(1) if number else "")


def value(text: str) -> str:
    """A value as shown: translated where it is a standard one, and in sentence case
    whatever its source, so "idle" and the pump's built-in "Auto" look alike."""
    shown = i18n._(VALUES[text]) if text in VALUES else text
    return shown[:1].upper() + shown[1:]


QUANTITIES = {
    "temperature": mark("Temperature"),
    "humidity": mark("Humidity"),
    "absolute_humidity": mark("Absolute humidity"),
    "dew_point": mark("Dew point"),
    "carbon_dioxide": mark("CO\N{SUBSCRIPT TWO}"),
    "volatile_organic_compounds": mark("VOC (µg/m³)"),
    "volatile_organic_compounds_parts": mark("VOC (ppb)"),
    "pm25": mark("PM2.5"),
    "pm10": mark("PM10"),
    "atmospheric_pressure": mark("Air pressure"),
    "illuminance": mark("Light"),
    "irradiance": mark("Sunlight"),
    "power": mark("Power"),
    "energy": mark("Energy"),
    "volume_flow_rate": mark("Flow"),
    "water": mark("Water"),
    "heat_demand": mark("Heat demand"),
    "setpoint": mark("Setpoint"),
    "zone.open": mark("Heating"),
    "window.open": mark("Window or door open"),
    "window": mark("Window open"),
    "door": mark("Door open"),
    "opening": mark("Open"),
    "presence": mark("Someone home"),
    "occupancy": mark("Occupied"),
    "motion": mark("Motion"),
    "moisture": mark("Water leak"),
    "alarm_panel": mark("Alarm"),
    # forecast quantities
    "temperature.p10": mark("Temperature, 10th percentile"),
    "temperature.p90": mark("Temperature, 90th percentile"),
    "relative_humidity": mark("Humidity"),
    "cloud_cover": mark("Cloud cover"),
    "irradiance.global": mark("Sunlight"),
    "irradiance.direct_normal": mark("Direct sunlight"),
    "irradiance.diffuse": mark("Diffuse sunlight"),
    "wind_speed": mark("Wind"),
    "wind_gust": mark("Gusts"),
    "wind_direction": mark("Wind direction"),
    "precipitation": mark("Precipitation"),
    "pressure": mark("Air pressure"),
}

SHOWN_ONLY = mark("Shown only; Thermaestro doesn't plan with it.")

OCCUPANCY = {
    "alarm": mark("Nobody home since %(began)s: the alarm is armed for away."),
    "quiet": mark("Nobody home since about %(began)s: no sign of anyone for %(hours)s hours."),
    "alarm_home": mark("Someone home: the alarm is armed for the night, or with someone home."),
    "disarmed": mark("Someone home: the alarm was disarmed at %(at)s."),
    "draw": mark("Someone home: hot water was drawn at %(at)s."),
    "activity": mark("Someone home: activity for half an hour from %(began)s."),
    "start": mark("Not known yet: Thermaestro has only just started assessing the evidence."),
    "no_sources": mark(
        "Not known: there is no alarm, presence sensor or hot-water tank to tell it by."
    ),
}
"""Whether anyone is home, by why it was concluded."""
OCCUPANCY_SOURCES = {
    "alarm": mark("The alarm"),
    "presence": mark("Presence sensors"),
    "draws": mark("Hot water drawn"),
}


def occupancy(found: dict[str, Any]) -> str:
    """What was concluded of whether anyone is home, as a sentence."""
    message = OCCUPANCY.get(found["why"])
    if message is None:
        return str(found["state"])
    args = found.get("args") or {}
    return i18n._(
        message,
        began=i18n.when(found.get("began")),
        at=i18n.when(args.get("at")),
        hours=args.get("hours", ""),
    )


def occupancy_source(name: str) -> str:
    found = OCCUPANCY_SOURCES.get(name)
    return i18n._(found) if found is not None else name


WITHOUT = {
    "temperature": mark("Without it, heat loss and the pump's efficiency can't be planned ahead."),
    "temperature.p10": mark(
        "Without it, only this house's own forecast errors show how far the forecast may miss."
    ),
    "temperature.p90": mark(
        "Without it, only this house's own forecast errors show how far the forecast may miss."
    ),
    "dew_point": mark(
        "Without it or humidity, there's no defrost estimate, and indoor humidity can't be"
        " predicted."
    ),
    "relative_humidity": mark(
        "Without it or the dew point, there's no defrost estimate, and indoor humidity can't"
        " be predicted."
    ),
    "irradiance.global": mark(
        "Without it, sun gains can't be planned ahead, only learned afterward."
    ),
    "irradiance.direct_normal": mark(
        "Without it, sunlight on windows facing a direction is estimated from global sunlight."
    ),
    "irradiance.diffuse": mark(
        "Without it, sunlight on windows facing a direction is estimated from global sunlight."
    ),
    "cloud_cover": mark("Without it, sunlight can't be estimated where a provider gives none."),
    "wind_speed": mark("Without it, the extra heat loss in wind can't be planned ahead."),
}
"""What Thermaestro does without a forecast quantity, in plain words."""


def without(name: str) -> str:
    return i18n._(WITHOUT.get(name, SHOWN_ONLY))


KNOWN = {
    "documented": mark("from its documents"),
    "verified": mark("observed in its answers"),
    "observed": mark("observed in operation"),
    "user": mark("as you set it"),
    "reported": mark("from a third party"),
    "refuted": mark("found to be false"),
    "unknown": mark("not known"),
}


def known(state: str) -> str:
    """How a fact is known, in words."""
    return i18n._(KNOWN[state]) if state in KNOWN else state


_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")
DURATION_PARTS = (mark("%(n)s d"), mark("%(n)s h"), mark("%(n)s min"))


def duration(code: str | None) -> str:
    """An ISO 8601 duration as people write it: `P2DT6H` is "2 d 6 h"."""
    match = _DURATION.match(code or "")
    if match is None:
        return code or ""
    parts = [
        i18n._(text, n=int(n)) for text, n in zip(DURATION_PARTS, match.groups(), strict=True) if n
    ]
    return " ".join(parts)


ROLES = {
    "energy.spot": mark("Spot price"),
    "energy.supplier": mark("Supplier"),
    "tax.energy": mark("Energy tax"),
    "grid.transfer": mark("Grid fee"),
    "grid.tou": mark("Grid fee by time of day"),
    "levy": mark("Levy"),
    "subsidy": mark("Subsidy"),
    "vat": mark("VAT"),
}
"""A price layer's role, in words, for the price chart's legend."""


def role(name: str) -> str:
    return i18n._(ROLES[name]) if name in ROLES else name


OWN_DEVICES = {
    "unknown": mark("not said yet"),
    "none": mark("nothing of its own"),
    "simple_thermostat": mark("a simple on/off thermostat"),
    "smart_thermostat": mark("a thermostat with an interface"),
    "radiator_valves": mark("radiator valves with an interface"),
    "zone_controller": mark("a zoning controller"),
}


def quantity(name: str) -> str:
    return i18n._(QUANTITIES[name]) if name in QUANTITIES else name


def own_device(kind: str) -> str:
    return i18n._(OWN_DEVICES[kind]) if kind in OWN_DEVICES else kind


SETTING_LABELS = {
    "heating.offset": mark("Heating offset"),
    "mode": mark("Hot-water mode"),
    "block": mark("Block its heating"),
    "boost_once": mark("One extra charge"),
    "stop_temp": mark("Stop temperature"),
    "start_temp": mark("Start temperature"),
    "max_power": mark("Most power"),
    "alarm.reset": mark("Reset the alarm"),
}
"""The settings Thermaestro could change, by their standard name."""
MODES = {"off": mark("Off"), "shadow": mark("Shadow"), "control": mark("Active")}
PLANNERS = {"rules": mark("The rules"), "optimizer": mark("The optimizer")}
STAGES = {
    "minimums": mark("The hot water's minimum temperature"),
    "comfort_low": mark("Rooms not below their comfort range"),
    "must_deadlines": mark("Hot water that must be ready"),
    "quiet": mark("Quiet hours and a fireplace: no charge, no heat raised"),
    "should_deadlines": mark("Hot water that should be ready"),
    "comfort_high": mark("Rooms not above their comfort range"),
    "power_peak": mark("The power limit"),
    "pools": mark("The pools' temperature ranges"),
}
"""What each stage of the optimizer's plan keeps, in the order it yields. Quiet hours count
heat raised in offset steps and charges in hours, so their shortfall has no one unit."""
STAGE_UNITS = {
    "minimums": "°C·h",
    "comfort_low": "°C·h",
    "must_deadlines": "°C",
    "should_deadlines": "°C",
    "comfort_high": "°C·h",
    "power_peak": "kWh",
    "pools": "°C·h",
}
EMITTERS = {
    "unknown": mark("Not said"),
    "radiators": mark("Radiators"),
    "fan_coils": mark("Fan coils"),
    "floor_light": mark("Underfloor heating in boards or grooves"),
    "slab": mark("Floor heating in a concrete slab"),
    "radiators_and_floor_light": mark("Radiators and underfloor heating in boards"),
    "radiators_and_slab": mark("Radiators and slab heating"),
}
HOUSES = {
    "unknown": mark("Not said"),
    "poorly_insulated": mark("Poorly insulated"),
    "average": mark("Average"),
    "well_insulated": mark("Well insulated"),
    "low_energy": mark("Low-energy house"),
}
WATERS = {
    "unknown": mark("Not said"),
    "municipal": mark("Municipal water"),
    "well": mark("A private well"),
}
PAST_DEADLINE = {
    "keep_heating": mark("Keep heating until it is met, or the next one is due"),
    "stop": mark("Stop at the deadline"),
}


KINDS = {
    "comfort_range": mark("Comfort"),
    "hot_water_by": mark("Hot water by"),
    "hot_water_minimum": mark("Lowest hot-water temperature"),
    "priority_order": mark("Priority order"),
    "auxiliary_policy": mark("The auxiliary heater"),
    "pool": mark("The pool"),
    "power_peak": mark("Power limit"),
    "quiet_hours": mark("Quiet hours"),
    "warmer": mark("Warmer, please"),
    "bath": mark("A bath"),
    "guests": mark("Guests"),
    "away": mark("Away"),
    "control_paused": mark("Control paused"),
    "fireplace": mark("A fireplace is on"),
    "boost_now": mark("Boost now"),
}
COOLER = mark("Cooler, please")
IMPORTED = {
    "carried": mark("carried over"),
    "translated": mark("translated"),
    "left_out": mark("left out"),
}
RULE_TYPES = {
    "tou": mark("Time-of-use price"),
    "interval_peak": mark("Power charge"),
    "subscribed_power": mark("Subscribed power"),
}
RULE_STATUS = {
    "in_force": mark("in force"),
    "announced": mark("announced"),
    "paused": mark("paused"),
    "withdrawn": mark("withdrawn"),
}
DAY_TYPES = {
    "all": mark("every day"),
    "working_days": mark("working days"),
    "non_working_days": mark("weekends and holidays"),
    "weekdays": mark("Monday to Friday"),
    "weekends": mark("weekends"),
}
RULE_FIELDS = {
    "base": mark("the base price"),
    "interval_minutes": mark("the interval measured"),
    "peaks": mark("how many peaks"),
    "different_days": mark("whether on different days"),
    "price_per_kw": mark("the price per kW"),
    "kw": mark("the power"),
}


def rule_field(name: str) -> str:
    """What a grid rule's field says, for "not given": "the price per kW"."""
    return i18n._(RULE_FIELDS[name]) if name in RULE_FIELDS else name


def intent_name(kind: str, parameters: Mapping[str, object]) -> str:
    """An intent's name: "warmer" with a negative offset is asked as cooler."""
    offset = parameters.get("offset")
    if kind == "warmer" and isinstance(offset, int | float) and offset < 0:
        return i18n._(COOLER)
    return i18n._(KINDS[kind]) if kind in KINDS else kind


RANKS = {
    "comfort_low": mark("Rooms not below their comfort range"),
    "must_deadlines": mark("Hot water that must be ready"),
    "should_deadlines": mark("Hot water that should be ready"),
    "comfort_high": mark("Rooms not above their comfort range"),
    "power_peak": mark("The power limit"),
    "pools": mark("The pools' temperature ranges"),
    "price": mark("Price: heat and hot water in the cheaper hours"),
}
"""The rows of the priority order, the household's to place; price below `must` hot water."""
POLICIES = {
    "pump": mark("As the pump does it"),
    "when_needed": mark("Only when the compressor can't keep up"),
    "not_when_expensive": mark("Not in expensive hours"),
    "limit": mark("Within a power limit"),
}
STATES = {
    "received": mark("received"),
    "scheduled": mark("scheduled"),
    "active": mark("active"),
    "at_risk": mark("at risk"),
    "giving_way": mark("yielding"),
    "met": mark("met"),
    "missed": mark("missed"),
    "finished": mark("finished"),
    "rejected": mark("refused"),
}


ESTIMATED = {
    "draw": mark("Estimated from the compressor's run time and its learned draw."),
    "maker": mark("Estimated from the compressor's run time and the maker's figures."),
}
"""How a summary's electricity was worked out, where no meter measured it."""


def _hot_water(water: Mapping[str, object], currency: str) -> str:
    """The hot water's line: its kWh, and where priced, what they cost and the price paid
    per kWh against the day's mean, the difference in percent."""
    kwh, cost = water.get("kwh"), water.get("cost")
    paid, mean = water.get("paid"), water.get("mean")
    used = i18n.number(float(kwh) if isinstance(kwh, int | float) else None)
    if (
        not isinstance(cost, int | float)
        or not isinstance(paid, int | float)
        or not isinstance(mean, int | float)
        or not mean
    ):
        return i18n._("Hot water used %(kwh)s kWh.", kwh=used)
    change = round((paid / mean - 1) * 100)
    sign = "+" if change > 0 else "\N{MINUS SIGN}" if change < 0 else "\N{PLUS-MINUS SIGN}"
    return i18n._(
        "Hot water used %(kwh)s kWh, costing %(cost)s %(currency)s: %(paid)s %(currency)s a kWh"
        " against the day's mean of %(mean)s (%(change)s %%).",
        kwh=used,
        cost=i18n.number(cost, 2),
        currency=currency,
        paid=i18n.number(paid, 2),
        mean=i18n.number(mean, 2),
        change=sign + i18n.number(abs(change), 0),
    )


def summary_lines(summary: Mapping[str, object]) -> list[str]:
    """A daily summary, a line each, in the current language: as the Events page shows it
    and a notification says it. The writes and the compressor's starts only where the
    summary carries them, for those who may read the settings."""
    s: dict[str, object] = dict(summary)
    out = []
    currency = str(s.get("currency") or "")
    kwh, cost = s.get("kwh"), s.get("cost")
    if isinstance(kwh, int | float):
        if isinstance(cost, int | float):
            out.append(
                i18n._(
                    "The pump used %(kwh)s kWh, costing %(cost)s %(currency)s.",
                    kwh=i18n.number(kwh),
                    cost=i18n.number(cost, 2),
                    currency=currency,
                )
            )
        else:
            out.append(i18n._("The pump used %(kwh)s kWh.", kwh=i18n.number(kwh)))
        estimated = ESTIMATED.get(str(s.get("energy_from")))
        if estimated is not None:
            out.append(i18n._(estimated))
    water = s.get("hot_water")
    if isinstance(water, Mapping):
        out.append(_hot_water(water, currency))
    ended = _rows(s.get("ended"))
    for i in ended:
        state = str(i.get("state"))
        line = f"{_named(i.get('name'))}: {i18n._(STATES[state]) if state in STATES else state}"
        message, why = i.get("why_message"), i.get("why")
        if isinstance(message, str) and message:
            args = i.get("why_args")
            line += f" ({i18n.said(message, args if isinstance(args, Mapping) else None)})"
        elif isinstance(why, str) and why:
            line += f" ({why})"
        out.append(line)
    for t in _rows(s.get("temporary")):
        name, used, paid = _named(t.get("name")), t.get("kwh"), t.get("cost")
        if not isinstance(used, int | float):
            continue  # nothing measured what it used
        number = i18n.number(used)
        if isinstance(paid, int | float):
            out.append(
                i18n._(
                    "%(name)s: %(kwh)s kWh while it ran, %(cost)s %(currency)s",
                    name=name,
                    kwh=number,
                    cost=i18n.number(paid, 2),
                    currency=currency,
                )
            )
        else:
            out.append(i18n._("%(name)s: %(kwh)s kWh while it ran", name=name, kwh=number))
    rooms, minimums = _rows(s.get("rooms")), _rows(s.get("minimums"))
    for r in rooms:
        out.append(
            i18n._(
                "%(room)s was below its comfort range for %(minutes)s minutes.",
                room=r.get("name"),
                minutes=r.get("minutes"),
            )
        )
    for f in minimums:
        out.append(
            i18n._(
                "The hot water was below its minimum temperature for %(minutes)s minutes.",
                minutes=f.get("minutes"),
            )
        )
    if not ended and not rooms and not minimums:
        out.append(i18n._("Everything was met."))
    if "writes" in s:
        starts = s.get("starts")
        out.append(
            i18n._(
                "%(writes)s settings written, %(starts)s compressor starts.",
                writes=s.get("writes"),
                starts=starts if starts is not None else "?",
            )
        )
    return out


def _rows(value: object) -> list[Mapping[str, object]]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _named(name: object) -> str:
    """An intent's name as a summary stores it: its label, and an offset where it has one."""
    if not isinstance(name, Mapping):
        return ""
    label = i18n._(str(name.get("name_label", "")))
    offset = name.get("offset")
    return f"{label} ({offset} °C)" if offset else label


OUTCOMES = {
    "verified": mark("done, and read back"),
    "not_retained": mark("accepted, but it didn't stick"),
    "unverifiable": mark("sent; it can't be checked"),
    "awaiting_effect": mark("sent; its effect is awaited"),
    "timeout": mark("no answer in time"),
    "lost": mark("sent; the connection ended before its fate was known"),
    "shadowed": mark("shadow: nothing was changed"),
    "dropped": mark("not delivered"),
    "device_refused": mark("the pump refused it"),
    "refused": mark("refused"),
    "unchanged": mark("already so"),
    "replaced": mark("a newer request replaced it"),
    "skipped": mark("not asked again yet"),
}


def setting(path: str) -> str:
    name = path.rpartition("/")[2]
    return i18n._(SETTING_LABELS[name]) if name in SETTING_LABELS else name


def choice(table: dict[str, str], key: str) -> str:
    return i18n._(table[key]) if key in table else key


QUALITY_COLORS = {
    "good": "green",
    "stale": "yellow",
    "transitional": "yellow",
    "assumed": "yellow",
    "out_of_range": "red",
    "not_connected": "gray",
    "no_flow": "gray",
    "unknown": "gray",
}
"""Green: use it. Yellow: a value, but not to be leaned on. Red: a value no device should
report. Gray: nothing usable."""

MARKED = (mark("uncertain"), mark("implausible"), mark("no usable value"))


def quality_color(quality: str) -> str:
    return QUALITY_COLORS.get(quality, "gray")
