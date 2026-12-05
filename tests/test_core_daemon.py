import asyncio
import hashlib
import json
import os
import signal
import socket
import sqlite3
import ssl
import sys
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from capfake import FakePump
from settingfake import SettingDevice

from thermaestro.auth import SetupCode
from thermaestro.core import Core, Key, run
from thermaestro.store import Control, Database, Layout, Plugin
from thermaestro.web import certificate


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def layout(tmp_path: Path) -> Layout:
    """A layout whose web UI listens on free local ports."""
    lay = Layout(tmp_path / "config", tmp_path / "state")
    lay.config.mkdir()
    lay.startup.write_text(
        f'[web]\nlisten = "127.0.0.1"\nport = {free_port()}\nhttps_port = {free_port()}\n'
    )
    return lay


def ports(lay: Layout) -> tuple[int, int]:
    text = lay.startup.read_text()
    found = dict(line.split(" = ") for line in text.splitlines() if "port" in line)
    return int(found["port"]), int(found["https_port"])


def audit_whats(state: Path) -> list[str]:
    path = state / "audit" / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["what"] for line in path.read_text().splitlines()]


async def test_runs_until_stopped_and_writes_history(tmp_path: Path) -> None:
    lay = layout(tmp_path)
    lay.state.mkdir(mode=0o700)
    async with await Database.open(lay.database) as db:
        await db.put(Plugin(plugin="fake"), "pump")
    stop = asyncio.Event()
    task = asyncio.create_task(
        run(lay, stop=stop, factories={"fake": lambda c: FakePump()}, flush_s=0.1)
    )
    async with asyncio.timeout(10):
        while "plugin.start" not in audit_whats(lay.state):
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert audit_whats(lay.state)[0] == "core.start"
    assert audit_whats(lay.state)[-1] == "core.stop"
    with closing(sqlite3.connect(lay.database)) as raw:
        points = {p for (p,) in raw.execute("SELECT DISTINCT point FROM history")}
    assert "hp1/outdoor.temp" in points


async def test_stopping_puts_every_setting_back(tmp_path: Path) -> None:
    lay = layout(tmp_path)
    lay.state.mkdir(mode=0o700)
    async with await Database.open(lay.database) as db:
        await db.put(Plugin(plugin="settingfake"), "dev")
        await db.put(Control(settings={"dev:hp1/offset": "control", "dev:hp1/block": "control"}))
    device = SettingDevice()
    stop = asyncio.Event()
    outcomes: list[str] = []

    async def started(core: Core) -> None:
        async with asyncio.timeout(10):
            while Key("dev", "hp1/x.fake.offset") not in core.values.latest:
                await asyncio.sleep(0.05)
        for ref, op, params in (
            ("dev:hp1/offset", "set", {"value": 3}),
            ("dev:hp1/block", "activate", {}),
        ):
            result = await core.executor.act(ref, op, params, who="test")  # type: ignore[arg-type]
            outcomes.append(result.outcome)
        stop.set()

    await asyncio.wait_for(
        run(lay, stop=stop, factories={"settingfake": lambda c: device}, started=started), 20
    )
    assert outcomes == ["verified", "awaiting_effect"]
    assert device.registers["x.fake.offset"] == -4
    assert device.active == set()
    whats = audit_whats(lay.state)
    assert whats.index("setting.restore") < whats.index("core.stop")


async def test_notifications_hear_the_whole_run(tmp_path: Path) -> None:
    """From the planner's first round to the settings restored on the way out."""
    lay = layout(tmp_path)
    lay.state.mkdir(mode=0o700)
    async with await Database.open(lay.database) as db:
        await db.put(Plugin(plugin="fake"), "pump")
    stop = asyncio.Event()
    hooks: list[str] = []

    async def started(core: Core) -> None:
        hooks.extend(h.__qualname__ for h in core.shutdown_hooks)
        stop.set()

    await asyncio.wait_for(
        run(lay, stop=stop, factories={"fake": lambda c: FakePump()}, started=started), 20
    )
    restore = next(i for i, h in enumerate(hooks) if "_restore" in h)
    notifying = next(i for i, h in enumerate(hooks) if "stop_notifying" in h)
    assert restore < notifying


async def test_the_web_ui_runs_inside(tmp_path: Path) -> None:
    lay = layout(tmp_path)
    http_port, https_port = ports(lay)
    stop = asyncio.Event()
    task = asyncio.create_task(run(lay, stop=stop, factories={}))
    try:
        async with asyncio.timeout(10):
            while "core.start" not in audit_whats(lay.state):
                await asyncio.sleep(0.05)
            while True:
                try:
                    async with httpx.AsyncClient() as client:
                        answer = await client.get(f"http://127.0.0.1:{http_port}/health")
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
        assert answer.json() == {"status": "ok"}
        # No administrator yet: a setup code, readable by the service user only.
        assert SetupCode(lay.setup_code).current() is not None
        assert (lay.setup_code.stat().st_mode & 0o777) == 0o600
        # HTTPS with the installation's own certificate.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        async with httpx.AsyncClient(verify=context) as client:
            secure = await client.get(f"https://127.0.0.1:{https_port}/login")
        assert secure.status_code == 200
        assert (lay.state / "tls" / "key.pem").stat().st_mode & 0o777 == 0o600
        der = ssl.PEM_cert_to_DER_cert((lay.state / "tls" / "cert.pem").read_text())
        _, writer = await asyncio.open_connection("127.0.0.1", https_port, ssl=context)
        presented = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        writer.close()
        await writer.wait_closed()
        assert presented == der
        # The fingerprint the UI shows is the one a browser computes.
        expected = ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
        assert certificate.ensure(lay.tls).fingerprint == expected
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


async def test_the_command_stops_cleanly_on_sigterm(tmp_path: Path) -> None:
    lay = layout(tmp_path)
    env = dict(
        os.environ,
        CONFIGURATION_DIRECTORY=str(lay.config),
        STATE_DIRECTORY=str(lay.state),
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "thermaestro.cli", "run", env=env
    )
    try:
        async with asyncio.timeout(20):
            while "core.start" not in audit_whats(lay.state):
                await asyncio.sleep(0.1)
        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), 20) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert audit_whats(lay.state)[-1] == "core.stop"


async def test_whether_anyone_is_home_from_home_assistant_through_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a household sets it up: an alarm and a sofa sensor from Home Assistant, added as
    sensors. The running core assesses them, and the API says what it concluded."""
    from hafake import TOKEN, FakeHomeAssistant, running

    import thermaestro.occupancy
    from thermaestro.auth import Accounts, Principal
    from thermaestro.core import AuditLog
    from thermaestro.core.plugins import discover
    from thermaestro.store import SecretStore, Sensor

    monkeypatch.setattr(thermaestro.occupancy, "TICK_S", 0.1)
    lay = layout(tmp_path)
    http_port, _ = ports(lay)
    lay.state.mkdir(mode=0o700)
    fake = FakeHomeAssistant()
    fake.set("alarm_control_panel.house", "disarmed", friendly_name="House alarm")
    fake.set("binary_sensor.sofa", "off", device_class="occupancy", friendly_name="Sofa")
    own = "homeassistant:ha/x.homeassistant."
    async with running(fake) as url:
        await SecretStore(lay.secrets).set("ha.token", TOKEN)
        async with await Database.open(lay.database) as db:
            entities = ["alarm_control_panel.house", "binary_sensor.sofa"]
            await db.put(
                Plugin(
                    plugin="homeassistant",
                    config={"url": url, "token": "ha.token", "entities": entities},
                ),
                "homeassistant",
            )
            await db.put(
                Sensor(
                    name="House alarm",
                    source="point",
                    point=f"{own}alarm_control_panel.house",
                    quantity="alarm_panel",
                    placement="other",
                ),
                "house-alarm",
            )
            await db.put(
                Sensor(
                    name="Sofa",
                    source="point",
                    point=f"{own}binary_sensor.sofa",
                    quantity="occupancy",
                    placement="other",
                ),
                "sofa",
            )
            accounts = Accounts(db, AuditLog(lay.audit))
            await accounts.set_group("Readers", ["points.read", "tokens.own"], by="cli")
            anna = await accounts.create_user(
                "anna", "correct horse battery staple", ["Readers"], by="cli"
            )
            token = await accounts.create_token(Principal(anna), "cli", ["points.read"])
        stop = asyncio.Event()
        answers: list[dict[str, object]] = []

        async def answer(client: httpx.AsyncClient) -> dict[str, object]:
            found = await client.get(
                f"http://127.0.0.1:{http_port}/api/v1/occupancy",
                headers={"authorization": f"Bearer {token}"},
            )
            assert found.status_code == 200
            body: dict[str, object] = found.json()
            return body

        async def started(core: Core) -> None:
            async with httpx.AsyncClient() as client:
                async with asyncio.timeout(20):
                    while (await answer(client))["sources"] != [
                        {"source": "alarm", "known": True, "why": None},
                        {"source": "presence", "known": True, "why": None},
                    ]:
                        await asyncio.sleep(0.1)
                await fake.change("alarm_control_panel.house", "armed_away")
                async with asyncio.timeout(10):
                    while (await answer(client))["state"] != "away":
                        await asyncio.sleep(0.1)
                answers.append(await answer(client))
                await fake.change("alarm_control_panel.house", "disarmed")
                async with asyncio.timeout(10):
                    while (await answer(client))["state"] != "home":
                        await asyncio.sleep(0.1)
                answers.append(await answer(client))
            stop.set()

        await asyncio.wait_for(run(lay, stop=stop, factories=discover(), started=started), 60)
        assert [(a["state"], a["why"]) for a in answers] == [
            ("away", "alarm"),
            ("home", "disarmed"),
        ]

        # Started again: the sensors' last readings are remembered, and Home Assistant,
        # once connected, sends the same states again. They are seen, not left stale.
        stop = asyncio.Event()
        observed: list[object] = []

        async def again(core: Core) -> None:
            async with httpx.AsyncClient() as client, asyncio.timeout(20):
                while True:
                    found = await answer(client)
                    observed.append(found["sources"])
                    if all(s["known"] for s in found["sources"]):  # type: ignore[attr-defined]
                        break
                    await asyncio.sleep(0.1)
            stop.set()

        await asyncio.wait_for(run(lay, stop=stop, factories=discover(), started=again), 60)
    assert observed[-1] == [
        {"source": "alarm", "known": True, "why": None},
        {"source": "presence", "known": True, "why": None},
    ]


async def test_the_status_command_reads_through_the_api(tmp_path: Path) -> None:
    lay = layout(tmp_path)
    http_port, _ = ports(lay)
    lay.state.mkdir(mode=0o700)
    async with await Database.open(lay.database) as db:
        await db.put(Plugin(plugin="fake"), "pump")
    stop = asyncio.Event()
    task = asyncio.create_task(run(lay, stop=stop, factories={"fake": lambda c: FakePump()}))
    try:
        async with asyncio.timeout(10):
            while "plugin.start" not in audit_whats(lay.state):
                await asyncio.sleep(0.05)
        from thermaestro.auth import Accounts, Principal
        from thermaestro.core import AuditLog

        async with await Database.open(lay.database) as db:
            accounts = Accounts(db, AuditLog(lay.audit))
            await accounts.set_group("Readers", ["points.read", "tokens.own"], by="cli")
            anna = await accounts.create_user(
                "anna", "correct horse battery staple", ["Readers"], by="cli"
            )
            token = await accounts.create_token(Principal(anna), "cli", ["points.read"])
        url = f"http://127.0.0.1:{http_port}"
        command = [sys.executable, "-m", "thermaestro.cli", "status", "--url", url]
        process = await asyncio.create_subprocess_exec(
            *command,
            env=dict(os.environ, THERMAESTRO_TOKEN=token),
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await process.communicate()
        assert process.returncode == 0
        assert "pump (fake): up" in out.decode()
        assert "hp1/outdoor.temp" in out.decode()
        refused = await asyncio.create_subprocess_exec(
            *command,
            env=dict(os.environ, THERMAESTRO_TOKEN="thm_wrong"),
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await refused.communicate()
        assert refused.returncode == 1
        assert "401" in err.decode()
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)
