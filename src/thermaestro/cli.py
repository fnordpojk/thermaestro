"""The `thermaestro` command."""

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import signal
import sys
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .auth import AccountError, Accounts, SetupCode
from .core import AuditLog, run, verify
from .files import UnsafePath, private_directory
from .store import Database, Layout, StoreError, load_startup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="thermaestro")
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="run Thermaestro")
    audit = commands.add_parser("audit", help="the audit log")
    audit_commands = audit.add_subparsers(dest="audit_command", required=True)
    check = audit_commands.add_parser("verify", help="check the audit log's chain")
    check.add_argument("file", nargs="?", type=Path, help="default: the state directory's")
    logset = commands.add_parser(
        "nibe-logset", help="write a LOG.SET for a Nibe bus-family pump, to copy to a USB stick"
    )
    logset.add_argument("model", help="as the register map names it, e.g. F1245")
    logset.add_argument("output", type=Path, help="the file to write, e.g. LOG.SET")
    commands.add_parser(
        "setup-code", help="print the code for creating the first administrator in the web UI"
    )
    admin = commands.add_parser("admin", help="users, from the host")
    admin_commands = admin.add_subparsers(dest="admin_command", required=True)
    create = admin_commands.add_parser("create", help="add a user; asks for the password")
    create.add_argument("name")
    create.add_argument(
        "--group", action="append", help="default: Administrators; may be given again"
    )
    reset = admin_commands.add_parser(
        "reset-password", help="set a user's password, and enable the user if disabled"
    )
    reset.add_argument("name")
    status = commands.add_parser(
        "status",
        help="what Thermaestro reads, through its API; an API token in THERMAESTRO_TOKEN",
    )
    status.add_argument("--url", default="http://127.0.0.1:8080", help="the web UI's address")
    probe = commands.add_parser(
        "probe",
        help="read a Nibe pump through its gateway or over Modbus TCP, writing nothing to it;"
        " makes a report and a capture to send with a new model or a bug",
    )
    _pump_arguments(probe)
    probe.add_argument("--minutes", type=float, default=5.0, help="how long to capture")
    probe.add_argument("--out", type=Path, default=Path(), help="the directory to write to")
    _rig_arguments(commands)
    imports = commands.add_parser("import", help="read another controller's settings")
    import_commands = imports.add_subparsers(dest="import_command", required=True)
    nibepi = import_commands.add_parser(
        "nibepi",
        help="read NibePi's config.json and say what Thermaestro would make of it; nothing"
        " is changed: confirm it under Setup → From NibePi",
    )
    nibepi.add_argument("config", type=Path, help="NibePi's config.json")
    exporting = commands.add_parser(
        "export",
        help="write a period of what was recorded, decided and learned, to replay elsewhere;"
        " no accounts, secrets, addresses or coordinates",
    )
    exporting.add_argument("output", type=Path, help="the file to write, e.g. week.jsonl.gz")
    exporting.add_argument(
        "--days", type=float, default=14.0, help="how many days back from now (raw history: 14)"
    )
    replaying = commands.add_parser(
        "replay", help="run the learners over an export, day by day, as they would have run then"
    )
    replaying.add_argument("export", type=Path, help="a file `thermaestro export` wrote")
    replaying.add_argument("out", type=Path, help="the directory to write the results to")
    replaying.add_argument(
        "--labels", type=Path, help="a CSV of hot-water use (time,what[,liters]) to score against"
    )
    replaying.add_argument("--days", type=int, help="replay only this many days")
    replaying.add_argument(
        "--raw-days",
        type=int,
        default=14,
        help="how long the installation keeps raw readings (its history's raw_days)",
    )
    args = parser.parse_args(argv)
    if args.command == "nibe-logset":
        return _logset(args.model, args.output)
    if args.command == "import":
        return _import_nibepi(args.config)
    if args.command == "status":
        return _status(args.url, os.environ.get("THERMAESTRO_TOKEN", ""))

    logging.basicConfig(
        level=args.log_level, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )
    if args.command == "probe":
        return _probe(args)
    if args.command == "rig":
        return _rig(args)
    if args.command == "replay":
        return _replay(args)
    layout = Layout.from_environment()
    try:
        layout = load_startup(layout.startup).layout(layout)
        if args.command == "run":
            asyncio.run(run(layout))
            return 0
        if args.command == "setup-code":
            return asyncio.run(_setup_code(layout))
        if args.command == "admin":
            return asyncio.run(_admin(layout, args))
        if args.command == "export":
            return asyncio.run(_export(layout, args))
        return _verify(args.file or layout.audit / "audit.jsonl")
    except StoreError as e:
        sys.stderr.write(f"{e}\n")
        return 2


async def _export(layout: Layout, args: argparse.Namespace) -> int:
    from . import clock
    from .replay import export

    end = clock.time()
    start = end - args.days * 86_400
    async with await Database.open(layout.database) as db:
        counts = await export(db, args.output, start, end)
    sys.stdout.write(
        f"wrote {args.output}: "
        + ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))
        + "\n"
    )
    return 0


def _replay(args: argparse.Namespace) -> int:
    from zoneinfo import ZoneInfo

    from .replay import replay
    from .replay.labels import read_labels
    from .replay.run import ReplayError, read

    try:
        labels = None
        if args.labels is not None:
            zone = ZoneInfo(read(args.export).header.get("timezone", "UTC"))
            labels = read_labels(args.labels, zone)
        summary = asyncio.run(
            replay(args.export, args.out, labels=labels, days=args.days, raw_days=args.raw_days)
        )
    except (ReplayError, OSError, ValueError) as e:
        sys.stderr.write(f"{e}\n")
        return 2
    sys.stdout.write(
        f"replayed {len(summary['days'])} days into {args.out}"
        + (
            f"; labels: {summary['scorecard']['found']} found, {summary['scorecard']['missed']}"
            f" missed, {summary['scorecard']['extra']} draws not labeled"
            if "scorecard" in summary
            else ""
        )
        + "\n"
    )
    sys.stdout.write(_by_condition(summary.get("by_condition", {})))
    return 0


def _by_condition(found: dict[str, Any]) -> str:
    """The replay's learners by condition, a line per climate system and tank."""
    lines = []
    for scope, by in found.get("house", {}).items():
        parts = []
        for condition, v in by.items():
            part = f"{condition} {v['hours']} h, off by {v['model']} °C"
            if v["both"]:
                part += (
                    f" (with the household's heat {v['household']} against {v['model_both']},"
                    f" {v['both']} h)"
                )
            parts.append(part)
        lines.append(f"house {scope}: " + "; ".join(parts))
    for scope, by in found.get("tank", {}).items():
        parts = [
            f"{kind} {v['days']} days, the week {v['week']}, by kind of day {v['line']}"
            f" (drawn within it {v['within']})"
            for kind, v in by.items()
        ]
        lines.append(f"tank {scope}, quantile loss: " + "; ".join(parts))
    return "".join(f"{line}\n" for line in lines)


def _logset(model_name: str, output: Path) -> int:
    from .nibe import logset, profile
    from .nibe.maps import load

    try:
        model = load("bus").model(model_name)
    except KeyError as e:
        sys.stderr.write(f"{e.args[0]}\n")
        return 2
    registers = [r for r in profile.LOG_SET if r in model]
    output.write_bytes(logset.render(model, registers, day=date.today()))
    sys.stdout.write(f"wrote {output}: {len(registers)} registers\n")
    return 0


def _import_nibepi(config: Path) -> int:
    """What a NibePi config.json would become: the settings, and every key's fate."""
    from .migrate.nibepi import NotNibePi, read

    try:
        draft = read(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, NotNibePi) as e:
        sys.stderr.write(f"{config}: {e}\n")
        return 2
    out = [f"NibePi line: {draft.line}", "", "Thermaestro would make:"]
    for item in draft.items:
        out.append(f"  {'[ ]' if item.optional else '[x]'} {item.what}")
    if draft.secrets:
        out.append(f"  [x] secrets kept: {', '.join(sorted(draft.secrets))}")
    out += ["", "Notes:", *(f"  - {n}" for n in draft.notes)] if draft.notes else []
    width = max((len(r.key) for r in draft.rows), default=0)
    out += ["", "Every key:"]
    out += [f"  {r.key:<{width}}  {r.outcome:<10}  {r.note}" for r in draft.rows]
    out += ["", "Nothing was changed. Confirm it under Setup → From NibePi."]
    sys.stdout.write("\n".join(out) + "\n")
    return 0


def _pump_arguments(parser: argparse.ArgumentParser) -> None:
    """How to reach a Nibe pump: the probe's and the pump test tool's."""
    parser.add_argument("host", help="the gateway's address, or an S-series pump's")
    parser.add_argument(
        "--protocol", choices=["nibegw", "thermaestro-gw", "modbus-tcp"], default="nibegw"
    )
    parser.add_argument(
        "--key-file", type=Path, help="Thermaestro gateway protocol: a file with its 64-digit key"
    )
    parser.add_argument("--read-port", type=int, default=9999)
    parser.add_argument("--write-port", type=int, default=10000)
    parser.add_argument("--control-port", type=int, default=10090)
    parser.add_argument(
        "--local-port", type=int, default=0, help="where to listen for the gateway; 0 picks one"
    )
    parser.add_argument("--modbus-port", type=int, default=502)
    parser.add_argument(
        "--model",
        help="the model: needed over Modbus TCP (S1255), else if the pump's own name"
        " isn't recognized",
    )


def _rig_arguments(commands: Any) -> None:
    from .nibe.rig import CHECKS

    rig = commands.add_parser(
        "rig",
        help="try a controlled setting on a Nibe pump through Thermaestro's own write path,"
        " and restore it; read-only unless --write",
        epilog="checks: "
        + "; ".join(f"{name}: {check.about}" for name, check in CHECKS.items())
        + "; restore: restore what a stopped run left changed",
    )
    rig.add_argument("check", choices=[*CHECKS, "restore"])
    _pump_arguments(rig)
    rig.add_argument(
        "--write", action="store_true", help="write to the pump; it asks before the first change"
    )
    rig.add_argument(
        "--minutes",
        type=float,
        default=240.0,
        help="the longest a check waits for the pump to do something by itself",
    )
    rig.add_argument(
        "--out",
        type=Path,
        help="where the log goes, and the state directory (rig-state) a stopped run is restored"
        " from; by default rig/ in Thermaestro's state directory (/data/rig in Docker)",
    )
    rig.add_argument("--system", type=int, default=1, help="offset: the climate system")
    rig.add_argument("--mode", choices=["eco", "normal", "lux"], help="mode: the mode to try")
    rig.add_argument(
        "--setting",
        choices=["stop_temp", "max_power"],
        default="stop_temp",
        help="auxiliary: the setting to try",
    )
    rig.add_argument("--pool", type=int, default=1, help="pool: which pool")
    rig.add_argument(
        "--due",
        help="periodic: when the periodic increase is due, by the real clock in the rig's"
        " time zone (HH:MM, or YYYY-MM-DD HH:MM); menu 2.9.1 shows the pump's own clock",
    )


def _pump(args: argparse.Namespace) -> tuple[Any, bytes | None] | None:
    """The pump's connection from the arguments, and the gateway protocol's key; None
    after saying what is wrong."""
    from .nibe.probe import PSK_NAME
    from .store import NibeGateway

    psk = None
    if args.key_file is not None:
        try:
            psk = bytes.fromhex(args.key_file.read_text().strip())
        except (OSError, ValueError) as e:
            sys.stderr.write(f"the key file can't be read as 64 hex digits: {e}\n")
            return None
        if len(psk) != 32:
            sys.stderr.write("the key is 64 hex digits\n")
            return None
    if args.protocol == "thermaestro-gw" and psk is None:
        sys.stderr.write("the Thermaestro gateway protocol needs --key-file\n")
        return None
    if args.protocol == "modbus-tcp":
        from .nibe.maps import load

        models = sorted(load("s-series").models)
        if args.model not in models:
            sys.stderr.write(f"Modbus TCP needs --model, one of {', '.join(models)}\n")
            return None
    gateway = NibeGateway(
        host=args.host,
        protocol=args.protocol,
        read_port=args.read_port,
        write_port=args.write_port,
        control_port=args.control_port,
        local_port=args.local_port,
        modbus_port=args.modbus_port,
        psk=PSK_NAME if psk is not None else None,
        model=args.model,
    )
    return gateway, psk


def _say(text: str) -> None:
    sys.stdout.write(f"{text}\n")
    sys.stdout.flush()


def _rig(args: argparse.Namespace) -> int:
    from .nibe.rig import Options, RigError, run, terminal_ask

    pump = _pump(args)
    if pump is None:
        return 2
    gateway, psk = pump
    if args.write and args.protocol == "nibegw":
        sys.stderr.write(
            "--write needs --protocol thermaestro-gw: plain NibeGW only reads, as it can't say"
            " whether a change reached the pump\n"
        )
        return 2
    # Stored with Thermaestro's own state by default: in a container, the working directory
    # is gone at the next rebuild, and the log with it.
    out = args.out if args.out is not None else Layout.from_environment().state / "rig"
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        sys.stderr.write(f"{out} can't be made ({e.strerror or e}): give --out\n")
        return 2
    options = Options(
        minutes=args.minutes,
        system=args.system,
        mode=args.mode,
        setting=args.setting,
        pool=args.pool,
        due=args.due,
    )

    async def main() -> Any:
        interrupt = asyncio.Event()
        loop = asyncio.get_running_loop()
        # Ctrl-C ends the check, and what it changed is restored (not where the command
        # runs outside the main thread, as in the tests).
        with contextlib.suppress(RuntimeError):
            loop.add_signal_handler(signal.SIGINT, interrupt.set)
        try:
            return await run(
                args.check,
                gateway,
                state=out / "rig-state",
                write=args.write,
                options=options,
                say=_say,
                ask=terminal_ask,
                psk=psk,
                interrupt=interrupt,
            )
        finally:
            loop.remove_signal_handler(signal.SIGINT)

    try:
        report = asyncio.run(main())
    except (RigError, UnsafePath) as e:
        sys.stderr.write(f"{e}\n")
        return 2
    except OSError as e:
        reached = "the pump" if args.protocol == "modbus-tcp" else "the gateway"
        sys.stderr.write(f"{reached} can't be reached: {e.strerror or e}\n")
        return 2
    model = report.pump.get("model") or "pump"
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    path = out / f"rig-{args.check}-{model}-{stamp}.json"
    path.write_text(json.dumps(report.log(), indent=1, ensure_ascii=False) + "\n")
    sys.stdout.write("\n" + report.table())
    _say(f"Wrote {path}.")
    return 1 if report.failed else 0


def _probe(args: argparse.Namespace) -> int:
    from .nibe.probe import ProbeFailed, probe

    pump = _pump(args)
    if pump is None:
        return 2
    gateway, psk = pump
    say = _say

    try:
        result = asyncio.run(probe(gateway, psk=psk, seconds=args.minutes * 60, progress=say))
    except ProbeFailed as e:
        sys.stderr.write(f"{e}\n")
        return 2
    except OSError as e:
        reached = "the pump" if args.protocol == "modbus-tcp" else "the gateway"
        sys.stderr.write(f"{reached} can't be reached: {e.strerror or e}\n")
        return 2
    report = result.report
    pump = report["pump"]
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    args.out.mkdir(parents=True, exist_ok=True)
    report_path = args.out / f"probe-{pump['model']}-{stamp}.json"
    capture_path = args.out / f"probe-{pump['model']}-{stamp}-capture.jsonl"
    report_path.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
    header = {"made": report["made"], **pump, "protocol": report["transport"]["protocol"]}
    capture_path.write_text(result.capture.text(header))
    points = report["points"]
    good = sum(1 for p in points if p["quality"] == "good")
    say("Nothing was written to the pump.")
    say(
        f"{good} of {len(points)} points read with a good value;"
        f" {len(report['missing'])} of Thermaestro's points aren't in this model's map;"
        f" {len(report['settings'])} controlled settings offered,"
        f" {len(report['settings_missing'])} not."
    )
    say(f"Wrote {report_path} and {capture_path}.")
    if args.protocol != "modbus-tcp":
        say("The capture holds everything on the bus, other devices' traffic too.")
    say("Look through both files before sending them.")
    return 0


async def _setup_code(layout: Layout) -> int:
    private_directory(layout.state)
    async with await Database.open(layout.database) as db:
        if await Accounts(db, AuditLog(layout.audit)).has_admin():
            sys.stderr.write("there is already an administrator; see `thermaestro admin`\n")
            return 1
    setup = SetupCode(layout.setup_code)
    code = setup.current() or setup.issue()
    sys.stdout.write(f"{code}\n")
    return 0


async def _admin(layout: Layout, args: argparse.Namespace) -> int:
    private_directory(layout.state)
    async with await Database.open(layout.database) as db:
        accounts = Accounts(db, AuditLog(layout.audit))
        if await accounts.user(args.name) is None and args.admin_command == "reset-password":
            sys.stderr.write(f"no user {args.name!r}\n")
            return 1
        password = await asyncio.to_thread(getpass.getpass, "Password: ")
        if await asyncio.to_thread(getpass.getpass, "The same again: ") != password:
            sys.stderr.write("the two passwords differ\n")
            return 1
        try:
            if args.admin_command == "create":
                groups = args.group or ["Administrators"]
                await accounts.create_user(args.name, password, groups, by="cli")
                sys.stdout.write(f"created {args.name} in {', '.join(groups)}\n")
            else:
                question = f"Also log {args.name} out everywhere? [Y/n] "
                answer = (await asyncio.to_thread(input, question)).strip().lower()
                end = answer in ("", "y", "yes")
                await accounts.set_password(args.name, password, by="cli", end_sessions=end)
                sys.stdout.write(f"set the password for {args.name}\n")
        except AccountError as e:
            sys.stderr.write(f"{e}\n")
            return 1
    return 0


def _status(url: str, token: str) -> int:
    """Print each plugin instance and its values, as the API gives them."""
    if not token:
        sys.stderr.write("set THERMAESTRO_TOKEN to an API token (made on your account page)\n")
        return 2
    if not url.startswith(("http://", "https://")):
        sys.stderr.write("the URL starts with http:// or https://\n")
        return 2
    request = urllib.request.Request(  # noqa: S310 - the scheme is checked above
        url.rstrip("/") + "/api/v1/status", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
            instances: list[dict[str, Any]] = json.load(answer)
    except urllib.error.HTTPError as e:
        sys.stderr.write(f"{url}: {e.code} {e.reason}\n")
        return 1
    except (urllib.error.URLError, OSError) as e:
        sys.stderr.write(f"{url}: {e}\n")
        return 1
    for instance in instances:
        sys.stdout.write(f"{instance['id']} ({instance['plugin']}): {instance['state']}\n")
        for p in instance["points"]:
            value = "-" if p["value"] is None else f"{p['value']}"
            unit = f" {p['unit']}" if p["unit"] and p["value"] is not None else ""
            quality = "" if p["quality"] == "good" else f"  [{p['quality']}"
            quality += f": {p['why']}]" if quality and p["why"] else ("]" if quality else "")
            sys.stdout.write(f"  {p['path']}  {value}{unit}{quality}\n")
    return 0


def _verify(path: Path) -> int:
    problems = verify(path)
    for problem in problems:
        sys.stdout.write(f"{problem}\n")
    sys.stdout.write("intact\n" if not problems else f"{len(problems)} problems\n")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
