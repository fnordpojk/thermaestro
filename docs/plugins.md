# Writing a plugin

Thermaestro reaches every device and data source through a plugin. A heat pump, a room sensor, a price source and a weather forecast are all plugins, and the core talks to each of them the same way. This page describes that interface for someone writing a plugin.

The code is in [`src/thermaestro/cap/`](../src/thermaestro/cap/). The message types are in `messages.py`, and what a plugin describes is in `model.py`.

## The model

A plugin speaks for its devices in four terms only: nodes, points, controlled settings and series. The core never sees registers, frames or URLs.

### Nodes: the device tree

A plugin describes its devices as a tree of **nodes**. Each node has a path, a kind and a presence:

- **Path:** slash-separated, such as `hp1`, `hp1/cs1` or `hp1/dhw`. The plugin chooses it and keeps it the same across restarts and updates. A node's parent must be described too.
- **Kind:** `site`, `unit`, `climate_system`, `dhw_tank`, `pool`, `compressor`, `auxiliary`, `brine_circuit`, `ventilation`, `room`, `meter` or `output`. A kind outside this list goes under the plugin's own namespace (see [Names](#names)).
- **Presence:** how the node is known to exist: `detected` (the rule that detected it must be named), `configured` or `assumed`. A register that answers is not proof: some pumps answer for hardware that isn't fitted.

A `unit` node (a heat pump, for example) also carries an **identity**: vendor, model, firmware, serial number, and the register map the plugin resolved for it. It may also carry the **promises** of its connection: whether a write's fate is known, what the device's acknowledgment means, whether other clients' writes can be observed, call limits, and whether the connection can restore settings by itself if the core stops responding. Over a connection whose `fate` is `best_effort`, which can't tell what became of a request, so a reply may be put to the wrong one, the core takes no reading, nor any write it reports as another client's, as saying what became of a change: nothing it changed, or still has to restore, is ended, released or taken as restored by what it sees there, and a change whose fate wasn't known stays so, until a connection that can tell reads it.

Any node may carry a **rating**: what its maker documents about it, and where. A hot-water tank's `liters`; a compressor's `heating` at standard conditions (EN 14511), each point its source and supply temperatures, heat and electricity in kW where given, and COP; and its `cop_dhw` making hot water (EN 16147); a climate system's `offset_step_k`, how many degrees one step of its heating offset moves the supply. `basis` names the document. The core reckons what heat costs from them; where a plugin gives none, the household is asked under House.

A node may list **shared constraints** with its siblings, such as `one_demand_at_a_time` for demands that compete for one compressor.

### Points: values to observe

A **point** is a value the plugin can report: a temperature, a state, a counter. It has a path under a node (`hp1/dhw/temp.top`), a unit, and how its values arrive:

- `pushed`, with the interval;
- `polled`, with the cost of one read in seconds;
- `on_change`.

A point can also state its resolution, range, enum values, how old a value may get before it is stale (`freshness_s`), the validity rules the plugin applies, and, for a counter, the value at which it wraps to 0.

Every value arrives in an **envelope**:

| Field | Meaning |
|---|---|
| `point` | the point's path |
| `value` | the value, or null |
| `unit` | its unit |
| `raw` | the device's value before scaling, for tracing; never planned on |
| `t_observed` | when the device sampled it, as close to the source as the connection allows; null if unknown. A value observed before the one the core shows for its point came late and is dropped; one at the same time replaces it (its quality, say). Only a value with it says anything of a change the core made: one without may have been taken before the change, so it never settles a change whose fate wasn't known, nor says someone else changed the setting. An answer to a read since a moment is the exception: the plugin vouches that it is since |
| `t_received` | when the plugin got it |
| `quality` | see below |
| `source` | `measured`, `calculated`, `estimated` or `assumed` |
| `why` | a short reason when the quality isn't `good` |

The **quality** is one of `good`, `stale`, `not_connected`, `no_flow`, `transitional`, `assumed`, `out_of_range` or `unknown`. Only `good` may drive a decision; anything else is shown and logged. A `good` value must have a value, and a `not_connected` one must not.

### Controlled settings: settings to act with

A **controlled setting** is something the core can change. It has one of four kinds:

| Kind | What it is | Operations |
|---|---|---|
| `setting` | a value that stays until changed | `set` |
| `block` | a state activated and then released, restoring what was there | `activate`, `release` |
| `one_shot` | a one-shot request the device completes by itself | `start`, `cancel` |
| `feed` | a value supplied continuously, which lapses if not renewed | `feed` |

A controlled setting must list the datapoints it writes, in the plugin's own terms (`touches`). The core can't take control of two controlled settings whose lists overlap at the same time. A controlled setting that can't be used on this connection says why in `unavailable` instead. One that the connection lets be tried out but not changed says why in `shadow_only`: Shadow decides on it as it would anywhere and writes nothing, Active isn't offered, and the core refuses every change it is asked for with that reason. The Nibe plugin says so of every setting over plain NibeGW, which can't say whether a change reached the pump, nor when an answer was read.

A controlled setting also says how a change can be checked (`verify`):

- `readback`: read a point and compare;
- `effect`: watch a point for a stated expectation;
- `none`: it can't be checked.

A block may also name a point that reads true while it is in place on the device and false while it isn't (`held`), which the plugin reads anew when asked with `after`. A device accepting a write isn't proof it applied it: the point stays true after a release until a reading the device took after it shows the block gone. Only a route that shows when the device took the request says a reading is since a moment, and a value the device pushes of its own accord is since a moment only where the gateway gives its own time; when either came in doesn't, as it can come late. Over a Nibe gateway that forwards only the pump's telegrams, such as openHAB's NibeGW, no reading says it, so none counts as since: there a block whose release was accepted before a restart stays stored, released, and isn't moved. It reads what the block changed, not what the block would change now: a block that follows something on the device (the Nibe hot-water block, the current mode's start) is still in place where it was activated until it is released there. Where it would act on something else now, the plugin describes it anew; the core moves it, releasing and activating it again, and tries the move again before each round of the planner until the release is read. After a restart the plugin does so too for a block left in place elsewhere, one whose release was accepted before the stop included, once a reading shows it still there. Once a release is read, the point is answered from that reading. The core reads it after each release, which counts only once the point reads false: in Active a release not kept is asked again at the next round, and one made to restore the block (taking it out of Active, Thermaestro stopping) stays to be restored, tried again, until it does. It reads it too before each round of the planner and right after a block's write whose fate isn't known. Where it disagrees with what the core believes, the core follows the point and records `setting.lapsed`. A block that didn't take, or was undone, is activated again; one still in place after its release, released again.

The rest of a controlled setting's description says how it behaves: its parameters and their ranges, whether it works at all, its preconditions, whether it is stored or volatile or leased, what happens when a lease lapses, wear (such as flash memory), the shortest time between changes, the delay before its effect shows, features of the device that move the same thing, and anything outside software that overrides it.

### Knowledge

Most facts about a device are wrapped in a **knowledge** object: a value, how it is known, and the basis for it.

| `known` | Meaning |
|---|---|
| `documented` | from a vendor document |
| `verified` | tested on this model and firmware |
| `observed` | observed in normal operation |
| `user` | confirmed by the user |
| `reported` | from a third-party source |
| `refuted` | tested and found false |
| `unknown` | not known; carries no value |

`basis` says where the fact came from: a document and page, a test and its date, a model and firmware. Sources that disagree are all listed.

Any knowledge may make the core more careful. Only `documented`, `verified` or `user` knowledge may make it less careful. An unknown field is treated conservatively: a controlled setting whose `works` isn't trusted is never used unattended, unknown persistence counts as stored, and unknown wear counts as flash wear. The rules are in [`cap/defaults.py`](../src/thermaestro/cap/defaults.py).

### Series: prices, grid rules and forecasts

A **series** is a sequence of intervals over time. It is described by a `SeriesInfo`:

- `id`: unique within the plugin;
- `kind`: `price`, `rule` or `forecast`;
- `role`: for a price, the layer of the price it is, such as `energy.spot`; the forecast plugins use `weather`;
- `unit`, and `vat` (`incl`, `excl` or `n/a`);
- `resolution`, an ISO 8601 duration such as `PT15M`;
- optionally the area, the daily publication time, the horizon, and for a forecast its quantity, time steps, weather models, update rate and percentiles.

Each **interval** has a start, an end, a value, a unit, a status (`final`, `preliminary`, `estimate` or `forecast`) and a revision number. A changed value for the same interval is sent again with a higher revision. Revisions count within one connection: a plugin started again may count over, and what it sends then replaces what was stored.

A plugin that offers series also describes its **provider**: who runs the source, what it covers, whether a key is needed, rate limits, and the license and attribution the user interface must show.

### Names

Standard names make points and controlled settings findable. They are listed in [`cap/vocabulary.py`](../src/thermaestro/cap/vocabulary.py):

- **Points**, with their unit and the node kinds they belong on: `outdoor.temp`, `supply.temp`, `temp.top`, `demand`, `degree_minutes`, `heat.produced`, and so on.
- **Sensor quantities**, by Home Assistant's sensor device classes, with the unit Thermaestro stores: `temperature` in `degC`, `humidity` in `%`, `carbon_dioxide` in `ppm`, and so on. Plugins convert.
- **Forecast quantities**, with the unit a forecast series gives them in.
- **On/off states**, by Home Assistant's binary sensor device classes, and a burglar alarm's state (`alarm_panel`, one of Home Assistant's alarm panel states).
- **Controlled settings**, with the kinds each may have: `heating.offset` is a `setting`, `dhw.block` a `block`, `dhw.boost_once` a `one_shot`. A name ending in `_input`, such as `room.temp_input`, is a `feed`.

Names are `area.quantity`. On a node of the area's own kind the area may be left out: `dhw.block` on a hot-water tank is written `hp1/dhw/block`. A name may carry qualifiers in braces, `heat.produced{purpose=dhw}`, and a suffix telling several of the same apart, `temperature#2`.

Anything outside the vocabulary goes under the plugin's own namespace, `x.<plugin>.<name>`, such as `x.nibe.47134`. The core logs and shows it, but never plans on it. Give such a point a `label` so people can tell what it is. A plugin may also answer reads of its own points that it doesn't describe, as the Nibe plugin answers `x.nibe.<register>` for any register of the model.

## The messages

Every request carries an `id` the core chooses, and everything that answers it carries the same `id`. In process, messages are passed as objects. Over a socket, each message is one JSON object on one line, in UTF-8. A line may be at most 1 MiB.

### From the core to a plugin

| Message | Answer |
|---|---|
| `hello` | the plugin's own `hello` |
| `describe` | `described`, complete |
| `read` | `values`; with `after`, only values sampled after that time |
| `subscribe` | `update` messages until `unsubscribe` |
| `unsubscribe` | none; ends the subscription with this `id` |
| `act` | one or more `fate` messages. With `set`, `baseline` gives the setting as Thermaestro found it: what a fail-safe timeout in the route restores if the core stops responding. A plugin whose route has one arms it before the write, and drops a change it can't arm; a write armed for is sent only while the gateway still holds that arm (the Nibe plugin: in the gateway session it was armed in, never retried in another), and dropped otherwise. With `failsafe_required` true, the plugin writes the change only with the fail-safe timeout armed for it, and drops it otherwise, also where its route no longer has one: the core asks this for a value the house can't live with if it is left behind, such as a heating offset more than three steps from its restore value. The op `baseline`, with `params.value`, is a setting's baseline chosen anew, for that fail-safe timeout to restore from now on: nothing is written, the plugin refuses it unless the fail-safe timeout confirms the change, and the core sends it only where a unit's `transport` has `failsafe` `supported` |
| `write` | one or more `fate` messages: a person's change of one of the device's settings, a point under `x.<plugin>`, to `value` in the units its reads give. Sent only to a plugin whose `hello` lists the `write` feature, and only for a person, never for the planner |
| `notify.targets` | `notify.list`: where the plugin can send a notification, each target's `id` and, where it says, its `name`. Sent only to a plugin whose `hello` lists the `notify` feature |
| `notify` | `notified`: whether a notification for a person, `title` and `message`, was handed on to one of those targets, and if not, why (`detail`). Sent only for a person who turned notifications on |
| `series.get` | `series.data` |
| `series.subscribe` | `series.update` messages until `unsubscribe` |
| `rules.get` | `rules` |

### From a plugin to the core, unasked

| Message | What it says |
|---|---|
| `health` | the plugin's or a unit's state: `up`, `down` or `contended`; last traffic; counters; why a person must act; series whose publication is late |
| `device_event` | an alarm or warning from a device, and when it ends |
| `foreign_write` | another client wrote a datapoint, where the connection can observe it |
| `failsafe.triggered` | while the core was not responding, the route's fail-safe timeout was triggered for a `setting`: `restored` (to its original value), `skipped` (someone else's value was `found` there and left), `refused` or `no_answer`; `triggered` is when, where known, and `t` when the route's report came in. Sent at least once: a plugin stores a report until it is notified that the core has it, and the core takes one received twice as once. A change the core sent after the fail-safe timeout was triggered (or after `t`, where `triggered` isn't known) isn't the one a report is about. For `skipped`, the core releases the setting, and still restores it if an act of its own came after the value found. For `restored`, `put` lists every value the fail-safe timeout may have written: what its entry was armed with, and any the route sent it and can't say it holds no longer, such as a baseline the core sent and didn't take, the route's answers lost or the plugin stopped while awaiting them. Where one isn't the core's baseline, the core reads the setting, and restores its baseline where it finds that value, unless it has sent a newer change meanwhile |
| `described` | changed parts of the description, with `complete` false and no `id` |

### Fates

An `act` or a `write` is answered by its fates, in order: optionally `queued`, then optionally `sent`, then one final stage: `device_accepted`, `device_refused`, `dropped` or `unknown`. Accepted isn't applied: whether a change took is the core's to decide, using the controlled setting's `verify`, or for a `write` a read of the point.

The core may have several acts with a plugin at once, and doesn't assume they are carried out in the order they were sent: a `release` can be done before the `activate` sent ahead of it. Nor does it take an act it no longer waits for (cut short, the connection ended, the fate `unknown`, the core restarted) as one that won't happen. For 60 seconds such an act may still be done, whatever the device reads: a reading of the value it asked for says what the device has, not that the act came, as someone else may have set the same. So a setting restored in that time is restored at once, and is still to be restored: once the 60 seconds are over the core reads the device anew, and restores it again if the act came after all. Only `device_accepted`, `device_refused` or `dropped` ends that sooner. The same goes for a `write`, a person's change of a register: until it can't come any more, the core sends no act that touches its register. A block without a `held` point is in place for certain only once an `activate` was accepted with no earlier `release` still able to come; until then the core takes it as one to release and one to activate again, both. So a plugin must be done with an act, or have given it up, within 60 seconds of receiving it or of the last fate it sent for it, along with anything its connection has queued. An act whose turn comes too late for that ends with `dropped`, unless it restores something, which may always be done.

### Errors

A plugin answers a request it can't serve with `error`, with the code `version`, `unsupported` or `invalid`. Two requests have their own way to fail instead:

- a read of an unknown point answers with quality `unknown`;
- an act on an unknown controlled setting, or a write the plugin won't send, ends with fate `dropped`, saying why.

### Examples

These lines were produced by the message types themselves:

```json
{"type":"hello","id":1,"protocol":"thermaestro-cap","version":"0.17","role":"core","plugin":null,"plugin_version":null,"features":["subscribe","forecast","write","notify"]}
{"type":"hello","id":1,"protocol":"thermaestro-cap","version":"0.17","role":"plugin","plugin":"omie","plugin_version":"0.1.0","features":["subscribe"]}
{"type":"read","id":3,"points":["hp1/dhw/temp.top"],"after":null}
{"type":"values","id":3,"values":[{"point":"hp1/dhw/temp.top","value":52.3,"unit":"degC","raw":null,"t_observed":"2026-10-09T12:00:00Z","t_received":"2026-10-09T12:00:00Z","quality":"good","source":"measured","resolution":null,"why":null}]}
{"type":"act","id":4,"setting":"hp1/dhw/block","op":"activate","params":{},"baseline":null}
{"type":"act","id":4,"setting":"hp1/cs1/heating.offset","op":"set","params":{"value":-2},"baseline":1,"failsafe_required":false}
{"type":"act","id":4,"setting":"hp1/cs1/heating.offset","op":"baseline","params":{"value":0},"baseline":null}
{"type":"failsafe.triggered","t":"2026-10-09T12:00:00Z","setting":"hp1/cs1/heating.offset","outcome":"restored","found":null,"triggered":"2026-10-09T11:40:00Z","put":null}
{"type":"fate","id":4,"stage":"device_accepted","t":"2026-10-09T12:00:00Z","detail":null}
{"type":"write","id":5,"point":"hp1/x.nibe.47134","value":30.0}
{"type":"series.get","id":5,"series":"spot","from":"2026-10-09T12:00:00Z","to":"2026-10-09T12:00:00Z"}
{"type":"error","id":6,"code":"unsupported","detail":"not offered"}
{"type":"notify.targets","id":7}
{"type":"notify.list","id":7,"targets":[{"id":"mobile_app_pixel_8","name":"Send a notification via Pixel 8"}]}
{"type":"notify","id":8,"target":"mobile_app_pixel_8","title":"Thermaestro","message":"Bath was missed"}
{"type":"notified","id":8,"ok":true,"detail":null}
```

Times are ISO 8601 with a time zone. Fields with defaults may be left out.

### The JSON Schema

For plugins written in other languages, the JSON Schema of every message is [`src/thermaestro/cap/data/thermaestro-cap-0.17.schema.json`](../src/thermaestro/cap/data/thermaestro-cap-0.17.schema.json). It is generated from the message types:

```sh
uv run python scripts/make-capschema.py          # write it
uv run python scripts/make-capschema.py --check  # fail if it is out of date
```

The test suite fails if the checked-in copy differs from the types.

### Versions

The protocol is `thermaestro-cap`, version `0.17`. The core says `hello` first, and the plugin answers with its own, naming itself (`plugin`, matching `^[a-z0-9_]+$`) and its version. The versions must be the same: a plugin answers another version with error `version`, and the core refuses a plugin that answers with another. `0.11` renamed what was a lever to a setting (`Described.settings`, an act's `setting`), the kinds `hold` and `trigger` to `block` and `one_shot`, and the ops `engage` and `fire` to `activate` and `start`; `0.12` renamed a transport's `deadman` to `failsafe`, the message `deadman.fired` to `failsafe.triggered` and its `fired` to `triggered`; `0.13` renamed the node kind `addition` to `auxiliary`, and its points and settings with it; `0.14` renamed the fail-safe timeout's outcome `put_back` to `restored`; `0.15` added an act's `failsafe_required`; `0.16` added a block's `held`, the point that says whether it is in place; `0.17` added a controlled setting's `shadow_only`, why its connection lets it be in Shadow and not Active. Since `0.11` each version renamed what the one before it sends, or asked for what it can't keep, so a plugin and a core talk only at the same version. Up to `0.10`, a plugin speaking an older minor version still talked to a newer core: `0.2` added the provider description and the forecast fields of `SeriesInfo`, `0.3` the `write` message, offered with the `write` feature, `0.4` a node's `rating`, `0.5` the `notify.targets` and `notify` messages, offered with the `notify` feature, `0.6` a climate system's `offset_step_k` in its rating, `0.7` an act's `baseline` and the message saying what a fail-safe timeout did, for a route with one, `0.8` the `baseline` op, a baseline chosen anew for that fail-safe timeout, `0.9` that message's `put`, what the fail-safe timeout may have restored in place of the baseline, and `0.10` `put` as a list of every value it may have written, its entry's own included; a single value, as `0.9` sends it, is still taken.

## Running a plugin

A plugin implements the `Plugin` protocol in [`cap/plugin.py`](../src/thermaestro/cap/plugin.py):

```python
class Plugin(Protocol):
    name: str
    version: str
    features: tuple[str, ...]

    async def handle(self, request: Message, send: Send) -> None: ...
    async def events(self, send: Send) -> None: ...
```

It is run with `serve(endpoint, plugin)`, which:

- answers `hello`, checking the protocol and version;
- answers lines that aren't messages, and messages meant for the core, with `error`;
- runs each other request as its own task with `handle`, so a slow answer holds up nothing else;
- cancels a subscription's task on `unsubscribe`;
- runs `events` for as long as the connection lasts, for what the plugin sends unasked. If `events` raises, or the handling of a `subscribe` or `series.subscribe` does, the connection ends and the core starts the plugin again (below): a plugin that can't continue, such as one whose device closed the connection, raises rather than lingering connected and not responding. Returning from `events` ends nothing.

A subscription's `handle` runs for as long as the subscription lasts, sending updates, and is canceled when it ends.

### What the core does with a plugin

Once a plugin has said `hello`, the core:

1. asks `describe`, waiting up to 60 seconds, since a plugin may first have to identify its device. A plugin that describes itself only after a first fetch from a web service gives that fetch less time, so a slow service shows in its health and is asked again, rather than the plugin being restarted;
2. subscribes to every described point, and stores the values;
3. for each series, asks `series.get` from a day back to two days ahead, then `series.subscribe`. A series that fails is logged and asked for again a minute later; the others continue;
4. applies each partial `described` it receives, replacing changed items and dropping removed paths, and subscribes to the points and series it adds.

If a plugin fails or its connection ends, the core restarts the instance after a pause that grows from 1 second to at most 60, and records the failure in the audit log. A session that lasted a minute resets the count. One plugin failing never stops the others. The device events a plugin said were on end with its connection: started again, it sends what is still on.

### In process

A plugin package registers a factory under the entry-point group `thermaestro.plugins`. The entry point's name is the plugin's name, as an instance's settings refer to it:

```toml
[project.entry-points."thermaestro.plugins"]
omie = "thermaestro.omie.plugin:create"
```

The factory takes a `PluginContext` ([`core/plugins.py`](../src/thermaestro/core/plugins.py)) and returns the plugin:

- `instance`: the instance's id, which tells several instances of one plugin apart;
- `config`: the instance's configuration;
- `secrets`: the secret store, read by name; a setting holds a secret's name, never its value;
- `state`: a JSON object of the plugin's own, stored in the database across restarts.

The core connects to an in-process plugin through a pair of in-memory endpoints (`cap.pair()`), with the same messages as over a socket.

### A plugin is trusted

A plugin is software you trust with the whole installation. An in-process plugin runs in Thermaestro's own process, as its user: it is handed the whole secret store, not only the secrets its settings name, and can reach whatever the core can. An out-of-process plugin gets no settings or secrets from the core, but by default it runs as the core's own user, so it can read what the core can. What a plugin describes is checked against this interface and values against what is plausible, which gives structure, not isolation: a plugin can describe any controlled setting, and send any value. Install only plugins you would trust as you trust Thermaestro.

### Out of process

A plugin with no factory runs as its own process and connects to the core. The core listens only if the start-up file names a socket:

```toml
[plugins]
socket = "/run/thermaestro/plugins.sock"
```

On a Unix socket ([`cap/sockets.py`](../src/thermaestro/cap/sockets.py)):

- the socket sits in a directory only the service user can enter (0700, or 0750 for a group of plugins), and the socket file is created so only that user can connect;
- each connection's peer credentials are checked: by default only a process running as the core's own user is taken.

Where there are no Unix sockets with peer credentials, the core listens on TCP `127.0.0.1` instead. It writes the address and a new token to a connection file next to the socket path, with the suffix `.json` (`plugins.json`), readable by the service user only. The plugin's first line must be `{"type":"auth","token":"..."}` with that token; otherwise the core closes the connection without answering.

From Python, `connect_unix(path)` or `connect_tcp(connection_file)` gives an endpoint to pass to `serve`.

The core matches a connecting plugin to a waiting instance by the plugin name in its `hello`. The instance must already exist in the settings, naming the plugin. The protocol carries no settings or secrets: an out-of-process plugin brings its own. There is no page or API call yet that adds an instance of a plugin Thermaestro doesn't ship.

## A plugin, walked through

The simplest real plugins are the day-ahead price sources. [`omie/plugin.py`](../src/thermaestro/omie/plugin.py) fetches Spain's and Portugal's prices from a file OMIE publishes each day. It builds on two shared classes:

- [`seriesplugin.py`](../src/thermaestro/seriesplugin.py): `SeriesPlugin` describes one `site` node with no points and no controlled settings, holds the fetched intervals, answers `series.get` from them, and sends new intervals and revisions to subscribers. It answers `read` and `subscribe` with quality `unknown`, and `act` with fate `dropped`.
- [`dayahead.py`](../src/thermaestro/dayahead.py): `DayAheadPlugin` adds the fetching, in `events`: today's and tomorrow's prices at start, then again once the next day's are due, asking every ten minutes until they come, and backing off when the source fails. It sends `health` every minute, `down` with the reason when fetching fails, and lists the series as stale two hours after their publication time if tomorrow's prices still haven't come.

The OMIE plugin itself only says what the source offers:

- `name`, `version`, `root` (its node's path) and `label`;
- `series_infos()`: one series, `spot`, of kind `price` and role `energy.spot`, in the household's currency per kWh, VAT excluded, at 15 minutes;
- `provider()`: OMIE, its coverage, that no key is needed, and the attribution its legal notice asks for;
- `publication()` and `zone()`: when and in which time zone the prices come;
- `fetch()`: the intervals for the given days, from the source's file;
- `create(context)`: the entry point, which validates the instance's settings.

A plugin for a device is larger, since it describes nodes, points and controlled settings. The Nibe plugin is one; a small invented heat pump is in [`tests/capfake.py`](../tests/capfake.py), written for the conformance tests. It runs in process or, as a script, connects to a socket from its own process.

## The conformance test

[`cap/conformance.py`](../src/thermaestro/cap/conformance.py) plays the core against a plugin and lists what doesn't conform. It checks:

- `hello`, and that another version is refused with error `version`;
- that the answer to `describe` is complete and the tree is sound: every node's parent is described, every unit has an identity, no path appears twice, every point and controlled setting is on a described node, standard names are used correctly with their units and on the right node kinds, other names are under the plugin's own namespace, and every controlled setting's `verify` point is described;
- `read` of every point, with the described units; a read of an unknown point answers quality `unknown`; a read with `after` returns no value sampled before that time, nor one worked out from such a value, even where its answer came in after;
- an `act` on an unknown controlled setting ends with fate `dropped` and a reason;
- a subscription delivers an update and stops after `unsubscribe`;
- `series.get` for every series, with intervals in order and not overlapping; `series.get` and `rules.get` are answered with error `unsupported` where the plugin offers no series or rules;
- a message meant for the core is answered with error `unsupported`;
- what the plugin sent unasked: events only for described units, partial `described` messages only, no unasked fates;
- that every line was a message.

The only `act` it sends goes to a controlled setting that doesn't exist, unless you name controlled settings to try, so it is meant to be safe against a real device.

To check a plugin in another process, start the suite, then start the plugin so it connects there:

```sh
uv run python -m thermaestro.cap.conformance --unix /tmp/cap/plugins.sock
```

Options:

- `--tcp FILE`: listen on TCP `127.0.0.1` instead, writing the connection file;
- `--timeout S`: seconds to wait for each answer (default 5);
- `--wait S`: seconds to wait for the plugin to connect (default 60);
- `--tries JSON`: controlled settings to act on, such as `[["hp1/dhw/block", "activate", {}]]`.

It prints `FAIL` and the problem for each finding, then `conforms` or the number of problems, and exits with 0 if the plugin conforms.

From Python, `await conformance.run(endpoint)` returns the findings; an empty list means the plugin conforms. [`tests/test_cap_conformance.py`](../tests/test_cap_conformance.py) runs it in process and over both sockets.
