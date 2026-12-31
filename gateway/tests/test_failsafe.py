"""The fail-safe timeout: what an offline client changed is restored, and only where nobody else has
changed it since (docs/gateway-protocol.md §15). Each client has its own entries, silence
and reports."""

import json
import tempfile
from pathlib import Path

import pytest
from thermaestro_gateway import nibe
from thermaestro_gateway import protocol as p
from thermaestro_gateway.bus import BusStats, Exchange, Reply
from thermaestro_gateway.control import Control, Settings
from thermaestro_gateway.failsafe import (
    MAX_CLIENTS,
    REPORT_KEPT_US,
    SAVE_EVERY_US,
    StateFileError,
)

A = ("192.0.2.10", 40000)
B = ("192.0.2.10", 40001)
C = ("192.0.2.11", 40000)
THERMAESTRO = bytes([0xA1] * 16)
RIG = bytes([0xB2] * 16)
PSK = bytes(range(32))
NONCE = bytes(range(0x10, 0x20))
BOOT = 0xDEADBEEF
S = 1_000_000
OFFSET = 47011
SET, FOUND = 0xFFFE, 0xFFFC  # Thermaestro's -2, the household's -4
LASTING = p.Option.u16(p.Tag.LEASE_S, 600)
"""For a session that goes on through minutes without a message."""


def make(
    state: Path | None = None,
    *,
    psk: bytes | None = PSK,
    stored: bool = True,
    started_us: int = 0,
) -> Control:
    """A gateway with a state file for the fail-safe timeout (a temporary one unless `state` is
    given), or, `stored` False, without one."""
    from thermaestro_gateway.engine import Engine

    if state is None and stored:
        state = Path(tempfile.mkdtemp()) / "failsafe.json"
    engine = Engine(keys={(nibe.MODBUS40, nibe.READ_TOKEN), (nibe.MODBUS40, nibe.WRITE_TOKEN)})
    settings = Settings(
        psk=psk,
        boot_id=BOOT,
        plain_ports=(9999, 0),
        failsafe_state=state,
        started_us=started_us,
    )
    return Control(engine, BusStats(), settings)


class Client:
    """An authenticated session, with its signing state."""

    def __init__(
        self,
        control: Control,
        addr: tuple[str, int],
        now_us: int,
        *options: p.Option,
        client: bytes | None = THERMAESTRO,
    ):
        self.control, self.addr = control, addr
        if client is not None:
            options = (*options, p.Option(p.Tag.CLIENT_ID, client))
        hello = p.Hello(id=1, options=(p.Option(p.Tag.CLIENT_NONCE | p.CRITICAL, NONCE), *options))
        out = control.handle(p.encode(hello, key=PSK, seq=1), addr, now_us)
        welcome = p.decode(out[0][1]).message
        assert isinstance(welcome, p.Welcome)
        self.welcome = welcome
        gateway_nonce = p.find(welcome.options, p.Tag.GATEWAY_NONCE)
        assert gateway_nonce is not None
        self.key = p.session_key(PSK, NONCE, gateway_nonce.value, BOOT)
        self.seq = 1
        self.after_welcome = [p.decode(d).message for _, d in out[1:]]

    def send(self, msg: p.Message, now_us: int) -> list[p.Message]:
        self.seq += 1
        out = self.control.handle(p.encode(msg, key=self.key, seq=self.seq), self.addr, now_us)
        return [p.decode(d).message for to, d in out if to == self.addr]

    def changes(self, msg: p.Arm, now_us: int) -> list[p.Message]:
        """An entry is armed, and then its value written, and answered."""
        out = self.send(msg, now_us)
        if isinstance(out[0], p.Armed) and out[0].result == p.ArmResult.ARMED:
            frame = nibe.write_request(msg.register, msg.expected)
            self.send(
                p.Request(address=nibe.MODBUS40, token=nibe.WRITE_TOKEN, frame=frame, id=9000),
                now_us,
            )
            Pump(self.control, {}).cycle(now_us, (nibe.WRITE_TOKEN,))
        return out


def asking(seconds: int = 900, entries: int = 16) -> p.Option:
    return p.Option.pack(p.Tag.FAILSAFE, seconds, entries, 0, 0)


def arm(entry: int = 0, register: int = OFFSET, expected: int = SET, put: int = FOUND) -> p.Arm:
    return p.Arm(
        id=10 + entry,
        entry=entry,
        width=2,
        register=register,
        expected=expected,
        frame=nibe.write_request(register, put),
    )


def telegram(command: int, payload: bytes) -> bytes:
    body = nibe.MODBUS40.to_bytes(2, "big") + bytes((command, len(payload))) + payload
    return bytes((nibe.START_TELEGRAM,)) + body + bytes((nibe.checksum(body),))


class Pump:
    """The pump's side of the bus: tokens, and the answers to what it took."""

    def __init__(self, control: Control, registers: dict[int, int]) -> None:
        self.control = control
        self.registers = registers
        self.writes: list[tuple[int, int]] = []
        self.sent: list[tuple[tuple[str, int], bytes]] = []
        """What the gateway sent the clients meanwhile."""
        self.refuses = False
        """It says no to a write, and doesn't do it."""
        self.silent = False
        """It takes a request, and doesn't answer it."""

    def cycle(
        self, now_us: int, tokens: tuple[int, ...] = (nibe.READ_TOKEN, nibe.WRITE_TOKEN)
    ) -> None:
        engine = self.control.engine
        for token in tokens:
            reply = engine.reply_for(nibe.MODBUS40, token, now_us)
            token_telegram = telegram(token, b"")
            self.sent += self.control.on_exchange(
                Exchange(
                    data=token_telegram + (reply.frame if reply else b"") + b"\x06",
                    kind=p.FrameKind.TO_GATEWAY,
                    telegram=nibe.parse_telegram(token_telegram),
                    reply=reply,
                    trailer=nibe.ACK,
                    t_complete_us=now_us,
                    t_reply_us=now_us if reply else None,
                )
            )
            if reply is None or self.silent:
                continue
            register = int.from_bytes(reply.frame[3:5], "little")
            if token == nibe.READ_TOKEN:
                value = self.registers.get(register, 0)
                answer = telegram(
                    nibe.READ_ANSWER, register.to_bytes(2, "little") + value.to_bytes(4, "little")
                )
            else:
                value = int.from_bytes(reply.frame[5:9], "little") & 0xFFFF
                if not self.refuses:
                    self.registers[register] = value
                    self.writes.append((register, value))
                answer = telegram(nibe.WRITE_ANSWER, b"\x00" if self.refuses else b"\x01")
            self._said(answer, now_us + 1000)

    def says(self, command: int, payload: bytes, now_us: int) -> None:
        self._said(telegram(command, payload), now_us)

    def _said(self, answer: bytes, now_us: int) -> None:
        self.sent += self.control.on_exchange(
            Exchange(
                data=answer + b"\x06",
                kind=p.FrameKind.TO_GATEWAY,
                telegram=nibe.parse_telegram(answer),
                reply=None,
                trailer=nibe.ACK,
                t_complete_us=now_us,
            )
        )

    def answer(self, read: Reply, taken_us: int, answered_us: int) -> None:
        """The pump takes this read, and answers it only later."""
        register = int.from_bytes(read.frame[3:5], "little")
        token = telegram(nibe.READ_TOKEN, b"")
        value = self.registers.get(register, 0).to_bytes(4, "little")
        said = telegram(nibe.READ_ANSWER, register.to_bytes(2, "little") + value)
        for data, telegram_, reply, at in (
            (token + read.frame, token, read, taken_us),
            (said, said, None, answered_us),
        ):
            self.sent += self.control.on_exchange(
                Exchange(
                    data=data + b"\x06",
                    kind=p.FrameKind.TO_GATEWAY,
                    telegram=nibe.parse_telegram(telegram_),
                    reply=reply,
                    trailer=nibe.ACK,
                    t_complete_us=at,
                    t_reply_us=at if reply else None,
                )
            )

    def run(self, start_us: int, until_us: int, step_us: int = S) -> None:
        t = start_us
        while t <= until_us:
            self.control.tick(t)
            self.cycle(t)
            t += step_us


def test_granted_only_with_a_key_and_when_asked() -> None:
    control = make()
    granted = Client(control, A, 0, asking(60, 40))
    option = p.find(granted.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack() == (300, 16, 0, 0)  # at least five minutes, at most 16 entries
    features = p.find(granted.welcome.options, p.Tag.FEATURES)
    assert features is not None
    assert p.Feature.FAILSAFE in p.Feature(features.as_int())
    plain = Client(control, B, 0)
    assert p.find(plain.welcome.options, p.Tag.FAILSAFE) is None
    (refused,) = plain.changes(arm(), 1)
    assert isinstance(refused, p.Armed)
    assert (refused.result, refused.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.NOT_GRANTED)
    keyless = make(psk=None)
    out = keyless.handle(p.encode(p.Hello(id=1, options=(asking(),))), A, 0)
    welcome = p.decode(out[0][1]).message
    assert p.find(welcome.options, p.Tag.FAILSAFE) is None
    assert keyless.failsafe is None


def test_what_arm_refuses() -> None:
    client = Client(make(), A, 0, asking(entries=4))
    cases = [
        (arm(entry=4), p.ArmRefusal.NO_SUCH_ENTRY),
        (
            p.Arm(entry=0, width=3, register=OFFSET, expected=SET, frame=arm().frame),
            p.ArmRefusal.BAD_WIDTH,
        ),
        (
            p.Arm(entry=0, width=2, register=OFFSET, expected=SET, frame=nibe.read_request(OFFSET)),
            p.ArmRefusal.INVALID_FRAME,
        ),
        (
            p.Arm(entry=0, width=2, register=47012, expected=SET, frame=arm().frame),
            p.ArmRefusal.REGISTER_MISMATCH,
        ),
    ]
    for msg, why in cases:
        (answer,) = client.send(msg, 1)
        assert isinstance(answer, p.Armed)
        assert (answer.result, answer.detail) == (p.ArmResult.REFUSED, why)
    (armed,) = client.changes(arm(), 2)
    assert isinstance(armed, p.Armed)
    assert armed.result == p.ArmResult.ARMED


def test_an_offline_client_has_its_change_restored_and_hears_of_it() -> None:
    control = make()
    client = Client(control, A, 0, asking())
    client.changes(arm(), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    pump.run(2 * S, 899 * S, step_us=60 * S)
    assert pump.writes == []  # still within its silence
    pump.run(902 * S, 910 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    back = Client(control, A, 1000 * S, asking())
    option = p.find(back.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack() == (900, 16, 0, 1)
    (triggered,) = back.after_welcome
    assert isinstance(triggered, p.Triggered)
    assert (triggered.entry, triggered.outcome, triggered.register) == (
        0,
        p.TriggeredOutcome.RESTORED,
        OFFSET,
    )
    assert triggered.triggered_us > 900 * S
    (cleared,) = back.send(p.AckTriggered(id=7, entry=0), 1001 * S)
    assert isinstance(cleared, p.Armed)
    assert cleared.result == p.ArmResult.DISARMED
    again = Client(control, A, 1002 * S, asking())
    assert again.after_welcome == []
    pump.run(1003 * S, 3000 * S, step_us=60 * S)
    assert pump.writes == [(OFFSET, FOUND)]  # once only


def test_a_change_made_by_someone_else_is_never_written_over() -> None:
    control = make()
    client = Client(control, A, 0, asking())
    client.changes(arm(), 1 * S)
    pump = Pump(control, {OFFSET: 0x0001})  # set to +1 at the pump while Thermaestro was away
    pump.run(901 * S, 910 * S)
    assert pump.writes == []
    assert pump.registers[OFFSET] == 0x0001
    (triggered,) = Client(control, A, 1000 * S, asking()).after_welcome
    assert isinstance(triggered, p.Triggered)
    assert (triggered.outcome, triggered.read) == (p.TriggeredOutcome.SKIPPED, 0x0001)


def test_any_message_from_the_client_keeps_it_from_triggering_and_disarm_ends_it() -> None:
    control = make()
    client = Client(control, A, 0, asking(), LASTING)
    client.changes(arm(), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    for t in range(500, 3000, 500):
        client.send(p.Keepalive(), t * S)
        pump.run(t * S, t * S + 10 * S)
    assert pump.writes == []
    client.send(p.Disarm(entry=0), 3000 * S)
    pump.run(3001 * S, 6000 * S, step_us=60 * S)
    assert pump.writes == []


def test_a_client_back_meanwhile_stops_the_triggering_after_the_entry_under_way() -> None:
    control = make()
    client = Client(control, A, 0, asking())
    client.changes(arm(0), 1 * S)
    client.changes(arm(1, register=47376, expected=0xFF6A, put=0x0096), 1 * S)
    pump = Pump(control, {OFFSET: SET, 47376: 0xFF6A})
    control.tick(901 * S)  # entry 0's read is queued
    back = Client(control, A, 901 * S + 1, asking())
    assert back.welcome is not None
    pump.run(902 * S, 920 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    assert set(control.failsafe.clients[THERMAESTRO].armed) == {1}  # type: ignore[union-attr]


def test_an_entry_keeps_its_number_until_its_outcome_is_acknowledged() -> None:
    """Being triggered, or triggered and not acknowledged, an entry is neither armed anew nor
    disarmed: a report for it is always for what the client armed last."""
    control = make()
    Client(control, A, 0, asking(300)).changes(arm(0), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    control.tick(302 * S)  # offline: its read is queued
    back = Client(control, A, 302 * S + 1, asking(300))
    for msg in (arm(0, expected=0x0003), p.Disarm(id=20, entry=0)):
        (answer,) = back.send(msg, 303 * S)
        assert isinstance(answer, p.Armed)
        assert (answer.result, answer.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.TRIGGERED)
    pump.run(304 * S, 310 * S)
    assert pump.writes == [(OFFSET, FOUND)]  # the triggering under way, as it was armed
    (answer,) = back.changes(arm(0, expected=0x0003), 311 * S)
    assert isinstance(answer, p.Armed)
    assert (answer.result, answer.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.TRIGGERED)
    (cleared,) = back.send(p.AckTriggered(id=21, entry=0), 312 * S)
    assert isinstance(cleared, p.Armed)
    assert cleared.result == p.ArmResult.DISARMED
    (armed,) = back.changes(arm(0, expected=0x0003), 313 * S)
    assert isinstance(armed, p.Armed)
    assert armed.result == p.ArmResult.ARMED


def test_an_entry_that_fires_once_a_client_is_back_is_reported_at_once() -> None:
    """The entry under way as a session starts isn't in its WELCOME: it is reported as it
    finishes, not only at the next one."""
    control = make()
    Client(control, A, 0, asking(300)).changes(arm(0), 1 * S)
    pump = Pump(control, {OFFSET: 0x0001})  # set at the pump meanwhile
    control.tick(302 * S)  # its read is queued
    back = Client(control, A, 302 * S + 1, asking(300))
    assert back.after_welcome == []
    pump.cycle(303 * S)
    reports = [p.decode(d).message for to, d in pump.sent if to == A]
    assert [(r.entry, r.outcome, r.read) for r in reports if isinstance(r, p.Triggered)] == [
        (0, p.TriggeredOutcome.SKIPPED, 0x0001)
    ]


def saved(state: Path) -> dict[str, dict[str, object]]:
    """The state file's clients, by id."""
    return {c["id"]: c for c in json.loads(state.read_text())["clients"]}


def test_kept_through_a_restart_of_the_gateway(tmp_path: Path) -> None:
    state = tmp_path / "failsafe.json"
    control = make(state)
    (armed,) = Client(control, A, 0, asking()).changes(arm(), 1 * S)
    assert isinstance(armed, p.Armed)
    assert armed.result == p.ArmResult.ARMED
    # Saved before it was confirmed: the gateway may reboot right after, the client gone.
    assert saved(state)[THERMAESTRO.hex()]["armed"][0]["register"] == OFFSET  # type: ignore[index]
    restarted = make(state)  # the silence counts from the restart
    pump = Pump(restarted, {OFFSET: SET})
    pump.run(0, 899 * S, step_us=60 * S)
    assert pump.writes == []
    pump.run(901 * S, 910 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    # Triggered and kept at once: a second restart reports it, and doesn't trigger it again.
    again = make(state)
    pump = Pump(again, {OFFSET: SET})
    pump.run(901 * S, 910 * S)
    assert pump.writes == []
    (triggered,) = Client(again, A, 1000 * S, asking()).after_welcome
    assert isinstance(triggered, p.Triggered)
    assert (triggered.outcome, triggered.triggered_us) == (p.TriggeredOutcome.RESTORED, 0)


def test_stopping_mid_triggering_keeps_the_entry_armed(tmp_path: Path) -> None:
    state = tmp_path / "failsafe.json"
    control = make(state)
    Client(control, A, 0, asking()).changes(arm(), 1 * S)
    control.tick(901 * S)  # its read is queued
    control.shutdown(902 * S)
    stored = saved(state)[THERMAESTRO.hex()]["armed"]
    assert [e["number"] for e in stored] == [0]  # type: ignore[attr-defined]


def triggering_saved(tmp_path: Path, *, past_read: bool) -> tuple[Path, Pump]:
    """Armed (and saved) at 299 s and offline for 300 s, so triggered at 599 s; the gateway gone
    without a word while its read (or, with `past_read`, its write) is still out."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    state = tmp_path / "failsafe.json"
    control = make(state)
    Client(control, A, 0, asking(300), LASTING).changes(arm(), 299 * S)
    pump = Pump(control, {OFFSET: SET})
    control.tick(599 * S)  # the read is queued
    if past_read:
        pump.cycle(599 * S + 500_000, tokens=(nibe.READ_TOKEN,))  # answered: the write is queued
    control.tick(SAVE_EVERY_US)
    return state, pump


def test_a_restart_during_a_triggering_triggers_it_again(tmp_path: Path) -> None:
    for past_read in (False, True):
        state, before = triggering_saved(tmp_path / str(past_read), past_read=past_read)
        assert before.writes == []
        restarted = make(state)
        pump = Pump(restarted, {OFFSET: SET})  # still as the client left it
        pump.run(0, 310 * S)
        assert pump.writes == [(OFFSET, FOUND)], past_read
        (triggered,) = Client(restarted, A, 1000 * S, asking()).after_welcome
        assert isinstance(triggered, p.Triggered)
        assert triggered.outcome == p.TriggeredOutcome.RESTORED


def test_after_a_restart_a_register_already_back_or_changed_isnt_written(tmp_path: Path) -> None:
    for value, outcome in (
        (FOUND, p.TriggeredOutcome.RESTORED),
        (0x0001, p.TriggeredOutcome.SKIPPED),
    ):
        state, _ = triggering_saved(tmp_path / str(value), past_read=True)
        restarted = make(state)
        # The write before the restart went through, or someone set the register meanwhile.
        pump = Pump(restarted, {OFFSET: value})
        pump.run(0, 310 * S)
        assert pump.writes == []
        assert pump.registers[OFFSET] == value
        (triggered,) = Client(restarted, A, 1000 * S, asking()).after_welcome
        assert isinstance(triggered, p.Triggered)
        assert (triggered.outcome, triggered.read) == (outcome, value)


# --- each client its own ---------------------------------------------------------------------


def test_not_offered_without_a_state_file() -> None:
    """A restart would forget what a client was told is armed: no fail-safe timeout rather than one
    that may lose its entries."""
    control = make(stored=False)
    assert control.failsafe is None
    client = Client(control, A, 0, asking())
    assert p.find(client.welcome.options, p.Tag.FAILSAFE) is None
    features = p.find(client.welcome.options, p.Tag.FEATURES)
    assert features is not None
    assert p.Feature.FAILSAFE not in p.Feature(features.as_int())
    assert p.Feature.AUTH in p.Feature(features.as_int())
    (refused,) = client.changes(arm(), 1 * S)
    assert isinstance(refused, p.Armed)
    assert (refused.result, refused.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.NOT_GRANTED)


def test_granted_only_to_a_client_that_says_who_it_is() -> None:
    control = make()
    anonymous = Client(control, A, 0, asking(), client=None)
    assert p.find(anonymous.welcome.options, p.Tag.FAILSAFE) is None
    (refused,) = anonymous.changes(arm(), 1 * S)
    assert isinstance(refused, p.Armed)
    assert (refused.result, refused.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.NOT_GRANTED)


def test_two_clients_entries_of_one_number_are_each_their_own() -> None:
    control = make()
    thermaestro = Client(control, A, 0, asking())
    rig = Client(control, B, 0, asking(), client=RIG)
    thermaestro.changes(arm(0), 1 * S)
    rig.changes(arm(0, register=47376, expected=0xFF6A, put=0x0096), 2 * S)
    rig.send(p.Disarm(id=30, entry=0), 3 * S)  # the test tool restores its own
    pump = Pump(control, {OFFSET: SET, 47376: 0xFF6A})
    pump.run(904 * S, 910 * S)
    assert pump.writes == [(OFFSET, FOUND)]  # Thermaestro's entry 0: not replaced, not dropped


def test_another_client_talking_doesnt_keep_an_offline_ones_entries_from_triggering() -> None:
    control = make()
    Client(control, A, 0, asking()).changes(arm(0), 1 * S)
    rig = Client(control, B, 0, asking(), client=RIG)
    rig.changes(arm(0, register=47376, expected=0xFF6A, put=0x0096), 1 * S)
    pump = Pump(control, {OFFSET: SET, 47376: 0xFF6A})
    for t in range(60, 1200, 60):
        rig.send(p.Keepalive(), t * S)
        pump.run(t * S, t * S + 10 * S)
    assert pump.writes == [(OFFSET, FOUND)]  # Thermaestro's, after its own silence; not the rig's


def test_a_client_back_from_another_address_is_the_same_client() -> None:
    """A restart of Thermaestro binds another port: its entries are still its own."""
    control = make()
    Client(control, A, 0, asking()).changes(arm(0), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    back = Client(control, C, 600 * S, asking())
    option = p.find(back.welcome.options, p.Tag.FAILSAFE)
    assert option is not None
    assert option.unpack() == (900, 16, 1, 0)  # its entry, held for it
    pump.run(901 * S, 1400 * S, step_us=60 * S)
    assert pump.writes == []  # its silence started again at 600 s
    back = Client(control, C, 1401 * S, asking())  # its lease ended meanwhile
    (disarmed,) = back.send(p.Disarm(id=31, entry=0), 1401 * S)
    assert isinstance(disarmed, p.Armed)
    assert disarmed.result == p.ArmResult.DISARMED
    pump.run(1402 * S, 4000 * S, step_us=60 * S)
    assert pump.writes == []


def test_a_report_goes_to_its_own_client_only() -> None:
    control = make()
    Client(control, A, 0, asking(300)).changes(arm(0), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    rig = Client(control, B, 0, asking(), client=RIG)
    for t in range(60, 400, 60):
        rig.send(p.Keepalive(), t * S)
        pump.run(t * S, t * S + 10 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    assert not [
        d for to, d in pump.sent if to == B and isinstance(p.decode(d).message, p.Triggered)
    ]
    rig.send(p.AckTriggered(id=32, entry=0), 401 * S)  # the rig's entry 0 has no report: no effect
    back = Client(control, A, 402 * S, asking(300))
    (triggered,) = back.after_welcome
    assert isinstance(triggered, p.Triggered)
    assert (triggered.entry, triggered.outcome) == (0, p.TriggeredOutcome.RESTORED)
    welcome = Client(control, B, 403 * S, asking(), client=RIG)
    assert welcome.after_welcome == []


ENTRY = {
    "number": 3,
    "width": 2,
    "register": OFFSET,
    "expected": SET,
    "frame": nibe.write_request(OFFSET, FOUND).hex(),
    "wrote": True,
    "release": False,
    "activated": "no",
    "recent": False,
}
REPORT = {"entry": 1, "outcome": int(p.TriggeredOutcome.RESTORED), "register": OFFSET, "read": SET}


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (  # a report stored under the name before the rename: it would load as none
            {
                "clients": [
                    {"id": THERMAESTRO.hex(), "failsafe_s": 300, "armed": [], "fired": [REPORT]}
                ]
            },
            "a client has armed, failsafe_s, fired, id, not armed, failsafe_s, id, triggered",
        ),
        (  # revision 4's single set of entries, which knew no clients
            {"failsafe_s": 300, "armed": [ENTRY], "triggered": []},
            "the file has armed, failsafe_s, triggered, not clients",
        ),
        (
            {
                "clients": [
                    {
                        "id": THERMAESTRO.hex(),
                        "failsafe_s": 300,
                        "armed": [{**ENTRY, "kept": True}],
                        "triggered": [],
                    }
                ]
            },
            "an armed entry has",
        ),
    ],
)
def test_a_state_file_in_another_form_is_refused(
    tmp_path: Path, body: dict[str, object], said: str
) -> None:
    """Refused, not loaded as holding nothing: what it holds may still be to restore or to
    report. The gateway doesn't start until it is converted or removed."""
    state = tmp_path / "failsafe.json"
    state.write_text(json.dumps(body))
    with pytest.raises(StateFileError, match=said):
        make(state)


def held(**changes: object) -> dict[str, object]:
    """A client holding an armed entry and a report, with these fields changed."""
    return {
        "id": THERMAESTRO.hex(),
        "failsafe_s": 300,
        "armed": [ENTRY],
        "triggered": [REPORT],
        **changes,
    }


@pytest.mark.parametrize(
    ("second", "said"),
    [
        (held(id=RIG.hex(), armed=None), "a client's armed isn't a list: None"),
        (held(id=RIG.hex(), triggered={}), r"a client's triggered isn't a list: \{\}"),
        (held(id=RIG.hex(), failsafe_s=True), "a client's failsafe_s isn't a whole number: True"),
        (held(id=RIG.hex(), failsafe_s="300"), "a client's failsafe_s isn't a whole number"),
        (held(id="not hex"), "a client's id isn't bytes as hex"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "frame": 7}]), "an armed entry's frame isn't"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "width": 2.5}]), "an armed entry's width isn't"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "recent": 1}]), "an armed entry's recent isn't"),
        (held(id=RIG.hex(), armed=[ENTRY, ENTRY]), "entry 3 is armed twice"),
        (held(id=RIG.hex(), triggered=[{**REPORT, "outcome": 99}]), "outcome isn't one: 99"),
        (held(id=RIG.hex(), triggered=[REPORT, REPORT]), "entry 1 is reported twice"),
        (held(), f"client {THERMAESTRO.hex()} is in it twice"),
        # In the right form, but out of what the gateway could have stored, or can send.
        (held(id=bytes(15).hex()), "client 0{30} isn't 16 bytes"),
        (held(id=RIG.hex(), failsafe_s=299), "a client's failsafe_s isn't from 300 to 7200: 299"),
        (held(id=RIG.hex(), failsafe_s=7201), "failsafe_s isn't from 300 to 7200: 7201"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "number": 16}]), "number isn't from 0 to 15: 16"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "number": -1}]), "number isn't from 0 to 15: -1"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "width": 3}]), "would be refused: BAD_WIDTH"),
        (held(id=RIG.hex(), armed=[{**ENTRY, "width": 8}]), "width isn't from 1 to 4: 8"),
        (
            held(id=RIG.hex(), armed=[{**ENTRY, "register": 0x10000}]),
            "register isn't from 0 to 65535: 65536",
        ),
        (
            held(id=RIG.hex(), armed=[{**ENTRY, "expected": 1 << 32}]),
            "expected isn't from 0 to 4294967295: 4294967296",
        ),
        (
            held(id=RIG.hex(), armed=[{**ENTRY, "frame": nibe.read_request(OFFSET).hex()}]),
            "would be refused: INVALID_FRAME",
        ),
        (
            held(id=RIG.hex(), armed=[{**ENTRY, "frame": nibe.write_request(40, FOUND).hex()}]),
            "would be refused: REGISTER_MISMATCH",
        ),
        (
            held(id=RIG.hex(), triggered=[{**REPORT, "entry": 256}]),
            "a report's entry isn't from 0 to 15: 256",
        ),
        (
            held(id=RIG.hex(), triggered=[{**REPORT, "register": -1}]),
            "a report's register isn't from 0 to 65535: -1",
        ),
        (
            held(id=RIG.hex(), triggered=[{**REPORT, "read": 1 << 32}]),
            "a report's read isn't from 0 to 4294967295",
        ),
    ],
)
def test_a_bad_field_refuses_the_whole_state_file(
    tmp_path: Path, second: dict[str, object], said: str
) -> None:
    """A valid client first, holding an armed entry and a report, then one with a bad field:
    refused as a whole, so nothing is dropped in silence, the valid client's included."""
    state = tmp_path / "failsafe.json"
    state.write_text(json.dumps({"clients": [held(), second]}))
    with pytest.raises(StateFileError, match=said):
        make(state)


def test_a_state_file_in_this_form_is_loaded(tmp_path: Path) -> None:
    state = tmp_path / "failsafe.json"
    client = {"id": THERMAESTRO.hex(), "failsafe_s": 300, "armed": [ENTRY], "triggered": [REPORT]}
    state.write_text(json.dumps({"clients": [client]}))
    failsafe = make(state).failsafe
    assert failsafe is not None
    known = failsafe.clients[THERMAESTRO]
    assert (list(known.armed), list(known.triggered)) == ([3], [1])


def test_a_state_file_past_the_clients_held_for_is_kept_whole(tmp_path: Path) -> None:
    """Each holds what is still to be restored or reported; the limit is on taking on another."""
    state = tmp_path / "failsafe.json"
    ids = [bytes([n] * 16) for n in range(MAX_CLIENTS + 1)]
    state.write_text(json.dumps({"clients": [held(id=i.hex()) for i in ids]}))
    control = make(state)
    assert control.failsafe is not None
    assert sorted(control.failsafe.clients) == ids
    for n, who in enumerate(ids):
        back = Client(control, ("192.0.2.10", 40000 + n), S, asking(), client=who)
        (report,) = back.after_welcome
        assert isinstance(report, p.Triggered)
        (armed,) = back.changes(arm(5), S + 1)  # it has its place already
        assert isinstance(armed, p.Armed)
        assert armed.result == p.ArmResult.ARMED
        back.send(p.Bye(), S + 2)
    late = Client(control, C, 2 * S, asking(), client=bytes([0xEE] * 16))
    assert p.find(late.welcome.options, p.Tag.FAILSAFE) is None


def test_a_state_file_at_the_edges_is_loaded_and_its_reports_sent(tmp_path: Path) -> None:
    """Each value at the end of its range loads, and a report holding them reaches the
    client in its WELCOME: what the gateway can store, it can send."""
    top, most = 0xFFFF, 0xFFFF_FFFF
    highest = {
        "id": THERMAESTRO.hex(),
        "failsafe_s": 7200,
        "armed": [
            {
                "number": 15,
                "width": 4,
                "register": top,
                "expected": most,
                "frame": nibe.write_request(top, 0).hex(),
                "wrote": False,
                "release": True,
                "activated": "accepted",
                "recent": True,
            }
        ],
        "triggered": [{**REPORT, "entry": 0, "register": 0, "read": 0}],
    }
    lowest = held(
        id=RIG.hex(),
        armed=[{**ENTRY, "number": 0}],
        triggered=[{**REPORT, "entry": 15, "register": top, "read": most}],
    )
    state = tmp_path / "failsafe.json"
    state.write_text(json.dumps({"clients": [highest, lowest]}))
    control = make(state)
    for who, addr, entry, register, read in ((THERMAESTRO, A, 0, 0, 0), (RIG, B, 15, top, most)):
        (report,) = Client(control, addr, S, asking(), client=who).after_welcome
        assert isinstance(report, p.Triggered)
        assert (report.entry, report.register, report.read) == (entry, register, read)


def test_a_state_file_that_cant_be_parsed_is_logged_and_left(tmp_path: Path) -> None:
    """Not another form, but nothing readable at all: the gateway starts holding nothing, as
    before, and says so."""
    state = tmp_path / "failsafe.json"
    state.write_text("{not json")
    failsafe = make(state).failsafe
    assert failsafe is not None
    assert failsafe.clients == {}


def test_no_failsafe_for_a_client_past_those_held_for() -> None:
    control = make()
    for n in range(MAX_CLIENTS):
        held = Client(control, A, n * S, asking(), client=bytes([n] * 16))
        held.changes(arm(0), n * S + 1)
        held.send(p.Bye(), n * S + 2)
    late = Client(control, A, 10 * S, asking(), client=bytes([0xEE] * 16))
    assert p.find(late.welcome.options, p.Tag.FAILSAFE) is None
    again = Client(control, B, 11 * S, asking(), client=bytes([0] * 16))
    assert p.find(again.welcome.options, p.Tag.FAILSAFE) is not None  # one it holds for


def test_an_arm_past_the_clients_held_for_is_refused() -> None:
    """Granted while there was room, and another took it meanwhile."""
    control = make()
    for n in range(MAX_CLIENTS - 1):
        held = Client(control, A, n * S, asking(), client=bytes([n] * 16))
        held.changes(arm(0), n * S + 1)
        held.send(p.Bye(), n * S + 2)
    first = Client(control, A, 10 * S, asking(), client=bytes([0xE0] * 16))
    second = Client(control, B, 10 * S, asking(), client=bytes([0xE1] * 16))
    (armed,) = first.changes(arm(0), 11 * S)
    assert isinstance(armed, p.Armed)
    assert armed.result == p.ArmResult.ARMED
    (refused,) = second.changes(arm(0), 12 * S)
    assert isinstance(refused, p.Armed)
    assert (refused.result, refused.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.NO_ROOM)


def test_a_client_whose_entry_is_being_triggered_keeps_its_place(tmp_path: Path) -> None:
    """Its last entry is neither armed nor reported while it is triggered, but is saved as
    armed: another client taking its place would make one more than the gateway holds for."""
    state = tmp_path / "failsafe.json"
    control = make(state)
    offline, other = bytes([0xD0] * 16), bytes([0xE1] * 16)
    Client(control, ("192.0.2.20", 1), 0, asking(), client=other)  # granted while there's room
    leaving = Client(control, ("192.0.2.20", 2), 0, asking(300), client=offline)
    for n in range(MAX_CLIENTS - 1):
        held = Client(control, ("192.0.2.10", n), 0, asking(), client=bytes([n] * 16))
        held.changes(arm(0), S)
        held.send(p.Bye(), S + 1)
    (armed,) = leaving.changes(arm(0), 1 * S)
    assert isinstance(armed, p.Armed)
    assert armed.result == p.ArmResult.ARMED
    control.tick(302 * S)  # its read is out
    assert control.failsafe is not None
    assert not control.failsafe.clients[offline].armed  # being triggered, not armed
    waiting = Client(control, ("192.0.2.20", 1), 303 * S, asking(), client=other)
    assert p.find(waiting.welcome.options, p.Tag.FAILSAFE) is not None  # known, so granted again
    (refused,) = waiting.changes(arm(0), 303 * S + 1)
    assert isinstance(refused, p.Armed)
    assert (refused.result, refused.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.NO_ROOM)
    late = Client(control, C, 303 * S, asking(), client=bytes([0xEE] * 16))
    assert p.find(late.welcome.options, p.Tag.FAILSAFE) is None
    control.shutdown(304 * S)
    assert len(saved(state)) == MAX_CLIENTS
    assert len(make(state).failsafe.clients) == MAX_CLIENTS  # type: ignore[union-attr]


def test_an_arm_that_cant_be_saved_is_refused(tmp_path: Path) -> None:
    control = make(tmp_path / "gone" / "failsafe.json")  # a directory that isn't there
    client = Client(control, A, 0, asking())
    (refused,) = client.changes(arm(0), 1 * S)
    assert isinstance(refused, p.Armed)
    assert (refused.result, refused.detail) == (p.ArmResult.REFUSED, p.ArmRefusal.NOT_STORED)
    pump = Pump(control, {OFFSET: SET})
    pump.run(901 * S, 910 * S)
    assert pump.writes == []  # not armed: the client doesn't make the change


def test_a_report_nobody_acknowledges_is_dropped_in_time() -> None:
    control = make()
    Client(control, A, 0, asking(300), client=RIG).changes(arm(0), 1 * S)
    pump = Pump(control, {OFFSET: SET})
    pump.run(302 * S, 310 * S)
    assert pump.writes == [(OFFSET, FOUND)]
    failsafe = control.failsafe
    assert failsafe is not None
    stored_us = failsafe.clients[RIG].triggered[0].stored_us
    control.tick(stored_us + REPORT_KEPT_US - S)
    assert RIG in failsafe.clients
    control.tick(stored_us + REPORT_KEPT_US)
    assert RIG not in failsafe.clients  # nothing left for it: forgotten
    back = Client(control, A, stored_us + REPORT_KEPT_US + S, asking(300), client=RIG)
    assert back.after_welcome == []
