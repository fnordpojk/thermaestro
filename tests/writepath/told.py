"""Where a test says itself from when on a write shows."""

from thermaestro.core.registers import Shows, shows_from


def shows(at: float | None, told: float = 0.0) -> Shows:
    """From then on. None: nobody knows when, only that it was before it was told of."""
    return shows_from(at, told, 0)
