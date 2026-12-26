"""The state database: everything set in the UI or learned.

SQLite, with every change in a transaction, so a crash leaves either the old state or
the new, never half of one. Every call runs on one worker thread that owns the
connection, so the event loop never waits on the disk.

The schema is versioned from the first version: each migration runs once, in its own
transaction, and the database records the version it reached.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Self

from pydantic import ValidationError

from .. import clock
from ..files import UnsafePath, check_private_file
from ..reworded import HEATING_REASONS, REWORDED
from .config import Config
from .errors import StoreError, name_fields

log = logging.getLogger(__name__)


def _quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _reworded(column: str) -> str:
    """`column` in the wording its message has now, where it holds one in an older wording."""
    cases = " ".join(f"WHEN {_quoted(old)} THEN {_quoted(new)}" for old, new in REWORDED.items())
    return f"CASE {column} {cases} ELSE {column} END"


_OLD_WORDING = ", ".join(_quoted(old) for old in REWORDED)
_WHY = "json_extract(body, '$.why')"
REWORDING = f"""
    UPDATE learned SET body = json_set(body, '$.why', {_reworded(_WHY)})
    WHERE {_WHY} IN ({_OLD_WORDING});
    UPDATE intents SET body = json_set(body, '$.why', {_reworded(_WHY)})
    WHERE {_WHY} IN ({_OLD_WORDING});
    UPDATE input_checks SET why = {_reworded("why")} WHERE why IN ({_OLD_WORDING});
    UPDATE events SET message = {_reworded("message")} WHERE message IN ({_OLD_WORDING});
    UPDATE occupancy SET why = {_reworded("why")} WHERE why IN ({_OLD_WORDING});
    """  # noqa: S608 (only this code's own messages, quoted)
"""Migration 34: messages stored in an older wording, in the wording they have now, so that
what compares a stored message with the current one (a learned value's reason, whether an
open event changed) still finds it."""


SETTINGS_RENAMING = """
    ALTER TABLE acts RENAME COLUMN lever TO setting;
    DROP INDEX IF EXISTS acts_by_lever;
    CREATE INDEX IF NOT EXISTS acts_by_setting ON acts (setting, t);
    ALTER TABLE claims RENAME COLUMN lever TO setting;
    ALTER TABLE claim_inflight RENAME COLUMN lever TO setting;
    ALTER TABLE claim_unit RENAME COLUMN lever TO setting;
    ALTER TABLE planned RENAME COLUMN lever TO setting;
    UPDATE acts SET op = CASE op WHEN 'engage' THEN 'activate' ELSE 'start' END
    WHERE op IN ('engage', 'fire');
    UPDATE planned SET op = CASE op WHEN 'engage' THEN 'activate' ELSE 'start' END
    WHERE op IN ('engage', 'fire');
    UPDATE claim_inflight SET op = CASE op WHEN 'engage' THEN 'activate' ELSE 'start' END
    WHERE op IN ('engage', 'fire');
    UPDATE events SET kind = 'setting.' || substr(kind, 7) WHERE kind LIKE 'lever.%';
    UPDATE events SET key = 'setting.' || substr(key, 7) WHERE key LIKE 'lever.%';
    UPDATE events
    SET message = replace(message, '%(lever)s', '%(setting)s'),
        args = json_remove(json_set(args, '$.setting', json_extract(args, '$.lever')), '$.lever')
    WHERE json_type(args, '$.lever') IS NOT NULL;
    UPDATE config
    SET body = json_remove(json_set(body, '$.settings', json(json_extract(body, '$.levers'))),
        '$.levers')
    WHERE kind = 'control' AND json_type(body, '$.levers') IS NOT NULL;
    UPDATE config
    SET body = json_remove(
        json_set(body, '$.data.blocks', json(json_extract(body, '$.data.holds'))), '$.data.holds'
    )
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.holds') IS NOT NULL;
    UPDATE described
    SET body = json_remove(
        json_set(body, '$.settings', json((
            SELECT json_group_array(json(CASE json_extract(item.value, '$.kind')
                WHEN 'hold' THEN json_set(item.value, '$.kind', 'block')
                WHEN 'trigger' THEN json_set(item.value, '$.kind', 'one_shot')
                ELSE item.value END))
            FROM json_each(body, '$.levers') AS item
        ))),
        '$.levers'
    )
    WHERE json_type(body, '$.levers') = 'array';
    UPDATE planner_memory
    SET body = json_set(body, '$.effects', json((
        SELECT json_group_array(json(CASE WHEN json_type(item.value, '$.lever') IS NULL
            THEN item.value
            ELSE json_remove(
                json_set(item.value, '$.setting', json_extract(item.value, '$.lever')), '$.lever'
            ) END))
        FROM json_each(body, '$.effects') AS item
    )))
    WHERE json_type(body, '$.effects') = 'array' AND EXISTS (
        SELECT 1 FROM json_each(body, '$.effects') AS item
        WHERE json_type(item.value, '$.lever') IS NOT NULL
    );
    """
"""Migration 39: a controlled setting is a `setting`, no longer a `lever`, wherever one is
stored: columns, operations, kinds, event kinds and keys, and the bodies that name one. A
subquery's result is wrapped in `json()`: under SQLite 3.54 it reaches `json_set` as plain
text, which would store an array as a string."""

FAILSAFE_RENAMING = """
    UPDATE events SET kind = 'setting.failsafe' WHERE kind = 'setting.deadman';
    UPDATE events SET key = 'setting.failsafe:' || substr(key, 17)
    WHERE key LIKE 'setting.deadman:%';
    UPDATE config
    SET body = json_remove(
        json_set(body, '$.data.failsafe_client', json_extract(body, '$.data.deadman_client')),
        '$.data.deadman_client'
    )
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.deadman_client') IS NOT NULL;
    UPDATE config
    SET body = json_remove(
        json_set(body, '$.data.failsafe', json(json_extract(body, '$.data.deadman'))),
        '$.data.deadman'
    )
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.deadman') IS NOT NULL;
    UPDATE config
    SET body = json_remove(
        json_set(body, '$.data.failsafe_reported', json((
            SELECT json_group_object(item.key, json(
                CASE WHEN json_type(item.value, '$.fired') IS NULL
                THEN item.value
                ELSE json_remove(
                    json_set(item.value, '$.triggered', json_extract(item.value, '$.fired')),
                    '$.fired'
                ) END))
            FROM json_each(body, '$.data.deadman_reported') AS item
        ))),
        '$.data.deadman_reported'
    )
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.deadman_reported') = 'object';
    UPDATE config
    SET body = json_remove(
        json_set(
            body, '$.data.failsafe_disarming', json(json_extract(body, '$.data.deadman_disarming'))
        ),
        '$.data.deadman_disarming'
    )
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.deadman_disarming') IS NOT NULL;
    UPDATE config
    SET body = json_remove(
        json_set(
            body, '$.data.failsafe_may_hold', json(json_extract(body, '$.data.deadman_may_hold'))
        ),
        '$.data.deadman_may_hold'
    )
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.deadman_may_hold') IS NOT NULL;
    UPDATE planner_memory
    SET body = json_remove(
        json_set(body, '$.triggered', json(json_extract(body, '$.fired'))), '$.fired'
    )
    WHERE json_type(body, '$.fired') IS NOT NULL;
    UPDATE described
    SET body = json_set(body, '$.nodes', json((
        SELECT json_group_array(json(CASE WHEN json_type(node.value, '$.transport.deadman') IS NULL
            THEN node.value
            ELSE json_remove(
                json_set(
                    node.value,
                    '$.transport.failsafe',
                    json_extract(node.value, '$.transport.deadman')
                ),
                '$.transport.deadman'
            ) END))
        FROM json_each(body, '$.nodes') AS node
    )))
    WHERE json_type(body, '$.nodes') = 'array' AND EXISTS (
        SELECT 1 FROM json_each(body, '$.nodes') AS node
        WHERE json_type(node.value, '$.transport.deadman') IS NOT NULL
    );
    """
"""Migration 41: the fail-safe timeout's names, `deadman` to `failsafe` and `fired` to
`triggered`, wherever they are stored: the events it raised, the Nibe plugin's state, the
planner's memory of one-shot settings started, a described transport."""


def _auxiliary_path(column: str) -> str:
    """`column`, a path or a reference, with the auxiliary heater's node renamed."""
    inner = f"replace({column} || '/', '/addition/', '/auxiliary/')"
    return f"substr({inner}, 1, length({inner}) - 1)"


def _auxiliary_body(column: str) -> str:
    """`column`, JSON, with the auxiliary heater's node renamed in every path it holds."""
    return f"replace(replace({column}, '/addition/', '/auxiliary/'), '/addition\"', '/auxiliary\"')"


_PATHS = "".join(
    f"UPDATE {table} SET {column} = {_auxiliary_path(column)}"  # noqa: S608 - names fixed here
    f" WHERE {column} || '/' LIKE '%/addition/%';\n"
    for table, column in (
        ("history", "point"),
        ("history_15m", "point"),
        ("input_checks", "point"),
        ("acts", "setting"),
        ("planned", "setting"),
        ("claims", "setting"),
        ("claim_inflight", "setting"),
        ("claim_unit", "setting"),
        ("events", "key"),
        ("events", "scope"),
        ("learned", "key"),
        ("learn_events", "scope"),
    )
)
_BODIES = "".join(
    f"UPDATE {table} SET {column} = {_auxiliary_body(column)}"  # noqa: S608 - names fixed here
    f" WHERE instr({column}, '/addition/') OR instr({column}, '/addition\"');\n"
    for table, column in (
        ("act_found", "found"),
        ("planned", "found"),
        ("config", "body"),
        ("described", "body"),
        ("events", "args"),
        ("learned", "body"),
        ("learn_events", "body"),
        ("planner_memory", "body"),
        ("plans", "body"),
        ("intents", "body"),
    )
)
INTENTS_RENAMING = """
    UPDATE intents SET body = json_set(body, '$.kind', CASE json_extract(body, '$.kind')
        WHEN 'hands_off' THEN 'control_paused'
        WHEN 'comfort_band' THEN 'comfort_range'
        WHEN 'cost_stance' THEN 'priority_order'
        WHEN 'hot_water_floor' THEN 'hot_water_minimum'
        WHEN 'addition_policy' THEN 'auxiliary_policy'
        END)
    WHERE json_extract(body, '$.kind') IN
        ('hands_off', 'comfort_band', 'cost_stance', 'hot_water_floor', 'addition_policy');
    UPDATE intents SET body = json_set(body, '$.tier', 'control_paused')
    WHERE json_extract(body, '$.tier') = 'hands_off';
    UPDATE intents
    SET body = json_remove(
        json_set(body, '$.parameters.order', json(json_extract(body, '$.parameters.ranking'))),
        '$.parameters.ranking'
    )
    WHERE json_type(body, '$.parameters.ranking') IS NOT NULL;
    UPDATE intents
    SET body = replace(replace(body, '"level":', '"preset":'), '"levels":', '"presets":')
    WHERE instr(body, '"level":') OR instr(body, '"levels":');
    UPDATE intents
    SET body = replace(replace(body, '"name":"addition"', '"name":"auxiliary"'),
        '"name": "addition"', '"name": "auxiliary"')
    WHERE instr(body, '"name":"addition"') OR instr(body, '"name": "addition"');
    ALTER TABLE levels RENAME TO presets;
    UPDATE events SET kind = 'minimum.broken' WHERE kind = 'floor.broken';
    UPDATE events SET key = 'minimum.broken:' || substr(key, 14) WHERE key LIKE 'floor.broken:%';
    UPDATE events
    SET message = replace(message, '%(floor)s', '%(minimum)s'),
        args = json_remove(json_set(args, '$.minimum', json_extract(args, '$.floor')), '$.floor')
    WHERE json_type(args, '$.floor') IS NOT NULL;
    UPDATE summaries
    SET body = json_remove(json_set(body, '$.minimums', json(json_extract(body, '$.floors'))),
        '$.floors')
    WHERE json_type(body, '$.floors') IS NOT NULL;
    UPDATE plans
    SET body = json_remove(
        json_set(body, '$.stages.minimums', json(json_extract(body, '$.stages.floors'))),
        '$.stages.floors'
    )
    WHERE json_type(body, '$.stages.floors') IS NOT NULL;
    UPDATE learned
    SET body = json_remove(
        json_set(replace(body, '%(addition)s', '%(auxiliary)s'), '$.args.auxiliary',
            json_extract(body, '$.args.addition')),
        '$.args.addition'
    )
    WHERE json_type(body, '$.args.addition') IS NOT NULL;
    UPDATE learn_events SET body = replace(body, '"addition_kwh":', '"auxiliary_kwh":')
    WHERE instr(body, '"addition_kwh":');
    UPDATE described
    SET body = replace(replace(body, '"kind":"addition"', '"kind":"auxiliary"'),
        '"kind": "addition"', '"kind": "auxiliary"')
    WHERE instr(body, '"kind":"addition"') OR instr(body, '"kind": "addition"');
    """
"""Migration 42: the intents' names (control paused, a comfort range, the priority order, a
preset, the hot-water minimum, the auxiliary heater) wherever they are stored, and the
auxiliary heater's node `addition` as `auxiliary` in every path that names it."""


def renamed_rights(names: dict[str, str]) -> str:
    """SQL that renames rights wherever they are granted: to groups, to users, in API
    tokens and in wall displays. Running it again changes nothing."""
    out = []
    for old, new in names.items():
        o, n = _quoted(old), _quoted(new)
        for table, who in (("group_permissions", "group_name"), ("user_permissions", "user_id")):
            out.append(
                f"INSERT OR IGNORE INTO {table} ({who}, permission)"  # noqa: S608 - names fixed here
                f" SELECT {who}, {n} FROM {table} WHERE permission = {o};"
                f" DELETE FROM {table} WHERE permission = {o};"
            )
        for table in ("tokens", "displays"):
            out.append(
                f"UPDATE {table} SET permissions = (SELECT json_group_array("  # noqa: S608
                f"CASE item.value WHEN {o} THEN {n} ELSE item.value END)"
                f" FROM json_each({table}.permissions) AS item)"
                f" WHERE EXISTS (SELECT 1 FROM json_each({table}.permissions) WHERE value = {o});"
            )
    return "\n".join(out) + "\n"


FAILED_REWORDED = {
    "Keeping a plugin's restart in the audit log": "Recording a plugin's restart in the audit log",
    "Keeping what a plugin described": "Storing what a plugin described",
    "Keeping forecasts to score them": "Storing forecasts to score them",
    "Keeping how often each sensor reports": "Storing how often each sensor reports",
    "Keeping the round's decisions": "Storing the round's decisions",
    "Weighing whether anyone is home": "Assessing whether anyone is home",
    "Putting a setting back": "Restoring a setting",
    "The watchdog putting the settings back": "The watchdog restoring the settings",
}
"""What was being done when a step failed, as a failure event names it (`what_label`)."""
REASONS_REWORDED = {
    "the pump's own hot-water charges blocked": (
        "the hot-water charges the pump starts by itself are blocked"
    ),
    "control is paused: the pump runs on its own settings": (
        "control is paused: the pump runs on its built-in control"
    ),
    "no cost/comfort balance: the pump's built-in offset": (
        "shifting by price is off: the pump's built-in offset"
    ),
}
"""Parts of the planners' reasons, as they appear in a reason stored in English and in its
parts (JSON, where none of these needs escaping)."""


def _reasons_reworded(table: str, column: str) -> str:
    replaced = column
    for old, new in REASONS_REWORDED.items():
        replaced = f"replace({replaced}, {_quoted(old)}, {_quoted(new)})"
    found = " OR ".join(f"instr({column}, {_quoted(old)})" for old in REASONS_REWORDED)
    return f"UPDATE {table} SET {column} = {replaced} WHERE {found};\n"  # noqa: S608


def _order_named(table: str, column: str) -> str:
    old, new = _quoted('"Cost stance"'), _quoted('"Priority order"')
    return (
        f"UPDATE {table} SET {column} = replace({column}, {old}, {new})"  # noqa: S608
        f" WHERE instr({column}, {old});\n"
    )


_WHAT = "json_extract(args, '$.what_label')"
TERMS_REWORDING = (
    f"UPDATE events SET args = json_set(args, '$.what_label', CASE {_WHAT} "  # noqa: S608
    + " ".join(f"WHEN {_quoted(old)} THEN {_quoted(new)}" for old, new in FAILED_REWORDED.items())
    + f" END) WHERE {_WHAT} IN ({', '.join(_quoted(old) for old in FAILED_REWORDED)});\n"
    + "".join(
        _reasons_reworded(table, column)
        for table, column in (
            ("planned", "why"),
            ("planned_said", "said"),
            ("acts", "why"),
            ("act_said", "said"),
        )
    )
    + "".join(
        _order_named(table, column)
        for table, column in (("intents", "body"), ("events", "args"), ("summaries", "body"))
    )
    + """
    UPDATE learned
    SET body = json_remove(
        json_set(body, '$.args.observed', json_extract(body, '$.args.seen')), '$.args.seen'
    )
    WHERE json_type(body, '$.args.seen') IS NOT NULL;
    """
)
"""Migration 46: messages still in the words the terms replaced, where they are stored:
what failed, the planners' reasons, and the priority order's name; and the value a learned
COP's reason names, which was still stored as `seen` after migration 45."""


HOUSE_MODELS = ("house.model", "house.household")
"""The learned values that hold a house model."""


def _house_by_median(connection: sqlite3.Connection) -> None:
    """Migration 48: a learned house model is three lags' fits (`fits`), so a stored one is
    its single fit, until the learner fits it again; a stored day's room is the rooms' median
    (`learn.heating.rooms_by_median`); and a fit that left the house's range is no longer
    said so, as none can now."""
    from ..learn.heating import rooms_by_median
    from ..learn.house import NO_HOUSE

    names = ", ".join(_quoted(n) for n in HOUSE_MODELS)
    for path in ("$.value", "$.validated"):
        connection.execute(
            f"UPDATE learned SET body = json_set(body, '{path}', json_object("  # noqa: S608
            f"'fits', json_array(json(json_extract(body, '{path}'))),"
            f" 'error', coalesce(json_extract(body, '{path}.error'), 0.0)))"
            f" WHERE json_extract(body, '$.name') IN ({names})"
            f" AND json_type(body, '{path}') = 'object'"
            f" AND json_type(body, '{path}.fits') IS NULL"
        )
    connection.execute(
        "UPDATE learned SET body = json_set(body, '$.why', ?, '$.args', json('{}'))"
        " WHERE json_extract(body, '$.why') = ?",
        (NO_HOUSE, "The fit gives a time constant of %(tau)s hours, which isn't a house's."),
    )
    rooms_by_median(connection)


HEATING_ENGLISH: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r" °C: (?:more|less) heat(?=;|$)"), " °C"),
    (
        re.compile(r"(below|above) its comfort range: (?:more|less) heat(?=;|$)"),
        r"\1 its comfort range",
    ),
    (re.compile(r"\bmore heat, to keep the rooms near "), "keeping the rooms near "),
    (re.compile(r"\bless heat: the rooms stay near "), "keeping the rooms near "),
    (re.compile(r"\bcheap hours: warming "), "cheap hours: steering "),
    (
        re.compile(r"\bexpensive hours: letting (.+?) drift to (\S+ °C, low in its comfort range)"),
        r"expensive hours: steering \1 toward \2",
    ),
    (
        re.compile(r"\bcheap hour: the heat raised \S+ ahead of more expensive ones"),
        "cheap hour, ahead of more expensive ones",
    ),
    (
        re.compile(r"\bexpensive hour: the heat lowered \S+, made up in cheaper ones"),
        "expensive hour, made up in cheaper ones",
    ),
    (re.compile(r"\ban average hour: normal heat\b"), "an average hour"),
    (
        re.compile(
            r"(?:^|(?<=; ))\S+ for the (\S+ °C expected in \S+ hours),"
            r" as the floor or radiators take that long"
        ),
        r"\1, and the heat takes about that long to show",
    ),
)
"""The heating reasons reworded on 2026-12-16, as a reason stored in English says them: each
part as `REWORDED` has it now."""


def _heating_reasons(connection: sqlite3.Connection) -> None:
    """Migration 49: the heating reasons as reworded, where the planners' decisions and the
    changes asked are stored, in English and in parts. A room above its range no longer says
    "less heat" whatever the offset: what a change does is a part of its own, and only new
    decisions have it."""
    # The weather's part always follows a part with "heat" in it.
    found = " OR ".join(f"{{c}} LIKE '%{w}%'" for w in ("heat", "warming", "drift to"))
    for table, said_table, key in (
        ("planned", "planned_said", "planned"),
        ("acts", "act_said", "act"),
    ):
        rows = connection.execute(
            f"SELECT id, why FROM {table} WHERE {found.format(c='why')}"  # noqa: S608 - fixed here
        ).fetchall()
        for row_id, why in rows:
            new = why
            for pattern, replacement in HEATING_ENGLISH:
                new = pattern.sub(replacement, new)
            if new != why:
                connection.execute(f"UPDATE {table} SET why = ? WHERE id = ?", (new, row_id))  # noqa: S608
        rows = connection.execute(
            f"SELECT {key}, said FROM {said_table} WHERE {found.format(c='said')}"  # noqa: S608
        ).fetchall()
        for row_id, said in rows:
            parts = json.loads(said)
            changed = False
            for p in parts:
                if isinstance(p, list) and p and isinstance(p[0], str) and p[0] in HEATING_REASONS:
                    p[0] = HEATING_REASONS[p[0]]
                    changed = True
            if changed:
                connection.execute(
                    f"UPDATE {said_table} SET said = ? WHERE {key} = ?",  # noqa: S608
                    (json.dumps(parts), row_id),  # as the planner and the executor store it
                )


MIGRATIONS: tuple[str | Callable[[sqlite3.Connection], None], ...] = (
    # 1: settings, one JSON document per kind and id
    """
    CREATE TABLE settings (
        kind TEXT NOT NULL,
        id TEXT NOT NULL,
        body TEXT NOT NULL CHECK (json_valid(body)),
        updated TEXT NOT NULL,
        PRIMARY KEY (kind, id)
    ) STRICT;
    """,
    # 2: value history: samples as they came, and 15-minute aggregates stored longer
    """
    CREATE TABLE history (
        instance TEXT NOT NULL,
        point TEXT NOT NULL,
        t REAL NOT NULL,
        value REAL,
        text TEXT,
        quality TEXT NOT NULL,
        PRIMARY KEY (instance, point, t)
    ) STRICT, WITHOUT ROWID;
    CREATE TABLE history_15m (
        instance TEXT NOT NULL,
        point TEXT NOT NULL,
        slot REAL NOT NULL,
        min REAL NOT NULL,
        mean REAL NOT NULL,
        max REAL NOT NULL,
        last REAL NOT NULL,
        n INTEGER NOT NULL,
        PRIMARY KEY (instance, point, slot)
    ) STRICT, WITHOUT ROWID;
    """,
    # 3: accounts: users, groups and their rights, sessions, API tokens
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password TEXT NOT NULL,
        created REAL NOT NULL,
        failures INTEGER NOT NULL DEFAULT 0,
        locked_until REAL NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0
    ) STRICT;
    CREATE TABLE groups (name TEXT PRIMARY KEY) STRICT;
    CREATE TABLE group_permissions (
        group_name TEXT NOT NULL REFERENCES groups (name) ON DELETE CASCADE,
        permission TEXT NOT NULL,
        PRIMARY KEY (group_name, permission)
    ) STRICT;
    CREATE TABLE user_groups (
        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        group_name TEXT NOT NULL REFERENCES groups (name) ON DELETE CASCADE,
        PRIMARY KEY (user_id, group_name)
    ) STRICT;
    CREATE TABLE user_permissions (
        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        permission TEXT NOT NULL,
        PRIMARY KEY (user_id, permission)
    ) STRICT;
    CREATE TABLE sessions (
        hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        created REAL NOT NULL,
        last_seen REAL NOT NULL,
        expires REAL NOT NULL,
        confirmed REAL NOT NULL,
        source TEXT,
        agent TEXT
    ) STRICT;
    CREATE TABLE tokens (
        id INTEGER PRIMARY KEY,
        hash TEXT NOT NULL UNIQUE,
        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        permissions TEXT NOT NULL CHECK (json_valid(permissions)),
        created REAL NOT NULL,
        expires REAL NOT NULL,
        last_used REAL
    ) STRICT;
    INSERT INTO groups (name) VALUES ('Administrators'), ('Household'), ('Viewers');
    INSERT INTO group_permissions (group_name, permission) VALUES
        ('Administrators', '*'),
        ('Household', 'points.read'),
        ('Viewers', 'points.read');
    """,
    # 4: each user's language and formats
    """
    ALTER TABLE users ADD COLUMN preferences TEXT NOT NULL DEFAULT '{}'
        CHECK (json_valid(preferences));
    """,
    # 5: series: prices, rules and forecasts, interval by interval, the latest revision
    """
    CREATE TABLE intervals (
        instance TEXT NOT NULL,
        series TEXT NOT NULL,
        start REAL NOT NULL,
        end REAL NOT NULL,
        value REAL NOT NULL,
        unit TEXT NOT NULL,
        vat TEXT NOT NULL,
        status TEXT NOT NULL,
        revision INTEGER NOT NULL,
        published REAL,
        source TEXT,
        why TEXT,
        PRIMARY KEY (instance, series, start)
    ) STRICT, WITHOUT ROWID;
    """,
    # 6: forecasts stored at fixed lead times, and what was measured then, for scoring
    """
    CREATE TABLE forecast_leads (
        source TEXT NOT NULL,
        quantity TEXT NOT NULL,
        valid REAL NOT NULL,
        lead INTEGER NOT NULL,
        value REAL NOT NULL,
        made REAL NOT NULL,
        observed REAL,
        PRIMARY KEY (source, quantity, valid, lead)
    ) STRICT, WITHOUT ROWID;
    """,
    # 7: the broker's Home Assistant discovery switch became a setting of its own
    """
    UPDATE settings SET body = json_remove(body, '$.discovery') WHERE kind = 'mqtt';
    """,
    # 8: price layers lose the "remainder" a short-lived release stored; the price stack
    # now splits a supplier's total itself. A remainder layer was a supplier's total that
    # includes VAT, so it is that again, and VAT is no longer charged on it. The list is
    # passed through json(): a subquery's result reaches json_set as text, which newer
    # SQLite stores as a string, not an array.
    """
    UPDATE settings SET body = json_set(body, '$.applies_to', json((
        SELECT json_group_array(item.value)
        FROM json_each(settings.body, '$.applies_to') AS item
        WHERE item.value NOT IN (
            SELECT layer.id FROM settings AS layer
            WHERE layer.kind = 'price.layer'
            AND json_extract(layer.body, '$.source') = 'remainder'
        )
    )))
    WHERE kind = 'price.vat';
    UPDATE settings
    SET body = json_set(body, '$.source', 'series', '$.vat', 'incl')
    WHERE kind = 'price.layer' AND json_extract(body, '$.source') = 'remainder';
    UPDATE settings SET body = json_remove(body, '$.minus') WHERE kind = 'price.layer';
    """,
    # 9: the write path: each controlled setting Thermaestro takes control of, with what it
    # was found at, and every change made or, in Shadow, decided. (IF NOT EXISTS: tests
    # replay migrations on a newer database by setting its version back.)
    """
    CREATE TABLE IF NOT EXISTS claims (
        lever TEXT PRIMARY KEY,
        claimed REAL NOT NULL,
        baseline TEXT CHECK (baseline IS NULL OR json_valid(baseline)),
        mode TEXT NOT NULL,
        held INTEGER NOT NULL DEFAULT 0,
        last TEXT CHECK (last IS NULL OR json_valid(last)),
        last_t REAL,
        drift TEXT
    ) STRICT;
    CREATE TABLE IF NOT EXISTS acts (
        id INTEGER PRIMARY KEY,
        t REAL NOT NULL,
        lever TEXT NOT NULL,
        op TEXT NOT NULL,
        params TEXT NOT NULL CHECK (json_valid(params)),
        who TEXT NOT NULL,
        why TEXT,
        mode TEXT NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT
    ) STRICT;
    CREATE INDEX IF NOT EXISTS acts_by_lever ON acts (lever, t);
    """,
    # 10: what the household wants: intents and the presets they name; and the household's
    # right to make temporary requests and to see the plan.
    """
    CREATE TABLE IF NOT EXISTS intents (
        id TEXT PRIMARY KEY,
        body TEXT NOT NULL CHECK (json_valid(body)),
        state TEXT NOT NULL,
        created REAL NOT NULL,
        ended REAL
    ) STRICT;
    CREATE INDEX IF NOT EXISTS intents_open ON intents (ended);
    CREATE TABLE IF NOT EXISTS levels (
        id TEXT PRIMARY KEY,
        body TEXT NOT NULL CHECK (json_valid(body))
    ) STRICT;
    INSERT OR IGNORE INTO group_permissions (group_name, permission)
        SELECT 'Household', granted.value
        FROM json_each('["intent.temporary.create", "intent.temporary.create.away",
            "intent.temporary.create.guests", "plan.read"]') AS granted
        WHERE EXISTS (SELECT 1 FROM groups WHERE name = 'Household');
    """,
    # 11: how often each sensor reports: its longest silence each day, so one that reports
    # seldom isn't taken for stale
    """
    CREATE TABLE IF NOT EXISTS sensor_silences (
        sensor TEXT NOT NULL,
        day INTEGER NOT NULL,
        longest REAL NOT NULL,
        PRIMARY KEY (sensor, day)
    ) STRICT, WITHOUT ROWID;
    """,
    # 12: emitters stop coming from Nibe's flow preset (47442), which stays at its factory
    # "radiator" on most pumps and says nothing about the house; setup asks instead
    """
    UPDATE settings SET body = json_set(body, '$.emitters', json('{}')) WHERE kind = 'home';
    """,
    # 13: the group whose rights requests over MQTT have; none until the administrator
    # gives some
    """
    INSERT OR IGNORE INTO groups (name) VALUES ('MQTT');
    """,
    # 14: wall displays: a link that opens once logs a browser in for good, with the rights
    # chosen for it; its session is marked as the display's
    """
    CREATE TABLE IF NOT EXISTS displays (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        permissions TEXT NOT NULL CHECK (json_valid(permissions)),
        created REAL NOT NULL,
        link_hash TEXT UNIQUE,
        link_expires REAL,
        opened REAL
    ) STRICT;
    CREATE TABLE IF NOT EXISTS display_sessions (
        session TEXT PRIMARY KEY REFERENCES sessions (hash) ON DELETE CASCADE,
        display INTEGER NOT NULL REFERENCES displays (id) ON DELETE CASCADE
    ) STRICT;
    """,
    # 15: what the device showed when a change was asked (in Shadow, would have been made),
    # to compare with what was asked: the point it is checked by and those it writes
    """
    CREATE TABLE IF NOT EXISTS act_found (
        act INTEGER PRIMARY KEY REFERENCES acts (id) ON DELETE CASCADE,
        found TEXT NOT NULL CHECK (json_valid(found))
    ) STRICT;
    """,
    # 16: underfloor heating splits into a light floor and a slab; what was answered as
    # underfloor heating meant a slab and becomes one, marked to be checked
    """
    UPDATE settings SET body = json_set(
        body,
        '$.check_emitters',
        json((
            SELECT json_group_array(key) FROM json_each(body, '$.emitters')
            WHERE value IN ('floor', 'radiators_and_floor')
        ))
    )
    WHERE kind = 'home' AND EXISTS (
        SELECT 1 FROM json_each(body, '$.emitters') WHERE value IN ('floor', 'radiators_and_floor')
    );
    UPDATE settings SET body = json_set(
        body,
        '$.emitters',
        json((
            SELECT json_group_object(
                key,
                CASE value
                    WHEN 'floor' THEN 'slab'
                    WHEN 'radiators_and_floor' THEN 'radiators_and_slab'
                    ELSE value
                END
            )
            FROM json_each(body, '$.emitters')
        ))
    )
    WHERE kind = 'home' AND EXISTS (
        SELECT 1 FROM json_each(body, '$.emitters') WHERE value IN ('floor', 'radiators_and_floor')
    );
    """,
    # 17: what has been learned, so a restart keeps it; and whether each input a learner
    # would use behaved as its quantity would
    """
    CREATE TABLE IF NOT EXISTS learned (
        key TEXT PRIMARY KEY,
        body TEXT NOT NULL CHECK (json_valid(body)),
        updated REAL NOT NULL
    ) STRICT;
    CREATE TABLE IF NOT EXISTS input_checks (
        instance TEXT NOT NULL,
        point TEXT NOT NULL,
        verdict TEXT NOT NULL,
        why TEXT NOT NULL,
        args TEXT NOT NULL CHECK (json_valid(args)),
        checked REAL NOT NULL,
        PRIMARY KEY (instance, point)
    ) STRICT, WITHOUT ROWID;
    """,
    # 18: what the learners found, as events: a tank's charges and draws, and each day read
    """
    CREATE TABLE IF NOT EXISTS learn_events (
        scope TEXT NOT NULL,
        kind TEXT NOT NULL,
        t REAL NOT NULL,
        body TEXT NOT NULL CHECK (json_valid(body)),
        PRIMARY KEY (scope, kind, t)
    ) STRICT, WITHOUT ROWID;
    """,
    # 19: what each plugin last described of its devices, so an export can carry it
    """
    CREATE TABLE IF NOT EXISTS described (
        instance TEXT PRIMARY KEY,
        body TEXT NOT NULL CHECK (json_valid(body)),
        updated REAL NOT NULL
    ) STRICT;
    """,
    # 20: what each planner decided in a round, the one driving and the one alongside it; and
    # the optimizer's plans, to show ahead and to check against what came
    """
    CREATE TABLE IF NOT EXISTS planned (
        id INTEGER PRIMARY KEY,
        t REAL NOT NULL,
        planner TEXT NOT NULL,
        driving INTEGER NOT NULL,
        lever TEXT NOT NULL,
        op TEXT NOT NULL,
        params TEXT NOT NULL CHECK (json_valid(params)),
        rank INTEGER NOT NULL,
        why TEXT NOT NULL,
        found TEXT CHECK (found IS NULL OR json_valid(found))
    ) STRICT;
    CREATE INDEX IF NOT EXISTS planned_by_time ON planned (t);
    CREATE TABLE IF NOT EXISTS plans (
        t REAL PRIMARY KEY,
        driving INTEGER NOT NULL,
        body TEXT NOT NULL CHECK (json_valid(body))
    ) STRICT;
    """,
    # 21: events, raised once and cleared once: what a person may want to know
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY,
        key TEXT NOT NULL,
        kind TEXT NOT NULL,
        scope TEXT NOT NULL,
        audience TEXT NOT NULL,
        principal TEXT,
        message TEXT NOT NULL,
        args TEXT NOT NULL CHECK (json_valid(args)),
        raised REAL NOT NULL,
        changed REAL NOT NULL,
        cleared REAL
    ) STRICT;
    CREATE UNIQUE INDEX IF NOT EXISTS events_open ON events (key) WHERE cleared IS NULL;
    CREATE INDEX IF NOT EXISTS events_by_time ON events (raised);
    """,
    # 22: the daily summaries, one for each day
    """
    CREATE TABLE IF NOT EXISTS summaries (
        day TEXT PRIMARY KEY,
        made REAL NOT NULL,
        body TEXT NOT NULL CHECK (json_valid(body))
    ) STRICT, WITHOUT ROWID;
    """,
    # 23: notifications: what each person turned on, and every one sent, failed or held back
    """
    CREATE TABLE IF NOT EXISTS notifications (
        user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
        body TEXT NOT NULL CHECK (json_valid(body))
    ) STRICT;
    CREATE TABLE IF NOT EXISTS notified (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        t REAL NOT NULL,
        channel TEXT NOT NULL,
        event TEXT NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT
    ) STRICT;
    CREATE INDEX IF NOT EXISTS notified_by_user ON notified (user_id, t);
    """,
    # 24: summaries made before the pump had described itself (no compressor starts, which
    # every pump has), made again from the history once Thermaestro runs
    """
    DELETE FROM summaries WHERE json_extract(body, '$.starts') IS NULL;
    """,
    # 25: the planner's memory between rounds, so a restart carries on from it
    """
    CREATE TABLE IF NOT EXISTS planner_memory (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        kept REAL NOT NULL,
        body TEXT NOT NULL CHECK (json_valid(body))
    ) STRICT;
    """,
    # 26: the COP's runs, stored with only the minutes the water's reading was good: a charge
    # counted as half its length. Read again from the raw history.
    """
    DELETE FROM learn_events WHERE kind IN ('cop_day', 'cop_charge', 'cop_hour');
    """,
    # 27: the house's days still in the raw history (14 days), stored with hours the outdoor
    # reference missed though the pump's built-in sensor had them: read again
    """
    DELETE FROM learn_events
    WHERE kind = 'house_day' AND t >= CAST(strftime('%s', 'now') AS REAL) - 14 * 86400;
    """,
    # 28: a change sent whose fate isn't known yet, stored with its controlled setting's
    # claim until it is: a process that stops meanwhile knows the device may have taken it
    """
    CREATE TABLE IF NOT EXISTS claim_inflight (
        lever TEXT PRIMARY KEY,
        op TEXT NOT NULL,
        params TEXT NOT NULL CHECK (json_valid(params))
    ) STRICT;
    """,
    # 29: the identity of the device on which Thermaestro took control of each controlled
    # setting, so a setting isn't restored to a value found on another device
    """
    CREATE TABLE IF NOT EXISTS claim_unit (
        lever TEXT PRIMARY KEY,
        identity TEXT NOT NULL CHECK (json_valid(identity))
    ) STRICT;
    """,
    # 30: the periodic increase as observed by its top against the mode's stop, which
    # ordinary charges reach once the mode changes: observed again from its own stop
    """
    DELETE FROM learned WHERE key LIKE 'tank.periodic@%';
    """,
    # 31: a validation that remained valid for lack of data put the newest value in use,
    # values added since it was validated among them; which those were isn't known:
    # evaluated again
    """
    UPDATE learned SET body = json_set(
        body,
        '$.state', 'learning',
        '$.why', 'An earlier version kept this proof for values it may not have tested: '
            || 'it is judged again.',
        '$.args', json('{}')
    )
    WHERE json_extract(body, '$.why') = 'Proved when last judged, %(seen)s; too little '
            || 'since to judge it again.'
      AND json_type(body, '$.proved') IS NULL;
    """,
    # 32: whether anyone is home, as concluded from the evidence: each conclusion, stored
    """
    CREATE TABLE IF NOT EXISTS occupancy (
        id INTEGER PRIMARY KEY,
        concluded REAL NOT NULL,
        began REAL,
        state TEXT NOT NULL CHECK (state IN ('home', 'away', 'unknown')),
        why TEXT NOT NULL,
        args TEXT NOT NULL CHECK (json_valid(args))
    ) STRICT;
    CREATE INDEX IF NOT EXISTS occupancy_by_time ON occupancy (concluded);
    """,
    # 33: VAT's list of layers as migration 8 stored it before its fix, where SQLite 3.54
    # made it a string holding the list: the list again. A string that isn't a list stays.
    """
    UPDATE settings
    SET body = json_set(body, '$.applies_to', json(json_extract(body, '$.applies_to')))
    WHERE kind = 'price.vat'
      AND json_type(body, '$.applies_to') = 'text'
      AND CASE WHEN json_valid(json_extract(body, '$.applies_to'))
          THEN json_type(json_extract(body, '$.applies_to')) END = 'array';
    """,
    # 34: messages stored in their earlier wording, in the wording they have now
    REWORDING,
    # 35: a decision's reason in parts, each a message and its values, so that every reader
    # is told why in their own language; earlier rows have only the English text
    """
    CREATE TABLE IF NOT EXISTS planned_said (
        planned INTEGER PRIMARY KEY REFERENCES planned (id) ON DELETE CASCADE,
        said TEXT NOT NULL CHECK (json_valid(said))
    ) STRICT;
    CREATE TABLE IF NOT EXISTS act_said (
        act INTEGER PRIMARY KEY REFERENCES acts (id) ON DELETE CASCADE,
        said TEXT NOT NULL CHECK (json_valid(said))
    ) STRICT;
    """,
    # 36: the cost/comfort balance became a switch on price's row in the priority order:
    # above 0 is on. Its right is renamed wherever it is granted.
    """
    UPDATE intents
    SET body = json_remove(
        json_set(
            body,
            '$.parameters.price',
            json(CASE WHEN json_extract(body, '$.parameters.slider') > 0
                THEN 'true' ELSE 'false' END)
        ),
        '$.parameters.slider'
    )
    WHERE json_extract(body, '$.kind') = 'cost_stance'
      AND json_type(body, '$.parameters.slider') IS NOT NULL;
    INSERT OR IGNORE INTO group_permissions (group_name, permission)
        SELECT group_name, 'intent.price.write' FROM group_permissions
        WHERE permission = 'intent.slider.write';
    DELETE FROM group_permissions WHERE permission = 'intent.slider.write';
    INSERT OR IGNORE INTO user_permissions (user_id, permission)
        SELECT user_id, 'intent.price.write' FROM user_permissions
        WHERE permission = 'intent.slider.write';
    DELETE FROM user_permissions WHERE permission = 'intent.slider.write';
    UPDATE tokens SET permissions = (
        SELECT json_group_array(
            CASE item.value WHEN 'intent.slider.write' THEN 'intent.price.write'
            ELSE item.value END
        ) FROM json_each(tokens.permissions) AS item
    ) WHERE EXISTS (
        SELECT 1 FROM json_each(tokens.permissions) WHERE value = 'intent.slider.write'
    );
    UPDATE displays SET permissions = (
        SELECT json_group_array(
            CASE item.value WHEN 'intent.slider.write' THEN 'intent.price.write'
            ELSE item.value END
        ) FROM json_each(displays.permissions) AS item
    ) WHERE EXISTS (
        SELECT 1 FROM json_each(displays.permissions) WHERE value = 'intent.slider.write'
    );
    """,
    # 37: the installation's configuration is `config`, since "settings" are the controlled
    # settings of devices; its rights with it. (Below this version the table is `settings`,
    # which the migrations before this one name.)
    "ALTER TABLE settings RENAME TO config;\n"
    + renamed_rights({"settings.read": "config.read", "settings.write": "config.write"}),
    # 38: a plugin instance's own configuration is its `config`
    """
    UPDATE config
    SET body = json_remove(
        json_set(body, '$.config', json(json_extract(body, '$.settings'))), '$.settings'
    )
    WHERE kind = 'plugin' AND json_type(body, '$.settings') IS NOT NULL;
    """,
    # 39: a controlled setting is a `setting`, no longer a `lever`: in columns, operations,
    # kinds, event kinds and keys, stored bodies and the right to control them
    SETTINGS_RENAMING + renamed_rights({"levers.control": "settings.control"}),
    # 40: a block that is on is `active`, no longer `held`
    """
    ALTER TABLE claims RENAME COLUMN held TO active;
    UPDATE planner_memory
    SET body = json_remove(
        json_set(body, '$.active_since', json(json_extract(body, '$.held_since'))), '$.held_since'
    )
    WHERE json_type(body, '$.held_since') IS NOT NULL;
    """,
    # 41: the fail-safe timeout is `failsafe`, and what it did `triggered`
    FAILSAFE_RENAMING,
    # 42: the intents' names, and the auxiliary heater's node, as the terms have them
    INTENTS_RENAMING
    + _PATHS
    + _BODIES
    + renamed_rights(
        {
            "intent.handsoff.create": "intent.pause.create",
            "intent.levels.write": "intent.presets.write",
            "intent.ranking.write": "intent.order.write",
        }
    ),
    # 43: the optimizer's last stage is `closeness` (to a comfort range's middle)
    """
    UPDATE plans
    SET body = json_remove(
        json_set(body, '$.stages.closeness', json(json_extract(body, '$.stages.slider'))),
        '$.stages.slider'
    )
    WHERE json_type(body, '$.stages.slider') IS NOT NULL;
    """,
    # 44: a learned value that beat its baseline is `validated`, no longer `proved`
    """
    UPDATE learned SET body = json_set(body, '$.state', 'validated')
    WHERE json_extract(body, '$.state') = 'proved';
    UPDATE learned
    SET body = json_remove(
        json_set(body, '$.validated', json(json_extract(body, '$.proved'))), '$.proved'
    )
    WHERE json_type(body, '$.proved') IS NOT NULL;
    """,
    # 45: what was `kept` is stored, what was `seen` observed: the planner's memory's time
    # stored, and the value a learned value's or an input check's reason names
    """
    ALTER TABLE planner_memory RENAME COLUMN kept TO stored;
    UPDATE learned
    SET body = json_remove(
        json_set(replace(body, '%(seen)s', '%(observed)s'), '$.args.observed',
            json_extract(body, '$.args.seen')),
        '$.args.seen'
    )
    WHERE json_type(body, '$.args.seen') IS NOT NULL;
    UPDATE input_checks
    SET why = replace(why, '%(seen)s', '%(observed)s'),
        args = json_remove(json_set(args, '$.observed', json_extract(args, '$.seen')), '$.seen')
    WHERE json_type(args, '$.seen') IS NOT NULL;
    """,
    # 46: messages still in the words the terms replaced, where they are stored
    TERMS_REWORDING,
    # 47: the last stored values in the replaced words: an act's outcome `not_retained` and
    # the planner's memory of one, the event kind `setting.released`, and the fail-safe
    # timeout's outcome `restored` in a plugin's reports not yet acknowledged
    """
    UPDATE acts SET outcome = 'not_retained' WHERE outcome = 'not_kept';
    UPDATE planner_memory
    SET body = json_remove(
        json_set(body, '$.not_retained', json(json_extract(body, '$.not_kept'))), '$.not_kept'
    )
    WHERE json_type(body, '$.not_kept') IS NOT NULL;
    UPDATE events SET kind = 'setting.released' WHERE kind = 'setting.let_go';
    UPDATE events SET key = 'setting.released:' || substr(key, 16)
    WHERE substr(key, 1, 15) = 'setting.let_go:';
    UPDATE config
    SET body = json_set(body, '$.data.failsafe_reported', json((
        SELECT json_group_object(item.key, json(
            CASE WHEN json_extract(item.value, '$.outcome') = 'put_back'
            THEN json_set(item.value, '$.outcome', 'restored')
            ELSE item.value END))
        FROM json_each(body, '$.data.failsafe_reported') AS item
    )))
    WHERE kind = 'plugin_state' AND json_type(body, '$.data.failsafe_reported') = 'object'
      AND EXISTS (
        SELECT 1 FROM json_each(body, '$.data.failsafe_reported') AS item
        WHERE json_extract(item.value, '$.outcome') = 'put_back'
      );
    """,
    # 48: the house model is three lags' fits, and a stored day's room the rooms' median
    _house_by_median,
    # 49: the heating reasons say what a change does
    _heating_reasons,
    # 50: when the write path last ran, so a start knows how long it was away
    """
    CREATE TABLE IF NOT EXISTS core_alive (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        at REAL NOT NULL
    ) STRICT;
    """,
    # 51: requests that may still reach a device, apart from what it holds; one in flight may
    """
    CREATE TABLE IF NOT EXISTS claim_outstanding (
        id INTEGER PRIMARY KEY,
        setting TEXT NOT NULL,
        op TEXT NOT NULL,
        params TEXT NOT NULL
    ) STRICT;
    INSERT INTO claim_outstanding (setting, op, params)
    SELECT setting, op, params FROM claim_inflight
    WHERE op IN ('set', 'feed', 'activate', 'release');
    """,
)
VERSION = len(MIGRATIONS)

RENAMED: dict[int, dict[str, str]] = {
    37: {"settings": "config", "settings.read": "config.read", "settings.write": "config.write"},
    38: {"plugin settings": "plugin config"},
    39: {
        "lever": "setting",
        "levers": "settings",
        "lever.*": "setting.*",
        "levers.control": "settings.control",
        "hold": "block",
        "holds": "blocks",
        "trigger": "one_shot",
        "engage": "activate",
        "fire": "start",
    },
    40: {"held": "active", "held_since": "active_since"},
    41: {
        "deadman": "failsafe",
        "deadman.fired": "failsafe.triggered",
        "setting.deadman": "setting.failsafe",
        "fired": "triggered",
        "silent": "offline",
    },
    42: {
        "hands_off": "control_paused",
        "intent.handsoff.create": "intent.pause.create",
        "comfort_band": "comfort_range",
        "level": "preset",
        "levels": "presets",
        "intent.levels.write": "intent.presets.write",
        "cost_stance": "priority_order",
        "ranking": "order",
        "intent.ranking.write": "intent.order.write",
        "hot_water_floor": "hot_water_minimum",
        "floor.broken": "minimum.broken",
        "floors": "minimums",
        "addition_policy": "auxiliary_policy",
        "addition": "auxiliary",
    },
    43: {
        "slider": "closeness",
        "/plan/beside": "/plan/alongside",
        "plan_beside.read": "plan_alongside.read",
        "checking in": "running",
    },
    44: {"proved": "validated", "judged": "evaluated"},
    45: {"kept": "stored", "seen": "observed"},
    47: {
        "not_kept": "not_retained",
        "setting.let_go": "setting.released",
        "put_back": "restored",
        "not_put_back": "unrestored",
    },
}
"""What each renaming migration renamed, old name to new: the audit log, which is never
rewritten, gets one entry with these on the start where they run, so its older entries can
be read."""


def renamed_since(version: int) -> dict[str, str]:
    """The renames done by the migrations after `version`, old name to new; none for a
    database that was just made."""
    out: dict[str, str] = {}
    for done in range(version + 1, VERSION + 1) if version else ():
        out.update(RENAMED.get(done, {}))
    return out


class Transaction:
    """The database inside one transaction. Only for the function given to `run`."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection

    def get[S: Config](self, model: type[S], id: str = "") -> S | None:
        row = self._db.execute(
            "SELECT body FROM config WHERE kind = ? AND id = ?", (model.kind, id)
        ).fetchone()
        return None if row is None else _load(model, id, row[0])

    def all[S: Config](self, model: type[S]) -> dict[str, S]:
        rows = self._db.execute(
            "SELECT id, body FROM config WHERE kind = ? ORDER BY id", (model.kind,)
        )
        return {id: _load(model, id, body) for id, body in rows}

    def put(self, config: Config, id: str = "") -> None:
        self._db.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (kind, id)"
            " DO UPDATE SET body = excluded.body, updated = excluded.updated",
            (config.kind, id, config.model_dump_json(), clock.now().isoformat()),
        )

    def delete(self, model: type[Config], id: str = "") -> bool:
        cursor = self._db.execute("DELETE FROM config WHERE kind = ? AND id = ?", (model.kind, id))
        return cursor.rowcount > 0

    def execute(self, sql: str, params: Sequence[object] = ()) -> sqlite3.Cursor:
        """Plain SQL, for the tables that aren't the configuration (history, and later state)."""
        return self._db.execute(sql, params)

    def executemany(self, sql: str, rows: Iterable[Sequence[object]]) -> sqlite3.Cursor:
        return self._db.executemany(sql, rows)


class Database:
    def __init__(
        self, executor: ThreadPoolExecutor, connection: sqlite3.Connection, found: int = VERSION
    ) -> None:
        self._executor = executor
        self._connection = connection
        self.renamed = renamed_since(found)
        """What the migrations run on opening renamed, old name to new."""

    @classmethod
    async def open(cls, path: Path) -> Self:
        """Open the database, creating it readable by this user only, and bring its schema
        up to date."""
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="thermaestro-db")
        try:
            connection, found = await asyncio.get_running_loop().run_in_executor(
                executor, _connect, path
            )
        except BaseException:
            executor.shutdown(wait=False)
            raise
        return cls(executor, connection, found)

    async def close(self) -> None:
        await self._call(self._connection.close)
        self._executor.shutdown(wait=True)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def run[T](self, work: Callable[[Transaction], T]) -> T:
        """Run `work` in one transaction: everything it changes is stored, or, if it raises,
        nothing is."""
        return await self._call(_in_transaction, self._connection, work)

    async def get[S: Config](self, model: type[S], id: str = "") -> S | None:
        return await self.run(lambda t: t.get(model, id))

    async def all[S: Config](self, model: type[S]) -> dict[str, S]:
        return await self.run(lambda t: t.all(model))

    async def put(self, config: Config, id: str = "") -> None:
        await self.run(lambda t: t.put(config, id))

    async def update[S: Config](
        self, model: type[S], change: Callable[[S], S], default: S, id: str = ""
    ) -> tuple[S, S]:
        """Change a configuration on what is stored as the change is made, in one
        transaction, so one made meanwhile isn't undone: `change` gets what is stored
        (`default` if nothing is) and gives what to store. Both, before and after. `change`
        runs in the transaction: it only computes, never waits."""

        def work(t: Transaction) -> tuple[S, S]:
            before = t.get(model, id) or default
            after = change(before)
            t.put(after, id)
            return before, after

        return await self.run(work)

    async def delete(self, model: type[Config], id: str = "") -> bool:
        return await self.run(lambda t: t.delete(model, id))

    async def version(self) -> int:
        return await self._call(_version, self._connection)

    async def _call[T](self, fn: Callable[..., T], *args: object) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)


def _connect(path: Path) -> tuple[sqlite3.Connection, int]:
    """The connection, and the schema version the database had before it was migrated."""
    # This user only. SQLite gives its journal files the database file's permissions.
    with contextlib.suppress(FileExistsError):
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        check_private_file(path)
    except UnsafePath as e:
        raise StoreError(str(e)) from None
    connection = sqlite3.connect(path, autocommit=True)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        found = _version(connection)
        _migrate(connection, path)
    except BaseException:
        connection.close()
        raise
    return connection, found


def _version(connection: sqlite3.Connection) -> int:
    version: int = connection.execute("PRAGMA user_version").fetchone()[0]
    return version


def _migrate(connection: sqlite3.Connection, path: Path) -> None:
    current = _version(connection)
    if current > VERSION:
        raise StoreError(
            f"{path} has schema version {current}, but this Thermaestro knows only up to "
            f"{VERSION}: it was used by a newer release"
        )
    for version in range(current + 1, VERSION + 1):
        log.info("migrating %s to schema version %d", path, version)
        step = MIGRATIONS[version - 1]
        try:
            if isinstance(step, str):
                connection.executescript(
                    f"BEGIN IMMEDIATE;\n{step}\nPRAGMA user_version = {version};\nCOMMIT;"
                )
            else:
                connection.execute("BEGIN IMMEDIATE")
                step(connection)
                connection.execute(f"PRAGMA user_version = {version}")
                connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


def _in_transaction[T](connection: sqlite3.Connection, work: Callable[[Transaction], T]) -> T:
    connection.execute("BEGIN IMMEDIATE")
    try:
        result = work(Transaction(connection))
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")
    return result


def _load[S: Config](model: type[S], id: str, body: str) -> S:
    try:
        return model.model_validate_json(body)
    except ValidationError as e:
        raise name_fields(f"config {model.kind}{f' {id!r}' if id else ''}", e) from e
