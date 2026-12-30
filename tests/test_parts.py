"""CI's parts of the tests leave none out."""

import pytest
from parts import part_of

IDS = [f"tests/test_{n % 7}.py::test_{n}" for n in range(103)]


@pytest.mark.parametrize("total", [1, 2, 4, 5])
def test_the_parts_are_every_test_once(total: int) -> None:
    parts = [part_of(IDS, f"{n}/{total}") for n in range(total)]
    assert sorted(i for part in parts for i in part) == sorted(IDS)
    assert max(map(len, parts)) - min(map(len, parts)) <= 1


def test_the_order_they_were_found_in_makes_no_difference() -> None:
    assert part_of(IDS[::-1], "1/4") == part_of(IDS, "1/4")


@pytest.mark.parametrize("part", ["4/4", "-1/4", "0/0", "", "1"])
def test_a_part_there_isnt_is_an_error(part: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - whatever it says, nothing runs
        part_of(IDS, part)
