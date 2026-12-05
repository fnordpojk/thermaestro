"""Events: raised once and cleared once, what they say kept for translation."""

from pathlib import Path

from thermaestro.core.events import KEEP_S, Events, Raise
from thermaestro.store import Database

MINIMUM = Raise(
    "minimum.broken", "pump:hp1/dhw", "The hot water is below its floor: %(top)s °C", {"top": 41.2}
)


async def test_raised_once_while_open(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        heard: list[object] = []
        events.listeners.append(heard.append)
        first = await events.raise_("minimum.broken:pump:hp1/dhw", MINIMUM, now=100.0)
        assert first is not None
        assert first.text() == "The hot water is below its floor: 41.2 °C"
        assert await events.raise_("minimum.broken:pump:hp1/dhw", MINIMUM, now=160.0) is None
        assert [e.id for e in await events.open()] == [first.id]
        # What it says changed: the same event, raised again.
        lower = Raise(MINIMUM.kind, MINIMUM.scope, MINIMUM.message, {"top": 40.1})
        changed = await events.raise_("minimum.broken:pump:hp1/dhw", lower, now=220.0)
        assert changed is not None
        assert (changed.id, changed.raised, changed.changed) == (first.id, 100.0, 220.0)
        cleared = await events.clear("minimum.broken:pump:hp1/dhw", now=300.0)
        assert cleared is not None
        assert cleared.cleared == 300.0
        assert await events.clear("minimum.broken:pump:hp1/dhw", now=360.0) is None
        # Raised after it cleared: a new event.
        again = await events.raise_("minimum.broken:pump:hp1/dhw", MINIMUM, now=400.0)
        assert again is not None
        assert again.id != first.id
        assert len(heard) == 4


async def test_a_moment_and_what_was_open_since(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        restored = Raise("restore.watchdog", "house", "Every setting was restored")
        await events.moment("restore.watchdog", restored, now=50.0)
        assert await events.open() == []
        await events.raise_("minimum.broken:pump:hp1/dhw", MINIMUM, now=100.0)
        assert [e.kind for e in await events.since(0.0)] == ["restore.watchdog", "minimum.broken"]
        assert [e.kind for e in await events.since(60.0)] == ["minimum.broken"]


async def test_sync_raises_what_is_wanted_and_clears_the_rest(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        a = Raise("setting.drift", "pump:hp1/cs1/heating.offset", "Released: %(why)s", {"why": "x"})
        b = Raise("setting.drift", "pump:hp1/dhw/block", "Released: %(why)s", {"why": "y"})
        await events.sync("setting.drift:", {"setting.drift:a": a, "setting.drift:b": b}, now=10.0)
        await events.raise_("minimum.broken:x", MINIMUM, now=10.0)
        await events.sync("setting.drift:", {"setting.drift:b": b}, now=20.0)
        assert sorted(e.key for e in await events.open()) == ["minimum.broken:x", "setting.drift:b"]
        # An underscore in a prefix is itself, not any one character.
        assert await events.open("setting_drift") == []


async def test_a_failure_cleared_by_hand_is_raised_anew_when_it_happens_again(
    tmp_path: Path,
) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        heard: list[object] = []
        events.listeners.append(heard.append)
        failed = Raise("failure", "web:/x", "Showing a page failed (error %(id)s)", {"id": "ab"})
        first = await events.raise_("failure:web:/x", failed, now=100.0)
        minimum = await events.raise_("minimum.broken:pump:hp1/dhw", MINIMUM, now=100.0)
        assert first is not None
        assert minimum is not None
        assert await events.dismiss(minimum.id, now=150.0) is None  # only a failure
        cleared = await events.dismiss(first.id, now=200.0)
        assert cleared is not None
        assert cleared.cleared == 200.0
        assert await events.dismiss(first.id, now=210.0) is None  # not open any more
        assert await events.dismiss(9999, now=210.0) is None
        assert [e.key for e in await events.open()] == ["minimum.broken:pump:hp1/dhw"]
        again = await events.raise_("failure:web:/x", failed, now=300.0)
        assert again is not None
        assert again.id != first.id
        assert len(heard) == 4  # raised, raised, cleared, raised


async def test_old_events_are_dropped(tmp_path: Path) -> None:
    async with await Database.open(tmp_path / "t.db") as db:
        events = Events(db)
        await events.raise_("minimum.broken:x", MINIMUM, now=0.0)
        await events.clear("minimum.broken:x", now=10.0)
        await events.raise_("minimum.broken:y", MINIMUM, now=10.0 + KEEP_S + 1)
        assert [e.key for e in await events.since(0.0)] == ["minimum.broken:y"]
