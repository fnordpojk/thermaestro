"""The optimizer: a plan over the horizon as a linear program, solved rank by rank, and
the controlled settings for the next hours picked from it.

It needs numpy and HiGHS, imported only once it runs.
"""

from .lp import plan
from .problem import (
    Auxiliary,
    ComfortRange,
    Deadline,
    Plan,
    Pool,
    Problem,
    Room,
    Slot,
    System,
    Tank,
)

__all__ = [
    "Auxiliary",
    "ComfortRange",
    "Deadline",
    "Plan",
    "Pool",
    "Problem",
    "Room",
    "Slot",
    "System",
    "Tank",
    "plan",
]
