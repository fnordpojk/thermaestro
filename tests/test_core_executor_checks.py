"""The write path's checks on a request, one refusal at a time; a change whose read-back never
comes; and a person's write that can't be made or checked."""

import time
from pathlib import Path

import pytest
from settingfake import WORKS, SettingDevice, number
from test_core_executor import BLOCK, OFFSET, audited, rig, until

from thermaestro.cap.model import (
    CompetingFeature,
    ControlledSetting,
    Knowledge,
    Param,
    Value,
    Verify,
)
from thermaestro.core.executor import Claim

REPORTED = {"known": "reported", "basis": "a forum post"}
DOCUMENTED = {"known": "documented", "basis": "the fake's manual"}


def offset(**changes: object) -> ControlledSetting:
    """The fake's offset setting, with these fields changed."""
    setting = ControlledSetting(
        path="hp1/offset",
        kind="setting",
        params={"value": number(-10, 10)},
        works=WORKS,
        verify=Verify(kind="readback", point="hp1/x.fake.offset"),
        touches=("x.fake.offset",),
    )
    return setting.model_copy(update=changes)


def claimed(baseline: Value | None) -> Claim:
    return Claim(OFFSET, time.time(), baseline, "control")


UNKNOWN_RANGE = {"value": Param(type="number")}
UNKNOWN_VALUES = {
    "value": Param(type="enum", enum=Knowledge[dict[str, int]](value={"eco": 0}, **REPORTED))
}


@pytest.mark.parametrize(
    ("setting", "params", "baseline", "why"),
    [
        (offset(), {}, None, "no value given"),
        (offset(), {"value": "2"}, None, "value is a number"),
        (offset(), {"value": True}, None, "value is a number"),
        (offset(), {"value": -11}, None, "-11 is below -10"),
        (
            offset(),
            {"value": 2, "speed": 1},
            None,
            "speed isn't a parameter of this controlled setting",
        ),
        (
            offset(params=UNKNOWN_RANGE),
            {"value": 3},
            None,
            "3 hasn't been observed on this device, and its range isn't known",
        ),
        (offset(params=UNKNOWN_RANGE), {"value": 3}, 3, None),
        (
            offset(params=UNKNOWN_VALUES),
            {"value": "eco"},
            None,
            "'eco' hasn't been observed on this device, and its values aren't known",
        ),
        (offset(params=UNKNOWN_VALUES), {"value": "eco"}, "eco", None),
    ],
    ids=[
        "none-given",
        "text",
        "bool",
        "below",
        "unknown-param",
        "range-unknown",
        "range-unknown-seen",
        "values-unknown",
        "values-unknown-seen",
    ],
)
async def test_what_a_value_must_be_to_be_taken(
    tmp_path: Path,
    setting: ControlledSetting,
    params: dict[str, Value],
    baseline: Value | None,
    why: str | None,
) -> None:
    async with rig(tmp_path) as r:
        claim = claimed(baseline) if baseline is not None else None
        assert r.executor._fits(setting, params, claim) == why


@pytest.mark.parametrize(
    ("setting", "why"),
    [
        (offset(unavailable="not over this route"), "not over this route"),
        (
            offset(
                competing_features=(
                    CompetingFeature(
                        name="the schedule", can_disable=Knowledge[bool](value=False, **DOCUMENTED)
                    ),
                )
            ),
            "the schedule can't be switched off",
        ),
        (
            offset(preconditions=Knowledge[tuple[str, ...]](value=("hp1/x == 0",), **REPORTED)),
            "its preconditions aren't known well enough",
        ),
    ],
    ids=["unavailable", "competing-for-good", "preconditions-not-known"],
)
async def test_a_setting_that_may_not_be_used(
    tmp_path: Path, setting: ControlledSetting, why: str
) -> None:
    async with rig(tmp_path) as r:
        control = await r.executor._control()
        refusal = r.executor._check(OFFSET, setting, "set", {"value": 1}, control, False, "planner")
        assert refusal == why


async def test_a_setting_its_route_lets_be_in_shadow_only(tmp_path: Path) -> None:
    """Shadow decides on it, as it would anywhere, so it can be tried out; in Active each
    change is refused with the route's why, and nothing reaches the device."""
    device = SettingDevice()
    why = "this route can't say whether a change reached the device"
    device.settings = tuple(
        s.model_copy(update={"shadow_only": why}) if s.path == "hp1/offset" else s
        for s in device.settings
    )
    async with rig(tmp_path, {OFFSET: "shadow"}, device=device) as r:
        shadowed = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert shadowed.outcome == "shadowed"
        await r.executor.set_mode(OFFSET, "control", who="anna")
        refused = await r.executor.act(OFFSET, "set", {"value": 3}, who="planner")
        assert (refused.outcome, refused.detail) == ("refused", why)
        assert device.acts == []
        assert device.registers["x.fake.offset"] == -4


async def test_a_setting_is_asked_only_what_its_kind_takes(tmp_path: Path) -> None:
    async with rig(tmp_path, {BLOCK: "control"}) as r:
        result = await r.executor.act(BLOCK, "set", {"value": 1}, who="planner")
        assert (result.outcome, result.detail) == (
            "refused",
            "a controlled setting of the block kind doesn't take set",
        )
        assert r.device.acts == []


async def test_a_settings_own_shortest_interval_counts_when_longer(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        control = await r.executor._control()
        setting = offset(min_interval_s=Knowledge[float](value=3600.0, **DOCUMENTED))
        claim = claimed(-4)
        claim.last_t = time.time() - 1800  # past the 15 min hold, not the setting's hour
        assert r.executor._limits(setting, claim, control, 0) == "changed less than 60 min ago"


async def test_protection_still_waits_for_the_devices_own_interval_and_the_guard(
    tmp_path: Path,
) -> None:
    """Protecting a minimum skips the household's shortest time between two changes, not
    the device's own, nor the runaway guard."""
    async with rig(tmp_path) as r:
        control = await r.executor._control()
        claim = claimed(-4)
        claim.last_t = time.time() - 120
        plain = offset()
        assert r.executor._limits(plain, claim, control, 0) == "changed less than 15 min ago"
        assert r.executor._limits(plain, claim, control, 0, protecting=True) is None
        own = offset(min_interval_s=Knowledge[float](value=3600.0, **DOCUMENTED))
        assert (
            r.executor._limits(own, claim, control, 0, protecting=True)
            == "changed less than 60 min ago"
        )
        assert (
            r.executor._limits(plain, claim, control, control.guard, protecting=True)
            == f"stopped by the runaway guard: {control.guard} writes in a day"
        )


async def test_a_setting_no_plugin_describes(tmp_path: Path) -> None:
    gone = "dev:hp1/nothing"
    async with rig(tmp_path, {gone: "control"}) as r:
        result = await r.executor.act(gone, "set", {"value": 1}, who="planner")
        assert (result.outcome, result.detail) == (
            "dropped",
            "no such controlled setting, or its plugin isn't running",
        )


async def test_a_change_whose_read_back_never_comes_fresh(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        r.device.stale["x.fake.offset"] = 2  # read an hour ago, whatever it holds now
        result = await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert (result.outcome, result.detail) == ("timeout", "no fresh value came back")


# --- a setting's baseline, a change released ------------------------------------------------


async def test_a_baseline_that_cant_be_set(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        missing = await r.executor.set_baseline("dev:hp1/nothing", 1, who="anna")
        assert missing == "no such controlled setting, or its plugin isn't running"
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.device.someone_writes("x.fake.offset", 5, tell=True)
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        refused = await r.executor.set_baseline(OFFSET, 1, who="anna")
        assert refused == (
            "released after a change Thermaestro didn't make: another client wrote x.fake.offset"
        )


async def test_a_baseline_set_to_what_thermaestro_set_makes_it_as_found(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        assert await r.executor.set_baseline(OFFSET, 2, who="anna") is None
        claim = r.executor.claims[OFFSET]
        assert (claim.baseline, claim.last, claim.changed) == (2, None, False)


async def test_keeping_a_change_no_setting_has_is_nothing(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        refusal = await r.executor.accept_drift(OFFSET, "it reads 0, not 2 as set", who="anna")
        assert refusal == "it isn't released: there is no change to keep"
        assert not any(e["what"] == "setting.drift_accepted" for e in audited(r))


# --- a person's write ---------------------------------------------------------------------


async def test_a_write_to_a_plugin_not_running(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        result = await r.executor.write("nodev", "hp1/x.fake.curve", 8, who="anna")
        assert (result.outcome, result.detail) == ("dropped", "its plugin isn't running")


async def test_a_write_to_a_plugin_that_takes_none(tmp_path: Path) -> None:
    device = SettingDevice()
    device.features = ("subscribe",)
    async with rig(tmp_path, device=device) as r:
        result = await r.executor.write("dev", "hp1/x.fake.curve", 8, who="anna")
        assert (result.outcome, result.detail) == ("refused", "its plugin doesn't take writes")
        assert device.writes == []


async def test_a_persons_writes_have_the_runaway_guard_too(tmp_path: Path) -> None:
    async with rig(tmp_path, guard=1) as r:
        first = await r.executor.write("dev", "hp1/x.fake.curve", 8, who="anna")
        assert first.outcome == "verified"
        second = await r.executor.write("dev", "hp1/x.fake.curve", 9, who="anna")
        assert (second.outcome, second.detail) == (
            "refused",
            "stopped by the runaway guard: 1 writes in a day",
        )
        assert r.device.registers["x.fake.curve"] == 8


async def test_a_write_the_plugin_drops(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        result = await r.executor.write("dev", "hp1/x.fake.nothing", 1, who="anna")
        assert (result.outcome, result.detail) == ("dropped", "no such register")


async def test_a_write_whose_read_back_never_comes_fresh(tmp_path: Path) -> None:
    async with rig(tmp_path) as r:
        r.device.stale["x.fake.curve"] = 8
        result = await r.executor.write("dev", "hp1/x.fake.curve", 8, who="anna")
        assert (result.outcome, result.detail) == ("timeout", "no fresh value came back")


async def test_a_write_under_a_released_setting_is_the_households(tmp_path: Path) -> None:
    async with rig(tmp_path, {OFFSET: "control"}) as r:
        await r.executor.act(OFFSET, "set", {"value": 2}, who="planner")
        await r.device.someone_writes("x.fake.offset", 5, tell=True)
        await until(lambda: r.executor.claims[OFFSET].drift is not None)
        result = await r.executor.write("dev", "hp1/x.fake.offset", 3, who="anna")
        assert result.outcome == "verified"  # not "hp1/offset is in control"
        assert OFFSET in r.executor.claims  # still released, for the household to settle
