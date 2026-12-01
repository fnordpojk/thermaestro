"""What the core assumes about a controlled setting, given what is known.

Unknown is treated conservatively, field by field. Any knowledge may make the core more
careful, but only documented, verified or user knowledge may make it less careful: a
reported "this controlled setting works" doesn't let the planner use it unattended.
"""

from dataclasses import dataclass

from .model import ControlledSetting, Persistence, Range, Wear

STORED = Persistence(kind="stored")
FLASH = Wear(kind="flash")


@dataclass(frozen=True, slots=True)
class Assumed:
    works: bool
    """False: the controlled setting is offered to the user as untested, never used unattended."""
    persistence: Persistence
    wear: Wear
    can_disable: dict[str, bool]
    """Per competing feature. False: Thermaestro doesn't take control of the setting while
    the feature may be active."""
    ranges: dict[str, Range | None]
    """Per parameter. None: only values already observed on this device."""
    effect_delay_s: float | None
    """None: long, so follow-up waits before evaluating."""


def assume(setting: ControlledSetting) -> Assumed:
    return Assumed(
        works=setting.works.trusted and setting.works.value is True,
        persistence=_persistence(setting),
        wear=_wear(setting),
        can_disable={
            f.name: f.can_disable.trusted and f.can_disable.value is True
            for f in setting.competing_features
        },
        ranges={
            name: p.range.value if p.range.trusted else None for name, p in setting.params.items()
        },
        effect_delay_s=setting.effect_delay_s.value if setting.effect_delay_s.trusted else None,
    )


def _persistence(setting: ControlledSetting) -> Persistence:
    # Any stated persistence is careful in its own way: stored costs wear, and volatile or
    # leased means the setting must be applied again. Only a refuted one isn't used.
    k = setting.persistence
    if k.value is None or k.known == "refuted":
        return STORED
    return k.value


def _wear(setting: ControlledSetting) -> Wear:
    k = setting.wear
    if k.value is None or k.known == "refuted":
        return FLASH
    if k.trusted or k.value.kind != "none":
        return k.value
    return FLASH  # "no wear" is less careful, so it needs trusted knowledge
