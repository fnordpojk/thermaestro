"""An installation's recording exported and replayed: a synthetic one, made from the
simulated house's tank, whose draws are known, so they serve as the labels."""

import gzip
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from test_learn_tank import DAYS, recorded, truth

from thermaestro.cap.messages import Described
from thermaestro.cap.model import Delivery, Node, Point, Presence
from thermaestro.core.values import Key
from thermaestro.learn.records import HOUSE_DAY, HouseDay, HouseHour
from thermaestro.replay import export, replay
from thermaestro.replay.labels import Label, read_labels
from thermaestro.replay.run import ReplayError, read
from thermaestro.store import Database, Home, Location, Plugin, Sensor
from thermaestro.store.database import VERSION

KEYS = {
    "top": Key("dev", "hp1/dhw/temp.top"),
    "low": Key("dev", "hp1/dhw/temp.charge"),
    "demand": Key("dev", "hp1/demand"),
}


def described() -> Described:
    every = Delivery(how="on_change")
    return Described(
        nodes=(
            Node(path="hp1", kind="unit", presence=Presence(how="configured")),
            Node(path="hp1/dhw", kind="dhw_tank", presence=Presence(how="configured")),
        ),
        points=tuple(Point(path=k.point, delivery=every) for k in KEYS.values()),
    )


async def recording(path: Path) -> Path:
    """The plant's tank, kept as an installation keeps it, and exported."""
    _, series = recorded()
    db_path = path / "installation.db"
    async with await Database.open(db_path) as db:
        await db.put(Location(latitude=59.3, longitude=18.1, timezone="UTC"))
        await db.put(Home(house="average"))
        await db.put(Plugin(plugin="nibe", config={"host": "192.0.2.7", "model": "F1245"}), "pump")
        body = described().model_dump_json(exclude={"id"})
        await db.run(
            lambda t: t.execute(
                "INSERT INTO described (instance, body, updated) VALUES ('dev', ?, 0)", (body,)
            )
        )
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (k.instance, k.point, s.t, s.value, s.text, s.quality)
                    for name, k in KEYS.items()
                    for s in series[name]
                ],
            )
        )
        out = path / "week.jsonl.gz"
        start, end = series["top"][0].t - 60, series["top"][-1].t + 60
        counts = await export(db, out, start, end)
    assert counts["described"] == 1
    assert counts["history"] == sum(len(series[n]) for n in KEYS)
    return out


def labels() -> list[Label]:
    scenario, _ = recorded()
    out = []
    for n in range(DAYS):
        day = date(2026, 1, 12) + timedelta(days=n)
        out += [
            Label(when.timestamp(), "draw", liters)
            for when, liters in truth(scenario, day)
            if liters >= 12
        ]
    return out


async def test_an_export_leaves_out_secrets_addresses_and_coordinates(tmp_path: Path) -> None:
    out = await recording(tmp_path)
    with gzip.open(out, "rt", encoding="utf-8") as f:
        text = f.read()
    assert "192.0.2.7" not in text  # the pump's address
    assert "59.3" not in text  # the location's coordinates
    assert "18.1" not in text
    header = json.loads(text.splitlines()[0])
    assert header["format"] == "thermaestro-export"
    assert header["timezone"] == "UTC"
    kinds = {json.loads(line)["record"] for line in text.splitlines()}
    assert {"header", "described", "config", "history"} <= kinds


async def test_an_export_carries_the_house_learners_days(tmp_path: Path) -> None:
    """Its stored hours, with the sun and wind as forecast then: past forecasts are kept a
    week, these as long as the learner learns from them. Only the period's."""
    path = tmp_path / "installation.db"
    start = datetime(2026, 1, 12, tzinfo=UTC).timestamp()
    hour = HouseHour(t=start, room=21.0, outdoor=-3.5, water=30.0, sun=180.0, wind=4.0)
    day = HouseDay(day=date(2026, 1, 12), hours=[hour])
    async with await Database.open(path) as db:
        await db.put(Location(latitude=59.3, longitude=18.1, timezone="UTC"))
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO learn_events (scope, kind, t, body) VALUES (?, ?, ?, ?)",
                [
                    ("pump:hp1/cs1", HOUSE_DAY.name, at, day.model_dump_json())
                    for at in (start, start - 86_400)
                ],
            )
        )
        out = tmp_path / "days.jsonl.gz"
        counts = await export(db, out, start, start + 86_400)
    assert counts["house_day"] == 1
    with gzip.open(out, "rt", encoding="utf-8") as f:
        found = [json.loads(line) for line in f if '"record":"house_day"' in line]
    assert [(d["scope"], d["t"]) for d in found] == [("pump:hp1/cs1", start)]
    assert found[0]["body"]["hours"][0]["sun"] == 180.0


async def test_the_tank_is_learned_on_replay_and_its_draws_scored(tmp_path: Path) -> None:
    out = await recording(tmp_path)
    summary = await replay(out, tmp_path / "replayed", labels=labels())
    # Every whole day but the last, which is read an hour after it ends: not recorded.
    assert len(summary["days"]) == DAYS - 1
    assert summary["coverage"]["dev:hp1/dhw/temp.top"]["samples"] > 0
    card = summary["scorecard"]
    assert card["found"] >= 0.8 * (card["found"] + card["missed"])
    inputs = json.loads((tmp_path / "replayed" / "inputs.json").read_text())
    assert {i["point"]: i["verdict"] for i in inputs}["hp1/dhw/temp.top"] == "usable"
    learned = json.loads((tmp_path / "replayed" / "learned.json").read_text())["replayed"]
    assert "tank.demand@dev:hp1/dhw" in learned
    # Whether anyone was home, assessed as it would have been: drawn from every day, so
    # someone was, and never nobody.
    concluded = [(c["state"], c["why"]) for c in summary["occupancy"]]
    assert concluded[0] == ("home", "draw")
    assert ("away", "quiet") not in concluded
    stored = (tmp_path / "replayed" / "occupancy.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in stored] == summary["occupancy"]
    # The tank by condition: every day at home here, each evaluated with what was learned by
    # the night before; the week once it had seen a day, the line by kind of day once days
    # were kept with their kinds.
    by = summary["by_condition"]
    assert json.loads((tmp_path / "replayed" / "conditions.json").read_text()) == by
    home = by["tank"]["dev:hp1/dhw"]["home"]
    assert home["days"] == len(summary["days"])
    assert home["week"] is not None
    assert home["line"] is not None
    assert 0.0 <= home["within"] <= 1.0
    assert by["house"] == {}  # no climate system in this recording


async def test_replaying_fewer_days_gives_the_same_for_those_days(tmp_path: Path) -> None:
    """Causal: nothing learned on a day depends on what came after it."""
    out = await recording(tmp_path)
    await replay(out, tmp_path / "all")
    await replay(out, tmp_path / "three", days=3)

    def lines(path: Path) -> list[dict[str, object]]:
        found = []
        for line in path.read_text().splitlines():
            row = json.loads(line)
            found.append(row)
        return found

    every = lines(tmp_path / "all" / "learned.jsonl")
    first = lines(tmp_path / "three" / "learned.jsonl")
    days = sorted({r["day"] for r in first})  # type: ignore[type-var]
    assert len(days) == 3
    assert [r for r in every if r["day"] in days] == first
    # Whether anyone was home, too: the same for the days both assessed.
    all_home = lines(tmp_path / "all" / "occupancy.jsonl")
    three_home = lines(tmp_path / "three" / "occupancy.jsonl")
    assert three_home
    assert all_home[: len(three_home)] == three_home


async def test_a_sensor_on_for_days_stays_on_through_each_days_learning(tmp_path: Path) -> None:
    """The sofa on from the start, through three nights, each followed by the learners'
    run, and off at noon on the fourth day: home all along, and nobody home only twelve
    quiet hours after it went off, as the core assesses it live. The history keeps on as 1."""
    start = datetime(2026, 1, 12, tzinfo=UTC).timestamp()
    off = start + 3.5 * 86_400
    async with await Database.open(tmp_path / "installation.db") as db:
        await db.put(Location(latitude=59.3, longitude=18.1, timezone="UTC"))
        for id, point, quantity in (
            ("alarm", "ha:alarm_control_panel.house", "alarm_panel"),
            ("sofa", "ha:binary_sensor.sofa", "occupancy"),
        ):
            await db.put(
                Sensor(name=id, source="point", point=point, quantity=quantity, placement="other"),
                id,
            )
        rows = [
            ("sensors", "alarm/alarm_panel", start + 60, None, "disarmed", "good"),
            ("sensors", "sofa/occupancy", start + 60, 1.0, None, "good"),
            ("sensors", "sofa/occupancy", off, 0.0, None, "good"),
        ]
        await db.run(
            lambda t: t.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        )
        recorded = tmp_path / "sofa.jsonl.gz"
        await export(db, recorded, start, start + 6 * 86_400)
    summary = await replay(recorded, tmp_path / "replayed")
    assert len(summary["days"]) == 4  # a learners' run after each of four nights
    stored = [
        json.loads(line)
        for line in (tmp_path / "replayed" / "occupancy.jsonl").read_text().splitlines()
    ]
    assert stored == summary["occupancy"]
    assert [(c["state"], c["why"]) for c in stored] == [("home", "activity"), ("away", "quiet")]
    away = stored[1]
    began = datetime.fromisoformat(away["began"]).timestamp()
    concluded = datetime.fromisoformat(away["concluded"]).timestamp()
    # The history goes in every five minutes, so its off is seen within five.
    assert off - 60 <= began <= off + 300
    assert off + 12 * 3600 <= concluded <= off + 12 * 3600 + 900
    # Each day replayed, as the learners read it at the end: left at noon on the fourth.
    assert summary["conditions"] == {
        "2026-01-13": "home",
        "2026-01-14": "home",
        "2026-01-15": "departure",
        "2026-01-16": "away",
    }


def test_labels_are_read_in_the_houses_time(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    path.write_text("time,what,liters\n2026-10-14 07:15,shower,40\n2026-10-14 21:00,bath,\n")
    found = read_labels(path, UTC)
    assert found[0] == Label(datetime(2026, 10, 14, 7, 15, tzinfo=UTC).timestamp(), "shower", 40.0)
    assert found[1].liters is None
    bad = tmp_path / "bad.csv"
    bad.write_text("time,what\nyesterday,shower\n")
    with pytest.raises(ValueError, match="a time such as"):
        read_labels(bad, UTC)


def made_at(path: Path, database: object) -> Path:
    """An export's header, and a record of the configuration as named before migration 37."""
    out = path / "old.jsonl.gz"
    header = {"record": "header", "format": "thermaestro-export", "version": 1}
    with gzip.open(out, "wt", encoding="utf-8") as f:
        f.write(json.dumps({**header, "database": database, "start": 0.0, "end": 1.0}) + "\n")
        f.write(json.dumps({"record": "setting", "kind": "control", "id": "", "body": {}}) + "\n")
    return out


@pytest.mark.parametrize(
    ("database", "why"),
    [
        (
            32,
            r"made at database version 32, and this Thermaestro reads exports made at"
            rf" version {VERSION}: export the period again, or convert",
        ),
        (VERSION - 1, rf"made at database version {VERSION - 1}, and"),
        (VERSION + 1, rf"made at database version {VERSION + 1}, and"),
        (None, "doesn't say which database version"),
        (True, "doesn't say which database version"),
    ],
)
def test_an_export_made_at_another_version_is_refused(
    tmp_path: Path, database: object, why: str
) -> None:
    """Its records are as stored then, and would be skipped or misread: refused before
    anything is replayed."""
    with pytest.raises(ReplayError, match=why):
        read(made_at(tmp_path, database))


async def test_the_replay_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import asyncio

    from thermaestro.cli import main

    out = await recording(tmp_path)
    labels = tmp_path / "labels.csv"
    labels.write_text("time,what\n2026-01-13 06:30,shower\n")
    code = await asyncio.to_thread(
        main, ["replay", str(out), str(tmp_path / "r"), "--labels", str(labels), "--days", "2"]
    )
    assert code == 0
    said = capsys.readouterr().out
    assert "replayed 2 days" in said
    assert "labels: 1 found, 0 missed" in said
    assert "tank dev:hp1/dhw, quantile loss: " in said
    assert await asyncio.to_thread(main, ["replay", str(labels), str(tmp_path / "x")]) == 2


async def test_the_raw_history_is_kept_as_long_as_on_an_installation(tmp_path: Path) -> None:
    """Older readings are folded into 15-minute aggregates as an installation folds them, so
    the learners see what they would have seen."""
    from thermaestro.core.values import HELD_MAX_S
    from thermaestro.replay.run import AFTER_S

    out = await recording(tmp_path)
    summary = await replay(out, tmp_path / "short", raw_days=2)
    last = date.fromisoformat(summary["days"][-1])
    end = datetime.combine(last + timedelta(days=1), datetime.min.time(), UTC).timestamp()
    cutoff = end + AFTER_S - 2 * 86_400
    async with await Database.open(tmp_path / "short" / "replay.db") as db:
        oldest = await db.run(lambda t: t.execute("SELECT MIN(t) FROM history").fetchone()[0])
        folded = await db.run(lambda t: t.execute("SELECT COUNT(*) FROM history_15m").fetchone()[0])
    assert oldest >= cutoff - HELD_MAX_S - 900  # the reading before the cutoff holds on past it
    assert folded > 0
