"""The optimizer in the running core: how it reads what was measured."""

from pathlib import Path

import pytest

from thermaestro.core import Values
from thermaestro.core.values import Key, Sample
from thermaestro.learn.inputs import States
from thermaestro.planner.optimizer import Optimizer, _running, held_mean
from thermaestro.store import Database


def good(t: float, value: float) -> Sample:
    return Sample(t, value, None, "good")


def heard(samples: list[Sample], end: float = 3600) -> States:
    """The samples, their plugin heard from throughout."""
    return States(samples, [(samples[0].t, end)] if samples else [])


def test_a_reading_holds_until_the_next() -> None:
    samples = [good(0, 30.0), good(1800, 40.0)]
    assert held_mean(heard(samples), 0, 3600) == pytest.approx(35.0)
    # Weighted by how long each held, not by how many there were.
    samples = [good(0, 30.0), good(3000, 40.0), good(3300, 40.0)]
    assert held_mean(heard(samples), 0, 3600) == pytest.approx((30 * 3000 + 40 * 600) / 3600)


def test_a_reading_holds_only_while_its_plugin_is_heard_from() -> None:
    """A state stored only when it changes: the compressor running from 0, Thermaestro
    down from 1200 to 3000, then stopped. The outage isn't counted as running."""
    ran = [Sample(0, None, "running", "good"), Sample(3000, None, "stopped", "good")]
    outage = States(ran, [(0.0, 1200.0), (3000.0, 3600.0)])
    assert held_mean(outage, 0, 3600, _running) == pytest.approx(1200 / 1800)
    assert held_mean(heard(ran), 0, 3600, _running) == pytest.approx(3000 / 3600)
    assert held_mean(States(ran, []), 0, 3600, _running) is None  # never heard from


async def test_a_mean_reads_the_state_in_force_before_it(tmp_path: Path) -> None:
    """The compressor started two hours before the hour read, and the plugin was heard from
    throughout: it ran the whole hour."""
    compressor = Key("dev", "hp1/compressor/state")
    rows = [(compressor, Sample(0.0, None, "running", "good"))]
    rows += [(Key("dev", "hp1/x"), good(t, 1.0)) for t in range(0, 3 * 3600, 600)]
    async with await Database.open(tmp_path / "t.db") as db:
        await db.run(
            lambda c: c.executemany(
                "INSERT INTO history (instance, point, t, value, text, quality)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [(k.instance, k.point, x.t, x.value, x.text, x.quality) for k, x in rows],
            )
        )
        optimizer = Optimizer.__new__(Optimizer)
        optimizer._values = Values(db)
        assert await optimizer._mean(compressor, 2 * 3600, 3 * 3600, _running) == 1.0


def test_a_reading_that_isnt_good_ends_the_one_before() -> None:
    """While a charge takes the water the supply has no flow: the heating's water before it
    isn't held through the charge, and the charge's own readings don't count."""
    samples = [
        good(0, 30.0),
        Sample(1200, 55.0, None, "no_flow"),
        Sample(1800, 56.0, None, "no_flow"),
        good(2400, 28.0),
    ]
    assert held_mean(heard(samples), 0, 3600) == pytest.approx((30 * 1200 + 28 * 1200) / 2400)
    assert held_mean(heard(samples[1:3]), 1200, 2400) is None
