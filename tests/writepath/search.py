"""Search from the command line, for a longer run or another revision:

    PYTHONPATH=src:tests python -m writepath.search random:0:5000 pairs triples
    PYTHONPATH=src:tests python -m writepath.search replay case.json

`KIND[:FIRST:COUNT]`, the kinds being `KINDS`' names. Another revision's `src` first in
`PYTHONPATH` searches that one. `--short N` shortens up to N cases of each way something broke,
`--json FILE` writes everything found, `--longest N` sets the most steps of those by chance.

To see what a change to the write path does, case by case, on the same cases:

    python -m writepath.search bounded random:0:5000 --save before.json
    python -m writepath.search bounded random:0:5000 --against before.json

It names each case that breaks something it didn't, also where others already broke the same. A case
is known by what it is, not by its place among the others. Where Thermaestro can be killed depends
on the write path itself, so a change to that adds and removes cases: those are named too.

`known` finds the known defects anew (`known.json`, `bounded.json`, `reached.json`); `release` lists
them, and fails while there are any.
"""

import argparse
import asyncio
import itertools
import json
import os
import re
import sys
import time
import traceback
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import events
from .run import SITUATIONS, Broken, Case, Outcome, judge, least, shorten
from .world import BLOCK, OFFSET

LONGEST = 18


def _variant(n: int, steps: list[events.Step], *, planner: bool = False) -> Case:
    guarded = n % 2 == 1 if planner else n % 4 == 2
    return Case(tuple(steps), n, blind=n % 3 == 1, guarded=guarded, planner=planner)


def _numbered(found: Iterable[list[events.Step]], *, planner: bool = False) -> Iterator[Case]:
    for n, steps in enumerate(found):
        yield _variant(n, steps, planner=planner)


def _around(make: Callable[[str, str], Iterator[list[events.Step]]], bases: Iterable[str]) -> Any:
    return (steps for base in bases for ref in (OFFSET, BLOCK) for steps in make(ref, base))


def at_random(first: int, count: int, longest: int = LONGEST) -> Iterator[Case]:
    for seed in range(first, first + count):
        yield _variant(seed, events.at_random(seed, longest))


def breaking(first: int, count: int, longest: int = LONGEST) -> Iterator[Case]:
    for seed in range(first, first + count):
        yield _variant(seed, events.at_random(seed, longest, breaking=True))


def planned_at_random(first: int, count: int, longest: int = LONGEST) -> Iterator[Case]:
    for seed in range(first, first + count):
        yield _variant(seed, events.planned_at_random(seed, longest), planner=True)


def kills(first: int, count: int, longest: int = 8) -> Iterator[Case]:
    """Each of some sequences, killed after every commit it makes and every request it sends."""
    for seed in range(first, first + count):
        planner = seed % 3 == 2
        make = events.planned_at_random if planner else events.at_random
        case = _variant(seed, make(10_000 + seed, min(longest, 8)), planner=planner)
        for what, step, n, there in judge(case).points:
            yield replace(case, kill=(what, step, n), there=there)


def every(make: Callable[[], Iterator[Case]]) -> Callable[..., Iterator[Case]]:
    """A kind that tries everything, or as many from `first` on as asked for."""

    def some(first: int = 0, count: int | None = None, longest: int = 0) -> Iterator[Case]:
        return itertools.islice(make(), first, None if count is None else first + count)

    return some


KINDS: dict[str, tuple[Callable[..., Iterator[Case]], int]] = {
    "random": (at_random, 1000),
    "pairs": (every(lambda: _numbered(_around(events.pairs, events.BASES))), 0),
    "triples": (every(lambda: _numbered(_around(events.triples, events.BASES))), 0),
    "kills": (kills, 6),
    "directed": (every(lambda: _numbered(_around(events.directed, events.DIRECTED))), 0),
    "reports": (every(lambda: _numbered(_around(events.reports, events.REPORTS))), 0),
    "planned": (planned_at_random, 1000),
    "planned-around": (
        every(
            lambda: _numbered(
                (
                    s
                    for t in (1, 2)
                    for base in events.PLANNED_BASES
                    for s in events.planned(base, t)
                ),
                planner=True,
            )
        ),
        0,
    ),
    "unclear": (every(lambda: _numbered(_around(events.unclear, events.UNCLEAR))), 0),
    "evidence": (
        every(
            lambda: _numbered(
                (s for base in ("free", *events.PLANNED_BASES) for s in events.evidence(base)),
                planner=True,
            )
        ),
        0,
    ),
    "breaking": (breaking, 1000),
}
"""Each kind of sequences, and how many where it doesn't try everything. Only `directed` was made
knowing what to reach; `breaking` breaks an assumption, and says what rests on it."""


BOUNDED = {
    "random:0:800": 1,
    "planned:0:400": 1,
    "pairs": 29,
    "triples": 47,
    "directed": 5,
    "reports": 5,
    "planned-around": 13,
    "kills:0:3": 1,
    "unclear": 5,
    "evidence": 13,
}
"""What every run of the tests tries: each kind, and which of its cases (every so many)."""


def bounded() -> list[Case]:
    return [case for what, every_ in BOUNDED.items() for case in cases(what)[::every_]]


def cases(what: str, longest: int = LONGEST) -> list[Case]:
    if what == "bounded":
        return bounded()
    kind, _, span = what.partition(":")
    make, count = KINDS[kind]
    if span:
        first, many = map(int, span.split(":"))
        return list(make(first, many, longest))
    return list(make(0, count or None, longest))


def attempt(case: Case) -> tuple[Case, Outcome]:
    try:
        return case, judge(case)
    except (Exception, asyncio.CancelledError) as e:  # noqa: BLE001 - its own fault is said as one
        text = "".join(traceback.format_exception(e))[-1500:]
        return case, Outcome([("search", text)], [], set())


def _short(job: tuple[Case, Broken, bool]) -> tuple[Broken, Case]:
    case, broken, unseen = job
    return broken, shorten(case, broken, unseen=unseen)


@dataclass(frozen=True)
class Came:
    """What came of a case: what it broke, and what went unseen."""

    ways: list[Broken]
    there: str = ""
    """What was stored or sent where it was killed."""


@dataclass
class Found:
    count: int = 0
    failed: int = 0
    broken: dict[Broken, list[Case]] = field(default_factory=lambda: defaultdict(list))
    spots: dict[Broken, list[Case]] = field(default_factory=lambda: defaultdict(list))
    reached: dict[str, int] = field(default_factory=lambda: dict.fromkeys(SITUATIONS, 0))
    each: dict[str, "Came"] = field(default_factory=dict)
    """Every case's own, by its `id`."""

    def add(self, case: Case, outcome: Outcome) -> None:
        self.count += 1
        self.failed += bool(outcome.broken)
        self.each[case.id] = Came(sorted({*outcome.broken, *outcome.blind_spots}), case.there)
        for way in outcome.broken:
            self.broken[way].append(case)
        for way in outcome.blind_spots:
            self.spots[way].append(case)
        for situation in outcome.situations:
            self.reached[situation] += 1


def search(tried: Iterable[Case], pool: ProcessPoolExecutor | None = None) -> Found:
    found = Found()
    done = map(attempt, tried) if pool is None else pool.map(attempt, tried, chunksize=8)
    for case, outcome in done:
        found.add(case, outcome)
    return found


@dataclass
class Compared:
    """What a change to the write path does, on the cases there were and those there are now."""

    worse: dict[str, list[Broken]]
    """The cases that break something they didn't."""
    added: dict[str, list[Broken]]
    """New ones, and what each breaks."""
    removed: list[str]
    moved: dict[str, tuple[str, str]]
    """Killed at the same place as before, where something else is stored or sent now."""

    def __str__(self) -> str:
        breaking = sum(map(bool, self.added.values()))
        return (
            f"{len(self.worse)} cases break something they didn't; {len(self.added)} cases are new"
            f" ({breaking} break something), {len(self.removed)} are gone, and {len(self.moved)}"
            " are killed at something else"
        )

    def lines(self) -> list[str]:
        ways = [("newly broken", self.worse), ("new", self.added)]
        out = [f"{what}: {id}: {of}" for what, cases_ in ways for id, of in cases_.items() if of]
        out += [f"gone: {id}" for id in self.removed]
        return out + [f"moved: {id}: {was} -> {now}" for id, (was, now) in self.moved.items()]


def compare(before: dict[str, Came], now: dict[str, Came]) -> Compared:
    both = [id for id in now if id in before]
    more = {id: [w for w in now[id].ways if w not in before[id].ways] for id in both}
    return Compared(
        {id: ways for id, ways in more.items() if ways},
        {id: came.ways for id, came in now.items() if id not in before},
        [id for id in before if id not in now],
        {id: (before[id].there, now[id].there) for id in both if before[id].there != now[id].there},
    )


def stored(each: dict[str, Came]) -> dict[str, Any]:
    ways = sorted({way for came in each.values() for way in came.ways}, key=_order)
    number = {way: n for n, way in enumerate(ways)}
    cases_ = {
        id: [came.there, *(number[w] for w in came.ways)] for id, came in sorted(each.items())
    }
    return {"ways": ways, "cases": cases_}


def read_back(text: dict[str, Any]) -> dict[str, Came]:
    ways = [(w[0], w[1]) for w in text["ways"]]
    return {id: Came([ways[n] for n in of], there) for id, (there, *of) in text["cases"].items()}


HERE = Path(__file__).parent
FULL = (
    "bounded",
    "random:0:12000",
    "planned:0:6000",
    "pairs",
    "triples",
    "directed",
    "reports",
    "planned-around",
    "kills:0:40",
    "unclear",
    "evidence",
)
"""What the known defects are looked for with."""


def _reaching(job: tuple[str, Case]) -> tuple[str, Case]:
    situation, case = job
    return situation, least(case, lambda o: situation in o.situations)


def know(pool: ProcessPoolExecutor) -> None:
    """Every way the write path is now known to break, with a shortened case of each."""
    ways: dict[tuple[bool, bool, Broken], Case] = {}
    came: dict[str, Case] = {}
    for what in (*FULL, "breaking:0:4000"):
        assumed = not what.startswith("breaking")
        tried = cases(what)
        outcomes = list(pool.map(attempt, tried, chunksize=8))
        if what == "bounded":
            found = Found()
            for case, outcome in outcomes:
                found.add(case, outcome)
            text = json.dumps(stored(found.each), indent=0).replace(",\n", ",")
            (HERE / "bounded.json").write_text(text.replace('],"', '],\n"') + "\n")
        for case, outcome in outcomes:
            for unseen, broken in ((False, outcome.broken), (True, outcome.blind_spots)):
                for way in broken:
                    key = (assumed, unseen, way)
                    if not assumed and (True, unseen, way) in ways:
                        continue
                    if key not in ways or len(case.steps) < len(ways[key].steps):
                        ways[key] = case
            for situation in outcome.situations if assumed else ():
                if situation not in came or len(case.steps) < len(came[situation].steps):
                    came[situation] = case
        print(what, len(tried), len(ways), "ways,", len(came), "situations", flush=True)
    keys = list(ways)
    short = list(pool.map(_short, [(ways[k], k[2], k[1]) for k in keys if k[2][0] != "search"]))
    known = [
        {
            "invariant": way[0],
            "how": way[1],
            "unseen": unseen,
            "breaks_assumption": not assumed,
            "case": json.loads(case.dump()),
        }
        for (assumed, unseen, _), (way, case) in zip(
            [k for k in keys if k[2][0] != "search"], short, strict=True
        )
    ]
    known.sort(
        key=lambda k: (k["breaks_assumption"], k["unseen"], _order((k["invariant"], k["how"])))
    )
    _write("known.json", known)
    reached = dict(pool.map(_reaching, came.items()))
    _write("reached.json", {s: json.loads(reached[s].dump()) for s in SITUATIONS if s in reached})


def _write(name: str, what: Any) -> None:
    lines = [json.dumps(x) for x in what] if isinstance(what, list) else None
    text = "[\n" + ",\n".join(lines) + "\n]\n" if lines is not None else json.dumps(what, indent=0)
    (HERE / name).write_text(text.rstrip("\n") + "\n")


def release() -> int:
    known = json.loads((HERE / "known.json").read_text())
    for k in known:
        kind = (
            "with an assumption broken"
            if k["breaks_assumption"]
            else "unseen"
            if k["unseen"]
            else ""
        )
        print(k["invariant"], k["how"], f"({kind})" if kind else "")
    elsewhere = json.loads((HERE / "elsewhere.json").read_text())
    for k in elsewhere:
        print(k["invariant"], k["how"], f"({k['test']})")
    count = len(known) + len(elsewhere)
    print(f"{count} known ways to break the write path" if count else "none known")
    return 1 if count else 0


def _order(way: Broken) -> tuple[int, str]:
    number = re.fullmatch(r"I(\d+)", way[0])
    return (int(number[1]) if number else 99, way[1])


def report(what: str, tried: list[Case], short: int, pool: ProcessPoolExecutor) -> dict[str, Any]:
    t = time.time()
    found = search(tried, pool)
    print(f"\n{what}: {found.failed} of {found.count} broke something, {time.time() - t:.0f} s")
    for way in sorted(found.broken, key=_order):
        print(f"  {way[0]:4} {len(found.broken[way]):5}  {way[1]}")
    print("  wrong on the device, and unseen:" + ("" if found.spots else " none"))
    for way in sorted(found.spots, key=_order):
        print(f"  {way[0]:4} {len(found.spots[way]):5}  {way[1]}")
    print("  never came about:", [s for s, n in found.reached.items() if not n] or "all did")
    jobs = [
        (case, way, unseen)
        for unseen, ways in ((False, found.broken), (True, found.spots))
        for way, of in ways.items()
        if way[0] != "search"
        for case in sorted(of, key=lambda c: len(c.steps))[:short]
    ]
    shortest: dict[Broken, Case] = {}
    for way, case in pool.map(_short, jobs):
        if way not in shortest or len(case.steps) < len(shortest[way].steps):
            shortest[way] = case
    for way, case in shortest.items():
        print(f"\n  {way[0]} {way[1]}\n    {replace(case, steps=())}")
        for step in case.steps:
            print("     ", *step)
    sys.stdout.flush()
    return {
        "each": stored(found.each),
        "cases": found.count,
        "broken": found.failed,
        "ways": [
            {
                "invariant": way[0],
                "how": way[1],
                "count": len(of),
                "unseen": unseen,
                "short": json.loads(shortest[way].dump()) if way in shortest else None,
                "seeds": [c.seed for c in of[:20]],
            }
            for unseen, ways in ((False, found.broken), (True, found.spots))
            for way, of in ways.items()
        ],
        "reached": found.reached,
    }


def main() -> int:
    parser = argparse.ArgumentParser(prog="writepath.search", description=__doc__)
    parser.add_argument("what", nargs="+")
    parser.add_argument("--short", type=int, default=0)
    parser.add_argument("--json")
    parser.add_argument("--save")
    parser.add_argument("--against")
    parser.add_argument("--longest", type=int, default=LONGEST)
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    args = parser.parse_args()
    if args.what[0] == "release":
        return release()
    if args.what[0] == "known":
        with ProcessPoolExecutor(args.workers) as pool:
            know(pool)
        return 0
    if args.what[0] == "replay":
        outcome = judge(Case.load(Path(args.what[1]).read_text()))
        for way in outcome.broken:
            print(*way)
        for way in outcome.blind_spots:
            print("unseen:", *way)
        return 0
    out = {}
    with ProcessPoolExecutor(args.workers) as pool:
        for what in args.what:
            out[what] = report(what, cases(what, args.longest), args.short, pool)
            if args.json:
                Path(args.json).write_text(json.dumps(out, indent=1))
    if args.save:
        Path(args.save).write_text(json.dumps({what: o["each"] for what, o in out.items()}))
    if args.against:
        before = json.loads(Path(args.against).read_text())
        worse = 0
        for what, o in out.items():
            now = read_back(json.loads(json.dumps(o["each"])))
            compared = compare(read_back(before[what]), now)
            print(f"\n{what}: {compared}", *compared.lines(), sep="\n  ")
            worse += len(compared.worse) + sum(map(bool, compared.added.values()))
        return 1 if worse else 0
    return 1 if any(o["broken"] for o in out.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
