import json
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from thermaestro.learn.house import NO_HOUSE
from thermaestro.learn.store import SET_ASIDE, STILL_VALIDATED
from thermaestro.planner import reasons as R
from thermaestro.store import (
    VERSION,
    Database,
    Home,
    Location,
    Mqtt,
    Plugin,
    PriceLayer,
    Sensor,
    StoreError,
    Transaction,
    Vat,
)

HOME = Location(latitude=52.52, longitude=13.40, timezone="Europe/Berlin")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


RENAMED = 37
"""The migration that named the configuration's table `config`: below it, it is `settings`."""
SETTINGS = 39
"""The migration that named the controlled settings' columns `setting`: below it, `lever`."""
COLUMNS = ("acts", "claims", "claim_inflight", "claim_unit", "planned")
ACTIVE = 40
"""The migration that named a block's being on `active`: below it, `held`."""
INTENTS = 42
"""The migration that named the intents' words as the terms have them: below it, the presets'
table is `levels`."""
STORED = 45
"""The migration that named the planner's memory's time `stored`: below it, `kept`."""
REWORDED = 46
"""The migration that reworded the messages still in the replaced words."""
RETAINED = 47
"""The migration that renamed the last stored values in the replaced words."""
HOUSE = 48
"""The migration that made the house model three lags and its rooms the median."""
HEATING = 49
"""The migration that reworded the heating reasons to say what an offset is compared with."""
OUTSTANDING = 51
"""The migration that keeps the requests that may still come apart from the one in flight."""


def back(raw: sqlite3.Connection, version: int) -> None:
    """The database as at `version`, so that the migrations after it run again: below the
    renames, with its tables and columns under their old names."""
    stored = raw.execute(
        "SELECT 1 FROM pragma_table_info('planner_memory') WHERE name = 'stored'"
    ).fetchone()
    if version < STORED and stored:
        raw.execute("ALTER TABLE planner_memory RENAME COLUMN stored TO kept")
    presets = raw.execute("SELECT 1 FROM sqlite_schema WHERE name = 'presets'").fetchone()
    if version < INTENTS and presets:
        raw.execute("ALTER TABLE presets RENAME TO levels")
    active = raw.execute(
        "SELECT 1 FROM pragma_table_info('claims') WHERE name = 'active'"
    ).fetchone()
    if version < ACTIVE and active:
        raw.execute("ALTER TABLE claims RENAME COLUMN active TO held")
    named = raw.execute("SELECT 1 FROM pragma_table_info('acts') WHERE name = 'setting'").fetchone()
    if version < SETTINGS and named:
        for table in COLUMNS:
            raw.execute(f"ALTER TABLE {table} RENAME COLUMN setting TO lever")
    renamed = raw.execute("SELECT 1 FROM sqlite_schema WHERE name = 'config'").fetchone()
    if version < RENAMED and renamed:
        raw.execute("ALTER TABLE config RENAME TO settings")
    raw.execute(f"PRAGMA user_version = {version}")


async def test_a_new_database_is_migrated_from_empty(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        assert await db.version() == VERSION
        assert await db.all(Sensor) == {}
    with closing(sqlite3.connect(path)) as raw:
        tables = raw.execute("SELECT name FROM sqlite_schema").fetchall()
    assert ("config",) in tables


async def test_migrations_run_once(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        await db.put(HOME)
    async with await Database.open(path) as db:
        assert await db.version() == VERSION
        assert await db.get(Location) == HOME


async def test_the_brokers_old_discovery_switch_is_dropped(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        await db.put(Mqtt(host="192.0.2.30"))
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute(
            "UPDATE config SET body = json_set(body, '$.discovery', json('true'))"
            " WHERE kind = 'mqtt'"
        )
        back(raw, 6)
    async with await Database.open(path) as db:
        assert await db.get(Mqtt) == Mqtt(host="192.0.2.30")


async def test_emitters_taken_from_the_pump_are_forgotten(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        await db.put(Home(emitters={"pump:hp1/cs1": "radiators"}, water="well"))
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 11)
    async with await Database.open(path) as db:
        assert await db.get(Home) == Home(water="well")


async def test_underfloor_heating_answered_before_the_split_is_a_slab(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    old = {
        "emitters": {
            "pump:hp1/cs1": "floor",
            "pump:hp1/cs2": "radiators_and_floor",
            "pump:hp1/cs3": "radiators",
        },
        "water": "well",
    }
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES ('home', '', ?, '2026-10-10')",
            (json.dumps(old),),
        )
        back(raw, 15)
    async with await Database.open(path) as db:
        home = await db.get(Home)
    assert home is not None
    assert home.emitters == {
        "pump:hp1/cs1": "slab",
        "pump:hp1/cs2": "radiators_and_slab",
        "pump:hp1/cs3": "radiators",
    }
    assert set(home.check_emitters) == {"pump:hp1/cs1", "pump:hp1/cs2"}
    # Run again (as after a restore): nothing more changes.
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 15)
    async with await Database.open(path) as db:
        assert await db.get(Home) == home


async def test_a_stored_remainder_is_a_suppliers_total_again(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    spot = PriceLayer(
        role="energy.spot",
        source="series",
        plugin="entsoe",
        series="spot",
        unit="SEK/kWh",
        vat="excl",
    )
    async with await Database.open(path) as db:
        await db.put(spot, "energy-spot")
        await db.put(spot.model_copy(update={"series": "total"}), "energy-supplier")
        await db.put(Vat(rate=0.25, applies_to=("energy-spot", "energy-supplier", "tax.energy")))
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        # As the release that stored them wrote them: every layer with `minus`, the
        # supplier's as a remainder.
        raw.execute(
            "UPDATE config SET body = json_set(body, '$.minus', json('null'))"
            " WHERE kind = 'price.layer'"
        )
        raw.execute(
            "UPDATE config SET body = json_set(body, '$.source', 'remainder',"
            " '$.plugin', 'tibber', '$.minus', 'tibber:energy', '$.role', 'energy.supplier')"
            " WHERE kind = 'price.layer' AND id = 'energy-supplier'"
        )
        back(raw, 7)
    async with await Database.open(path) as db:
        layers = await db.all(PriceLayer)
        assert layers["energy-spot"] == spot
        supplier = layers["energy-supplier"]
        assert (supplier.source, supplier.plugin, supplier.series, supplier.vat) == (
            "series",
            "tibber",
            "total",
            "incl",
        )
        vat = await db.get(Vat)
        assert vat is not None
        assert vat.applies_to == ("energy-spot", "tax.energy")


@pytest.mark.parametrize("applies_to", [["energy-spot", "tax.energy"], []])
async def test_vats_list_stored_as_a_string_is_a_list_again(
    tmp_path: Path, applies_to: list[str]
) -> None:
    """Migration 8 before its fix, under SQLite 3.54, stored the list as a string holding
    it; a database that ran it is repaired on its next start."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        # A bound parameter is plain text to json_set, as the subquery's result was.
        raw.execute(
            "INSERT INTO config (kind, id, body, updated)"
            " VALUES ('price.vat', '', json_set('{\"rate\": 0.25}', '$.applies_to', ?), '')",
            (json.dumps(applies_to),),
        )
        assert raw.execute("SELECT json_type(body, '$.applies_to') FROM config").fetchone() == (
            "text",
        )
        back(raw, 32)
    async with await Database.open(path) as db:
        assert await db.get(Vat) == Vat(rate=0.25, applies_to=tuple(applies_to))


async def test_a_vat_string_that_isnt_a_list_is_left_as_it_is(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    body = '{"rate": 0.25, "applies_to": "energy-spot"}'
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES ('price.vat', '', ?, '')",
            (body,),
        )
        back(raw, 32)
    async with await Database.open(path) as db:
        assert await db.version() == VERSION
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("SELECT body FROM config WHERE kind = 'price.vat'").fetchone() == (body,)


async def test_the_configuration_is_config_and_its_rights_with_it(tmp_path: Path) -> None:
    """Migration 37: the table renamed, what it holds kept; `config.read` and
    `config.write` renamed wherever granted; a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        await db.put(HOME)
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, RENAMED - 1)
            raw.execute(
                "INSERT OR IGNORE INTO group_permissions VALUES ('Household', 'settings.read')"
            )
            raw.execute(
                "INSERT OR IGNORE INTO users (id, name, password, created) VALUES (7, 'a', 'x', 1)"
            )
            raw.execute(
                "INSERT OR REPLACE INTO tokens (id, hash, user_id, name, permissions, created,"
                " expires) VALUES (1, 'h', 7, 't', '[\"plan.read\", \"settings.write\"]', 1, 2)"
            )
        async with await Database.open(path) as db:
            assert await db.get(Location) == HOME
            granted = await db.run(
                lambda t: [
                    p
                    for (p,) in t.execute(
                        "SELECT permission FROM group_permissions WHERE group_name = 'Household'"
                    )
                ]
            )
            token = await db.run(lambda t: t.execute("SELECT permissions FROM tokens").fetchone())
        assert "config.read" in granted
        assert "settings.read" not in granted
        assert json.loads(token[0]) == ["plan.read", "config.write"]
    with closing(sqlite3.connect(path)) as raw:
        names = {n for (n,) in raw.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    assert "config" in names
    assert "settings" not in names


async def test_a_newer_database_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute(f"PRAGMA user_version = {VERSION + 1}")
    with pytest.raises(StoreError, match="newer release"):
        await Database.open(path)


async def test_the_files_are_this_users_only(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        await db.put(HOME)
        assert mode(path) == 0o600
        assert mode(tmp_path / "thermaestro.db-wal") == 0o600


async def test_a_database_open_to_others_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    with pytest.raises(StoreError, match="open to others"):
        await Database.open(path)


async def test_the_configuration_round_trip(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        living = Sensor(name="Living room", source="mqtt", topic="home/living/t")
        await db.put(living, "living")
        await db.put(HOME)
        assert await db.get(Sensor, "living") == living
        assert await db.all(Sensor) == {"living": living}
        assert await db.get(Mqtt) is None
        assert await db.delete(Sensor, "living")
        assert not await db.delete(Sensor, "living")


async def test_a_transaction_is_all_or_nothing(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:

        def half_done(t: Transaction) -> None:
            t.put(HOME)
            raise RuntimeError("crash halfway")

        with pytest.raises(RuntimeError):
            await db.run(half_done)
        assert await db.get(Location) is None


async def test_a_bad_stored_configuration_names_the_field(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    async with await Database.open(path) as db:
        await db.put(HOME)
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute("UPDATE config SET body = json_set(body, '$.latitude', 123)")
    async with await Database.open(path) as db:
        with pytest.raises(StoreError, match=r"config location: latitude: "):
            await db.get(Location)


async def test_a_plugins_own_settings_are_its_config(tmp_path: Path) -> None:
    """Migration 38: a plugin instance's `settings` stored as its `config`, the same object."""
    path = tmp_path / "t.db"
    async with await Database.open(path):
        pass
    old = {"plugin": "example", "enabled": True, "settings": {"token": "tibber.token"}}
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES ('plugin', 'prices', ?, '')",
            (json.dumps(old),),
        )
        back(raw, 37)
    async with await Database.open(path) as db:
        found = await db.get(Plugin, "prices")
    assert found is not None
    assert found.config == {"token": "tibber.token"}


async def test_the_cops_runs_are_read_again(tmp_path: Path) -> None:
    """The COP's runs kept before their whole run time was counted go, so the days still in
    the raw history are read again; what other learners kept stays."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        rows = [
            ("pump:hp1", kind, 1.0 + i, "{}")
            for i, kind in enumerate(("cop_day", "cop_charge", "cop_hour", "charge"))
        ]
        rows.append(("pump:hp1/cs1", "house_day", 9.0, "{}"))
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, ?, ?, ?)", rows
            )
        )
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 25)
    async with await Database.open(path) as db:
        kinds = await db.run(
            lambda t: sorted(k for (k,) in t.execute("SELECT kind FROM learn_events"))
        )
    assert kinds == ["charge", "house_day"]


async def test_the_houses_recent_days_are_read_again(tmp_path: Path) -> None:
    """Days still in the raw history are read again, with the outdoor sensor to fall back
    on; older ones, which can't be, stay."""
    import time as clock_

    path = tmp_path / "thermaestro.db"
    now = clock_.time()
    async with await Database.open(path) as db:
        rows = [
            ("pump:hp1/cs1", "house_day", now - 3 * 86_400, "{}"),
            ("pump:hp1/cs1", "house_day", now - 20 * 86_400, "{}"),
            ("pump:hp1/dhw", "day", now - 3 * 86_400, "{}"),
        ]
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, ?, ?, ?)", rows
            )
        )
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 26)
    async with await Database.open(path) as db:
        left = await db.run(
            lambda t: sorted(
                (k, round((now - at) / 86_400))
                for k, at in t.execute("SELECT kind, t FROM learn_events")
            )
        )
    assert left == [("day", 3), ("house_day", 20)]


async def test_the_device_of_a_controlled_setting_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 28)
    async with await Database.open(path) as db:
        tables = await db.run(
            lambda t: [
                n for (n,) in t.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            ]
        )
    assert "claim_unit" in tables


async def test_periodic_increases_seen_from_the_modes_stop_are_forgotten(tmp_path: Path) -> None:
    """Ordinary charges counted as the periodic increase once the mode changed: forgotten,
    to be seen again from its own stop. Other learned values stay."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        rows = [
            ("tank.periodic@pump:hp1/dhw", '{"value": {"last": 1}}', 1.0),
            ("tank.ceiling@pump:hp1/dhw", '{"value": 47.8}', 1.0),
        ]
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO learned (key, body, updated) VALUES (?, ?, ?)", rows
            )
        )
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 29)
    async with await Database.open(path) as db:
        left = await db.run(lambda t: [k for (k,) in t.execute("SELECT key FROM learned")])
    assert left == ["tank.ceiling@pump:hp1/dhw"]


async def test_a_validation_an_earlier_version_kept_is_evaluated_again(tmp_path: Path) -> None:
    """Rows the earlier version kept proved for too little to judge by may use values added
    since (hot water's draw beside heating's): set aside, to be judged again. A pin stays,
    and a proof judged as such is untouched."""
    path = tmp_path / "thermaestro.db"
    kept = {
        "name": "compressor.draw",
        "kind": "model",
        "value": {"heating": 1.9, "dhw": 3.2},
        "state": "proved",
        "why": "Proved when last judged, %(seen)s; too little since to judge it again.",
        "args": {"seen": 1.0},
        "n": 30,
    }  # as a version-30 database holds it, in the wording before migration 34
    rows = [
        ("compressor.draw@dev:hp1", json.dumps({**kept, "scope": "dev:hp1"}), 1.0),
        ("compressor.draw@dev:hp2", json.dumps({**kept, "scope": "dev:hp2", "pinned": 2.5}), 1.0),
        (
            "house.tau_h@dev:hp1/cs1",
            json.dumps(
                {
                    "name": "house.tau_h",
                    "scope": "dev:hp1/cs1",
                    "kind": "model",
                    "value": 40.0,
                    "state": "proved",
                    "why": "proved",
                }
            ),
            1.0,
        ),
    ]
    async with await Database.open(path) as db:
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO learned (key, body, updated) VALUES (?, ?, ?)", rows
            )
        )
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 30)
    async with await Database.open(path) as db:
        found = await db.run(
            lambda t: {k: json.loads(b) for k, b in t.execute("SELECT key, body FROM learned")}
        )
    one, pinned, tau = (found[k] for k, _, _ in rows)
    assert (one["state"], one["why"], one["args"]) == ("learning", SET_ASIDE, {})
    assert (pinned["state"], pinned["pinned"]) == ("learning", 2.5)
    assert (tau["state"], tau["why"]) == ("validated", "proved")  # its reason as stored


async def test_the_cost_comfort_balance_becomes_prices_switch(tmp_path: Path) -> None:
    """Above 0 is on, 0 off; the order stays as stored; the right's new name wherever it was
    granted, and a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    order = ["comfort_low", "must_deadlines", "should_deadlines", "comfort_high", "power_peak"]

    def stance(slider: float) -> str:
        parameters = {"ranking": order, "slider": slider}  # as a version-35 database holds it
        return json.dumps({"kind": "cost_stance", "parameters": parameters})

    def fill(t: Transaction) -> None:
        t.executemany(
            "INSERT INTO intents (id, body, state, created) VALUES (?, ?, 'active', 1)",
            [("on", stance(0.4)), ("off", stance(0.0))],
        )
        t.execute("INSERT INTO group_permissions VALUES ('Household', 'intent.slider.write')")
        t.execute("INSERT INTO users (id, name, password, created) VALUES (7, 'a', 'x', 1)")
        t.execute("INSERT INTO user_permissions VALUES (7, 'intent.slider.write')")
        t.execute(
            "INSERT INTO tokens (hash, user_id, name, permissions, created, expires)"
            " VALUES ('h', 7, 't', '[\"plan.read\", \"intent.slider.write\"]', 1, 2)"
        )

    async with await Database.open(path) as db:
        await db.run(fill)
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, 35)
        async with await Database.open(path) as db:
            bodies = await db.run(
                lambda t: {i: json.loads(b) for i, b in t.execute("SELECT id, body FROM intents")}
            )
            rights = await db.run(
                lambda t: t.execute(
                    "SELECT permission FROM group_permissions WHERE group_name = 'Household'"
                    " UNION ALL SELECT permission FROM user_permissions"
                ).fetchall()
            )
            token = await db.run(lambda t: t.execute("SELECT permissions FROM tokens").fetchone())
        assert bodies["on"]["parameters"] == {"order": order, "price": True}
        assert bodies["off"]["parameters"] == {"order": order, "price": False}
        granted = [r for (r,) in rights]
        assert "intent.slider.write" not in granted
        assert granted.count("intent.price.write") == 2
        assert json.loads(token[0]) == ["plan.read", "intent.price.write"]


async def test_messages_stored_in_their_earlier_wording_are_reworded(tmp_path: Path) -> None:
    """What compares a stored message with the current one still finds it: a learned value
    kept proved, an open event that hasn't changed."""
    path = tmp_path / "thermaestro.db"
    old_proof = "Proved when last judged, %(seen)s; too little since to judge it again."
    old_event = "While Thermaestro was silent, the gateway put %(lever)s back as found"
    untouched = "Rose in %(warmed)s of %(charges)s hot-water charges."
    learned = {"name": "house.model", "kind": "model", "state": "proved", "why": old_proof}

    def fill(t: Transaction) -> None:
        t.execute(
            "INSERT INTO learned (key, body, updated) VALUES (?, ?, 1)",
            ("house.model@x", json.dumps(learned)),
        )
        t.execute(
            "INSERT INTO events (key, kind, scope, audience, principal, message, args, raised,"
            " changed, cleared) VALUES ('k', 'lever.fired', 's', 'house', NULL, ?, '{}', 1, 1,"
            " NULL)",
            (old_event,),
        )
        t.executemany(
            "INSERT INTO input_checks (instance, point, verdict, why, args, checked)"
            " VALUES ('pump', ?, 'not_yet', ?, '{}', 1)",
            [("a", "Not seen enough yet"), ("b", untouched)],
        )
        t.execute(
            "INSERT INTO occupancy (concluded, began, state, why, args)"
            " VALUES (1, NULL, 'unknown', 'Not seen enough yet', '{}')"
        )

    async with await Database.open(path) as db:
        await db.run(fill)
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 33)
    async with await Database.open(path) as db:
        body = await db.run(lambda t: t.execute("SELECT body FROM learned").fetchone()[0])
        message = await db.run(lambda t: t.execute("SELECT message FROM events").fetchone()[0])
        checks = await db.run(
            lambda t: dict(t.execute("SELECT point, why FROM input_checks").fetchall())
        )
        why = await db.run(lambda t: t.execute("SELECT why FROM occupancy").fetchone()[0])
    assert json.loads(body)["why"] == STILL_VALIDATED
    assert message == (
        "While Thermaestro was offline, the gateway restored %(setting)s to its original value"
    )
    assert checks == {"a": "Not observed enough yet", "b": untouched}
    assert why == "Not observed enough yet"


REF = "pump:hp1/dhw/block"


def _as_levers(t: sqlite3.Connection) -> None:
    """What a version-38 database holds of its controlled settings, under their old names."""
    t.execute(
        "INSERT INTO acts (t, lever, op, params, who, why, mode, outcome)"
        " VALUES (1, ?, 'engage', '{}', 'planner', 'w', 'control', 'verified'),"
        " (2, 'pump:hp1/dhw/boost_once', 'fire', '{}', 'planner', 'w', 'control', 'verified'),"
        " (3, 'pump:hp1/cs1/heating.offset', 'set', '{\"value\": 1}', 'planner', 'w',"
        " 'control', 'verified')",
        (REF,),
    )
    t.execute("INSERT INTO claims (lever, claimed, mode, held) VALUES (?, 1, 'control', 1)", (REF,))
    t.execute("INSERT INTO claim_inflight (lever, op, params) VALUES (?, 'engage', '{}')", (REF,))
    t.execute("INSERT INTO claim_unit (lever, identity) VALUES (?, '{}')", (REF,))
    t.execute(
        "INSERT INTO planned (t, planner, driving, lever, op, params, rank, why)"
        " VALUES (1, 'rules', 1, ?, 'engage', '{}', 3, 'w')",
        (REF,),
    )
    t.execute(
        "INSERT INTO events (key, kind, scope, audience, principal, message, args, raised,"
        " changed, cleared) VALUES (?, 'lever.not_back', ?, 'house', NULL, ?, ?, 1, 1, NULL)",
        (
            f"lever.not_back:{REF}",
            REF,
            "%(lever)s couldn't be restored to its original value (%(why)s): it is tried again",
            json.dumps({"lever": REF, "why": "w"}),
        ),
    )
    t.executemany(
        "INSERT INTO config (kind, id, body, updated) VALUES (?, ?, ?, '')",
        [
            ("control", "", json.dumps({"levers": {REF: "control"}, "guard": 100})),
            ("plugin_state", "pump", json.dumps({"data": {"holds": {"hp1/dhw/block": {}}}})),
        ],
    )
    described = {
        "type": "described",
        "levers": [
            {"path": "hp1/dhw/block", "kind": "hold"},
            {"path": "hp1/dhw/boost_once", "kind": "trigger"},
            {"path": "hp1/cs1/heating.offset", "kind": "setting"},
        ],
    }
    t.execute(
        "INSERT INTO described (instance, body, updated) VALUES ('pump', ?, 1)",
        (json.dumps(described),),
    )
    effect = {"lever": REF, "reason": "r", "since": "2026-12-01T00:00:00+00:00", "wait_s": 60}
    t.execute(
        "INSERT INTO planner_memory (id, kept, body) VALUES (1, 1, ?)",
        (json.dumps({"effects": [effect], "triggered": {}}),),
    )
    t.execute("INSERT INTO group_permissions VALUES ('Household', 'levers.control')")
    t.execute("INSERT INTO users (id, name, password, created) VALUES (7, 'a', 'x', 1)")
    t.execute(
        "INSERT INTO tokens (hash, user_id, name, permissions, created, expires)"
        " VALUES ('h', 7, 't', '[\"plan.read\", \"levers.control\"]', 1, 2)"
    )


async def test_levers_are_settings_wherever_they_are_stored(tmp_path: Path) -> None:
    """Migration 39: the columns, operations, kinds, event kinds and keys, stored bodies and
    the right take their new names; what else they hold stays, and a second run changes
    nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, SETTINGS - 1)
        _as_levers(raw)
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, SETTINGS - 1)
        async with await Database.open(path) as db:
            assert db.renamed["lever"] == "setting"
            assert db.renamed["engage"] == "activate"

            def read(t: Transaction) -> dict[str, object]:
                one = t.execute
                return {
                    "acts": one("SELECT setting, op FROM acts ORDER BY t").fetchall(),
                    "claims": one("SELECT setting FROM claims").fetchall(),
                    "inflight": one("SELECT setting, op FROM claim_inflight").fetchall(),
                    "unit": one("SELECT setting FROM claim_unit").fetchall(),
                    "planned": one("SELECT setting, op FROM planned").fetchall(),
                    "event": one("SELECT key, kind, message, args FROM events").fetchone(),
                    "config": dict(one("SELECT kind, body FROM config").fetchall()),
                    "described": one("SELECT body FROM described").fetchone()[0],
                    "memory": one("SELECT body FROM planner_memory").fetchone()[0],
                    "granted": one(
                        "SELECT permission FROM group_permissions WHERE permission LIKE '%.control'"
                    ).fetchall(),
                    "token": one("SELECT permissions FROM tokens").fetchone()[0],
                    "indexes": one(
                        "SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'acts'"
                    ).fetchall(),
                }

            found = await db.run(read)
        assert found["acts"] == [
            (REF, "activate"),
            ("pump:hp1/dhw/boost_once", "start"),
            ("pump:hp1/cs1/heating.offset", "set"),
        ]
        assert found["claims"] == found["unit"] == [(REF,)]
        assert found["inflight"] == found["planned"] == [(REF, "activate")]
        event = found["event"]
        assert isinstance(event, tuple)
        key, kind, message, args = event
        assert (key, kind) == (f"setting.not_back:{REF}", "setting.not_back")
        assert message == (
            "%(setting)s couldn't be restored to its original value (%(why)s): it is tried again"
        )
        assert json.loads(args) == {"setting": REF, "why": "w"}
        config = found["config"]
        assert isinstance(config, dict)
        assert json.loads(config["control"]) == {"settings": {REF: "control"}, "guard": 100}
        assert json.loads(config["plugin_state"]) == {"data": {"blocks": {"hp1/dhw/block": {}}}}
        described = json.loads(str(found["described"]))
        assert "levers" not in described
        assert [(s["path"], s["kind"]) for s in described["settings"]] == [
            ("hp1/dhw/block", "block"),
            ("hp1/dhw/boost_once", "one_shot"),
            ("hp1/cs1/heating.offset", "setting"),
        ]
        memory = json.loads(str(found["memory"]))
        assert memory["effects"] == [
            {"setting": REF, "reason": "r", "since": "2026-12-01T00:00:00+00:00", "wait_s": 60}
        ]
        assert memory["triggered"] == {}
        assert found["granted"] == [("settings.control",)]
        assert json.loads(str(found["token"])) == ["plan.read", "settings.control"]
        assert found["indexes"] == [("acts_by_setting",)]


async def test_a_block_on_is_active(tmp_path: Path) -> None:
    """Migration 40: a claim's `held` is `active`, the planner's `held_since` its
    `active_since`; what else they hold stays, and a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    since = {"pump:hp1/dhw": "2026-12-01T00:00:00+00:00"}
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, ACTIVE - 1)
        raw.execute(
            "INSERT INTO claims (setting, claimed, mode, held) VALUES (?, 1, 'control', 1)", (REF,)
        )
        raw.execute(
            "INSERT INTO planner_memory (id, kept, body) VALUES (1, 1, ?)",
            (json.dumps({"held_since": since, "spent": {}}),),
        )
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, ACTIVE - 1)
        async with await Database.open(path) as db:
            assert db.renamed["held"] == "active"
            assert db.renamed["held_since"] == "active_since"
            claims = await db.run(
                lambda t: t.execute("SELECT setting, active FROM claims").fetchall()
            )
            body = await db.run(
                lambda t: t.execute("SELECT body FROM planner_memory").fetchone()[0]
            )
        assert claims == [(REF, 1)]
        assert json.loads(body) == {"active_since": since, "spent": {}}


FAILSAFE = 41
"""The migration that named the fail-safe timeout `failsafe`."""


async def test_the_fail_safe_timeouts_names_wherever_they_are_stored(tmp_path: Path) -> None:
    """Migration 41: the events it raised, the Nibe plugin's state, the planner's memory and
    a described transport take the new names; what else they hold stays, and a second run
    changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    state = {
        "data": {
            "deadman_client": "00ff",
            "deadman": {"hp1/dhw/block": [{"entry": 1}]},
            "deadman_reported": {"3": {"path": "hp1/cs1/heating.offset", "fired": "2026-12-01"}},
            "deadman_disarming": [4],
            "deadman_may_hold": {"1": [450]},
            "meters": {},
        }
    }
    described = {
        "type": "described",
        "nodes": [
            {"path": "hp1", "transport": {"fate": "exact", "deadman": "supported"}},
            {"path": "hp1/dhw", "transport": None},
        ],
    }
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, FAILSAFE - 1)
        raw.execute(
            "INSERT INTO events (key, kind, scope, audience, principal, message, args, raised,"
            " changed, cleared) VALUES (?, 'setting.deadman', ?, 'house', NULL, 'm', '{}', 1, 1,"
            " 1)",
            (f"setting.deadman:{REF}", REF),
        )
        raw.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES ('plugin_state', 'pump', ?, '')",
            (json.dumps(state),),
        )
        raw.execute(
            "INSERT INTO planner_memory (id, kept, body) VALUES (1, 1, ?)",
            (json.dumps({"fired": {"pump:hp1/dhw": "2026-12-01T00:00:00+00:00"}}),),
        )
        raw.execute(
            "INSERT INTO described (instance, body, updated) VALUES ('pump', ?, 1)",
            (json.dumps(described),),
        )
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, FAILSAFE - 1)
        async with await Database.open(path) as db:
            assert db.renamed["deadman.fired"] == "failsafe.triggered"

            def read(t: Transaction) -> tuple[object, ...]:
                return (
                    t.execute("SELECT key, kind FROM events").fetchone(),
                    t.execute("SELECT body FROM config WHERE kind = 'plugin_state'").fetchone()[0],
                    t.execute("SELECT body FROM planner_memory").fetchone()[0],
                    t.execute("SELECT body FROM described").fetchone()[0],
                )

            event, kept, memory, body = await db.run(read)
        assert event == (f"setting.failsafe:{REF}", "setting.failsafe")
        assert json.loads(str(kept)) == {
            "data": {
                "failsafe_client": "00ff",
                "failsafe": {"hp1/dhw/block": [{"entry": 1}]},
                "failsafe_reported": {
                    "3": {"path": "hp1/cs1/heating.offset", "triggered": "2026-12-01"}
                },
                "failsafe_disarming": [4],
                "failsafe_may_hold": {"1": [450]},
                "meters": {},
            }
        }
        assert json.loads(str(memory)) == {
            "triggered": {"pump:hp1/dhw": "2026-12-01T00:00:00+00:00"}
        }
        assert json.loads(str(body))["nodes"] == [
            {"path": "hp1", "transport": {"fate": "exact", "failsafe": "supported"}},
            {"path": "hp1/dhw", "transport": None},
        ]


async def test_the_intents_words_and_the_auxiliary_heater_wherever_they_are_stored(
    tmp_path: Path,
) -> None:
    """Migration 42: intent kinds, tiers and fields, the rights, the presets' table, the
    hot-water minimum's events and summaries, and the auxiliary heater's node in every path;
    what else they hold stays, and a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    paused = {"kind": "hands_off", "tier": "hands_off", "parameters": {"until": "x"}}
    stance = {"kind": "cost_stance", "tier": "default", "parameters": {"ranking": ["a"]}}
    band = {
        "kind": "comfort_band",
        "expectations": [{"targets": [{"name": "room_temp", "level": "day"}]}],
        "parameters": {"pattern": [{"level": "day", "days": [0]}]},
    }
    away = {"kind": "away", "parameters": {"levels": {"pump:hp1/cs1": "frost"}}}
    policy = {
        "kind": "addition_policy",
        "expectations": [{"targets": [{"name": "addition", "value": "auto"}]}],
    }
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, INTENTS - 1)
        raw.executemany(
            "INSERT INTO intents (id, body, state, created) VALUES (?, ?, 'active', 1)",
            [
                (n, json.dumps(b))
                for n, b in (("p", paused), ("s", stance), ("b", band), ("a", away), ("x", policy))
            ],
        )
        raw.execute("INSERT INTO levels (id, body) VALUES ('day', '{\"low\": 20}')")
        raw.execute(
            "INSERT INTO events (key, kind, scope, audience, principal, message, args, raised,"
            " changed, cleared) VALUES ('floor.broken:pump:hp1/dhw', 'floor.broken',"
            " 'pump:hp1/dhw', 'house', NULL, 'below %(floor)s °C', '{\"floor\": 42.0}', 1, 1, 1)"
        )
        raw.execute(
            "INSERT INTO summaries (day, made, body) VALUES ('2026-12-01', 1, ?)",
            (json.dumps({"floors": [{"name": "x", "minutes": 3}], "rooms": []}),),
        )
        raw.execute(
            "INSERT INTO history (instance, point, t, value, text, quality)"
            " VALUES ('pump', 'hp1/addition/power', 1, 0.0, NULL, 'good')"
        )
        raw.execute(
            "INSERT INTO acts (t, setting, op, params, who, why, mode, outcome)"
            " VALUES (1, 'pump:hp1/addition/stop_temp', 'set', '{}', 'p', 'w', 'shadow',"
            " 'shadowed')"
        )
        raw.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES ('control', '', ?, '')",
            (json.dumps({"settings": {"pump:hp1/addition/max_power": "shadow"}}),),
        )
        raw.execute(
            "INSERT INTO described (instance, body, updated) VALUES ('pump', ?, 1)",
            (json.dumps({"nodes": [{"path": "hp1/addition", "kind": "addition"}]}),),
        )
        raw.execute(
            "INSERT INTO learned (key, body, updated) VALUES ('pump.energy@pump:hp1', ?, 1)",
            (json.dumps({"why": "%(addition)s kWh", "args": {"days": 7, "addition": 0.1}}),),
        )
        raw.execute("INSERT INTO group_permissions VALUES ('Household', 'intent.levels.write')")
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, INTENTS - 1)
        async with await Database.open(path) as db:
            assert db.renamed["cost_stance"] == "priority_order"

            def read(t: Transaction) -> dict[str, object]:
                one = t.execute
                return {
                    "intents": {i: json.loads(b) for i, b in one("SELECT id, body FROM intents")},
                    "presets": one("SELECT id FROM presets").fetchall(),
                    "event": one("SELECT key, kind, message, args FROM events").fetchone(),
                    "summary": json.loads(one("SELECT body FROM summaries").fetchone()[0]),
                    "point": one("SELECT point FROM history").fetchone()[0],
                    "act": one("SELECT setting FROM acts").fetchone()[0],
                    "control": json.loads(
                        one("SELECT body FROM config WHERE kind = 'control'").fetchone()[0]
                    ),
                    "described": json.loads(one("SELECT body FROM described").fetchone()[0]),
                    "learned": json.loads(one("SELECT body FROM learned").fetchone()[0]),
                    "granted": one(
                        "SELECT permission FROM group_permissions"
                        " WHERE permission LIKE 'intent.%s.write'"
                    ).fetchall(),
                }

            found = await db.run(read)
        intents = found["intents"]
        assert isinstance(intents, dict)
        assert (intents["p"]["kind"], intents["p"]["tier"]) == ("control_paused", "control_paused")
        assert (intents["s"]["kind"], intents["s"]["parameters"]) == (
            "priority_order",
            {"order": ["a"]},
        )
        assert intents["b"]["kind"] == "comfort_range"
        assert intents["b"]["expectations"][0]["targets"][0] == {
            "name": "room_temp",
            "preset": "day",
        }
        assert intents["b"]["parameters"] == {"pattern": [{"preset": "day", "days": [0]}]}
        assert intents["a"]["parameters"] == {"presets": {"pump:hp1/cs1": "frost"}}
        assert intents["x"]["kind"] == "auxiliary_policy"
        assert intents["x"]["expectations"][0]["targets"][0]["name"] == "auxiliary"
        assert found["presets"] == [("day",)]
        event = found["event"]
        assert isinstance(event, tuple)
        assert event[:3] == (
            "minimum.broken:pump:hp1/dhw",
            "minimum.broken",
            "below %(minimum)s °C",
        )
        assert json.loads(event[3]) == {"minimum": 42.0}
        assert found["summary"] == {"minimums": [{"name": "x", "minutes": 3}], "rooms": []}
        assert found["point"] == "hp1/auxiliary/power"
        assert found["act"] == "pump:hp1/auxiliary/stop_temp"
        assert found["control"] == {"settings": {"pump:hp1/auxiliary/max_power": "shadow"}}
        assert found["described"] == {"nodes": [{"path": "hp1/auxiliary", "kind": "auxiliary"}]}
        assert found["learned"] == {
            "why": "%(auxiliary)s kWh",
            "args": {"days": 7, "auxiliary": 0.1},
        }
        assert found["granted"] == [("intent.presets.write",)]


async def test_the_optimizers_last_stage_is_closeness(tmp_path: Path) -> None:
    """Migration 43: a stored plan's stage `slider` is `closeness`; the others stay."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    plan = {"ok": True, "stages": {"minimums": 0.0, "price": 1.5, "slider": 0.25}}
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 42)
        raw.execute("INSERT INTO plans (t, driving, body) VALUES (1, 1, ?)", (json.dumps(plan),))
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, 42)
        async with await Database.open(path) as db:
            assert db.renamed["slider"] == "closeness"
            body = await db.run(lambda t: t.execute("SELECT body FROM plans").fetchone()[0])
        assert json.loads(body)["stages"] == {"minimums": 0.0, "price": 1.5, "closeness": 0.25}


async def test_a_validated_value_is_validated(tmp_path: Path) -> None:
    """Migration 44: a learned value's state `proved` is `validated`, its `proved` value its
    `validated`; the others stay, and a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    rows = [
        ("a@x", json.dumps({"name": "a", "state": "proved", "value": 2.0, "proved": 1.9})),
        ("b@x", json.dumps({"name": "b", "state": "learning", "value": 3.0})),
    ]
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, 43)
        raw.executemany("INSERT INTO learned (key, body, updated) VALUES (?, ?, 1)", rows)
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, 43)
        async with await Database.open(path) as db:
            assert db.renamed["proved"] == "validated"
            found = await db.run(
                lambda t: {k: json.loads(b) for k, b in t.execute("SELECT key, body FROM learned")}
            )
        assert found["a@x"] == {"name": "a", "state": "validated", "value": 2.0, "validated": 1.9}
        assert found["b@x"] == {"name": "b", "state": "learning", "value": 3.0}


async def test_what_was_kept_is_stored_and_what_was_seen_observed(tmp_path: Path) -> None:
    """Migration 45: the planner's memory's `kept` is `stored`; a reason's `%(seen)s` and its
    value are `observed`, in learned values and input checks; a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    why = "Behaved as it should when last observed, %(seen)s; not observed since."
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, STORED - 1)
        raw.execute("INSERT INTO planner_memory (id, kept, body) VALUES (1, 5.0, '{}')")
        raw.execute(
            "INSERT INTO learned (key, body, updated) VALUES ('a@x', ?, 1)",
            (json.dumps({"why": "x %(seen)s", "args": {"seen": 1.0, "least": 3}}),),
        )
        raw.execute(
            "INSERT INTO input_checks (instance, point, verdict, why, args, checked)"
            " VALUES ('pump', 'p', 'usable', ?, ?, 1)",
            (why, json.dumps({"seen": 2.0})),
        )
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, STORED - 1)
        async with await Database.open(path) as db:
            assert db.renamed["kept"] == "stored"

            def read(t: Transaction) -> tuple[object, ...]:
                return (
                    t.execute("SELECT stored FROM planner_memory").fetchone()[0],
                    json.loads(t.execute("SELECT body FROM learned").fetchone()[0]),
                    t.execute("SELECT why, args FROM input_checks").fetchone(),
                )

            stored, learned, check = await db.run(read)
        assert stored == 5.0
        assert learned == {"why": "x %(observed)s", "args": {"least": 3, "observed": 1.0}}
        assert isinstance(check, tuple)
        assert check[0] == why.replace("%(seen)s", "%(observed)s")
        assert json.loads(check[1]) == {"observed": 2.0}


async def test_messages_in_the_replaced_words_are_reworded_where_stored(tmp_path: Path) -> None:
    """Migration 46: what failed, the planners' reasons (in English and in their parts) and
    the priority order's name, in the words the terms have, and a learned COP's `seen` as
    `observed`; a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    blocked = "the plan: the pump's own hot-water charges blocked; it charges at %(when)s"
    paused = "control is paused: the pump runs on its own settings"
    balance = "no cost/comfort balance: the pump's built-in offset"
    said = json.dumps([[blocked, {"when": "03:00"}], [paused, {}]])
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, REWORDED - 1)
        failed = {"what_label": "Weighing whether anyone is home", "error": "x", "id": "e1"}
        named = {"name_label": "Cost stance", "principal": "anna"}
        for key, args in (("failure:a", failed), ("intent:b", named)):
            raw.execute(
                "INSERT INTO events (key, kind, scope, audience, principal, message, args,"
                " raised, changed) VALUES (?, 'k', 'house', 'house', NULL, 'm', ?, 1, 1)",
                (key, json.dumps(args)),
            )
        planned = raw.execute(
            "INSERT INTO planned (t, planner, driving, setting, op, params, rank, why)"
            " VALUES (1, 'rules', 1, ?, 'activate', '{}', 5, ?)",
            (REF, blocked.replace("%(when)s", "03:00") + "; " + balance),
        ).lastrowid
        raw.execute("INSERT INTO planned_said (planned, said) VALUES (?, ?)", (planned, said))
        act = raw.execute(
            "INSERT INTO acts (t, setting, op, params, who, why, mode, outcome)"
            " VALUES (1, ?, 'restore', '{}', 'planner', ?, 'control', 'ok')",
            (REF, paused),
        ).lastrowid
        raw.execute("INSERT INTO act_said (act, said) VALUES (?, ?)", (act, said))
        raw.execute(
            "INSERT INTO intents (id, body, state, created) VALUES ('i', ?, 'active', 1)",
            (json.dumps({"kind": "priority_order", "why_args": named}),),
        )
        few = "%(observed)s of %(least)s charges or hours observed to learn from."
        raw.execute(
            "INSERT INTO learned (key, body, updated) VALUES ('cop@x', ?, 1)",
            (json.dumps({"why": few, "args": {"seen": 3, "least": 10}}),),
        )
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, REWORDED - 1)
        async with await Database.open(path) as db:

            def read(t: Transaction) -> dict[str, object]:
                return {
                    "events": [json.loads(a) for (a,) in t.execute("SELECT args FROM events")],
                    "planned": t.execute("SELECT why FROM planned").fetchone()[0],
                    "planned_said": json.loads(
                        t.execute("SELECT said FROM planned_said").fetchone()[0]
                    ),
                    "acts": t.execute("SELECT why FROM acts").fetchone()[0],
                    "act_said": json.loads(t.execute("SELECT said FROM act_said").fetchone()[0]),
                    "intent": json.loads(t.execute("SELECT body FROM intents").fetchone()[0]),
                    "learned": json.loads(t.execute("SELECT body FROM learned").fetchone()[0]),
                }

            found = await db.run(read)
        assert found["events"] == [
            {**failed, "what_label": "Assessing whether anyone is home"},
            {**named, "name_label": "Priority order"},
        ]
        assert found["planned"] == (
            "the plan: the hot-water charges the pump starts by itself are blocked; it charges at"
            " 03:00; shifting by price is off: the pump's built-in offset"
        )
        parts = [
            [R.BLOCK_PLANNED, {"when": "03:00"}],
            [R.CONTROL_PAUSED, {}],
        ]
        assert found["planned_said"] == found["act_said"] == parts
        assert found["acts"] == R.CONTROL_PAUSED
        assert found["intent"] == {
            "kind": "priority_order",
            "why_args": {**named, "name_label": "Priority order"},
        }
        assert found["learned"] == {"why": few, "args": {"least": 10, "observed": 3}}


async def test_the_last_stored_values_in_the_replaced_words_are_renamed(tmp_path: Path) -> None:
    """Migration 47: an act's outcome and the planner's memory of it, the event kind of a
    released setting, and a plugin's fail-safe report not yet acknowledged; the rest stays,
    and a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    released = "setting.let_go:" + REF
    reported = {
        "3": {"path": "hp1/cs1/heating.offset", "outcome": "put_back", "t": "x"},
        "4": {"path": "hp1/dhw/block", "outcome": "skipped", "t": "y"},
    }
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, RETAINED - 1)
        raw.execute(
            "INSERT INTO acts (t, setting, op, params, who, why, mode, outcome) VALUES"
            " (1, ?, 'set', '{}', 'planner', 'w', 'control', 'not_kept'),"
            " (2, ?, 'set', '{}', 'planner', 'w', 'control', 'verified')",
            (REF, REF),
        )
        raw.execute(
            "INSERT INTO planner_memory (id, stored, body) VALUES (1, 5.0, ?)",
            (json.dumps({"not_kept": {"k": 9.0}, "spent": []}),),
        )
        raw.execute(
            "INSERT INTO events (key, kind, scope, audience, principal, message, args,"
            " raised, changed) VALUES (?, 'setting.let_go', ?, 'house', NULL, 'm', '{}', 1, 1)",
            (released, REF),
        )
        raw.execute(
            "INSERT INTO config (kind, id, body, updated) VALUES ('plugin_state', 'pump', ?, 1)",
            (json.dumps({"data": {"failsafe_reported": reported, "blocks": {}}}),),
        )
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, RETAINED - 1)
        async with await Database.open(path) as db:
            assert db.renamed["not_kept"] == "not_retained"

            def read(t: Transaction) -> tuple[object, ...]:
                return (
                    [o for (o,) in t.execute("SELECT outcome FROM acts ORDER BY t")],
                    json.loads(t.execute("SELECT body FROM planner_memory").fetchone()[0]),
                    t.execute("SELECT key, kind FROM events").fetchone(),
                    json.loads(
                        t.execute("SELECT body FROM config WHERE kind = 'plugin_state'").fetchone()[
                            0
                        ]
                    )["data"],
                )

            outcomes, memory, event, data = await db.run(read)
        assert outcomes == ["not_retained", "verified"]
        assert memory == {"not_retained": {"k": 9.0}, "spent": []}
        assert event == ("setting.released:" + REF, "setting.released")
        assert data == {
            "failsafe_reported": {
                "3": {**reported["3"], "outcome": "restored"},
                "4": reported["4"],
            },
            "blocks": {},
        }


async def test_the_house_model_is_three_lags_and_its_rooms_the_median(tmp_path: Path) -> None:
    """Migration 48: a stored house model (and its validated copy) is its single fit as one
    of `fits`; a stored day's room is its climate system's rooms' median, from the 15-minute
    means where no raw is kept and the raw after, an unusable room left out and the rest of
    the day as stored; an hour with no samples left to work it out from keeps its room as
    stored; a fit outside a house's range is said in today's words."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    system, t0 = "pump:hp1/cs1", 1_790_000_000.0
    one = {
        "alpha": 0.3,
        "beta": 0.1,
        "sigma": 0.0,
        "omega": 0.0,
        "gamma": 0.0,
        "r": 0.2,
        "lag": 3.0,
        "error": 0.21,
    }
    day: dict[str, Any] = {
        "day": "2026-09-23",
        "hours": [
            {"t": t0, "room": 24.0, "outdoor": 1.0, "sun": 120.0, "wind": 3.0, "skip": None},
            {
                "t": t0 + 3600,
                "room": 23.0,
                "outdoor": 2.0,
                "sun": 80.0,
                "wind": 2.0,
                "skip": "airing",
            },
        ],
    }
    later = t0 + 3 * 86_400
    unread: dict[str, Any] = {
        "day": "2026-09-26",
        "hours": [
            {"t": later, "room": 21.5, "outdoor": 0.0, "sun": 0.0, "wind": 1.0, "skip": None}
        ],
    }
    rooms = {
        "a": (system, 20.0),
        "b": (system, 22.0),
        "c": (system, 40.0),
        "d": (system, 30.0),
        "e": ("pump:hp1/cs2", 10.0),
    }
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, HOUSE - 1)
        for id, (scope, temp) in rooms.items():
            raw.execute(
                "INSERT INTO config (kind, id, body, updated) VALUES ('room', ?, ?, 1)",
                (id, json.dumps({"name": id, "climate_system": scope})),
            )
            raw.execute(
                "INSERT INTO config (kind, id, body, updated) VALUES ('sensor', ?, ?, 1)",
                (f"s-{id}", json.dumps({"name": id, "source": "mqtt", "topic": id, "room": id})),
            )
            raw.executemany(
                "INSERT INTO history_15m (instance, point, slot, min, mean, max, last, n)"
                " VALUES ('site', ?, ?, ?, ?, ?, ?, 1)",
                [
                    (
                        f"room.{id}/temperature",
                        t0 + 900 * j,
                        temp,
                        temp + (1.5 if j >= 4 else 0),
                        temp,
                        temp,
                    )
                    for j in range(8)
                ],
            )
        # Room a's raw history begins with the second hour: its 15-minute means stand in
        # only before.
        raw.execute(
            "INSERT INTO history (instance, point, t, value, text, quality)"
            " VALUES ('site', 'room.a/temperature', ?, 25.0, NULL, 'good')",
            (t0 + 3600,),
        )
        raw.execute(
            "INSERT INTO input_checks (instance, point, verdict, why, args, checked)"
            " VALUES ('site', 'room.c/temperature', 'not_usable', 'w', '{}', 1)"
        )
        raw.execute(
            "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, 'house_day', ?, ?)",
            (system, t0, json.dumps(day)),
        )
        # Days later, beyond every sample kept: no median to work out, so the room as stored.
        raw.execute(
            "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, 'house_day', ?, ?)",
            (system, later, json.dumps(unread)),
        )
        model = {
            "name": "house.model",
            "scope": system,
            "kind": "model",
            "value": one,
            "validated": one,
            "state": "validated",
            "why": "w",
            "args": {},
        }
        far = {
            "name": "house.household",
            "scope": system,
            "kind": "model",
            "value": None,
            "state": "learning",
            "args": {"tau": 700},
            "why": "The fit gives a time constant of %(tau)s hours, which isn't a house's.",
        }
        raw.executemany(
            "INSERT INTO learned (key, body, updated) VALUES (?, ?, 1)",
            [
                (f"house.model@{system}", json.dumps(model)),
                (f"house.household@{system}", json.dumps(far)),
            ],
        )
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, HOUSE - 1)
        async with await Database.open(path) as db:

            def read(t: Transaction) -> tuple[Any, ...]:
                stored = [b for (b,) in t.execute("SELECT body FROM learn_events ORDER BY t")]
                learned = dict(t.execute("SELECT key, body FROM learned"))
                return [json.loads(b) for b in stored], {
                    k: json.loads(v) for k, v in learned.items()
                }

            (stored, kept), learned = await db.run(read)
            assert kept == unread
        # The first hour: a 20, b 22, d 30 (c unusable, e another system's): 22. The second:
        # a's raw 25, b 22, d 30: 25.
        assert [x["room"] for x in stored["hours"]] == [22.0, 25.0]
        assert [{k: v for k, v in x.items() if k != "room"} for x in stored["hours"]] == [
            {k: v for k, v in x.items() if k != "room"} for x in day["hours"]
        ]
        house = learned[f"house.model@{system}"]
        assert house["value"] == house["validated"] == {"fits": [one], "error": 0.21}
        household = learned[f"house.household@{system}"]
        assert (household["why"], household["args"]) == (NO_HOUSE, {})


OLD_WEATHER = (
    "%(lead)s for the %(temp)s °C expected in %(hours)s hours, as the floor or radiators take"
    " that long"
)
OLD_HEATING = [
    (
        [
            [
                "%(room)s is %(temp)s °C, above its %(high)s °C: less heat",
                {"room": "Hall", "temp": 21.6, "high": 21},
            ]
        ],
        "Hall is 21.6 °C, above its 21 °C: less heat",
        [[R.ABOVE, {"room": "Hall", "temp": 21.6, "high": 21}]],
        "Hall is 21.6 °C, above its 21 °C",
    ),
    (
        [
            [
                "%(room)s is %(temp)s °C, below its %(low)s °C: more heat",
                {"room": "Stairs", "temp": 17.9, "low": 18},
            ],
            [R.NOT_RAISED, {"why_label": R.QUIET_HOURS}],
        ],
        "Stairs is 17.9 °C, below its 18 °C: more heat; not raised: quiet hours",
        [
            [R.BELOW, {"room": "Stairs", "temp": 17.9, "low": 18}],
            [R.NOT_RAISED, {"why_label": R.QUIET_HOURS}],
        ],
        "Stairs is 17.9 °C, below its 18 °C; not raised: quiet hours",
    ),
    (
        [["%(room)s is below its comfort range: more heat", {"room": "Hall"}]],
        "Hall is below its comfort range: more heat",
        [[R.ROOM_BELOW, {"room": "Hall"}]],
        "Hall is below its comfort range",
    ),
    (
        [["%(room)s is above its comfort range: less heat", {"room": "Hall"}]],
        "Hall is above its comfort range: less heat",
        [[R.ROOM_ABOVE, {"room": "Hall"}]],
        "Hall is above its comfort range",
    ),
    (
        [["more heat, to keep the rooms near %(temp)s °C", {"temp": 21.5}]],
        "more heat, to keep the rooms near 21.5 °C",
        [[R.ROOMS_NEAR, {"temp": 21.5}]],
        "keeping the rooms near 21.5 °C",
    ),
    (
        [["less heat: the rooms stay near %(temp)s °C", {"temp": 21}]],
        "less heat: the rooms stay near 21 °C",
        [[R.ROOMS_NEAR, {"temp": 21}]],
        "keeping the rooms near 21 °C",
    ),
    (
        [
            [
                "cheap hours: warming %(room)s toward %(target)s °C, high in its comfort range",
                {"room": "Living room", "target": 21.8},
            ]
        ],
        "cheap hours: warming Living room toward 21.8 °C, high in its comfort range",
        [[R.CHEAP_WARMING, {"room": "Living room", "target": 21.8}]],
        "cheap hours: steering Living room toward 21.8 °C, high in its comfort range",
    ),
    (
        [
            [
                "expensive hours: letting %(room)s drift to %(target)s °C, low in its"
                " comfort range",
                {"room": "Living room", "target": 20.6},
            ]
        ],
        "expensive hours: letting Living room drift to 20.6 °C, low in its comfort range",
        [[R.EXPENSIVE_DRIFT, {"room": "Living room", "target": 20.6}]],
        "expensive hours: steering Living room toward 20.6 °C, low in its comfort range",
    ),
    (
        [
            ["cheap hour: the heat raised %(shift)s ahead of more expensive ones", {"shift": "+2"}],
            [OLD_WEATHER, {"lead": "-1", "temp": 3, "hours": 6}],
        ],
        "cheap hour: the heat raised +2 ahead of more expensive ones; -1 for the 3 °C expected in"
        " 6 hours, as the floor or radiators take that long",
        [
            [R.CHEAP_RAISED, {"shift": "+2"}],
            [R.WEATHER, {"lead": "-1", "temp": 3, "hours": 6}],
        ],
        "cheap hour, ahead of more expensive ones; 3 °C expected in 6 hours, and the heat takes"
        " about that long to show",
    ),
    (
        [["expensive hour: the heat lowered %(shift)s, made up in cheaper ones", {"shift": "-2"}]],
        "expensive hour: the heat lowered -2, made up in cheaper ones",
        [[R.EXPENSIVE_LOWERED, {"shift": "-2"}]],
        "expensive hour, made up in cheaper ones",
    ),
    (
        [["an average hour: normal heat", {}]],
        "an average hour: normal heat",
        [[R.AVERAGE_HOUR, {}]],
        "an average hour",
    ),
    (
        [
            ["heating ahead of the weather", {}],
            [OLD_WEATHER, {"lead": "+2", "temp": -8, "hours": 9}],
        ],
        "heating ahead of the weather; +2 for the -8 °C expected in 9 hours, as the floor or"
        " radiators take that long",
        [
            [R.AHEAD_OF_WEATHER, {}],
            [R.WEATHER, {"lead": "+2", "temp": -8, "hours": 9}],
        ],
        "heating ahead of the weather; -8 °C expected in 9 hours, and the heat takes about that"
        " long to show",
    ),
]
"""Each reworded heating reason as stored before migration 49 (its parts, its English) and
after it."""


async def test_the_heating_reasons_say_what_a_change_does(tmp_path: Path) -> None:
    """Migration 49: every reworded heating reason, in its parts and in English, in the
    decisions planned and the changes asked; a reason only in English (stored before the
    parts were) too; others left as they are, the held room's "the heat isn't lowered" among
    them; a second run changes nothing."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    held = "Hall is 17.9 °C, below its 18 °C: the heat isn't lowered"
    held_said = [[R.BELOW_HELD, {"room": "Hall", "temp": 17.9, "low": 18}]]
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, HEATING - 1)
        cases = [(old, why) for old, why, _, _ in OLD_HEATING] + [(held_said, held)]
        for old, why in cases:
            planned = raw.execute(
                "INSERT INTO planned (t, planner, driving, setting, op, params, rank, why)"
                " VALUES (1, 'rules', 1, 'pump:hp1/cs1/heating.offset', 'set', '{}', 7, ?)",
                (why,),
            ).lastrowid
            raw.execute(
                "INSERT INTO planned_said (planned, said) VALUES (?, ?)", (planned, json.dumps(old))
            )
            act = raw.execute(
                "INSERT INTO acts (t, setting, op, params, who, why, mode, outcome)"
                " VALUES (1, 'pump:hp1/cs1/heating.offset', 'set', '{}', 'planner', ?, 'shadow',"
                " 'shadowed')",
                (why,),
            ).lastrowid
            raw.execute("INSERT INTO act_said (act, said) VALUES (?, ?)", (act, json.dumps(old)))
        raw.execute(
            "INSERT INTO acts (t, setting, op, params, who, why, mode, outcome)"
            " VALUES (0, 'pump:hp1/cs1/heating.offset', 'set', '{}', 'planner', ?, 'shadow',"
            " 'shadowed')",
            (OLD_HEATING[0][1],),
        )
    expected = [(new, why) for _, _, new, why in OLD_HEATING] + [(held_said, held)]
    for _ in range(2):
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            back(raw, HEATING - 1)
        async with await Database.open(path) as db:

            def read(t: Transaction) -> dict[str, list[Any]]:
                return {
                    "planned": [
                        (json.loads(s), w)
                        for s, w in t.execute(
                            "SELECT s.said, p.why FROM planned p JOIN planned_said s"
                            " ON s.planned = p.id ORDER BY p.id"
                        )
                    ],
                    "acts": [
                        (json.loads(s), w)
                        for s, w in t.execute(
                            "SELECT s.said, a.why FROM acts a JOIN act_said s ON s.act = a.id"
                            " ORDER BY a.id"
                        )
                    ],
                    "english": [
                        w
                        for (w,) in t.execute(
                            "SELECT why FROM acts WHERE id NOT IN (SELECT act FROM act_said)"
                        )
                    ],
                }

            found = await db.run(read)
        assert found["planned"] == found["acts"] == expected
        assert found["english"] == [OLD_HEATING[0][3]]


async def test_what_the_migrations_renamed_is_known_once(tmp_path: Path) -> None:
    """For the audit log: what was renamed on the start that ran the migrations, nothing on
    the next, and nothing for a database just made."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path) as db:
        assert db.renamed == {}
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        back(raw, RENAMED - 1)
    async with await Database.open(path) as db:
        assert db.renamed["settings.read"] == "config.read"
        assert db.renamed["plugin settings"] == "plugin config"
        assert db.renamed["levers.control"] == "settings.control"
    async with await Database.open(path) as db:
        assert db.renamed == {}


async def test_a_change_in_flight_may_still_come(tmp_path: Path) -> None:
    """In flight as Thermaestro is updated: kept as in flight, and as one that may still come.
    A one-shot leaves nothing to restore, and isn't."""
    path = tmp_path / "thermaestro.db"
    async with await Database.open(path):
        pass
    with closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute("DROP TABLE claim_outstanding")
        raw.execute(f"PRAGMA user_version = {OUTSTANDING - 1}")
        raw.executemany(
            "INSERT INTO claim_inflight (setting, op, params) VALUES (?, ?, ?)",
            [
                ("dev:hp1/block", "activate", "{}"),
                ("dev:hp1/boost", "start", "{}"),
                ("dev:hp1/offset", "set", '{"value": 2}'),
            ],
        )
    for _ in range(2):  # and only once
        async with await Database.open(path) as db:

            def read(t: Transaction) -> tuple[int, list[Any]]:
                return (
                    t.execute("SELECT count(*) FROM claim_inflight").fetchone()[0],
                    t.execute(
                        "SELECT setting, op, params FROM claim_outstanding ORDER BY setting"
                    ).fetchall(),
                )

            inflight, outstanding = await db.run(read)
        assert inflight == 3
        assert [tuple(row) for row in outstanding] == [
            ("dev:hp1/block", "activate", "{}"),
            ("dev:hp1/offset", "set", '{"value": 2}'),
        ]
