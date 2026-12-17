"""Rooms that are watched only: what the house has, the defaults seeded from it, the check of
a new comfort range, and what the heating learner learns from. The planner's side is in
`test_planner_rules` and `test_planner_watch`."""

from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from thermaestro.cap.model import Rating
from thermaestro.core import AuditLog, Values
from thermaestro.core.house import House
from thermaestro.intents import Capabilities, kinds
from thermaestro.intents.entry import NO_ROOM_SENSOR, _gaps
from thermaestro.learn import Learnings
from thermaestro.learn.heating import Heating
from thermaestro.store import Database, Room, Sensor, steering_rooms

CS = "pump:hp1/cs1"
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


async def stocked(db: Database, *, stairs_steers: bool = False) -> None:
    """A hall that steers and a stairwell watched only, each with a temperature sensor; and
    a room with no sensor, left out of both."""
    await db.put(Room(name="Hall", climate_system=CS), "hall")
    await db.put(Room(name="Stairs", climate_system=CS, steers=stairs_steers), "stairs")
    await db.put(Room(name="Attic", climate_system=CS, steers=False), "attic")
    await db.put(Sensor(name="Hall", source="mqtt", topic="t/hall", room="hall"), "hall")
    await db.put(Sensor(name="Stairs", source="mqtt", topic="t/stairs", room="stairs"), "stairs")


class Week:
    """Values with a week of history for every point: a mean of 21 °C a day."""

    latest: dict[Any, Any] = {}  # noqa: RUF012 - a stand-in, never changed

    async def first(self, key: object) -> float:
        return NOW.timestamp() - 30 * 86400

    async def daily(self, key: object, *args: object) -> list[tuple[date, float, float, float]]:
        return [(date(2026, 12, d), 20.0, 21.0, 22.0) for d in range(10, 17)]


def house(db: Database) -> House:
    host = cast(Any, SimpleNamespace(instances={}))
    return House(db, host, cast(Values, Week()))


async def test_a_room_watched_only_has_its_range_but_steers_nothing(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        await stocked(db)
        rooms, watched = await house(db)._rooms({CS})
        assert rooms == {"room:hall": CS, "room:stairs": CS}  # its climate system's range too
        assert watched == {"room:stairs"}
        caps = Capabilities(systems=frozenset({CS}), rooms=rooms, watched=watched)
        assert caps.steering == {"room:hall": CS}


async def test_a_room_watched_only_seeds_nothing(tmp_path: Path) -> None:
    """The comfort range a climate system is seeded with comes from the rooms that steer it;
    with none but a room watched only, it has no room sensor to seed from."""
    async with await Database.open(tmp_path / "t.db") as db:
        await stocked(db)
        found = house(db)
        rooms, watched = await found._rooms({CS})
        found.capabilities = Capabilities(systems=frozenset({CS}), rooms=rooms, watched=watched)
        seeded = await found.found()
        assert seeded.rooms == {"room:hall": CS}
        assert set(seeded.room_means) == {"room:hall"}
        assert seeded.systems == (CS,)
        # The hall gone: the stairwell alone doesn't seed it.
        found.capabilities = Capabilities(
            systems=frozenset({CS}), rooms={"room:stairs": CS}, watched=frozenset({"room:stairs"})
        )
        alone = await found.found()
        assert (alone.rooms, dict(alone.room_means)) == ({}, {})


def test_a_comfort_range_over_rooms_watched_only_has_no_room_sensor() -> None:
    intent = kinds.comfort_range(CS, [("day", ((), None, None))], principal="user:a", created=NOW)
    watched = Capabilities(
        systems=frozenset({CS}),
        offset=frozenset({CS}),
        rooms={"room:stairs": CS},
        watched=frozenset({"room:stairs"}),
    )
    assert [message for message, _ in _gaps(intent, watched)] == [NO_ROOM_SENSOR]
    steering = Capabilities(
        systems=frozenset({CS}), offset=frozenset({CS}), rooms={"room:stairs": CS}
    )
    assert _gaps(intent, steering) == []


async def test_the_optimizer_keeps_no_room_watched_only_in_or_out(tmp_path: Path) -> None:
    """The optimizer's guards, no room below its range given less heat nor one above it
    more, are for rooms the heat reaches: a stairwell watched only, however cold, sets none."""
    from test_planner_rules import CS as SYSTEM
    from test_planner_rules import comfort_range, rooms, situation

    from thermaestro.planner.optimizer import Optimizer

    cold = rooms(situation([comfort_range()]), {"stairs": 17.0})
    async with await Database.open(tmp_path / "t.db") as db:
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()
        host = cast(Any, SimpleNamespace(instances={}))
        optimizer = Optimizer(db, Values(db), host, learnings)
        steering = await optimizer.now(cold, cast(Any, None))
        assert steering.rooms_below == {SYSTEM: "stairs"}
        watched = replace(cold, rooms=[replace(r, steers=False) for r in cold.rooms])
        assert (await optimizer.now(watched, cast(Any, None))).rooms_below == {}


def test_each_climate_systems_steering_rooms() -> None:
    """As the house is learned on and its plan's rooms are checked against: the rooms that
    steer, by id; not one watched only, nor one without a climate system."""
    rooms = {
        "stairs": Room(name="Stairs", climate_system=CS, steers=False),
        "office": Room(name="Office", climate_system=CS),
        "hall": Room(name="Hall", climate_system=CS),
        "loft": Room(name="Loft"),
    }
    assert steering_rooms(rooms) == {CS: ["hall", "office"]}


async def test_the_planner_marks_a_room_watched_only(tmp_path: Path) -> None:
    from thermaestro.planner import Planner

    caps = Capabilities(
        systems=frozenset({CS}),
        rooms={"room:hall": CS, "room:stairs": CS},
        watched=frozenset({"room:stairs"}),
    )
    async with await Database.open(tmp_path / "t.db") as db:
        nothing = cast(Any, None)
        audit = AuditLog(tmp_path / "audit")
        planner = Planner(db, Values(db), nothing, nothing, nothing, nothing, audit)
        found = [(r.scope, r.steers) for r in planner._readings(caps, NOW)]
        assert found == [("room:hall", True), ("room:stairs", False)]


async def test_the_heating_learner_leaves_a_room_watched_only_out(tmp_path: Path) -> None:
    node = SimpleNamespace
    described = node(
        nodes=[
            node(path="hp1", kind="unit", rating=None),
            node(
                path="hp1/cs1",
                kind="climate_system",
                rating=Rating(offset_step_k=2.5, basis="the manual"),
            ),
        ],
        points=[],
        settings=[],
    )
    host = cast(Any, node(instances={"pump": node(described=described)}))
    async with await Database.open(tmp_path / "t.db") as db:
        await stocked(db)
        learnings = Learnings(db, AuditLog(tmp_path / "audit"))
        await learnings.load()
        [keys] = await Heating(db, Values(db), host, learnings, lambda key: True).systems()
        assert keys.rooms == ["hall"]
        await stocked(db, stairs_steers=True)
        [keys] = await Heating(db, Values(db), host, learnings, lambda key: True).systems()
        assert keys.rooms == ["hall", "stairs"]
