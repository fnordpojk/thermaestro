"""The write path against its invariants (`writepath/INVARIANTS.md`), over many orders of events.

The defects found and not yet corrected are listed in `writepath/known.json`. They are open defects,
not accepted ones: `python -m writepath.search release` fails while there are any. A case may stop
breaking something, never start to.
"""

import json
import os
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from writepath import run, search
from writepath.run import SITUATIONS, Case, judge

HERE = Path(search.__file__).parent
KNOWN: list[dict[str, Any]] = json.loads((HERE / "known.json").read_text())
REACHED: dict[str, Any] = json.loads((HERE / "reached.json").read_text())
PARTS = 8


@pytest.mark.parametrize("known", KNOWN, ids=lambda k: f"{k['invariant']} {k['how']}")
def test_each_known_defect_is_still_there(known: dict[str, Any]) -> None:
    """One that is corrected leaves the list, with the correction."""
    outcome = judge(Case.load(json.dumps(known["case"])))
    found = outcome.blind_spots if known["unseen"] else outcome.broken
    assert (known["invariant"], known["how"]) in found


@pytest.mark.parametrize("part", range(PARTS))
def test_no_case_breaks_anything_it_didnt(part: int) -> None:
    before = search.read_back(json.loads((HERE / "bounded.json").read_text()))[part::PARTS]
    tried = search.bounded()[part::PARTS]
    worse = search.worse(before, search.search(tried).each)
    assert not worse, "\n".join(f"{ways}\n{tried[n].dump()}" for n, ways in worse.items())


@pytest.mark.parametrize("situation", SITUATIONS)
def test_what_went_wrong_before_still_comes_about(situation: str) -> None:
    """Else the search says nothing of it."""
    assert situation in judge(Case.load(json.dumps(REACHED[situation]))).situations


@pytest.mark.nightly
def test_a_long_search_finds_nothing_new() -> None:
    """Everything there is of each kind, and new ones by chance."""
    first = random.SystemRandom().randrange(10**6, 10**9)
    whats = [
        f"random:{first}:20000",
        f"planned:{first}:10000",
        f"kills:{first}:60",
        f"breaking:{first}:5000",
        "pairs",
        "triples",
        "directed",
        "planned-around",
    ]
    listed = {(k["invariant"], k["how"]) for k in KNOWN}
    assumed = {(k["invariant"], k["how"]) for k in KNOWN if not k["breaks_assumption"]}
    new, reached = [], set()
    with ProcessPoolExecutor(os.cpu_count()) as pool:
        for what in whats:
            found = search.search(search.cases(what), pool)
            allowed = listed if what.startswith("breaking") else assumed
            reached |= {s for s, n in found.reached.items() if n}
            for unseen, ways in ((False, found.broken), (True, found.spots)):
                for way, of in ways.items():
                    if way not in allowed:
                        case = min(of, key=lambda c: len(c.steps))
                        if way[0] != "search":
                            case = run.shorten(case, way, unseen=unseen)
                        new.append(f"{what}: {way}\n{case.dump()}")
    assert not new, "\n\n".join(new)
    assert reached == set(SITUATIONS)
