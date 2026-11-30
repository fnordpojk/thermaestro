"""Serving the web UI inside the running core: HTTP, and HTTPS with the installation's
own certificate. While HTTPS is on, plain HTTP sends everything to it but `/health`,
`/ready` and requests from this machine (the container's health check, `thermaestro
status`), unless the start-up file says to serve it all.

uvicorn replaces the SIGINT and SIGTERM handlers while it serves; here it doesn't, so
the core keeps them and stops in its own order. The sockets are bound before uvicorn
starts, so a port in use is an error at start that names the port.
"""

import asyncio
import contextlib
import ipaddress
import logging
import secrets
import socket
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn
from starlette.datastructures import URL
from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ..auth import Accounts, SetupCode
from ..core.events import mark
from ..core.failures import failures
from ..store import StoreError
from . import certificate
from .app import create_app
from .discovery_names import Names
from .notifications import Notifier
from .operations import Services

if TYPE_CHECKING:
    from ..core.daemon import Core

NOTIFY_DRAIN_S = 10.0
"""How long the way out waits for notifications still to be sent."""
log = logging.getLogger(__name__)
RENEWING = mark("Renewing the HTTPS certificate")

RENEW_CHECK_S = 86_400.0

CSRF_KEY = "web.csrf-key"


SERVED_PLAIN = ("/health", "/ready")
"""What plain HTTP serves to anyone while HTTPS is on."""


def to_https(app: ASGIApp, https_port: int) -> ASGIApp:
    """`app` over plain HTTP: `SERVED_PLAIN` and requests from this machine as they are,
    everything else sent to the same address over HTTPS."""

    async def plain(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in SERVED_PLAIN or _here(scope):
            await app(scope, receive, send)
            return
        url = URL(scope=scope).replace(scheme="https", port=https_port)
        await RedirectResponse(str(url), status_code=308)(scope, receive, send)

    return plain


def _here(scope: Scope) -> bool:
    client = scope.get("client")
    try:
        return client is not None and ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # the core's handlers stay


def _bind(host: str, port: int) -> socket.socket:
    try:
        return socket.create_server((host, port), reuse_port=False)
    except OSError as e:
        raise StoreError(f"the web UI can't listen on {host} port {port}: {e.strerror}") from e


async def _csrf_key(core: "Core") -> bytes:
    """The key the CSRF tokens are signed with, made once and stored with the secrets, so
    a restart doesn't invalidate open forms."""
    stored = await core.secrets.get(CSRF_KEY)
    if stored is None:
        await core.secrets.set(CSRF_KEY, secrets.token_hex(32))
        stored = await core.secrets.get(CSRF_KEY)
        assert stored is not None  # noqa: S101 - just written
    return bytes.fromhex(stored.get_secret_value())


async def _first_run(accounts: Accounts, setup: SetupCode) -> None:
    """Until an administrator exists, each start makes a new setup code and says where
    it is."""
    if await accounts.has_admin():
        setup.discard()
        return
    code = setup.issue()
    log.warning(
        "No administrator yet. Create one in the web UI with the setup code %s; it works "
        "once, for 60 minutes. `thermaestro setup-code` shows it, or a new one, on the host.",
        code,
    )


async def start(core: "Core") -> Callable[[], Awaitable[None]]:
    """Start the web servers; the function returned stops them."""
    web = core.startup.web
    accounts = Accounts(core.db, core.audit)
    setup = SetupCode(core.layout.setup_code)
    await _first_run(accounts, setup)
    own = certificate.ensure(core.layout.tls) if web.https else None
    services = Services(
        accounts=accounts,
        db=core.db,
        values=core.values,
        host=core.host,
        audit=core.audit,
        secrets=core.secrets,
        setup=setup,
        fingerprint=own.fingerprint if own else None,
        sensors=core.sensors,
        mqtt=core.mqtt,
        series=core.host.series,
        weather=core.weather,
        discovery=core.discovery,
        intents=core.intents,
        executor=core.executor,
        planner=core.planner,
        learning=core.learning,
        occupancy=core.occupancy,
    )
    await services.load_zone()
    notifier = Notifier(core.db, accounts, core.host, core.discovery, lambda: services.zone)
    if core.events is not None:
        notifier.listen(core.events)
    services.notifier = notifier
    sending = asyncio.create_task(notifier.run())
    app = create_app(services, await _csrf_key(core))
    core.discovery.start(Names(services))

    listeners: list[tuple[socket.socket, uvicorn.Config]] = []
    try:
        common = {
            "lifespan": "off",
            "log_config": None,
            "access_log": False,
            "server_header": False,
            "proxy_headers": False,
            "http": "h11",
            "ws": "none",
            "timeout_graceful_shutdown": 5,
        }
        plain = _bind(web.listen, web.port)
        served = (
            to_https(app, web.https_port) if own is not None and web.http == "redirect" else app
        )
        listeners.append((plain, uvicorn.Config(served, **common)))  # type: ignore[arg-type]
        if own is not None:
            tls = _bind(web.listen, web.https_port)
            config = uvicorn.Config(
                app,
                ssl_certfile=str(own.cert),
                ssl_keyfile=str(own.key),
                **common,  # type: ignore[arg-type]
            )
            listeners.append((tls, config))
    except BaseException:
        for sock, _ in listeners:
            sock.close()
        raise

    servers = [_Server(config) for _, config in listeners]
    tasks = [
        asyncio.create_task(server.serve(sockets=[sock]))
        for server, (sock, _) in zip(servers, listeners, strict=True)
    ]
    while not all(s.started for s in servers):
        failed = [t for t in tasks if t.done()]
        if failed:
            await _stop(servers, tasks, listeners)
            raise StoreError("the web UI didn't start; see the messages before this one")
        await asyncio.sleep(0.02)
    log.info(
        "web UI on http://%s:%d%s",
        web.listen,
        web.port,
        f" and https://{web.listen}:{web.https_port} (SHA-256 {own.fingerprint})" if own else "",
    )

    async def stop_notifying() -> None:
        # Last, after the controlled settings are restored: its notifications go out too.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(notifier.drain(), NOTIFY_DRAIN_S)
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)

    core.shutdown_hooks.append(stop_notifying)
    renewing = (
        asyncio.create_task(_renew(core.layout.tls, listeners[-1][1], services))
        if own is not None
        else None
    )

    async def stop() -> None:
        if renewing is not None:
            renewing.cancel()
            await asyncio.gather(renewing, return_exceptions=True)
        await _stop(servers, tasks, listeners)

    return stop


async def _renew(directory: Path, config: uvicorn.Config, services: Services) -> None:
    """Every day while running, the certificate made again where it is due: a process
    may run longer than the month before it expires."""
    while True:
        await asyncio.sleep(RENEW_CHECK_S)
        try:
            if config.ssl is not None and services.fingerprint is not None:
                own = certificate.renew(directory, config.ssl, services.fingerprint)
                if own is not None:
                    services.fingerprint = own.fingerprint
                    log.info("HTTPS certificate renewed, SHA-256 %s", own.fingerprint)
        except Exception as e:  # noqa: BLE001 - logged and raised as an event
            failures.failed("https.renew", RENEWING, e, logger=log)
        else:
            failures.worked("https.renew")


async def _stop(
    servers: list[_Server],
    tasks: list["asyncio.Task[None]"],
    listeners: list[tuple[socket.socket, uvicorn.Config]],
) -> None:
    for server in servers:
        server.should_exit = True
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            log.warning("a web server stopped with %r", result)
    for sock, _ in listeners:
        sock.close()
