"""A simulated pump with the Python gateway in front of it, on localhost."""

import contextlib
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from parts import part_of
from simpump import TEST_PSK, PtyEnd, SimPump
from thermaestro_gateway import nibe
from thermaestro_gateway.server import Config, Gateway

REGISTERS = {
    40004: 0xFFC4,  # BT1 outdoor, -6.0 °C
    47011: 0xFFFC,  # heating offset, -4
    47134: 30,
    47135: 30,
    47387: 1,
}


@pytest.hookimpl(trylast=True)  # after "-m" has left out its own
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """With TEST_PART set, only that part of the tests: "0/4" is the first of four."""
    if part := os.environ.get("TEST_PART"):
        mine = part_of([item.nodeid for item in items], part)
        others = [item for item in items if item.nodeid not in mine]
        items[:] = [item for item in items if item.nodeid in mine]
        config.hook.pytest_deselected(items=others)


@pytest.fixture
async def pump() -> AsyncIterator[SimPump]:
    end = PtyEnd()
    pump = SimPump(end, registers=dict(REGISTERS))
    yield pump
    await pump.stop()
    end.close()


async def _gateway(pump: SimPump, psk: bytes | None, state_file: Path | None = None) -> Gateway:
    gateway = Gateway(
        Config(
            serial_port=pump.end.path,
            listen="127.0.0.1",
            read_port=0,
            write_port=0,
            control_port=0,
            psk=psk,
            state_file=state_file,
        )
    )
    await gateway.start()
    pump.start()
    return gateway


def only_telegrams(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plain gateway forwards only the pump's telegrams, as openHAB's NibeGW does: no
    request a client sent shows on the way back, nor whether the pump took it."""
    forward = Gateway._forward_plain

    def telegrams(self: Gateway, data: bytes, now: int) -> None:
        with contextlib.suppress(nibe.FrameError):  # unparsed: forwarded as it came
            data = nibe.split_exchange(data).telegram
        forward(self, data, now)

    monkeypatch.setattr(Gateway, "_forward_plain", telegrams)


@pytest.fixture
async def gateway(pump: SimPump) -> AsyncIterator[Gateway]:
    gateway = await _gateway(pump, None)
    yield gateway
    await pump.stop()
    await gateway.close()


@pytest.fixture
async def keyed(pump: SimPump) -> AsyncIterator[Gateway]:
    """With a key and no fail-safe timeout, which it isn't offered without a state file:
    what Thermaestro changes over it is made, and nothing armed."""
    gateway = await _gateway(pump, TEST_PSK)
    yield gateway
    await pump.stop()
    await gateway.close()


@pytest.fixture
async def gateway_with_psk(pump: SimPump, tmp_path: Path) -> AsyncIterator[Gateway]:
    """With a key, and a state file for the fail-safe timeout, which it is offered only with."""
    (tmp_path / "gateway").mkdir()
    gateway = await _gateway(pump, TEST_PSK, tmp_path / "gateway" / "failsafe.json")
    yield gateway
    await pump.stop()
    await gateway.close()
