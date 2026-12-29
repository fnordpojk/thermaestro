"""What can happen, and the orders it is made to happen in.

A step is its own number, the seconds since the one before, what happens, and with what. Its number
gives it its own chance, so taking one away changes none of the others.
"""

import itertools
import random
import zlib
from collections.abc import Iterator
from typing import Any

from .world import (
    BLOCK,
    BLOCKED,
    BOOST,
    LEASED,
    OFFSET,
    R_BOOST,
    R_LEASED,
    R_OFFSET,
    R_START,
    TWIN,
)

Step = tuple[Any, ...]

# Whose a value is shows in the value, except where a run asks for the same ones.
OURS = {OFFSET: (5, 3), TWIN: (6, 2), LEASED: (40, 60)}
PERSONS = {R_OFFSET: (0, 1), R_START: (44, 43), R_LEASED: (11, 12), R_BOOST: (7, 8)}
OTHERS = {R_OFFSET: (-1, -2), R_START: (41, 42), R_LEASED: (21, 22), R_BOOST: (9, 10)}
CHOSEN = {OFFSET: -3, TWIN: -5}

GAPS = (0.0, 0.06, 0.5, 5.0, 30.0, 61.0)

DELIVERY = tuple(
    ("fate", how, after)
    for how, after in (
        ("late", 25.0),
        ("late", 55.0),
        ("unknown", 25.0),
        ("never", 0.0),
        ("cut", 0.05),
        ("slow", 20.0),
        ("refused", 0.05),
        ("ok", 0.05),
    )
)


BREAKING: tuple[Step, ...] = (
    ("fate", "late", 90.0),
    ("fate", "unknown", 90.0),
    ("fate", "unkept", 0.05),
    ("read", "lying"),
)
"""What breaks an assumption (INVARIANTS.md): done after its deadline (A1), accepted and not done
(A2), an old value given as read now (A3). Tried apart, to show what rests on each."""


def change(ref: str, which: int = 0) -> Step:
    if ref == BLOCK:
        return ("act", ref, "activate", None)
    if ref == BOOST:
        return ("act", ref, "start", None)
    return ("act", ref, "set", OURS[ref][which])


def categories(ref: str) -> dict[str, tuple[Step, ...]]:
    """Everything that can happen around one controlled setting, by what kind of thing it is."""
    register = R_START if ref == BLOCK else R_OFFSET
    path = ref.partition(":")[2]
    again: tuple[Step, ...] = (
        (("act", ref, "release", None),) if ref == BLOCK else (change(ref, 1),)
    )
    return {
        "delivery": DELIVERY,
        "request": (change(ref), *again, ("write", register, PERSONS[register][0])),
        "other setting": (("take", TWIN),) if ref == OFFSET else (),
        "mode": (
            ("mode", ref, "off"),
            ("mode", ref, "shadow"),
            ("mode", ref, "control"),
            ("protect", ref),
        ),
        "interruption": (("cancel",), ("cut",), ("stop",), ("kill",)),
        "description": (("withdraw", path), ("describe", path), ("move", path)),
        "reading": tuple(
            ("read", how) for how in ("old", "untimed", "slow", "lagging", "no", "yes")
        ),
        "others": (
            ("other", register, OTHERS[register][0], "unseen"),
            ("other", register, OTHERS[register][0], "told"),
            ("report", ref, "skipped"),
            ("report", ref, "restored"),
            ("report", ref, "refused"),
        ),
        "faults": (("storage", "once"), ("storage", "down"), ("storage", "ok"), ("audit", "once")),
        "people": (
            ("keep", ref),
            ("forget",),
            ("confirm", ref),
            ("modes at once", ref),
            *((("choose", ref, CHOSEN[ref]),) if ref in CHOSEN else ()),
        ),
        "planner": (("planner", False), ("planner", True)),
    }


def critical(ref: str) -> tuple[Step, ...]:
    """What takes away evidence, moves responsibility, or contends for the register: every three
    of them are tried together."""
    of = categories(ref)
    register = R_START if ref == BLOCK else R_OFFSET
    path = ref.partition(":")[2]
    return (
        ("mode", ref, "off"),
        ("mode", ref, "control"),
        ("protect", ref),
        ("kill",),
        ("cut",),
        ("withdraw", path),
        ("describe", path),
        ("read", "no"),
        ("report", ref, "skipped"),
        ("other", register, OTHERS[register][0], "told"),
        ("write", register, PERSONS[register][0]),
        change(ref),
        *of["request"][1:2],
        *of["other setting"],
    )


BASES = ("changed", "outstanding", "written")


def _base(ref: str, base: str) -> tuple[list[Step], list[Step]]:
    """What comes before and after: the setting changed; its change still to come; or, in Off,
    a person's write still to come, and the planner's change at the end."""
    register = R_START if ref == BLOCK else R_OFFSET
    active, act = ("mode", ref, "control"), change(ref)
    late, ok = ("fate", "late", 55.0), ("fate", "ok", 0.05)
    if base == "changed":
        return [active, act], []
    if base == "outstanding":
        return [active, late, act, ("rest", 0.5), ok], []
    write = ("write", register, PERSONS[register][1])
    before = [active, act, ("mode", ref, "off"), late, write, ("rest", 0.5), ok]
    return before, [active, act]


def _numbered(steps: list[Step], gaps: list[float]) -> list[Step]:
    return [(n, gap, *step) for n, (gap, step) in enumerate(zip(gaps, steps, strict=True))]


def _combined(ref: str, base: str, events: tuple[Step, ...]) -> list[Step]:
    before, after = _base(ref, base)
    pick = zlib.crc32(repr((ref, base, events)).encode())
    between = [GAPS[(pick >> (4 * i)) % len(GAPS)] for i in range(len(events))]
    steps = [*before, *events, *after, ("rest", 200.0)]
    return _numbered(steps, [0.5] * len(before) + between + [0.5] * (len(after) + 1))


def pairs(ref: str, base: str) -> Iterator[list[Step]]:
    """Any two things, in either order, around one setting."""
    everything = [event for of in categories(ref).values() for event in of]
    for events in itertools.product(everything, repeat=2):
        yield _combined(ref, base, events)


def triples(ref: str, base: str) -> Iterator[list[Step]]:
    """Any three critical things, in every order."""
    for events in itertools.product(critical(ref), repeat=3):
        yield _combined(ref, base, events)


DIRECTED = ("same", "released", "kept", "asked")


def directed(ref: str, mechanism: str) -> Iterator[list[Step]]:
    """Mechanisms the search by chance hardly reaches, and pairs and triples not at all, brought
    about on purpose, with anything else before and after. What only these find was found because
    the mechanism was known.

    `same`: someone else sets the very value of a change still to come. `released`: a restoration
    still to come when the setting is changed anew, which takes a restart or a cut connection
    between them. `kept`: a person keeps someone else's change while one through Thermaestro is
    still to come. `asked`: Off while a new change waits for a look at the device, which an earlier
    one of unknown fate asks for."""
    register, active, act = (
        R_START if ref == BLOCK else R_OFFSET,
        ("mode", ref, "control"),
        change(ref),
    )
    late, ok = ("fate", "late", 55.0), ("fate", "ok", 0.05)
    value = BLOCKED if ref == BLOCK else OURS[ref][0]
    everything = [event for of in categories(ref).values() for event in of]
    if mechanism == "same":
        cores: list[list[Step]] = [
            [late, act, ("rest", 0.5), ok, ("other", register, value, seen)]
            for seen in ("told", "unseen")
        ]
    elif mechanism == "released":
        off = ("mode", ref, "off") if ref == OFFSET else ("act", ref, "release", None)
        cores = [
            [act, ("rest", 1.0), late, *going, ok, active, act]
            for going in (
                (("stop",),),
                (off, ("rest", 0.5), ("kill",)),
                (off, ("rest", 0.5), ("cut",)),
            )
        ]
    elif mechanism == "asked":
        again = ("act", ref, "set", OURS[ref][1]) if ref == OFFSET else act
        cores = [
            [fate, act, ("rest", rest), ok, ("read", "lagging"), again, ("rest", 0.5), off]
            for off in (("mode", ref, "off"), ("mode", ref, "shadow"))
            for fate, rest in ((("fate", "unknown", 25.0), 10.0), (("fate", "cut", 0.05), 30.0))
        ]
    else:
        told = ("other", register, OTHERS[register][0], "told")
        write = ("write", register, PERSONS[register][0])
        cores = [
            [late, act, ("rest", 0.5), ok, told, ("rest", 0.5), ("keep", ref)],
            [
                act,
                ("rest", 1.0),
                told,
                ("rest", 0.5),
                late,
                write,
                ("rest", 0.5),
                ok,
                ("keep", ref),
            ],
        ]
    for core in cores:
        for event in everything:
            for steps in ([active, event, *core], [active, *core, event]):
                yield _numbered([*steps, ("rest", 200.0)], [0.5] * (len(steps) + 1))


REPORTS = ("timed", "untimed", "either")


def reports(ref: str, how: str) -> Iterator[list[Step]]:
    """The gateway restores the setting, and says so only later: with anything else before it does,
    in between, or after it said so."""
    for event in (event for of in categories(ref).values() for event in of):
        for after in (6.0, 45.0):
            before: list[Step] = [("mode", ref, "control"), change(ref), ("rest", 1.0)]
            late: Step = ("late report", ref, after, how)
            for steps in ([event, late], [late, event], [late, ("rest", after), event]):
                whole = [*before, *steps, ("rest", 200.0)]
                yield _numbered(whole, [0.5] * len(whole))


UNCLEAR = ("skipped", "under way", "unstored")


def unclear(ref: str, how: str) -> Iterator[list[Step]]:
    """What Thermaestro is told too little of, with anything else before and after it.

    `skipped`: the gateway left someone else's value, and doesn't say when. `under way`: it is
    restoring the setting, and says nothing until it has. `unstored`: storage stays down, and
    Thermaestro is killed, once and again."""
    kill, down = ("kill",), ("storage", "down")
    for event in (event for of in categories(ref).values() for event in of):
        if how == "skipped":
            skip: Step = ("unclear skip", ref)
            orders: list[list[Step]] = [[event, skip], [skip, event], [skip, event, kill]]
        elif how == "under way":
            orders = [
                [("under way", ref, 6.0), event],
                [("under way", ref, 45.0), event],
                [event, ("under way", ref, 45.0), ("write", *_theirs(ref))],
            ]
        else:
            orders = [[down, event, kill], [down, kill, event, kill], [event, down, kill, kill]]
        for steps in orders:
            whole = [("mode", ref, "control"), change(ref), ("rest", 1.0), *steps, ("rest", 200.0)]
            yield _numbered(whole, [0.5] * len(whole))


def _theirs(ref: str) -> tuple[str, int]:
    register = R_START if ref == BLOCK else R_OFFSET
    return register, PERSONS[register][0]


# --- With the real planner ----------------------------------------------------------------

PLANNED: dict[str, tuple[Step, ...]] = {
    "needs": (("top", 39.0), ("top", 50.0), ("pause",), ("resume",)),
    "prices": (("price", "high"), ("price", "low")),
    "delivery": tuple(f for f in DELIVERY if f[1:] != ("late", 25.0)),
    "mode": (("mode", BLOCK, "off"), ("mode", BLOCK, "shadow"), ("mode", BLOCK, "control")),
    "interruption": (("cut",), ("stop",), ("kill",)),
    "description": (("withdraw", "hp1/block"), ("describe", "hp1/block")),
    "reading": tuple(("read", how) for how in ("no", "slow", "lagging", "old", "yes")),
    "others": (
        ("write", R_START, 44),
        ("other", R_START, 41, "told"),
        ("other", R_START, 41, "unseen"),
        ("report", BLOCK, "skipped"),
        ("report", BLOCK, "restored"),
    ),
    "faults": (("storage", "once"), ("storage", "ok"), ("audit", "once")),
    "planner": (("planner", False), ("planner", True)),
}
"""What a real planner decides by, and what comes between its decision and the device. It activates
and releases the block by itself: by price, and for the minimum temperature or a pause."""

HIGH, WAIT = ("price", "high"), ("rest", 25.0)
LATE, OK = ("fate", "late", 55.0), ("fate", "ok", 0.05)
PLANNED_BASES: dict[str, list[Step]] = {
    "blocked": [("mode", BLOCK, "control"), HIGH, WAIT],
    "blocking": [("mode", BLOCK, "control"), LATE, HIGH, WAIT, OK],
}
"""The block in place; and its activation still to come."""
PROTECTING: tuple[Step, ...] = (("top", 39.0), ("pause",))


def planned(base: str, times: int) -> Iterator[list[Step]]:
    """The hot water comes to need the block gone, with so many other things around it, in every
    order."""
    everything = [event for of in PLANNED.values() for event in of]
    some = everything if times == 1 else [*PLANNED["needs"], *PLANNED["prices"], LATE, *_HINDERS]
    for need in PROTECTING:
        for others in itertools.product(some, repeat=times):
            for at in range(times + 1):
                events = [*others[:at], need, *others[at:]]
                pick = zlib.crc32(repr((base, events)).encode())
                gaps = [(0.5, 5.0, 21.0, 61.0)[(pick >> (4 * i)) % 4] for i in range(len(events))]
                before = PLANNED_BASES[base]
                yield _numbered(
                    [*before, *events, ("rest", 300.0)], [0.5] * len(before) + gaps + [0.5]
                )


EVIDENCE: tuple[Step, ...] = (
    ("top", 39.0),
    ("top", 50.0),
    ("late top", 10.0),
    ("late top", 20.0),
    ("late top", 60.0),
    ("pause",),
    ("resume",),
    ("read", "no"),
    HIGH,
)


def evidence(base: str) -> Iterator[list[Step]]:
    """What protection rests on, told in another order than it came about, and each of two reasons
    for it ending while the other lasts."""
    before = [("mode", BLOCK, "control"), WAIT] if base == "free" else PLANNED_BASES[base]
    for events in itertools.permutations(EVIDENCE, 3):
        whole = [*before, *events, WAIT, HIGH, ("rest", 300.0)]
        yield _numbered(whole, [0.5] * len(before) + [6.0] * 3 + [0.5] * 3)


_HINDERS: tuple[Step, ...] = (
    ("fate", "never", 0.0),
    ("kill",),
    ("cut",),
    ("withdraw", "hp1/block"),
    ("read", "no"),
    ("read", "slow"),
    ("other", R_START, 41, "told"),
    ("write", R_START, 44),
    ("mode", BLOCK, "off"),
    ("mode", BLOCK, "control"),
)


def planned_at_random(seed: int, longest: int = 18) -> list[Step]:
    rng = random.Random(f"planned {seed}")
    weights = {
        "needs": 26,
        "prices": 18,
        "delivery": 16,
        "mode": 8,
        "interruption": 9,
        "description": 4,
        "reading": 7,
        "others": 8,
        "faults": 2,
        "planner": 2,
    }
    steps: list[Step] = [("mode", BLOCK, "control"), HIGH]
    for _ in range(rng.randint(5, longest)):
        kind = rng.choices(list(weights), list(weights.values()))[0]
        steps.append(rng.choice(PLANNED[kind]))
    return _numbered(steps, [0.5, 0.5, *(rng.choice((*GAPS, 21.0)) for _ in steps[2:])])


def at_random(seed: int, longest: int = 18, *, breaking: bool = False) -> list[Step]:
    """Anything after anything, over all the settings at once, mostly requests with trouble around
    them. Long ones take a register, give it back and take it again several times."""
    rng = random.Random(f"steps {seed}")
    same = seed % 5 == 4  # everyone sets the same values: who did can't be told by them
    weights = {
        "request": 34,
        "delivery": 18,
        "mode": 16,
        "interruption": 12,
        "reading": 6,
        "others": 7,
        "description": 7,
        "faults": 3,
        "people": 5,
        "planner": 2,
        "other setting": 4,
        "rest": 4,
    }
    refs = rng.choice(((OFFSET,), (BLOCK,), (OFFSET, BLOCK), (OFFSET, BLOCK, LEASED, BOOST)))
    steps: list[Step] = [("mode", ref, "control") for ref in refs]
    for _ in range(rng.randint(5, longest)):
        kind = rng.choices(list(weights), list(weights.values()))[0]
        ref = rng.choice(refs)
        if kind == "rest":
            steps.append(("rest", rng.choice((70.0, 200.0, 500.0))))
        elif ref in (LEASED, BOOST) and kind == "request":
            steps.append(rng.choice((change(ref), ("write", *_person(ref)))))
        elif found := categories(OFFSET if ref in (LEASED, BOOST) else ref)[kind]:
            steps.append(
                rng.choice(BREAKING)
                if breaking and kind in ("delivery", "reading") and rng.random() < 0.4
                else rng.choice(found)
            )
    if same:
        steps = [_same(step) for step in steps]
    return _numbered(steps, [0.5, *(rng.choice(GAPS) for _ in steps[1:])])


def _person(ref: str) -> tuple[str, int]:
    register = R_LEASED if ref == LEASED else R_BOOST
    return register, PERSONS[register][0]


def _same(step: Step) -> Step:
    if step[0] in ("write", "other") and step[1] == R_OFFSET:
        return (step[0], step[1], OURS[OFFSET][0], *step[3:])
    if step[0] in ("write", "other") and step[1] == R_START:
        return (step[0], step[1], 25, *step[3:])
    return step
