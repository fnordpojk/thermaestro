"""Why each planner asks what it asks: the reasons, as messages marked for translation.

A decision's reason is made of parts (`model.part`), each one of these with its values, so
that every language can put a sentence in its own order. Values named `…_label` are
messages themselves (`HELD_BACK`)."""

from .model import mark

CONTROL_PAUSED = mark("control is paused: the pump runs on its built-in control")

# --- heating, with room sensors ------------------------------------------------------------

BELOW = mark("%(room)s is %(temp)s °C, below its %(low)s °C")
ABOVE = mark("%(room)s is %(temp)s °C, above its %(high)s °C")
BELOW_HELD = mark("%(room)s is %(temp)s °C, below its %(low)s °C: the heat isn't lowered")
ABOVE_HELD = mark("%(room)s is %(temp)s °C, above its %(high)s °C: the heat isn't raised")
CHEAP_WARMING = mark(
    "cheap hours: steering %(room)s toward %(target)s °C, high in its comfort range"
)
EXPENSIVE_DRIFT = mark(
    "expensive hours: steering %(room)s toward %(target)s °C, low in its comfort range"
)
KEEPING = mark("keeping %(room)s near %(target)s °C")
# What the offset asked is compared with: the pump's built-in offset, its restore value. Said
# apart from why, so the cause (a room, the price) never claims a direction the value doesn't
# have.
MORE_THAN_BUILT_IN = mark("more heat than the pump's built-in offset of %(base)s")
LESS_THAN_BUILT_IN = mark("less heat than the pump's built-in offset of %(base)s")
AS_BUILT_IN = mark("as much heat as the pump's built-in offset of %(base)s")
NOT_RAISED = mark("not raised: %(why_label)s")
FIREPLACE_ON = mark("a fireplace is on")
QUIET_HOURS = mark("quiet hours")
NEAR_POWER_LIMIT = mark("the house is near its power limit")
HELD_BACK = (FIREPLACE_ON, QUIET_HOURS, NEAR_POWER_LIMIT)
"""What keeps the heat from being raised, said within `NOT_RAISED`."""
HEATING_STOP = mark("the pump's heating stop has heating off: its built-in offset")
NO_FRESH_ROOM = mark("no room in it has a fresh temperature: the pump's built-in offset meanwhile")

# --- heating, without a room sensor -------------------------------------------------------

NO_SHIFTING = mark("shifting by price is off: the pump's built-in offset")
ROOM_CONTROL_ON = mark(
    "the pump's built-in room control is on and corrects the offset itself: no shifting by price,"
    " the offset as the household set it"
)
PRICE_BEFORE_LOW = mark(
    "%(room)s is below its comfort range, which comes after price: not warmed in an expensive hour"
)
PRICE_BEFORE_HIGH = mark(
    "%(room)s is above its comfort range, which comes after price: not cooled in a cheap hour"
)
NO_PRICES = mark("no prices: the pump's built-in offset")
CHEAP_RAISED = mark(
    "cheap hour: %(shift)s on the pump's built-in offset, ahead of more expensive ones"
)
EXPENSIVE_LOWERED = mark(
    "expensive hour: %(shift)s on the pump's built-in offset, made up in cheaper ones"
)
AHEAD_OF_WEATHER = mark("heating ahead of the weather")
AVERAGE_HOUR = mark("an average hour: normal heat")
WEATHER = mark(
    "%(lead)s for the %(temp)s °C expected in %(hours)s hours, as the floor or radiators take"
    " that long"
)

# --- heating, the optimizer ---------------------------------------------------------------

ROOM_BELOW = mark("%(room)s is below its comfort range")
ROOM_ABOVE = mark("%(room)s is above its comfort range")
STORING = mark("cheaper now than in the hours ahead: storing heat in the house, toward %(temp)s °C")
USING_STORED = mark(
    "more expensive now than in the hours ahead: using the heat stored in the house, letting"
    " it drift to %(temp)s °C"
)
ROOMS_NEAR = mark("keeping the rooms near %(temp)s °C")
# Which way the optimizer moves the offset, from what it is now (in Shadow, what Shadow last
# had): it asks only for a change.
RAISED_FROM = mark("the offset raised from %(now)s")
LOWERED_FROM = mark("the offset lowered from %(now)s")

# --- hot water ------------------------------------------------------------------------------

NEAR_MINIMUM = mark("the hot water is %(top)s °C, near its minimum temperature of %(least)s °C")
BELOW_MINIMUM_CHARGING = mark(
    "the hot water is %(top)s °C, near its minimum temperature of %(least)s °C: charging now"
)
BOOST_ASKED = mark("boost now, as asked")
DEADLINE_LATE = mark("hot water %(least)s °C by %(when)s: starting now to make it")
DEADLINE_CHEAPEST = mark("hot water %(least)s °C by %(when)s: the cheapest time before it")
DEADLINE_PLANNED = mark(
    "hot water %(least)s °C by %(when)s: the plan charges now, the cheapest way to make it"
)
BLOCK_EXPENSIVE = mark(
    "expensive hours: the hot-water charges the pump starts by itself are blocked"
)
BLOCK_UNTIL_CHEAP = mark(
    "the hot-water charges the pump starts by itself are blocked until a cheap hour"
)
BLOCK_PLANNED = mark(
    "the plan: the hot-water charges the pump starts by itself are blocked; it charges at %(when)s"
)
BLOCK_PLANNED_NONE = mark(
    "the plan: the hot-water charges the pump starts by itself are blocked; no charge is"
    " needed before then"
)
CHEAP_CHARGE = mark("a cheap hour: the tank charges")
BLOCK_AHEAD = mark(
    "the hot-water charges the pump starts by itself are blocked; the cheapest charge before"
    " the hot water nears its minimum temperature starts at %(when)s"
)
BLOCK_AHEAD_NONE = mark(
    "the hot-water charges the pump starts by itself are blocked; the hot water stays above"
    " its minimum temperature while prices are known"
)
CHARGE_AHEAD = mark(
    "the cheapest time to charge before the hot water nears its minimum temperature, about"
    " %(when)s: the tank charges"
)
PERIODIC_OFF = mark("the pump's periodic increase is off: no block")
PERIODIC_RARE = mark(
    "the pump's periodic increase is set %(days)s days apart, more than 7: no block"
)
RELEASE_DEADLINE = mark("a deadline is near: the pump may charge again")
RELEASE_LONG = mark("blocked long enough: the pump may charge again")
RELEASE_CHEAPER = mark("cheaper now: the pump may charge again")
RELEASE_PLANNED = mark("the plan charges soon: the pump may charge again")
RELEASE_UNKNOWN = mark("the hot water's temperature isn't known: the pump may charge again")
RELEASE_NEAR_MINIMUM = mark(
    "the hot water is %(top)s °C, near its minimum temperature: the pump may charge again"
)
RELEASE_LOW_DOWN = mark(
    "the hot water is %(top)s °C at the top and %(low)s °C lower down, near its minimum "
    "temperature: the pump may charge again"
)
RELEASE_NO_SHIFTING = mark("no shifting by price now: the pump may charge again")

# --- the auxiliary heater -------------------------------------------------------------------

AUX_LIMITED = mark("the auxiliary heater limited to %(kw)s kW, as set")
AUX_POWER_AS_PUMP = mark("the auxiliary heater's power as the pump has it")
AUX_OFF_EXPENSIVE = mark("expensive hours: the auxiliary heater kept off")
AUX_OFF_PEAK = mark("the house is near its power limit: the auxiliary heater kept off")
AUX_OFF_PLANNED = mark("the plan needs no auxiliary heater this hour: kept off")
AUX_MAY_HELP = mark("a room is below its comfort range: the auxiliary heater may help")
AUX_AS_PUMP = mark("the auxiliary heater as the pump has it")
AUX_PLANNED = mark("the plan uses the auxiliary heater: as the pump has it")

# --- pools ----------------------------------------------------------------------------------

POOL_NO_SHIFTING = mark("no shifting by price: the pool as the pump has it")
POOL_WARMED = mark("cheap hours: the pool warmed toward its top")
POOL_BOTTOM = mark("the pool kept at the bottom of its temperature range")
POOL_PLANNED = mark("the plan heats the pool now, while it is cheap")
POOL_WAITS = mark("the pool kept at the bottom of its temperature range until the plan heats it")
POOL_TOP = mark("the top of its temperature range")
