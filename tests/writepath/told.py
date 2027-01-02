"""Where a test says itself when a write was over, by a device that applies it at once."""

from thermaestro.core.registers import Over, when_over


def shows(at: float | None, told: float = 0.0) -> Over:
    """Then, and it shows from then on. None: nobody knows when, only that it was before it was told
    of."""
    return when_over(at, told, 0)
