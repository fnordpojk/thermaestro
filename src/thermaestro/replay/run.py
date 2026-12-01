"""An export replayed: the learners run over it day by day, in the time it was recorded.

Everything but the history, the forecasts' leads and what was decided is loaded first: the
settings, the descriptions, intents, the forecasts' and prices' intervals. The history then
goes in a day at a time, only what had been recorded by then (and the forecasts' leads
measured by then), and at the end of each day, an hour on, as the core does, the inputs
are checked and the learners run with the clock at that moment. So nothing learns from
what came after: replaying fewer days gives the same values for those days.

Written to the output directory:
- `audit.json`: the export's SHA-256, its header, the days replayed, and each point's
  coverage (its first and last sample, how many, the hours it covered);
- `learned.jsonl`: every learned value after each day: its state, value and what is used;
- `inputs.json`: how each input was evaluated at the end;
- `learned.json`: what was learned at the end, alongside what the installation had learned
  when it was exported;
- `occupancy.jsonl`: whether anyone was home, each conclusion as evaluated minute by minute;
  `audit.json` gives each day's label from them, as the learners read it at the end
  (`learn.occupied`);
- `conditions.json`: how the house and the tank learners did, by whether anyone was home,
  each day with what they had learned by the night before (`replay.conditions`);
- `scorecard.json`, given labels: the hot-water draws found against them;
- `replay.db`: the replay's database, to look into.
"""

import asyncio
import gzip
import hashlib
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

from .. import clock
from ..cap.messages import Described
from ..cap.model import Envelope
from ..cap.vocabulary import ALARM_PANEL, QUANTITIES
from ..core.audit import AuditLog
from ..core.sensors import SENSORS, SensorHub, remembered
from ..core.values import Key, Values
from ..core.weather import Forecast, Span
from ..intents import Intents
from ..learn import Learning, occupied
from ..occupancy import PRESENCE, TICK_S, Occupancy
from ..store import Database, Location, Transaction
from ..store.config import CONFIGS
from ..store.database import VERSION
from ..store.startup import History
from .conditions import Conditions
from .export import FORMAT
from .labels import Label, score

log = logging.getLogger(__name__)

AFTER_S = 3600.0
"""Each day is learned from an hour after it ends, as the core reads a day."""


class ReplayError(Exception):
    pass


@dataclass
class Clock:
    t: float = 0.0

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t


class ReplayWeather:
    """The forecasts the learners ask for, from the exported intervals: the first provider
    that has the quantity."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def forecast(self, quantity: str, start: datetime, end: datetime) -> Forecast:
        t0, t1 = start.timestamp(), end.timestamp()

        def read(t: Transaction) -> list[tuple[str, float, float, float]]:
            return list(
                t.execute(
                    "SELECT instance, start, end, value FROM intervals"
                    " WHERE (series = ? OR series LIKE ?) AND end > ? AND start < ?"
                    " ORDER BY instance, start",
                    (quantity, f"%/{quantity}", t0, t1),
                )
            )

        rows = await self._db.run(read)
        if not rows:
            return Forecast(quantity, None)
        source = rows[0][0]
        spans = [
            Span(datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC), v)
            for s, a, b, v in rows
            if s == source
        ]
        return Forecast(quantity, source, spans=spans)


@dataclass
class Export:
    header: dict[str, Any]
    described: dict[str, Described] = field(default_factory=dict)
    records: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    sha256: str = ""


def read(path: Path) -> Export:
    """An export, all but the history read into memory; the history is read again as it
    is replayed."""
    digest = hashlib.sha256()
    with path.open("rb") as raw:
        for chunk in iter(lambda: raw.read(1 << 20), b""):
            digest.update(chunk)
    found: Export | None = None
    for item in _lines(path):
        kind = item["record"]
        if kind == "header":
            if item.get("format") != FORMAT:
                raise ReplayError(f"{path} isn't a Thermaestro export")
            _version(path, item.get("database"))
            found = Export(item, sha256=digest.hexdigest())
        elif found is None:
            raise ReplayError(f"{path} doesn't start with its header")
        elif kind == "described":
            found.described[item["instance"]] = Described.model_validate(item["body"])
        elif kind not in ("history", "history_15m"):
            found.records.setdefault(kind, []).append(item)
    if found is None:
        raise ReplayError(f"{path} is empty")
    return found


def _version(path: Path, made: object) -> None:
    """Refuse an export made at another database version than this Thermaestro's: what it
    holds is as stored then, and a migration since may have renamed or reshaped it, so its
    records would be skipped or misread without a word."""
    if not isinstance(made, int) or isinstance(made, bool) or made < 1:
        raise ReplayError(f"{path} doesn't say which database version it was made at")
    if made != VERSION:
        raise ReplayError(
            f"{path} was made at database version {made}, and this Thermaestro reads exports"
            f" made at version {VERSION}: export the period again, or convert the file to"
            f" version {VERSION} and set its header's database to {VERSION}"
        )


def _fresh(out: Path) -> Path:
    """The output directory, with no replay database left in it from before."""
    out.mkdir(parents=True, exist_ok=True)
    database = out / "replay.db"
    for stale in (database, out / "replay.db-wal", out / "replay.db-shm"):
        stale.unlink(missing_ok=True)
    return database


def _lines(path: Path) -> Iterator[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


async def replay(
    source: Path,
    out: Path,
    *,
    labels: list[Label] | None = None,
    days: int | None = None,
    raw_days: int = History().raw_days,
) -> dict[str, Any]:
    """Replay `source` into `out`; the audit's summary. The raw history is stored for
    `raw_days` and older readings folded into 15-minute aggregates, as an installation
    stores them, so the learners observe what they would have observed."""
    found = read(source)
    database = await asyncio.to_thread(_fresh, out)
    zone = ZoneInfo(found.header.get("timezone", "UTC"))
    start, end = float(found.header["start"]), float(found.header["end"])
    first = datetime.fromtimestamp(start, zone).date() + timedelta(days=1)
    last = datetime.fromtimestamp(end - AFTER_S, zone).date() - timedelta(days=1)
    every = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    if days is not None:
        every = every[:days]
    timer = Clock(start)
    with clock.simulated(timer):
        async with await Database.open(database) as db:
            await _load(db, found)
            await _stage(db, source)
            values = Values(db)
            host = SimpleNamespace(
                instances={
                    i: SimpleNamespace(described=d) for i, d in sorted(found.described.items())
                }
            )
            units = _units(found.described)
            intents = Intents(db, AuditLog(out / "audit"))
            learning = Learning(
                db,
                values,
                cast(Any, host),
                AuditLog(out / "audit"),
                cast(Any, ReplayWeather(db)),
                intents,
            )
            await learning.load()
            hub = SensorHub(db, values, clock=timer.time)
            await hub.load()
            occupancy = Occupancy(
                db,
                values,
                hub,
                hot_water=learning.hot_water,
                usable=learning.usable,
                learnings=learning.learnings,
                intents=intents,
                clock=timer.time,
            )
            assessed = Assessing(db, values, hub, occupancy, timer, start)
            evaluated = Conditions(db, learning, intents, occupancy)
            if every:
                await evaluated.before(every[0])
            timeline = (out / "learned.jsonl").open("w", encoding="utf-8")
            with timeline:
                for day in every:
                    now = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)
                    await assessed.until(now.timestamp() + AFTER_S)
                    timer.t = now.timestamp() + AFTER_S
                    await _feed(db, timer.t)
                    await values.prune(raw_days, History().aggregate_days, now=timer.t)
                    values.latest = await _latest(db, units)
                    await learning.check_inputs()
                    await learning.learn()
                    await evaluated.before(day + timedelta(days=1))
                    for x in learning.learnings.all():
                        timeline.write(
                            json.dumps(
                                {
                                    "day": day.isoformat(),
                                    "name": x.name,
                                    "scope": x.scope,
                                    "state": x.state,
                                    "value": x.value,
                                    "used": x.used,
                                    "why": x.why,
                                    "args": x.args,
                                }
                            )
                            + "\n"
                        )
            checks = [
                {
                    "instance": c.instance,
                    "point": c.point,
                    "verdict": c.verdict,
                    "why": c.why,
                    "args": dict(c.args),
                }
                for c in learning.checks.values()
            ]
            (out / "inputs.json").write_text(json.dumps(checks, indent=1), encoding="utf-8")
            exported = {r["key"]: r["body"] for r in found.records.get("learned", [])}
            ended = {x.key: x.model_dump(mode="json") for x in learning.learnings.all()}
            (out / "learned.json").write_text(
                json.dumps({"replayed": ended, "exported": exported}, indent=1), encoding="utf-8"
            )
            coverage = await _coverage(db)
            concluded = [
                {
                    "state": c.state,
                    "why": c.why,
                    "began": _iso(c.began),
                    "concluded": _iso(c.concluded),
                    "args": c.args,
                }
                for c in await occupancy.recent(0.0)
            ]
            with (out / "occupancy.jsonl").open("w", encoding="utf-8") as f:
                for row in concluded:
                    f.write(json.dumps(row) + "\n")
            tanks = [k.scope for k in learning.hot_water.tanks()]
            observed = await occupied.timeline(db, timer.t, start, tanks, zone, intents)
            summary: dict[str, Any] = {
                "source": str(source),
                "sha256": found.sha256,
                "header": found.header,
                "days": [d.isoformat() for d in every],
                "coverage": coverage,
                "occupancy": concluded,
                "conditions": {d.isoformat(): observed.day(d, zone) for d in every},
                "by_condition": await evaluated.report(timer.t, start, every),
            }
            (out / "conditions.json").write_text(
                json.dumps(summary["by_condition"], indent=1), encoding="utf-8"
            )
            if labels is not None:
                card = await score(db, labels, zone)
                (out / "scorecard.json").write_text(json.dumps(card, indent=1), encoding="utf-8")
                summary["scorecard"] = {k: v for k, v in card.items() if k != "labels"}
            (out / "audit.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


async def _load(db: Database, found: Export) -> None:
    """Everything but what comes in day by day."""
    header = found.header

    def write(t: Transaction) -> None:
        for item in found.records.get("config", []):
            if item["kind"] in CONFIGS:
                t.execute(
                    "INSERT OR REPLACE INTO config (kind, id, body, updated) VALUES (?, ?, ?, ?)",
                    (item["kind"], item["id"], json.dumps(item["body"]), "replay"),
                )
        location = Location(
            latitude=-45.0 if header.get("south") else 45.0,
            longitude=0.0,
            timezone=header.get("timezone", "UTC"),
        )
        t.execute(
            "INSERT OR REPLACE INTO config (kind, id, body, updated) VALUES (?, ?, ?, ?)",
            ("location", "", location.model_dump_json(), "replay"),
        )
        t.executemany(
            "INSERT OR REPLACE INTO intervals (instance, series, start, end, value, unit, vat,"
            " status, revision, published, source, why)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [r["row"] for r in found.records.get("interval", [])],
        )
        t.executemany(
            "INSERT OR REPLACE INTO intents (id, body, state, created, ended)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                (r["id"], json.dumps(r["body"]), r["state"], r["created"], r["ended"])
                for r in found.records.get("intent", [])
            ],
        )
        t.executemany(
            "INSERT OR REPLACE INTO presets (id, body) VALUES (?, ?)",
            [(r["id"], json.dumps(r["body"])) for r in found.records.get("preset", [])],
        )
        t.execute(
            "CREATE TABLE replay_leads (source TEXT, quantity TEXT, valid REAL, lead INTEGER,"
            " value REAL, made REAL, observed REAL)"
        )
        t.executemany(
            "INSERT INTO replay_leads VALUES (?, ?, ?, ?, ?, ?, ?)",
            [r["row"] for r in found.records.get("forecast_lead", [])],
        )

    await db.run(write)


async def _stage(db: Database, source: Path) -> None:
    """The history, held aside to go in a day at a time."""

    def write(t: Transaction) -> None:
        t.execute(
            "CREATE TABLE replay_history (instance TEXT, point TEXT, t REAL, value REAL,"
            " text TEXT, quality TEXT)"
        )
        t.execute(
            "CREATE TABLE replay_history_15m (instance TEXT, point TEXT, slot REAL, min REAL,"
            " mean REAL, max REAL, last REAL, n INTEGER)"
        )
        insert = {
            "history": "INSERT INTO replay_history VALUES (?, ?, ?, ?, ?, ?)",
            "history_15m": "INSERT INTO replay_history_15m VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        }
        batches: dict[str, list[list[Any]]] = {kind: [] for kind in insert}
        for item in _lines(source):
            batch = batches.get(item["record"])
            if batch is None:
                continue
            batch.append(item["row"])
            if len(batch) >= 10_000:
                t.executemany(insert[item["record"]], batch)
                batch.clear()
        for kind, batch in batches.items():
            t.executemany(insert[kind], batch)
        t.execute("CREATE INDEX replay_history_t ON replay_history (t)")
        t.execute("CREATE INDEX replay_history_15m_slot ON replay_history_15m (slot)")

    await db.run(write)


async def _feed(db: Database, until: float) -> None:
    """What had been recorded, and measured, by `until`."""

    def write(t: Transaction) -> None:
        t.execute(
            "INSERT OR REPLACE INTO history (instance, point, t, value, text, quality)"
            " SELECT instance, point, t, value, text, quality FROM replay_history WHERE t < ?",
            (until,),
        )
        t.execute("DELETE FROM replay_history WHERE t < ?", (until,))
        t.execute(
            "INSERT OR IGNORE INTO history_15m (instance, point, slot, min, mean, max, last, n)"
            " SELECT instance, point, slot, min, mean, max, last, n FROM replay_history_15m"
            " WHERE slot + 900 <= ?",
            (until,),
        )
        t.execute("DELETE FROM replay_history_15m WHERE slot + 900 <= ?", (until,))
        t.execute(
            "INSERT OR REPLACE INTO forecast_leads (source, quantity, valid, lead, value, made,"
            " observed) SELECT source, quantity, valid, lead, value, made, observed"
            " FROM replay_leads WHERE valid < ?",
            (until,),
        )
        t.execute("DELETE FROM replay_leads WHERE valid < ?", (until,))

    await db.run(write)


FEED_S = 300.0
"""Between evaluations, the history goes in this often."""


def _iso(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t, UTC).isoformat()


class Assessing:
    """Whether anyone is home, evaluated minute by minute on the replay's clock, with the
    history fed as it was recorded, presence turning on given as it came, and the alarm's
    and presence sensors' last values as the core held them."""

    def __init__(
        self,
        db: Database,
        values: Values,
        hub: SensorHub,
        occupancy: Occupancy,
        timer: Clock,
        start: float,
    ) -> None:
        self._db = db
        self._values = values
        self._hub = hub
        self._occupancy = occupancy
        self._timer = timer
        self._t = start
        self._fed = start

    def _keys(self) -> list[Key]:
        wanted = {*PRESENCE, ALARM_PANEL}
        return [
            Key(SENSORS, f"{id}/{s.quantity}")
            for id, s in self._hub.sensors.items()
            if s.quantity in wanted
        ]

    async def until(self, end: float) -> None:
        keys = self._keys()
        while self._t + TICK_S <= end:
            self._t += TICK_S
            self._timer.t = self._t
            if self._t - self._fed >= FEED_S:
                await _feed(self._db, self._t)
                for key in keys:
                    for s in await self._values.history(key, self._fed, self._t):
                        envelope = _envelope(key, s.t, s.value, s.text, s.quality)
                        self._values.latest[key] = envelope
                        self._occupancy.heard(key.instance, envelope)
                self._fed = self._t
            await self._occupancy.tick(self._t)


def _shown(key: Key, value: float | None, text: str | None) -> float | bool | str | None:
    """A sample as the core holds its point: a sensor's on and off back from the 1 and 0
    the history stores, as at a restart; any other point as stored."""
    if key.instance == SENSORS:
        return remembered(key.point.rpartition("/")[2], value, text)
    return value if value is not None else text


def _envelope(
    key: Key,
    t: float,
    value: float | None,
    text: str | None,
    quality: str,
    unit: str | None = None,
) -> Envelope:
    observed = datetime.fromtimestamp(t, UTC)
    shown = _shown(key, value, text)
    return Envelope.model_validate(
        {
            "point": key.point,
            "value": shown,
            "unit": unit if isinstance(shown, float) else None,
            "t_observed": observed,
            "t_received": observed,
            "quality": quality,
            "source": "measured",
        }
    )


def _units(described: dict[str, Described]) -> dict[Key, str | None]:
    return {Key(instance, p.path): p.unit for instance, d in described.items() for p in d.points}


async def _latest(db: Database, units: dict[Key, str | None]) -> dict[Key, Envelope]:
    """Each point's last sample so far, as the core's latest values would hold it."""

    def read(t: Transaction) -> list[tuple[str, str, float, float | None, str | None, str]]:
        return list(
            t.execute(
                "SELECT h.instance, h.point, h.t, h.value, h.text, h.quality FROM history h"
                " JOIN (SELECT instance, point, MAX(t) AS last FROM history"
                " GROUP BY instance, point) m"
                " ON h.instance = m.instance AND h.point = m.point AND h.t = m.last"
            )
        )

    out = {}
    for instance, point, t, value, text, quality in await db.run(read):
        key = Key(instance, point)
        unit = units.get(key, QUANTITIES.get(point.rpartition("/")[2]))
        out[key] = _envelope(key, t, value, text, quality, unit)
    return out


async def _coverage(db: Database) -> dict[str, dict[str, Any]]:
    def read(t: Transaction) -> list[tuple[str, str, float, float, int]]:
        return list(
            t.execute(
                "SELECT instance, point, MIN(t), MAX(t), COUNT(*) FROM history"
                " GROUP BY instance, point ORDER BY instance, point"
            )
        )

    return {
        f"{instance}:{point}": {
            "first": datetime.fromtimestamp(a, UTC).isoformat(),
            "last": datetime.fromtimestamp(b, UTC).isoformat(),
            "samples": n,
            "hours": round((b - a) / 3600, 1),
        }
        for instance, point, a, b, n in await db.run(read)
    }
