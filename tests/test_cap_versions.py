"""Both sides of the capability interface talk only to a peer of the same version: since
0.11 each version renamed what the one before it sends, so a peer of another version is
refused at `hello`, rather than failing later on what it sends."""

import asyncio

import pytest
from capfake import FakePump

from thermaestro.cap import VERSION, Link, VersionMismatch, pair
from thermaestro.cap.messages import PROTOCOL, Error, Hello
from thermaestro.cap.plugin import answer_hello

MAJOR, MINOR = VERSION.split(".")
OLDER = f"{MAJOR}.{int(MINOR) - 1}"
NEWER = f"{MAJOR}.{int(MINOR) + 1}"


async def test_the_core_refuses_a_plugin_of_another_version() -> None:
    """A plugin of 0.10, say, answers `hello` as if all were well: the core says so there,
    not by a `describe` it can't read."""
    core, plugin = pair()
    link = Link(core)
    link.start()

    async def answer() -> None:
        hello = await plugin.receive()
        assert isinstance(hello, Hello)
        await plugin.send(
            Hello(
                id=hello.id,
                protocol=PROTOCOL,
                version=OLDER,
                role="plugin",
                plugin="old",
                plugin_version="1.0",
            )
        )

    answering = asyncio.create_task(answer())
    try:
        with pytest.raises(VersionMismatch, match=rf"plugin old speaks {PROTOCOL} {OLDER}"):
            await link.hello(timeout=2)
        await answering
    finally:
        await link.close()
        await plugin.close()


@pytest.mark.parametrize("version", [OLDER, NEWER, f"{int(MAJOR) + 1}.0"])
def test_a_plugin_refuses_a_core_of_another_version(version: str) -> None:
    answered = answer_hello(
        Hello(id=1, protocol=PROTOCOL, version=version, role="core"), FakePump()
    )
    assert isinstance(answered, Error)
    assert answered.code == "version"
    assert answered.detail == f"this plugin speaks {PROTOCOL} {VERSION}, not {PROTOCOL} {version}"


def test_the_same_version_is_answered() -> None:
    answered = answer_hello(
        Hello(id=1, protocol=PROTOCOL, version=VERSION, role="core"), FakePump()
    )
    assert isinstance(answered, Hello)
    assert answered.version == VERSION
