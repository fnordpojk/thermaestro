"""Rights, named after what they allow. Granted to groups and to users; a token carries a
subset of its user's. Nothing is allowed unless a right says so."""

ALL = "*"


def mark(text: str) -> str:
    """Marks a description for the web UI's catalog: shown translated, kept in English here."""
    return text


PERMISSIONS: dict[str, str] = {
    "points.read": mark("see devices, values and their history"),
    "config.read": mark("see the installation's settings"),
    "config.write": mark("change the installation's settings"),
    "secrets.manage": mark("enter or replace secrets (never read them back)"),
    "plugins.manage": mark("add, change and remove plugin instances"),
    "users.manage": mark("add, change and remove users and their rights"),
    "tokens.own": mark("create and revoke one's own API tokens"),
    "wall_displays.own": mark("make and revoke one's own wall displays, which stay logged in"),
    "audit.read": mark("read the audit log"),
    "intent.temporary.create": mark("make temporary requests: warmer, a bath, a boost"),
    "intent.temporary.create.away": mark("say the house is away until a date"),
    "intent.temporary.create.guests": mark("say there are guests until a date"),
    "intent.handsoff.create": mark("pause control: Thermaestro changes nothing for up to 48 hours"),
    "intent.standing.write": mark("set the permanent intents: comfort ranges, hot water, limits"),
    "intent.levels.write": mark("add, change and remove presets"),
    "intent.ranking.write": mark("change the priority order"),
    "intent.price.write": mark("turn shifting by price on or off"),
    "intent.any.end": mark("end what someone else asked for"),
    "plan.read": mark("see the plan and why"),
    "settings.control": mark("switch controlled settings Off, to Shadow or to Active"),
    "device.write": mark("change a device's settings directly, outside the controlled settings"),
}

MQTT_GROUP = "MQTT"
"""The group whose rights requests over MQTT have: none until the administrator gives
some. The broker isn't trusted to say who sent a message."""

STEP_UP = frozenset(
    {"users.manage", "secrets.manage", "plugins.manage", "settings.control", "device.write"}
)
"""Changes under these rights need the password entered again."""


def allows(granted: frozenset[str], permission: str) -> bool:
    return ALL in granted or permission in granted


def known(permission: str) -> bool:
    return permission == ALL or permission in PERMISSIONS
