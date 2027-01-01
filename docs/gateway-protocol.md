# The Thermaestro gateway protocol (`thermaestro-gw`), version 0

`thermaestro-gw` is the protocol's id. `thermaestro-gateway` is a program that implements it: the Python gateway in this repository (§14).

**Status: draft.** The major version is 0 until the protocol is stable; version 1 will be the first stable one, and an incompatible change on purpose. Features are added as options (§5), so most growth needs no version change.

## 1. What it is for

A gateway sits on a Nibe heat pump's accessory bus (RS485, 9600 baud) and answers there as the MODBUS40 accessory. Clients talk to it over UDP. The established way to do that is the NibeGW protocol (openHAB's NibeGW, esphome-nibe): a client sends a request frame to a UDP port, the gateway queues it and hands it to the pump at the next matching token, and every completed bus exchange is forwarded to the clients.

Plain NibeGW says nothing about a request after it is sent:

- whether it was queued, dropped from a full queue, sent, or ACKed by the pump;
- which of the pump's `0x6A` read answers or `0x6C` write results answers which request;
- when any of it happened;
- how healthy the bus and the gateway are.

This protocol adds, on its own UDP port alongside the plain NibeGW ports, which stay exactly as they are:

1. **request ids and fate reports**, and answers tagged with the request's id;
2. **gateway timestamps** on every event;
3. **validation before the bus**, with capped queues whose refusals are reported;
4. **subscriptions and health**, for several clients at once;
5. **a version handshake**, so a client can tell a gateway that speaks it from a plain NibeGW gateway and fall back;
6. **a bus path that never waits on the network**: everything the gateway sends is non-blocking, and what it can't send is counted;
7. **health counters that expose stalls**, not just averages: the longest gap between passes of the gateway's loop, and the pump's NAKs of the gateway's replies;
8. **optional authentication** with a pre-shared key (§11);
9. **a fail-safe timeout**, with a key: what a client changed is restored to its original value if the client stops responding, and only where nobody else is known to have changed it since (§15).

The gateway doesn't parse payloads, with two exceptions: it reads the register number of a `0x6A`, to pair answers (§8), and the fail-safe timeout reads the values of the registers it has entries for, wherever the pump states them: in the answer to anyone's read, and in the `0x68` it sends by itself (§15).

## 2. Background: the bus

The pump is the bus master. Its telegrams are `5C ADDR_HI ADDR_LO CMD LEN DATA… CHK`; an accessory's reply is `C0 CMD LEN DATA… CHK`.

- LEN counts the data bytes as sent. The checksum is the XOR of everything after the start byte (for a reply, including the `C0`), and is sent as `0xC5` when it comes out as `0x5C`. A `0x5C` inside a telegram's data is sent doubled and stands for one.
- MODBUS40 is address `0x0020`. The pump sends it tokens (telegrams without data) that invite a reply: `0x69` read, `0x6B` write, `0xEE` accessory. A reply to a token, or an ACK (`0x06`) if there is nothing to send, must come at once; after a reply, the pump sends ACK, or NAK (`0x15`) on a bad checksum.
- A read request is the reply `C0 69 02 REG_LO REG_HI CHK`. The value comes later in a `0x6A` telegram whose data is the register number (little-endian) and two 16-bit words: that register's and the next one's. On the pumps this was developed against, it came about 1 s after the pump took the request.
- A write request is `C0 6B 06 REG_LO REG_HI VALUE(4 bytes, LE) CHK`. The pump reports the result in a `0x6C` telegram with one byte: 1 accepted, 0 refused. **Accepted isn't applied**: a pump can accept a write and keep its old value, so only a read afterward shows the result.
- The pump also sends `0x68` (its LOG.SET data stream) and `0x6D` (product information) to MODBUS40, and telegrams to other accessories' addresses, which those devices answer.

A plain NibeGW gateway takes requests on one UDP port per (address, token), by convention 9999 for MODBUS40 reads and 10000 for writes. It keeps a queue of at most 3 per port and drops the oldest when it is full. It forwards every completed exchange (the telegram, the reply that followed, and the closing ACK/NAK) as one datagram to every client heard from in the last 120 s.

## 3. Transport and framing

- **A separate UDP port, the control port**, by default **10090**. A client speaks this protocol only there. Some plain gateways put any datagram on their ports onto the bus unvalidated, so a handshake sent to a plain port could become a bogus reply on the bus; a port that plain gateways don't use has no such risk.
- **Binary, little-endian, one message per datagram**, at most **512 bytes**.

**Header (20 bytes):**

| offset | size | field | meaning |
|---|---|---|---|
| 0 | 2 | `magic` | `0x54 0x47` ("TG") |
| 2 | 1 | `ver_major` | incompatible changes; 0 for this version |
| 3 | 1 | `ver_minor` | informational: the registry revision the sender was built against (§7); 7 here |
| 4 | 1 | `type` | message type (§6) |
| 5 | 1 | `flags` | bit 7: authenticated (§11); the others are 0 |
| 6 | 2 | `body_len` | bytes after the header, not counting the authentication trailer |
| 8 | 4 | `id` | a request id, or an event sequence number (§7.8) |
| 12 | 8 | `gw_time_us` | the gateway's monotonic clock in µs since boot; 0 in client messages |

A receiver checks, in this order: at least 20 bytes (`malformed`), the magic (`bad_magic`), `ver_major` (`bad_version`), the type (`unknown_type`), that the datagram is exactly header + `body_len` + the trailer if bit 7 is set (`malformed`), the fixed core (`malformed`), then the options (§5).

## 4. The body

A message body is a **fixed core**, the few fields that message type always has (§6), followed by an **option list** filling the rest of the body. A core never changes within a major version.

## 5. Options

**One option:**

| size | field | meaning |
|---|---|---|
| 2 | `tag` | the option's number; **bit 15 = critical** |
| 2 | `len` | value length in bytes |
| `len` | `value` | integers little-endian at the width the registry states; strings UTF-8 without a terminator |

**Rules:**

- **Unknown and not critical:** ignored. This is how new features stay safe with older receivers.
- **Unknown and critical:** the receiver refuses the whole message with ERROR `unsupported_option` naming the tag; for a REQUEST it also sends FATE `DROPPED(UNSUPPORTED_OPTION)`. A sender can insist this way: "if you don't understand this, don't act on my message."
- **Order is free.** An option appears **once** unless the registry marks it *repeatable*. A second copy of a non-repeatable option, a length running past the body, a known option with the wrong length, text that isn't UTF-8 or is longer than its limit: `malformed`, and the message is refused.
- **Request and grant share a tag.** In HELLO an option says what the client asks for; the same tag in WELCOME says what the gateway granted. An option asked for but missing from WELCOME is not granted.
- **The authentication trailer is not an option** (§11).

**Tag ranges** (the critical bit comes on top):

| range | used in |
|---|---|
| `0x0001`–`0x00FF` | session options: HELLO, SUBSCRIBE, echoed in WELCOME |
| `0x0100`–`0x01FF` | gateway information: WELCOME |
| `0x0200`–`0x02FF` | ERROR details |
| `0x0300`–`0x03FF` | HEALTH values |
| `0x0400`–`0x04FF` | per-request and per-event options: REQUEST, FATE, ANSWER, FRAME, ARM |
| `0x0800`–`0x0FFF` | features with parameters, asked for in HELLO and granted in WELCOME |
| `0x7F00`–`0x7FFF` | implementation-private diagnostics; never critical |

**Versions:** `ver_major` changes only if the header or a fixed core changes; a client and a gateway with different majors don't talk (§13). `ver_minor` is informational. Adding a feature means a new tag, asked for in HELLO and granted (or not) in WELCOME.

## 6. Messages

**Client → gateway**

| type | name | fixed core | options |
|---|---|---|---|
| `0x01` | HELLO | `ver_min` u8, `ver_max` u8: the range of major versions the client speaks | `CLIENT_NAME`, `CLIENT_NONCE` (§11), `CLIENT_ID` (§15), `SUBSCRIBE`, `LEASE_S`, `HEALTH_INTERVAL_S`, feature options |
| `0x02` | KEEPALIVE | none | none. Renews the lease |
| `0x03` | BYE | none | none. Ends the session |
| `0x04` | SUBSCRIBE | none | `SUBSCRIBE`: the new mask |
| `0x10` | REQUEST | `address` u16, `token` u8, `flags` u8 (bit 0 PRIORITY, bit 1 EXPECT_ANSWER), `ttl_ms` u16 (0: no limit), `answer_timeout_ms` u16 (0: the gateway's default), `frame_len` u8, `frame`: the `C0` reply frame to send on the token | none yet |
| `0x11` | CANCEL | none; the header `id` names the queued request | none |
| `0x20` | ARM | `entry` u8, `width` u8 (1, 2 or 4), `register` u16, `expected` u32, `frame_len` u8, `frame`: the `C0 6B` write that restores the register | `RELEASE`. §15 |
| `0x21` | DISARM | `entry` u8 | none yet. §15 |
| `0x22` | ACK_TRIGGERED | `entry` u8: the TRIGGERED report was read | none yet. §15 |

**Gateway → client**

| type | name | fixed core | options |
|---|---|---|---|
| `0x81` | WELCOME | `ver_major` u8, `ver_minor` u8: the gateway's | `BOOT_ID`, `FEATURES`, `GATEWAY_NONCE` (with a key), `IMPL`, `IMPL_VERSION`, `UPTIME_S`, `QUEUE_CAP`, `PROTOCOL_SLOTS`, `MAX_CLIENTS`, `ANSWER_TIMEOUT_MS`, `TIMESTAMP_LAG_MAX_US`, `PLAIN_PORTS`, `ACK_ADDRESS` (repeated), and the granted `SUBSCRIBE`, `LEASE_S`, `HEALTH_INTERVAL_S` |
| `0x90` | FATE | `stage` u8, reserved u8 (0), `detail` u16, `stage_time_us` u64 | none yet |
| `0x91` | ANSWER | `status` u8, `frame_len` u8, `frame`: the pump's `0x6A`/`0x6C` telegram exactly as received (empty on TIMEOUT) | none yet |
| `0x92` | ARMED | `entry` u8, `result` u8, `detail` u16 | none yet. §15 |
| `0x93` | TRIGGERED | `entry` u8, `outcome` u8, `register` u16, `read` u32, `triggered_us` u64 | none yet. §15 |
| `0xA0` | FRAME | `kind` u8, `origin` u8, `request_id` u32 (0 unless this client's request), `t_complete_us` u64, `t_reply_us` u64 (0 if the gateway sent no reply), `data_len` u16, `data`: the exchange's bytes exactly as a plain NibeGW datagram carries them | none yet |
| `0xB0` | HEALTH | none | the values of §10, one option each |
| `0xE0` | ERROR | `code` u16 | `ERR_TAG` (the offending option), `ERR_DETAIL`. The header `id` echoes the offending message's |

## 7. Registry, revision 7

Revision 2 added `PROTOCOL_SLOTS` and the queue entries reserved for protocol requests (§8). Revision 3 added the fail-safe timeout (§15): `FAILSAFE`, the messages ARM, DISARM, ACK_TRIGGERED, ARMED and TRIGGERED, and `FEATURES` bit 7. Revision 4 reserves `PROTOCOL_SLOTS` entries for each protocol client, rather than for all of them together, so two protocol clients don't push each other's requests out. Revision 5 gives each client of the fail-safe timeout its own entries, timeout and reports, known by `CLIENT_ID`, and has an ARM saved before it is confirmed; it adds the refusals `NO_ROOM` and `NOT_STORED`. Revision 6 adds `FEATURES` bit 8: what the gateway confirms of an entry is stored first, and a restoration is written within 5 seconds of its reading (§15). Revision 7 adds entries that only release a block: `RELEASE`, `FEATURES` bit 9 and the outcome `UNVERIFIED`; an ACK_TRIGGERED may be answered with `ARMED` (§15).

### 7.1 FATE `stage` (u8)

1 `QUEUED`, 2 `SENT`, 3 `PUMP_ACK`, 4 `PUMP_NAK`, 5 `NO_ACK_OBSERVED`, 6 `DROPPED`.

`detail` for `QUEUED` is the number of requests ahead of this one in its queue (0: next on the token); for `DROPPED`, the reason below; otherwise 0.

### 7.2 Drop reasons (u16)

1 `INVALID_FRAME` (not a valid `C0` frame), 2 `TOKEN_MISMATCH` (the frame's command isn't the token), 3 `UNKNOWN_KEY` (no queue for that address and token), 4 `QUEUE_FULL`, 5 `EXPIRED` (the ttl passed before the token came), 6 `CANCELED`, 7 `EVICTED` (a plain request pushed it out; not sent since revision 2, where plain requests can't), 8 `UNSUPPORTED_OPTION`, 9 `SHUTDOWN`.

### 7.3 ANSWER `status` (u8)

1 `OK`, 2 `TIMEOUT`, 3 `AMBIGUOUS`.

### 7.4 FRAME `kind` (u8)

1 `TO_GATEWAY`: a telegram to an address this gateway answers for, with what the gateway sent back and the pump's byte after a reply. 2 `TO_OTHER`: a telegram to another address, with that device's reply and the closing byte, if any. 3 `UNPARSED`: bytes the gateway completed as an exchange but couldn't parse (a bad checksum, an overlong frame).

### 7.5 FRAME `origin` (u8)

Who supplied the gateway's reply, set per recipient: 0 `NONE` (no reply from the gateway), 1 `ACK_ONLY` (the gateway ACKed or NAKed, with no queued request), 2 `PLAIN_CLIENT`, 3 `THIS_CLIENT` (`request_id` set), 4 `OTHER_CLIENT` (`request_id` 0, since ids are per client), 5 `CONSTANT` (a configured fixed reply).

### 7.6 ERROR `code` (u16)

1 `bad_magic`, 2 `bad_version`, 3 `unknown_type`, 4 `malformed`, 5 `unsupported_option`, 6 `not_subscribed`, 7 `too_many_clients`, 8 `source_refused`, 9 `auth_required`, 10 `auth_failed`, 11 `replay`, 12 `no_session` (a message other than HELLO from a sender without a session), 13 `unknown_request` (CANCEL of an id that isn't queued).

### 7.7 Options

Types are little-endian; "str" is UTF-8; R = repeatable.

| tag | name | type | in | meaning |
|---|---|---|---|---|
| `0x0001` | `CLIENT_NAME` | str ≤ 32 | HELLO | for logs and the gateway's client list |
| `0x0002` | `CLIENT_NONCE` | 16 bytes | HELLO | §11 |
| `0x0003` | `SUBSCRIBE` | u32 | HELLO, SUBSCRIBE; WELCOME | bit 0 `FRAMES_ALL`, bit 1 `FRAMES_OWN`, bit 2 `HEALTH` |
| `0x0004` | `LEASE_S` | u16 | HELLO; WELCOME | session lease |
| `0x0005` | `HEALTH_INTERVAL_S` | u16 | HELLO; WELCOME | HEALTH period |
| `0x0006` | `CLIENT_ID` | 16 bytes | HELLO | who the client is to the fail-safe timeout, the same in every session: random, made once by the client and stored (§15; revision 5) |
| `0x0100` | `BOOT_ID` | u32 | WELCOME, HEALTH | random per gateway boot |
| `0x0101` | `GATEWAY_NONCE` | 16 bytes | WELCOME | §11 |
| `0x0102` | `IMPL` | str | WELCOME | e.g. `esphome-nibe`, `thermaestro-gateway` |
| `0x0103` | `IMPL_VERSION` | str | WELCOME | |
| `0x0104` | `UPTIME_S` | u32 | WELCOME, HEALTH | |
| `0x0105` | `FEATURES` | u32 | WELCOME | bit 0 fate, 1 answer pairing, 2 frames, 3 health, 4 priority, 5 ttl, 6 auth (a key is configured and required), 7 fail-safe timeout (§15), 8 confirmed is stored: a loss of power undoes nothing the gateway has confirmed of an entry (§15), 9 releases: `RELEASE` is known (§15; revision 7) |
| `0x0106` | `QUEUE_CAP` | u8 | WELCOME | plain requests per (address, token) |
| `0x0107` | `MAX_CLIENTS` | u8 | WELCOME | |
| `0x0108` | `ANSWER_TIMEOUT_MS` | u16 | WELCOME | the default |
| `0x0109` | `TIMESTAMP_LAG_MAX_US` | u32 | WELCOME | §9 |
| `0x010A` | `PLAIN_PORTS` | u16 read, u16 write | WELCOME | 0 where a plain port is off |
| `0x010B` | `ACK_ADDRESS` | u16, R | WELCOME | the addresses the gateway answers for |
| `0x010C` | `PROTOCOL_SLOTS` | u8 | WELCOME | entries per (address, token) reserved for each protocol client's requests, on top of `QUEUE_CAP` (revision 2; for each client since revision 4) |
| `0x0200` | `ERR_TAG` | u16 | ERROR | the option that caused it |
| `0x0201` | `ERR_DETAIL` | str | ERROR | human-readable |
| `0x0301`–`0x0319` | HEALTH values | §10 | HEALTH | |
| `0x0401` | `RELEASE` | u8 | ARM | 1: `expected` blocks something, and `frame` only releases that (§15; revision 7). Sent as critical, so that a gateway that doesn't know it refuses the ARM |
| `0x0801` | `FAILSAFE` | u16 `failsafe_s`, u8 `entries`, u8 `armed`, u8 `triggered` | HELLO; WELCOME | §15. In HELLO, `armed` and `triggered` are 0 |
| `0x0802` | | | | reserved for a future feature |

**Subscription bits** are those of `SUBSCRIBE`. **REQUEST flags:** bit 0 `PRIORITY` (to the front of its queue), bit 1 `EXPECT_ANSWER` (pair the pump's answer with it).

### 7.8 Header `id` in gateway messages

FATE and ANSWER carry the request's id. ARMED echoes the ARM, DISARM or ACK_TRIGGERED it answers; a TRIGGERED report has 0. FRAME and HEALTH carry a sequence number per session, shared by the two and starting at 1, so a client can count events it missed. WELCOME and ERROR echo the id of the message they answer (0 if it couldn't be read).

### 7.9 Defaults

Lease 120 s (granted between 10 and 600), health interval 10 s (1 to 3600), answer timeout 5 s, 4 clients, 3 plain requests and 1 protocol request of each client per (address, token), datagrams of at most 512 bytes. The fail-safe timeout: 900 s (granted between 300 and 7200), 16 entries for each client, entries or reports held for at most 4 clients, a report stored 30 days unacknowledged.

### 7.10 The fail-safe timeout's codes

ARMED `result` (u8): 1 `ARMED`, 2 `DISARMED`, 3 `REFUSED`. ACK_TRIGGERED is answered with `DISARMED`, or with `ARMED` where the entry is armed yet (§15). Its `detail` for a refusal (u16): 1 `NOT_GRANTED` (the session wasn't granted the fail-safe timeout), 2 `NO_SUCH_ENTRY` (past the entries granted), 3 `INVALID_FRAME` (not a valid `C0 6B` write of 6 data bytes), 4 `REGISTER_MISMATCH` (the frame writes another register), 5 `BAD_WIDTH`, 6 `TRIGGERED` (the entry is being triggered, or its outcome isn't acknowledged yet), 7 `NO_ROOM` (the gateway holds entries or reports for as many other clients as it can), 8 `NOT_STORED` (the entry couldn't be saved, so it isn't armed).

TRIGGERED `outcome` (u8): 1 `RESTORED` (the pump's `0x6C` was 1), 2 `REFUSED` (it was 0), 3 `SKIPPED` (the register no longer held `expected`; `read` is what it held), 4 `NO_ANSWER` (the read or the write got no answer, an ambiguous one, or was dropped; or the register held `expected`, and it isn't known to be the client's, §15), 5 `UNVERIFIED` (only for an entry with `RELEASE`: the pump has taken the write, and the register hasn't been read as released; the entry is armed yet).

## 8. A request's life, and pairing answers

```
REQUEST ─► validate ─► DROPPED(INVALID_FRAME | TOKEN_MISMATCH | UNKNOWN_KEY | QUEUE_FULL)
             │
             ▼
          QUEUED ──(ttl passed when its token comes)──► DROPPED(EXPIRED)
             │   ──(CANCEL)───────────────────────────► DROPPED(CANCELED)
             ▼
           SENT (on the pump's token)
             │
             ├─► PUMP_ACK / PUMP_NAK / NO_ACK_OBSERVED   (the pump's byte after the reply)
             ▼
          ANSWER(OK | TIMEOUT | AMBIGUOUS)            (with EXPECT_ANSWER)
```

**Queues.**

- One queue per (address, token), **shared with plain requests**, and sent in the order the requests arrived.
- **Plain requests behave as in plain NibeGW**: at most `QUEUE_CAP` (3) of them, and a new one drops the oldest plain entry.
- **On top of those, each protocol client has `PROTOCOL_SLOTS` (1) entries of its own.** When its own are taken, its next request is refused with `QUEUE_FULL`, and the client decides whether to try again. Another protocol client's requests don't take its entries. The gateway's fail-safe timeout (§15) is a client of its own in this.
- **Nobody pushes anybody out**, so a plain client that keeps its entries full doesn't keep protocol requests out, nor does one protocol client keep out another's. A queue holds at most `QUEUE_CAP` + `PROTOCOL_SLOTS` for each protocol client, the fail-safe timeout included.
- `PRIORITY` puts a request at the front of its queue.
- **The ttl is checked when a token arrives** (and periodically): an expired request is dropped and the next one is tried, so a write that arrives after its client gave up never reaches the pump.
- When the gateway stops, every queued protocol request gets `DROPPED(SHUTDOWN)`.

**The pump's byte after the reply.** 0x06 or 0x15 gives `PUMP_ACK` or `PUMP_NAK`; if the next telegram starts instead, `NO_ACK_OBSERVED`. `PUMP_ACK` means the pump received the request frame. It is not a write result, which comes in `0x6C`, and certainly not "applied". A NAKed request was not taken, and gets no answer.

**Reads (`0x6A`): first in, first out per register.**

- The gateway keeps, for each register, the read requests the pump took (ACKed, or with no byte seen after them), in the order it took them, **from every client, plain ones included**.
- A `0x6A` answers the oldest of them. If that is a protocol request with `EXPECT_ANSWER`, its owner gets `ANSWER(OK)` with the telegram; a plain request's answer goes nowhere but the forwarded frame. Later requests wait for their own answers.
- **Why not give an answer to every waiting read of the register:** a read-back after a write would then get the answer to a request taken *before* the write, by this client or another, and show the old value.
- A request with no answer within its answer timeout gets `ANSWER(TIMEOUT)` and leaves the list, including when the next answer for that register arrives first, so a lost answer doesn't shift later pairings.
- This relies on the pump answering each read request it takes with one `0x6A`, in the order taken.

**Writes (`0x6C`): by order, one in flight.**

- A `0x6C` carries no register.
- So a protocol write isn't sent while another write the gateway sent (plain or protocol) awaits its `0x6C` or its timeout. On that write token the gateway sends the next eligible request, or just ACKs.
- A plain client's write can still be in flight at the same time. Every write the gateway sends is recorded in send order. If a `0x6C` arrives while more than one is in flight, it pairs with the oldest, and a protocol request gets `ANSWER(AMBIGUOUS)` rather than a guess.

**A gateway restart loses all state.** `BOOT_ID` changes; a client seeing a new `BOOT_ID` knows the fates of its earlier requests are unknown, and should check by reading.

## 9. Time

- `gw_time_us` is the gateway's monotonic clock since boot (64-bit µs), together with `BOOT_ID`.
- A frame's time is when the gateway **processed** its last byte, not when it crossed the wire. The gateway states the largest lag between the two in WELCOME as `TIMESTAMP_LAG_MAX_US`.
- **Mapping to the client's clock:** every message from the gateway is a sample. Its arrival time minus its `gw_time_us` is the clocks' offset plus the delay on the way, so the smallest recent sample is the best estimate. Forgetting old samples follows a drifting crystal. The gateway needs no NTP.

## 10. Health

HEALTH goes to sessions subscribed to it every health interval, and at once when the bus state changes. The bus counts as active while a byte has arrived within the last 5 s. Counters are u32 since boot unless marked "interval" (reset with each report). A gateway leaves out what it can't measure.

| tag | name | type |
|---|---|---|
| `0x0100` | `BOOT_ID` | u32 |
| `0x0104` | `UPTIME_S` | u32 |
| `0x0301` | `BUS_STATE` | u8: 0 offline, 1 active |
| `0x0302` | `MS_SINCE_LAST_BYTE` | u32 |
| `0x0303` | `MS_SINCE_LAST_TOKEN` | u32 (to an address the gateway answers for) |
| `0x0304` | `FRAMES_OK` | u32 |
| `0x0305` | `CRC_ERRORS` | u32 |
| `0x0306` | `NAKS_SENT` | u32 |
| `0x0307` | `INVALID_BYTES` | u32 |
| `0x0308` | `PUMP_NAKS` | u32: the pump NAKed the gateway's reply |
| `0x0309` | `NO_ACK_OBSERVED` | u32 |
| `0x030A` | `TOKENS_WITH_REPLY` | u32 |
| `0x030B` | `TOKENS_ACK_ONLY` | u32 |
| `0x030C` | `DROPS` | R: u16 reason, u32 count (6 bytes); only reasons that occurred |
| `0x030D` | `EVICTIONS` | u32: 0 since revision 2 |
| `0x030E` | `AMBIGUOUS_ANSWERS` | u32 |
| `0x030F` | `ANSWER_TIMEOUTS` | u32 |
| `0x0310` | `LOOP_GAP_MAX_MS` | u32, interval: the longest gap between passes of the gateway's loop, the best available sign of a late reply |
| `0x0311` | `REPLY_PREP_MAX_US` | u32, interval: from processing a token to having the reply ready |
| `0x0312` | `UDP_SEND_ERRORS` | u32 |
| `0x0313` | `EVENTS_DROPPED` | u32 |
| `0x0314` | `CLIENTS` | u8 |
| `0x0315` | `QUEUE_DEPTH` | R: u16 address, u8 token, u8 depth (4 bytes) |
| `0x0316` | `AUTH_FAILURES` | u32, with a key |
| `0x0317` | `REPLAYS_REJECTED` | u32, with a key |
| `0x0318` | `WIFI_RSSI` | i8 dBm, where there is Wi-Fi |
| `0x0319` | `FREE_HEAP` | u32 bytes, where it is known |

A stall can't be reported while it happens; the next HEALTH reports it in `LOOP_GAP_MAX_MS`.

## 11. Authentication: an optional pre-shared key

Without a key, the control port works unauthenticated, like plain NibeGW. With one, **every message on the control port must be authenticated**.

**The key** is 32 random bytes, configured on the gateway and in the client, and never sent.

**The session key:**

- HELLO carries a 16-byte random `CLIENT_NONCE`; WELCOME carries a 16-byte random `GATEWAY_NONCE`.
- Both sides derive `session_key = HMAC-SHA256(key, "thermaestro-gw session" ‖ client_nonce ‖ gateway_nonce ‖ boot_id)`, the boot id as u32 little-endian.

**Every authenticated message ends with a trailer** after the body (header flag bit 7 set; `body_len` excludes it):

| size | field |
|---|---|
| 4 | `seq`: per session and per direction, starting at 1, strictly increasing |
| 16 | `mac`: the first 16 bytes of HMAC-SHA256(signing key, header ‖ body ‖ seq) |

- HELLO is signed with the **key itself**. Every later message in both directions, WELCOME included (its `seq` is 1), is signed with the **session key**, so a correct WELCOME also proves the gateway knows the key.
- A message whose `seq` isn't greater than the last one accepted in that direction gets ERROR `replay` and is counted. A replayed HELLO only starts a session the sender can't use without the key.
- A missing or wrong MAC gets ERROR `auth_failed` (signed, inside a session) and is counted; it never reaches a queue.
- **A sender without a session hears only `auth_required` or `auth_failed`**, unsigned and at most one ERROR a second.
- With a key configured, a HELLO without `CLIENT_NONCE`, or unsigned, gets `auth_required`.
- **A client can insist on authentication** by sending `CLIENT_NONCE` with the critical bit set. A gateway without a key then refuses it (`unsupported_option`) rather than open an unauthenticated session, so the client knows the gateway is unprotected.

**What a key doesn't cover:** the plain NibeGW ports stay unauthenticated. To make every write to the pump need the key, turn the plain write port off on the gateway. `thermaestro-gateway` does so by itself when it has a key, unless `--write-port` opens it.

## 12. Sessions and subscriptions

- A **session** starts with HELLO and lasts for the granted lease. Any authenticated message from the client renews it; KEEPALIVE exists for that. BYE ends it, and so does an expired lease, which drops the session's queued requests silently.
- HELLO from an address that has a session replaces it. A HELLO beyond the client limit gets `too_many_clients`; one whose `[ver_min, ver_max]` doesn't include the gateway's major gets `bad_version`. A gateway may restrict which addresses may use the control port (`source_refused`).
- A message other than HELLO from a sender without a session gets `no_session`, or `auth_required` with a key. ERRORs to one sender come at most once a second.
- **Subscriptions:** `FRAMES_ALL` (every exchange, with its metadata), `FRAMES_OWN` (only exchanges that carry this client's requests), `HEALTH`. FATE and ANSWER always go to a request's owner, whatever its subscription.
- A protocol client is not also a plain NibeGW target, so it doesn't get every frame twice.
- **Other writers become visible:** a FRAME's `origin` says whether a reply came from a plain client, another protocol client or a configured constant.

## 13. The client's side: handshake and fallback

1. Send HELLO to the control port, and twice more, a second apart, if nothing comes back.
2. **WELCOME:** use the protocol.
3. **No WELCOME, or another major version:** fall back to plain NibeGW on the read and write ports, with what plain NibeGW can promise. **Not when the client is configured with a key:** then it stops and reports that the gateway doesn't speak the protocol, since the plain ports are unauthenticated.
4. **ERROR `unsupported_option`:** the gateway doesn't know a critical option. The client retries without it if it can live without the feature, or stops and reports what is missing. It doesn't fall back to plain NibeGW when the missing option was the authentication it insisted on.
5. **WELCOME without an option the client asked for:** that feature isn't granted, and the client works without it.
6. **A new `BOOT_ID`**, `no_session`, or no HEALTH for a lease: send HELLO again. The fates of requests made before are unknown.
7. **The fail-safe timeout:** with a key, ask for it in HELLO (`FAILSAFE`), saying who you are (`CLIENT_ID`). A WELCOME that grants it is followed by a TRIGGERED report for each of your entries triggered while you were away (§15). One without `FAILSAFE`, from a gateway that offers it, grants you none: count on nothing you armed before, and write nothing you want restored. If the gateway couldn't tell what it has stored, it ends the session once it can, and the next HELLO is granted it.

## 14. Implementations and test vectors

- **Python gateway:** the `thermaestro-gateway` package (`gateway/` in this repository), for an RS485 adapter on a Linux machine.
- **esphome-nibe:** an optional `thermaestro` block in a fork of [esphome-nibe](https://github.com/elupus/esphome-nibe), at [fnordpojk/esphome-nibe](https://github.com/fnordpojk/esphome-nibe), branch `thermaestro-protocol`.
- **Client:** `thermaestro.nibe.transport` in this repository.
- **Test vectors:** `testvectors/` holds byte sequences for every message type, invalid datagrams with the error each must give, and the authentication steps. Both implementations are tested against them. They are licensed AGPL-3.0-or-later or MIT, at your choice, so implementations under either license can use them. `scripts/make-testvectors.py` builds them with `struct` and `hmac` directly, not with the codec.

## 15. The fail-safe timeout

A Nibe pump keeps every setting written to it; nothing in it expires. A client that changes a setting and then stops responding (it crashed, its machine lost power, the network between them failed) leaves the setting changed. The fail-safe timeout lets the gateway, which keeps running on the pump's bus, restore it to its original value.

**Granted only with a key, to a client that says who it is.** A client asks for it in HELLO with `FAILSAFE` (the timeout in seconds, and how many entries it wants) and `CLIENT_ID`: 16 random bytes it made once and stores, so that each of its sessions, after a restart or from another address, is the same client. A gateway with a key grants it to an authenticated session in WELCOME, possibly with a shorter or longer timeout (300 to 7200 s) and fewer entries (at most 16). In WELCOME, `armed` and `triggered` say how many of that client's entries the gateway holds armed, and how many have been triggered without the client having acknowledged them. Without a key, a gateway never grants it: anyone could arm writes. Without `CLIENT_ID`, a gateway of revision 5 doesn't grant it.

**Each client its own.** A client's entries are its own: entry 0 of one client is not entry 0 of another, and ARM, DISARM and ACK_TRIGGERED from a session touch only the entries of its client. Its timeout is its own: another client's traffic doesn't keep its entries from being triggered. Its reports are its own: they go only to its sessions, and only it can acknowledge them. A gateway holds entries or reports for at most 4 clients; a client whose entry is being triggered keeps its place, and a client is forgotten once it has nothing armed, nothing being triggered and no report waiting. A fifth is granted no fail-safe timeout while four hold some, and an ARM that would make a fifth is refused with `NO_ROOM`. A report no session of its client acknowledges within 30 days is dropped, so a client that never comes back doesn't hold a place for good; but not one of an entry that is armed yet.

**Arming.** Before the client writes a value it will want restored, it sends ARM:
- `entry`, a number below the entries granted, of its choosing;
- `register` and `width`, 1, 2 or 4 bytes: of a register of one byte only that byte is compared, as the pump may fill the other one either way;
- `expected`, the raw value it is about to write;
- `frame`, the `C0 6B` write that restores the register to the value it found.

**What is confirmed is stored.** A gateway that sets `FEATURES` bit 8 answers an ARM, a DISARM or an ACK_TRIGGERED only once a loss of power can't undo what the answer says. The same goes for a timeout granted to a client it holds entries for. So a client that stops right after `ARMED` still has its entry triggered, and one that was told `DISARMED` never has it come back. What couldn't be saved is answered `NOT_STORED`, and nothing has changed: the client asks again. Until it has another answer it can't tell which of the two the disk has, so it takes an entry whose ARM was answered so for one that may be armed. A DISARM of an entry the gateway doesn't hold is saved too where an earlier save failed, as the disk may hold it.

**A failed save can still have stored something.** A file may have been replaced before the step that failed. So nothing is confirmed unless what is stored is *known* to be what the gateway holds. Where the save failed before anything was replaced, WELCOME grants the timeout from before. Where that isn't certain, it grants none: no `FAILSAFE`, and bit 8 isn't set. The gateway still knows that the client is there, and restores nothing while its session lasts. The same holds where what is stored can't be read as the gateway starts: that isn't the same as nothing being stored. The gateway doesn't write over it, tries again every 10 seconds, and until then confirms nothing. Once it knows, it ends those sessions, so that the clients ask again.

A gateway without bit 8 saves an ARM before it confirms it, and the others up to 10 minutes after.

A second ARM for an entry replaces the first. DISARM drops an entry: the client restored the register itself, or let another writer's value stand. The gateway answers each with ARMED, giving `ARMED`, `DISARMED` or `REFUSED` with why (§7.10). An entry being triggered, or one that has been triggered and whose outcome the client hasn't acknowledged, keeps its number: ARM and DISARM for it are refused with `TRIGGERED`. So a TRIGGERED report is always for what the client armed last under that number, and a client never gives a number to a new value while an outcome for the old one may still come. Every authenticated message renews the session; ARM, DISARM and ACK_TRIGGERED are no exception.

**Triggering.** Once no session of a client has sent anything for that client's timeout, the gateway triggers each of its armed entries in turn, in entry order, one write at a time whatever the client:
1. It reads the register, as a protocol read of its own, paired as any other (§8).
2. It compares the answer's value with `expected`. A 2-byte entry compares the first word after the register; a 4-byte entry compares both, the first as the low half.
3. **If they match, and the client was the last to write it,** the gateway sends `frame`, as a protocol write of its own, waiting for the write in flight as any other. **If they don't match,** someone changed the register while the client was away, and the gateway leaves it as it is (`SKIPPED`). **If they match, and the client wasn't the last,** whose the value is can't be told, and the gateway leaves it too (`NO_ANSWER`).

**Whose the value is.** That a register holds `expected` doesn't say that the client wrote it. The client may have stopped before it sent its change, or right after it restored the register, and someone may have chosen the same number since. So a gateway that sets `FEATURES` bit 8 remembers, for each entry, whether the last write to its register that passed through the gateway was a request of that client's, from any of its sessions, with the value `expected`:
- A write counts as soon as the pump may have taken it. Every write to that register counts: another client's, a plain program's, and the gateway's own.
- One that the pump answered with a refusal has set nothing, and what was so before it stands. Where two writes overlap, so that which one was refused isn't certain, neither is taken to be the client's.
- An entry armed again with the same `register`, `width` and `expected` keeps what the gateway knows of it. Any other starts with nothing known. **So a client arms an entry before it writes the value.** One armed after its value was written, or again at a gateway that lost its entries, isn't restored: it comes back as `NO_ANSWER`.
- **It counts until the pump is handed the write.** Whatever ends it while the gateway's own write waits for its token withdraws that write, and the register is read again.
- It is stored with the entry as soon as it changes. If that fails it is tried again every 10 seconds. A gateway that loses power before it has stored it knows only what was so before.

- **It heeds what the pump says.** If the pump states another value for the register than `expected`, after the client's write was over, the client's value is there no more, whoever asked. The same number found later isn't the client's. The gateway stores that before it passes the value on. If that fails, it passes the value on all the same, and tries again every 10 seconds: one that loses power before that has worked has forgotten it. A read counts by when it was asked, not by when it was answered. A value the pump sends by itself counts as up to 2 seconds old.

What this can't tell apart is the same number set at the pump's own display after the client's write, with nothing else read in between: that is restored as the client's.

**The write follows its reading within 5 seconds,** counted from when the pump is handed the read request to when it is handed the write. If no write token comes in time, the gateway drops the write and reads again. It also reads again if another write to the register, or to one beside it, passes through the gateway in between, is still unanswered, or was over less than 10 seconds before the reading was asked for, as the pump may not show it yet. What is written elsewhere while the reading is on its way changes nothing of that. After a minute of that it gives up (`NO_ANSWER`), with nothing written. What it can't see is a change at the pump's own display in those seconds: that is written over.

Each entry is triggered once, and then holds an outcome (§7.10) instead of being armed. One that only releases a block is another matter (below). A register that already holds what `frame` writes (a triggering before a restart wrote it, or someone restored it) counts as `RESTORED`, and isn't written again. A client that is heard meanwhile stops the triggering of its entries after the one under way; the rest stay armed. There is no read-back after the write: accepted isn't applied (§2), so the client reads the register when it returns.

**An entry that only releases a block.** Some changes keep something from running, such as hot-water charges, and do harm if they stay. With the option `RELEASE` = 1, an ARM says that `expected` is such a block, and that `frame` only releases it. A gateway that sets `FEATURES` bit 9 treats that entry so:
- **It also releases a block of which it can't tell whose it is by now.** Once the client's own write of `expected` has activated the block, the gateway releases that value wherever it finds it, whoever wrote last, until the pump states another value for the register. So the very same block, set by someone else before the next reading, is released too.
- **That it was activated,** the gateway takes from one of two things. Either the pump accepted that write. Or nobody heard what the pump answered, and the pump then states the block for the register, to anyone. The second counts only if the gateway handed the pump the write, the pump didn't refuse it, the statement has all `width` bytes of `expected`, what it says is from after the write could show (below), and no other write to the register, and no other value stated for it, came in between. What the gateway can't rule out then is that the client's write was never done, and someone else set the very same block before that statement: theirs is released.
- **What a write has done shows only a while after it.** A pump may state the earlier value for a moment after it has accepted a new one. How long isn't known for each pump, so the gateway takes it to be 10 seconds, counted from when the write was answered, or given up on. What is read from that very microsecond on shows it, and nothing read before does. For that long after the client's write of the block, a statement tells neither that the block was activated nor that it has ended. After a restart it can't tell when a write from right before was over, so there the time is 15 seconds.
- **It takes no answer for a release.** Whatever the pump says to the write, the gateway reads the register again, and tries again until that holds something else.
- **One attempt at a time.** An attempt is a reading and at most one write. The next comes after 10 seconds, then after twice as long each time, at most 15 minutes, and behind the entries that wait. So a register that never answers keeps the others waiting for one attempt, never for good. There is no last attempt.
- **Its outcome** is `RESTORED` once the register is read to hold what `frame` writes, and `SKIPPED` if it holds another value. If it holds `expected`, the client wasn't the last to write it, and the gateway doesn't know that the client's activated it, the outcome is `NO_ANSWER`, with nothing written.

A block stays if the pump's answer to it was lost, and something else was written to the register before the pump stated the block; if the gateway lost power just as the block was activated; and if it lost what it had stored.

Without `RELEASE`, or with 0, an entry is as described before this. A client sends the option as critical (§5), and never writes a block on an ARM that wasn't confirmed: a gateway that doesn't know the option refuses the message.

**Handing a block back.** Neither side takes for granted that the other has stopped.
1. **What ends the gateway's turn** is any authenticated message of a session of that client, a HELLO included. From then on it begins nothing for that client's entries. A reading or a write of a block's that the pump hasn't taken yet is withdrawn at once, and the entry is armed as before.
2. **A write that the pump has taken** can't be withdrawn. Until it is answered, or given up on, the entry counts neither as `armed` nor as `triggered` in WELCOME, and ARM, DISARM and ACK_TRIGGERED for it are refused with `TRIGGERED`.
3. **Then the gateway reports it:** `UNVERIFIED`, as nothing has read the register since. The same report comes after a WELCOME if any earlier attempt wrote, and the register was never read as released. Its `triggered_us` is when that write was over: answered, or given up on. **A reading from before that says nothing of what came of the write,** also one the client took itself while the write was out: the pump may have shown the block then, and released it since. So the client reads the register anew, and takes only a reading from after the write could show.
4. **The client's turn begins** with the answer to its ACK_TRIGGERED. Until then it sends no write to that register, whatever it is for. Where WELCOME counts fewer entries than the client has armed, it waits for the report of the one that is missing.
5. **The entry stays armed** through all of this: the answer to that ACK_TRIGGERED is `ARMED`. If the client is gone again for its timeout, the gateway goes on, whether the report was acknowledged or not.

What is written is stored as a report as the pump takes it, so a gateway that loses power then still reports it.

**Coming back.** After a WELCOME that grants the fail-safe timeout, the gateway sends one TRIGGERED for each of the client's entries that has been triggered since it last acknowledged it: `outcome`, the `register`, `read` (the value found), and `triggered_us`, the gateway's clock when it was over (0 when that was before the gateway restarted). An entry whose triggering finishes after that (the one under way as the session started) is reported at once to that client's sessions, as is any that is triggered while one lingers. The client answers each with ACK_TRIGGERED once it has taken it in. Until then, every later WELCOME reports it again. The answer says whether the entry is armed: `ARMED` for a block that wasn't read as released, and for an entry whose outcome the gateway lost with its power before it had stored it. A client that is told so disarms it, or arms it anew, as it sees fit.

**Through a restart of the gateway.** A gateway may keep each client's armed entries and unacknowledged outcomes through a restart. `thermaestro-gateway` stores them in the file given with `--state-file`: whatever it confirms, before it does, and an entry that is triggered at once. An outcome that couldn't be saved is tried again every 10 seconds. Without a state file it offers no fail-safe timeout (no `FEATURES` bit 7, no `FAILSAFE` in WELCOME), since an entry confirmed as armed would be lost in a restart. An entry being triggered is saved as still armed until its outcome is stored, so a restart in the middle of a triggering triggers it again. After a restart, each client's timeout counts from the boot. `thermaestro-gateway` refuses to start with a state file in another form than the one it writes (another revision's, keys renamed since, or a field of the wrong kind) or holding what it couldn't have written (a timeout, entry number, register or value out of the range it grants or sends, or an entry an ARM would have been refused), saying what differs, and takes nothing from it in part, rather than start holding nothing: what the file holds may still be to restore or to report, so it is converted, or removed once nothing in it is needed. A state file that can't be read is logged and tried again (see "A failed save", above). One that isn't JSON at all is lost: that is logged, and the gateway starts holding nothing.

**While what is stored can't be read,** the gateway doesn't know its entries, but it remembers what passes: which registers were written, and what the pump said they held. Once it can read them, each entry is told that before anything is triggered, just as if it had been there all along. What clients ask for meanwhile never puts off the next try.

**What it doesn't cover.** A plain NibeGW gateway has no fail-safe timeout. A gateway that loses power with the pump comes back with it, and the client's own start (§13) then restores things as it would. The fail-safe timeout writes only what a client armed, and only to the register named in its frame.

