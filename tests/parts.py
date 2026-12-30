"""The tests split into parts, each run by a machine of its own in CI."""

from collections.abc import Collection


def part_of(ids: Collection[str], part: str) -> set[str]:
    """One part's tests, "0/4" the first of four. By their sorted names, so every machine
    comes to the same split whatever order it found them in. Neighbors, which often take as
    long as each other, go to different parts."""
    index, total = (int(n) for n in part.split("/"))
    if not 0 <= index < total:
        raise ValueError(f"no such part: {part}")
    return set(sorted(ids)[index::total])
