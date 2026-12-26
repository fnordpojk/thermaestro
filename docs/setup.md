# Setting up Thermaestro

This walks through a new installation: installing it, the first start, and the setup pages in the web UI.

## What it does today

Thermaestro reads. It connects to a Nibe pump, stores every value with its quality and its history, and shows them with electricity prices and weather forecasts. It can publish all of it to Home Assistant over MQTT. It also works out whether anyone is home, from an alarm, presence sensors and hot water drawn, and shows it (see [Whether anyone is home](#whether-anyone-is-home)); the house learns internal heat gains from it, and nothing heats less for an absence yet.

It doesn't change anything on the pump unless told to. Two planners run and decide what each setting should be, the rules and [the optimizer](optimizer.md), but every pump setting starts Off. **Setup → Control** switches each one to Shadow (decide and show what it would do, change nothing) or Active; so does [the API](api.md#controlled-settings-and-the-plan). What the household wants goes on the **Intents** page.

If you want to help with a model Thermaestro doesn't know yet, [the read-only probe](probe.md) makes a report to send with an issue.

## Installing

### With Docker Compose

This is the way to run it. [docker.md](docker.md) has the steps: the compose file, the first build, updates, backups and moving an installation.

### From source

For development. It needs [uv](https://docs.astral.sh/uv/) and git; uv fetches Python 3.13 if the machine doesn't have it.

```
git clone https://github.com/fnordpojk/thermaestro.git
cd thermaestro
uv sync
```

Thermaestro keeps its files in `/etc/thermaestro` and `/var/lib/thermaestro` unless told otherwise. To keep them in your home directory instead:

```
export CONFIGURATION_DIRECTORY=~/thermaestro-config STATE_DIRECTORY=~/thermaestro-state
uv run thermaestro run
```

## Where things live

| | Docker | Run directly | |
|---|---|---|---|
| configuration | `/config` (`./config` next to `compose.yaml`) | `/etc/thermaestro` | the start-up file, `thermaestro.toml` |
| state | `/data` (the `thermaestro_data` volume) | `/var/lib/thermaestro` | everything else |

The configuration directory holds only the start-up file, which Thermaestro reads and never writes. Without it, everything has its default:

```toml
[web]
listen = "0.0.0.0"
port = 8080           # HTTP
https = true          # also HTTPS, with a certificate of its own
https_port = 8443
http = "redirect"     # while HTTPS is on, plain HTTP sends to it; "serve" serves

[paths]
state = "/var/lib/thermaestro"

[history]
raw_days = 14         # samples as they came
aggregate_days = 400  # then 15-minute minimum, mean, maximum and last
```

The state directory holds what is set in the web UI or learned:

- `thermaestro.db`, the database;
- `secrets.json`, the tokens, passwords and keys you enter;
- `tls/`, the HTTPS certificate and its key;
- `audit/`, the audit log of every change;
- `maps/`, register maps converted from your own exports;
- `setup-code`, while there is no administrator.

The state directory must belong to the user Thermaestro runs as, and be closed to others (mode 0700, or 0750). Thermaestro won't start otherwise. Moving an installation is a copy of this directory.

## The first start

### The first administrator

Until there is an administrator, each start makes a setup code and logs it:

```
No administrator yet. Create one in the web UI with the setup code …; it works once, for 60 minutes.
```

`thermaestro setup-code` on the host prints it again, or a new one (`docker compose exec thermaestro thermaestro setup-code` in Docker).

Open the web UI at `https://<the machine's address>:8443` (plain `http://…:8080` sends you there). The **First administrator** page asks for the setup code, a user name, and a password of at least 15 characters. Saving creates the user in the Administrators group and logs you in.

A user can also be made on the host, without the web UI: `thermaestro admin create <name>` asks for the password. `thermaestro admin reset-password <name>` sets a new one, and enables the user if it was disabled.

### HTTPS

HTTPS is on port 8443, with a certificate the installation makes for itself. It names the host, `<host>.local` and `localhost`, but not the machine's LAN address. It lasts 825 days, and a start within its last 30 days makes a new one. No authority signed it, so the browser warns. Compare its SHA-256 fingerprint with the one in the log at start (the first time, before you log in), or under **System → Health**.

Plain HTTP on port 8080 sends pages and the API to HTTPS, so a password or a login cookie never crosses the network unencrypted. It still answers `/health` and `/ready`, and every request from the machine itself (the container's health check, `thermaestro status` run there). A setup that needs plain HTTP, such as a proxy in front of Thermaestro on another machine, sets `http = "serve"` in the start-up file; the login cookie is then sent over HTTP too, so the network between must be trusted. `https = false` turns HTTPS off, and plain HTTP serves everything.

Everyone logs in, also on the home network. Changes under some rights (users, secrets, plugins, switching controlled settings, and changing the pump's settings directly) ask for your password again if you last entered it more than 15 minutes ago.

## The setup pages

**Setup** in the menu has nine topics: House, Pump, External, Sensors, Prices, Weather, Control, Learned and From NibePi. Coming from NibePi, start with the last: it fills in much of the rest from NibePi's settings (see [Coming from NibePi](nibepi.md)). The topics can be done in any order, but some need others first:

- weather forecasts need the location, under House;
- sensors from Home Assistant need Home Assistant, under External;
- MQTT sensors and Home Assistant discovery need the MQTT broker, under External.

A good order is House (location), Pump, External, Sensors, then Prices and Weather.

### House

- **Location:** latitude and longitude with a decimal point, such as 59.33, and the time zone. The time zone is preselected from the browser. The location is for forecasts and the sun's position.
- **The location's climate:** the annual mean temperature and how far the warmest month's mean is from the coldest's. Thermaestro estimates the cold water's temperature from them. With Open-Meteo added under Weather, **Get it from Open-Meteo's archive** fills it in, and fills it in again when the location moves; otherwise enter it yourself.
- **About the house:** what heats each climate system (radiators, fan coils, underfloor heating in boards or grooves, floor heating in a concrete slab, or radiators with either), how well the house is insulated, whether the water comes from a private well or the municipal supply, the public holidays' calendar (a country, and maybe a region, such as `SE` or `DE-BY`) and which day of the week a holiday counts as, and what to do after a missed hot-water deadline. Thermaestro starts from these until it has learned the house: a concrete slab answers far more slowly than radiators (about 12 hours to their 2), so it plans earlier for it and regulates it more gently; underfloor heating in boards answers in about 3. An answer given as plain underfloor heating before the two were told apart was taken as a slab, and is marked to be checked.
- **From the documentation:** each hot-water tank's volume and each compressor's COP, which what heat costs is reckoned from, and what one step of a climate system's heating offset does. A pump's plugin gives them for the models it knows (Nibe's F1245: its 178 l tank, COP 4.47 at 0/35 °C and 3.51 at 0/45 for the 6 kW model, 2.8 making hot water), shown with where they come from. Otherwise enter them from the pump's documentation: the tank's liters, and the COP heating with the brine (or outdoor air) and supply temperatures it is stated for, usually 0 and 35 °C.
- **Rooms:** a name, the climate system that heats the room, and the room's own control (none, a simple thermostat, a smart thermostat, radiator valves, a zone controller, or unknown). A room's temperature is the mean of its sensors, or its reference sensor alone. It steers the heating, or is watched only: a room the heating doesn't reach, an unheated stairwell say, has its climate system's comfort range and is reported when below it, as every room is, but its temperature never moves the heat and nothing is learned from it. A climate system whose rooms are all watched only is steered as one without a room sensor; with no shift by price set for it, its heating offset goes back to its restore value. With Home Assistant connected, its areas can be made into rooms in one go.

### Pump

**The pump's connection** takes the pump's address and the protocol to use. **Save and connect** starts reading.

| protocol | for | what it needs |
|---|---|---|
| **NibeGW (plain)** | reading an F-series pump, or another Nibe model on the same accessory bus, through a NibeGW gateway such as [esphome-nibe](https://github.com/elupus/esphome-nibe): its settings can be tried out in Shadow, not changed | the gateway's address |
| **Thermaestro gateway (with a key)** | the same pumps, through a gateway that speaks the [Thermaestro gateway protocol](gateway-protocol.md): `thermaestro-gateway` from this repository, or the [esphome-nibe fork](https://github.com/fnordpojk/esphome-nibe) (branch `thermaestro-protocol`) | the gateway's address, and its pre-shared key: 64 hex digits |
| **Modbus TCP (an S-series pump)** | an S-series pump, which needs no gateway | the pump's own address, and its model chosen from the list |

The Thermaestro gateway protocol reports to Thermaestro what happened to each request it sends, and it carries the bus's timing and the gateway's health. Over plain NibeGW, Thermaestro only reads: plain NibeGW can't say whether a change reached the pump, nor when an answer was read, as one can come in late, so no change could be checked. Every setting can still be tried out in Shadow (see Control); to let Thermaestro change one, switch to a gateway that speaks the Thermaestro gateway protocol, and set the connection to it here. A setting Thermaestro changed through that protocol before a switch to plain NibeGW stays to be restored: nothing read over plain NibeGW says it is back, nor does a write it shows as another program's, as it can't say when that was made, so Control shows it as still changed until a gateway on the Thermaestro protocol reads it again.

**openHAB's NibeGW.** Its gateways forward the pump's answers without the requests the pump took, so Thermaestro can't tell which request an answer belongs to. Replace it with `thermaestro-gateway` on the same Raspberry Pi and adapter, or with the esphome-nibe fork on an ESP32. Both speak plain NibeGW on the usual ports at the same time as the Thermaestro gateway protocol, so whatever used NibeGW keeps working. openHAB's Raspberry Pi program turns on hardware flow control unless it is run with `-f`; if yours ran without it, start `thermaestro-gateway` with `--rtscts`.

The other fields:

- **Read port** (9999), **Write port** (10000) and **Control port** (10090): the gateway's ports, if it uses others. The control port is the Thermaestro gateway protocol's.
- **Modbus port** (502): an S-series pump's, if it answers on another one.
- **Local port** (0): where Thermaestro listens for the gateway. 0 picks a free one. esphome-nibe and the Thermaestro gateway answer where Thermaestro sends from, so they need nothing here. A gateway that always sends to a fixed port, such as openHAB's NibeGW, needs that port here.
- **Model:** a bus pump says its own model every 15 seconds, so leave it at "as the pump reports it" unless the name isn't recognized. An S-series pump's model must be chosen.
- **Brine, for the heat taken from the ground:** the pump doesn't measure the brine flow. With the flow from the installation's papers, the brine pump's speed it was measured at, and the brine mix, Thermaestro estimates the heat taken from the ground, and the heating COP is learned from that estimate (see Learned). Without papers, the brine pump's curve in the heat pump's manual, where it meets the pressure drop of the borehole's collector (its length and pipe), gives a fair estimate. Leave the flow empty for no estimate.

On an S-series pump, turn Modbus TCP on in the pump's menu 7.5.9. The pump answers only addresses on the local network. What Thermaestro reads from an S-series pump comes from Nibe's documents, and hasn't been checked on a real one yet.

**LOG.SET:** an F-series pump sends up to 20 registers listed in a LOG.SET file by itself, twice a second, so Thermaestro needn't ask for them one at a time. Download the file for your model, copy it to a USB stick and load it in the pump's USB menu (7.2). Pumps are particular about sticks: those larger than 4 GB, or made in about the last 15 years, often aren't accepted. Everything works without it, more slowly. `thermaestro nibe-logset F1245 LOG.SET` writes the same file on the host.

The pump's values are then on the **Pump** page: the everyday ones, the settings read from the pump, and diagnostic values.

### External

- **Home Assistant:** its address, such as `http://homeassistant.local:8123`, and a long-lived access token, made in Home Assistant under your profile, Security. Thermaestro reads the entities you choose through Home Assistant's WebSocket API. **Save and choose entities** continues to the list. In Docker, addresses ending in `.local` don't resolve; use an IP address or a name your DNS knows.
- **MQTT broker:** address, port (1883), user name, password, and TLS.
- **Home Assistant discovery:** with **Publish to Home Assistant** ticked, Thermaestro and the pump appear in Home Assistant as devices, through the MQTT broker. They carry the rooms' and the outdoor values, the electricity price, the pump's values, and how the plugins are doing. The pump's settings and diagnostic values come disabled; enable those you want in Home Assistant. Nothing is accepted back. The options:
  - **Language of the names:** English, Swedish or German;
  - **Also each sensor's own values**, which Home Assistant may have already;
  - **Discovery prefix** (`homeassistant`), as set in Home Assistant's MQTT integration;
  - **Topic prefix** (`thermaestro`), where the values go.

### Sensors

Sensors from outside the pump, each placed in a room, outdoors, or elsewhere.

- **From Home Assistant:** tick the entities to read, then give each a name and a room. Each picked value becomes a sensor.
- **Add an MQTT sensor:** a name, the topic (such as `zigbee2mqtt/bedroom`), and the JSON field holding the value; leave the field empty if the payload is the number itself.
- **An electricity meter on a heat pump's supply**, where there is one (most pumps have none): an MQTT topic or a Home Assistant entity measuring energy, with "On the supply of" set to the pump. A meter that counts pulses gives its counts per kWh (a raw count of 10000 per kWh: `10000`); an entity in kWh, or in Wh as Home Assistant says, needs none. A counter is stored at most every 10 seconds, and one that starts over from 0 is read as such. Once it has counted faster while the compressor runs than while it is idle, the compressor's draw and each hot-water charge's electricity are read from it (see Learned).

Each sensor also has:

- **Measures:** what it measures;
- **Where:** in a room, outdoors, or elsewhere, and which room;
- **the room's reference:** this sensor alone gives the room's temperature;
- **Calibration:** added to each value;
- **Stale after (minutes):** when a value stops counting. Leave it empty and Thermaestro learns it from how often the sensor reports, between 60 and 720 minutes. An on/off sensor or an alarm from Home Assistant reports only when it changes: it counts for as long as Thermaestro is connected to Home Assistant, however long it stays the same, unless Home Assistant says it is unavailable or unknown.

A burglar alarm in Home Assistant (an alarm panel) can be picked like any other entity, placed elsewhere: its state is shown and stored (disarmed, armed for the night, armed away, and so on).

**Outdoor references** picks the outdoor sensor that counts for each quantity: forecasts are checked against it. Only sensors placed outdoors are offered. Without one for temperature, the pump's outdoor sensor is used.

### Prices

What one more kWh costs is a stack of layers: the spot price, the supplier's adders, taxes and grid fees, and VAT. Thermaestro adds them per 15 minutes, and refuses a stack that counts something twice.

1. **Spot price:** choose your bidding zone and **Show its sources**. Thermaestro suggests a source for the zone and, where there is one, a fallback for a day the first has none. Every zone of a country takes its prices from the same source. Saving sets up the source and adds the spot layer to the stack.

   | where | suggested source |
   |---|---|
   | Sweden | Beneficial Apps' Nordic price site, elprisetjustnu.se (15 minutes) |
   | Norway, Denmark, Finland | Energy-Charts, with Beneficial Apps' Nordic price site (hourly) as the fallback |
   | Spain, Portugal | OMIE |
   | other countries | Energy-Charts; in a country where some of its zones are for private use only and you have entered an ENTSO-E token, ENTSO-E first |

   Where Energy-Charts' prices for a zone are for private and internal use only, the page says so. Tibber, with your token, comes first in the countries it sells in; ENTSO-E, with your token, is offered for every zone.
2. **Tibber:** a personal access token from developer.tibber.com. It gives your home's prices per 15 minutes, the spot price and what Tibber charges with VAT. Thermaestro asks Tibber for prices only, never for your name, address or consumption.
3. **ENTSO-E:** the bidding zone, the currency, and a security token of your own. Register on the ENTSO-E Transparency Platform, then ask its helpdesk for access to the API. Prices in euros are converted at the ECB's reference rates.
4. **Octopus Agile:** for a household in Great Britain on Octopus Energy's Agile tariff, choose the region, then add its unit rate as a layer.
   **Denmark:** **Show the grid companies** lists every grid company's household tariff from Energi Data Service (Energinet's open data, no account); pick yours. Thermaestro then reads its tariff hour by hour (with any rebate on it), Energinet's transmission and system tariffs, and the electricity tax, and adds each as a layer where no layer has its role yet. Nothing about the house is sent.
5. **Grid rules:** your grid company's rules, entered by hand from its price list.
   - **A time-of-use price:** a base price per kWh, and the prices that apply instead at some times (months, working days or weekends, hours). The first that holds applies. It becomes a layer of the stack by itself, and counts as the grid fee.
   - **A power charge:** when power counts, how it is measured (per 15 minutes or per hour), how many of the month's highest intervals are averaged, whether on different days, and the price per kW (shown with the rule; the planner doesn't reckon with it). While it is in force, in its window, the planner keeps the house under the month's highest intervals so far, so a new one doesn't raise the bill. That needs the house's power from a meter (a `grid.import.power` sensor, in W or kW), and a rule that says how it is measured and how many intervals count. An interval's power is its mean over time, as its energy is billed; one the meter's readings cover less than half of (the meter or Thermaestro down) isn't counted.
   - **A subscribed power:** the most the house may draw; the planner keeps under it.
   - Leave a field empty when the grid company doesn't say: the rule lists it as not given. Working days leave out public holidays, from the calendar chosen under House. A rule's clock is civil time, or normal time all year where the grid company measures so. A rule that is paused, announced or withdrawn is stored and charges nothing.
6. **Layers:** add the series the sources offer, or fixed amounts per kWh for the supplier's charge, energy tax, a flat grid fee, levies or subsidies, each with or without VAT. Leave out no part of what a kWh costs, flat ones included: the planners count how much electricity a plan uses, not only when, and a kWh priced too low makes using more look cheaper than it is. The prices page and Setup → Control say what is missing.
7. **VAT:** the rate in percent, and the layers it is charged on.

The **Prices** page shows the result.

### Weather

Forecasts for the location, which must be set first, under House.

**Add a provider:**

- **MET Norway:** the forecast behind Yr, for the whole world. Thermaestro derives sunlight from its cloud cover.
- **SMHI:** Sweden's forecast, for the Nordic and Baltic countries only. Thermaestro derives the dew point, and sunlight from its cloud cover.
- **Open-Meteo:** many national and global models through one service, sunlight included, with a model to choose. Free for non-commercial use.
- **Home Assistant:** a weather entity's hourly forecast, to stand in while the chosen provider has none. Offered once Home Assistant is connected.

Several can run side by side. **Which provider for what** sets the main provider, a fallback, and another provider for any quantity. **What each provider gives** lists each one's quantities, steps and reach, and its terms. After some days, the **Weather** page shows how each has done at this house.

### Control

Each setting Thermaestro could change, by part of the pump: the heating offset of each climate system, the hot-water mode, blocking hot-water charges, one extra charge, the auxiliary heater's stop temperature and power, and the pool's where there is one. Each is:

- **Off** (the start): Thermaestro reads and plans, and changes nothing.
- **Shadow:** it decides as it would in Active mode, shows what it would have done at the bottom of the page, and changes nothing. **Shadow vs the pump** (linked there and from the Plan page) sets each decision alongside what the pump showed at that moment, to compare with what the pump did meanwhile, by itself or as another program such as NibePi set it: a chart per setting over the last day, week or 30 days (the pump's line and shadow's steps; a block or a start as bands), the decisions in a table by setting and day, and a CSV download of the same.
- **Active:** not offered over plain NibeGW, which only reads; the setting says so, and Shadow works there as anywhere. Active makes the change, reads it back, changes a setting, a block or a boost at most once every 15 minutes (protecting a minimum temperature never waits, nor does putting one back, except the heating offset, below), and restores the original value when Thermaestro stops (except a block or a heating offset the gateway's fail-safe timeout covers, below), when the room sensor a setting rests on goes quiet, or when the planner stops answering. A setting counts as restored only once the pump reads back its original value. One it can't restore yet, with the pump out of reach, refusing or not answering, is tried again until it is, even with the planner stopped or the setting switched to Off or Shadow meanwhile (Shadow decides on it again once it is restored), and it is an event until then. Switching a setting to Off or Shadow restores whatever Thermaestro still has changed on it, also when it shows Off already. Switched back to Active before that is done, what is still to come of it ends, and the planner decides on the setting as it then is; a restore made for another reason, such as a room sensor gone quiet, goes on. A switch cut short before its restore (the browser closed, the connection lost) is finished by Thermaestro itself, within seconds, and a change the planner was making just then isn't sent, or is undone. A setting whose plugin is down or removed can still be switched Off, and is restored once its pump is back. One left changed at a restart that its plugin no longer describes, or that isn't read, is waited for in the same way, and is an event once it is overdue. The Control page says how each setting stands: changed and to be restored, being restored, not restored yet, or not known, and what the pump was last read to have. Should the audit log fail to record the switch, the setting is restored all the same, and then the error shown. A change whose fate Thermaestro doesn't know, because the connection ended or no answer came, is resolved by the pump's next reading: taken, or changed by someone else, which releases the setting. That it didn't arrive, or that someone else's change stands, is taken from a reading only a minute later, also across a restart, as the gateway may still have it; should it arrive meanwhile it is restored like any other. A block taken out of Active in that minute is released at once, and looked at again when the minute is over. So too a setting released because someone else changed it: should a change of Thermaestro's arrive after theirs, it is restored to the original value, not to theirs. Until then nothing is decided from what the pump read before: restoring the setting, or changing it again, first reads the pump anew, and waits while it can't be reached. The hot-water block has no value of its own to read back; whether it is in place is read from the start temperature it lowered, whichever mode the pump is in now: right after each release, right after a write whose fate isn't known, and before each round of the planner. The pump answering that it took a release isn't taken as done: the block counts as in place until a reading of that start taken since shows it restored. A release not kept is asked again: at the next round in Active, and, when the block is being put back (taking it out of Active, Thermaestro stopping), until it is. When the hot-water mode changes, the block is moved to the new mode's start: released, then activated again, the move tried again before each round until its release is read. So too when Thermaestro starts with the pump in another mode and the block still on the start it lowered, including a block whose release the pump accepted before the stop without restoring that start. A block that isn't as Thermaestro had it (a write didn't take, or someone put the start back) is an event, and the planner releases it again, or activates it again once 15 minutes have passed since its last change. One cut off by a crash or a power cut is checked against the pump on the next start, with a reading taken since the start (a reading sent then may have been taken before), and restored. Should the pump be another by then (another model, firmware or serial number), the setting is released rather than given the old pump's value.

Switching needs the password again. A setting the pump has a built-in feature for (its hot-water schedule, Smart Price Adaption) asks you to confirm the feature is off first: two controllers on one setting fight. The heating offset also needs the pump's built-in room control off, which Thermaestro reads from the pump itself: with it on, the pump corrects an offset by itself, so nothing is shifted by price, and the Plan page says so. A setting someone changed elsewhere (the pump's menu, NibePi) is released and never written over; **Keep the change** takes control of it again from there. It keeps the change the page showed: should the pump, read again as you click, have another value by then, or not be readable, the page says so and nothing is kept. Over plain NibeGW, which can't say which reading an answer belongs to, no change can be kept.

**Restore value** is what a setting is restored to: at first the value Thermaestro found, or a value you choose, such as your usual heating offset rather than whatever another program last left it at. It needs the password again too.

Each heating decision's reason says why, then what the change does to the house, with the heating offset's values in brackets: "Hall is 21.1 °C, above its 21 °C; a little less heat (heating offset -1 → -2)". "Much" more or less heat is a change of three steps or more; "the heating offset stays at +2" where nothing changes. The first value is the offset in place before the decision. In Shadow that is the offset Shadow would have in place, which may differ from what the pump runs if another program sets it.

One change moves the heating offset at most three steps, whichever planner makes it, and so does putting it back while Thermaestro runs (the room sensor gone quiet, prices missing, control paused, the planner not answering): an offset further away gets there over the next changes, a quarter hour apart, never in one jump. Stopping Thermaestro leaves the offset where it is when the gateway's fail-safe timeout covers it (below), so after a restart the planner moves it on from there. Behind a gateway without the fail-safe timeout the offset is never more than three steps from its restore value, and is put back in one change.

**Only what can be left behind.** The pump keeps each setting as it was last set, also while Thermaestro is stopped, so the planners keep to values the house can live with until someone restores them:

- Behind a gateway without the fail-safe timeout, the heating offset moves at most three steps either way from its restore value. Left behind, it is a few degrees of water from what the house runs on. A house that needs more to stay in its comfort range has its heating curve set too low or too high (menu 1.9.1). Behind a gateway with the fail-safe timeout (below), the gateway restores the offset, and it may use the pump's whole range.
- Blocking charges doesn't block the pump's periodic hot-water increase, its legionella protection: the pump starts it on its own schedule (menu 2.9.1), not by the start temperature a block lowers, and runs it to its own stop temperature. Charges are blocked only while it is on and runs at least every 7 days: a blocked tank is heated through only by it. Set further apart, or off, every block is released, and the Events page and the block's row on the Plan page say so.
- Behind a gateway with the fail-safe timeout (below), blocking hot-water charges lowers the start temperature to 15 °C, and a block lasts as long as the planner keeps it: the planner releases it near the minimum temperature, and should Thermaestro stop, the gateway restores the start after 15 minutes.
- Behind a gateway without the fail-safe timeout, blocking lowers the start temperature to 35 °C, no lower: the pump still charges once the tank has fallen that far. Charges are blocked only in expensive hours, three hours at most, also across a restart, and only while the tank's top is more than 5 °C above its minimum temperature; no block begins again until the pump has charged.

**Hot water as thermal storage,** behind a gateway with the fail-safe timeout. With shifting by price on and prices, the rules block the hot-water charges the pump starts by itself while the tank's top is more than 2 °C above its minimum temperature, and release them where the charge sensor is below the current mode's start: the pump then charges, to that mode's stop. The mode you set at the pump is how full a charge makes the tank.

When charges are released depends on what has been learned about the tank. Once its standing loss and its draws are both validated (**Setup → Learned**), Thermaestro plans ahead: it works out when the top will come within 2 °C of the minimum temperature, from how fast the tank loses heat and what the household is expected to draw, and releases charges in the cheapest hour before then, over all the published prices. A tank that stays warm while prices are known isn't charged. Until then, charges are released in a cheap hour (among the cheapest quarter of the published prices from 12 hours back to 12 hours ahead), but not during an away; and the tank is judged by the mean of its top and its charge sensor, not the top alone: a tank warm at the top over cold water below has little left to give, so its charges are released once that mean is within 2 °C of the minimum temperature.

Charges are also released within 2 °C of the minimum temperature and for a hot-water time. A charge planned ahead, for the minimum or for a hot-water time that *should* be ready, is planned in the cheapest time outside quiet hours; one that *must* be ready takes the cheapest time, quiet or not. No release happens while the house's load and the charge would be over its power limit: the charge waits, and the next round plans it again. A charge under way is let finish before charges are blocked again.
- The auxiliary heater is kept off by its stop temperature at −15 °C, no lower: in real cold it still helps.
- A pool is blocked by its start temperature at the bottom of its comfort range, never by switching its heating off.
- However far the heating offset is raised, a climate system's supply stays at or below its own highest supply temperature (menu 5.1.2), and at or above its lowest (menu 1.9.3). Thermaestro reads both, shown with the pump's values, and never writes them. Set the highest for what the floor takes: underfloor heating is usually 35 to 45 °C, and laminate on boards about 35 °C.

**If Thermaestro stops.** The pump keeps each setting as Thermaestro last set it, within the limits above. Once Thermaestro starts again, it checks every setting it had changed against the pump and restores it. A setting someone changed meanwhile is released instead. It plans again once the plugins are up and the readings the plan rests on have come in (the hot-water tank's top, and what each setting in Shadow or Control is read back by and depends on), or after five minutes with what there is.

Through a Thermaestro gateway with a key (`thermaestro-gateway` with `--state-file`, or the esphome-nibe fork on an ESP32), the gateway restores them itself: Thermaestro arms its fail-safe timeout with each change, and once Thermaestro has been offline for 15 minutes (stopped, crashed, or cut off from the gateway), the gateway restores each setting to its original value, as long as the setting still has the value Thermaestro wrote. A setting someone changed meanwhile is left as it is. The timeout is Thermaestro's own: another program talking to the gateway, such as `thermaestro rig`, doesn't keep Thermaestro's settings from being restored. When Thermaestro comes back, the gateway notifies it of what it did, and the Events page says so. The Control page marks each setting the gateway covers. A change the gateway doesn't confirm it can restore isn't made, and a restore value you choose there is armed at the gateway too; one that can't be stays as it was. If the gateway's answers are lost just then, it may still restore the setting to the restore value you chose; when Thermaestro returns, it checks the setting and sets the restore value it stored. A gateway without it can't do this; there, the settings stay as Thermaestro left them until it starts again.

Stopping Thermaestro, for a restart or an update, restores what it changed, each setting in one change, with two exceptions where the gateway's fail-safe timeout covers them. A hot-water block is left activated: released, the pump would start the charge the block was keeping off, whatever the price that hour. The heating offset is left where it is: put back, it would jump by as far as the plan had moved it, and after the restart jump again or walk back. Should Thermaestro stay offline, the gateway restores each after the 15 minutes. Once Thermaestro is back, the planner takes control of them: it releases the block if it no longer wants it, and moves the offset on from where it is. It decides only once it has looked at the pump since the pump's connection came back, so a planner that started first doesn't release a block it couldn't see yet; should it not decide within the watchdog's period, the setting is restored to its original value, the offset three steps at a time. Shadow does the same with what it would have left: it stays as Shadow had it, unless Thermaestro was offline longer than the 15 minutes, when the gateway would have restored it. The audit log records it as `setting.left`.

To restore the settings by hand, use the pump's menus. They are listed here as on an F1145 or F1245; other models' manuals name them alike. Note the values while Thermaestro runs, since its pages are gone while it is stopped:

| Setting | Menu | Restore value |
|---|---|---|
| Heating offset | 1.1, temperature | What the Control page shows as "Restore value" |
| Hot-water block | 5.1.1, the current mode's start temperature | The hot water's start temperature among the pump's values: while charges are blocked, it shows the one to restore |
| The auxiliary heater's stop temperature | 4.9.2, stop additional heat | "Restore value" |
| The auxiliary heater's most power | 5.1.12 | "Restore value" |
| A pool's start and stop temperatures | 4.1.1 or 4.1.2, pool | "Restore value" |

A setting restored by hand is a change made elsewhere: Thermaestro releases it, and **Keep the change** takes control of it again.

On a plain NibeGW gateway, the page also says that Thermaestro only reads there, and that the gateway's write port lets anyone on the network change the pump's settings. To close it, use a gateway that speaks the Thermaestro gateway protocol, give it a key, and turn its plain write port off: Thermaestro's writes then need the key. A key alone doesn't close the plain port; `thermaestro-gateway` turns it off when it has a key, other gateways may not.

The page shows the day's changes against the planner's budget (about 50 a day).

**Which planner drives:** the rules, or [the optimizer](optimizer.md), which plans the next two days at once from what Thermaestro has learned. Both decide every slot; the one chosen drives, and the other's decisions are stored alongside it on the Plan page. The optimizer drives only the intents whose learned models have been validated, and the rules the rest; the page lists what it covers and why the rest is left to the rules. Switching needs the password again, and Thermaestro never switches by itself.

### Learned

What Thermaestro has learned, and what it learns from. Learning only watches: it never changes anything.

**What it learns from** lists each value learning would use, and whether it can: a value a pump offers isn't always a measurement, since some answer 0, or the same value forever. Each one must first have behaved as its quantity would over the last week:

- recorded for at least a day, with good values, and changing where its quantity changes;
- in step with the values it goes with: the compressor runs only while there is a demand, the tank warms during hot-water charges, the supply is warmer while the compressor heats the house, and the house's power is higher while the compressor runs.

Each is **Usable**, **Not usable on this pump** (with what was observed, such as "Always 0 in the last week"), or **Not observed enough yet** (no hot-water charge in the week, the auxiliary heater never running). One that isn't usable is left out. A week that shows nothing doesn't undo an earlier validation: the auxiliary heater may run only for the periodic hot-water increase and on the coldest days, so it stays usable, with when it was last observed. The check runs every hour, ten minutes after a start the first time, and **Check now** runs it at once.

**Hot water, the last week** counts the draws and charges read for each hot-water tank, and the days passed over because its readings had a gap. Once a day is over, it is read from the tank's two temperatures and the pump's demand:

- a **charge** is the demand on hot water for ten minutes or more; during one, and for 15 minutes after, the charge sensor shows the charge rather than the tank, so it isn't read. A day whose last charge is still going an hour after midnight is read once the charge has ended and the tank has settled (up to 12 hours on), so the charge is kept whole. A charge whose stop wasn't observed, because the readings broke off while it ran or it was still going 12 hours on, is counted, but where it ended and how warm it left the tank aren't learned from (the ceiling, the COP);
- the **standing loss** is how fast the tank cools between charges, from its typical (median) hour outside them: the small falls the taps make in most hours count as part of it, while the larger falls of draws, in a few of the hours, barely move it;
- a **draw** is a fall faster than that, by more than the tank's own quiet noise. A draw that makes the pump start a charge counts up to the charge. Its size is in degrees of the tank: how far it takes the mean of the two temperatures down;
- the **week**: what is drawn in each hour of the week, learned day by day. A public holiday counts as the weekday chosen under House. Where the location's climate is known (Weather), a draw is compared across seasons at the year's mean cold-water temperature, from the water source answered under House;
- **by kind of day**: alongside the week, what is drawn on a day at home, a day away, a day of leaving and a day of coming back, each day labeled from whether anyone was home in its waking hours (07:00 to 22:00; see [Whether anyone is home](#whether-anyone-is-home)), and, where it helps, working days apart from free ones (weekends, and public holidays as chosen under House). At a moment, for each three hours of the next two days, it gives how much will have been drawn by then in nine cases out of ten: each day ahead taken as any of the last eight weeks' days of its kind. A kind observed on fewer than three days takes every day. A second version takes only the last two weeks' days of each kind where there are three or more, so a change in habits (children home from school) is followed within days; each version, and telling working days from free ones, is retained only where it scores better. Each day ahead is away while an **Away** asked for lasts, a day of coming back when it ends and at home after it, as the heating's plan expects; otherwise as whether anyone is home was last concluded. It is evaluated each day, as at each midnight of the last two weeks, on the two days after, from only what was known by that midnight (the day just ended is read only after it, so it isn't among the days taken, and the week is taken as it stood then), by how far its line was off (a line too low counting nine times what one too high does, as a cold shower costs more than a little heat kept), against the week, a flat guess, the same days a week before and the last seven days' mean; how often the draws stayed within it is shown alongside, by kind of day. Once it is better than the best of those by the same margin as every model, the planner plans the tank with it instead of the week;
- the **ceiling**: the warmest the top has reached at the end of a charge, the pump's periodic increase left out. The periodic increase is told by its own stop temperature, not the mode's, which changes with the mode. While Thermaestro runs, it observes the periodic increase as it happens, from the charge sensor reaching that stop. The rules count on the next one to heat the tank before a hot-water time.

Days already recorded are read at once, as far back as the raw history goes (two weeks unless set otherwise). A day whose readings stop for more than an hour, Thermaestro or the pump's connection down, is passed over rather than learned as a day with nothing drawn; the compressor's days likewise. The tank is learned only once its top, its charge sensor and the pump's demand are usable.

**The house**, per climate system, is learned too, once a day is over, from the median of its rooms with a sensor (so one room kept differently, or with its sensor in a cold spot, doesn't pull it), an outdoor temperature (the outdoor reference, else, for any hour it misses, the pump's outdoor sensor), the system's water (the mean of its supply and return) and the sun and wind as forecast. Hours with a fireplace on, a room aired (a window open, or a fall of a degree within ten minutes) or the pump's heating stop keeping heating off are left out. A house is two parts: the air in its rooms, which follows quickly, and its walls and floors, which change slowly. What comes out:

- **how fast the house loses its heat**, its time constant: with no heat, how many hours it takes to lose most of a degree above the outdoor temperature;
- **how long the heating takes to show in the rooms**: once validated, the planner aims a change of comfort that many hours early, instead of the setup answer's.

A climate system takes its heat in over hours, not at one delay, so the model is three fits: the one that follows best, and the best at the next two delays, their predictions averaged. The delay shown is the best fit's.

It is evaluated by following the rooms six hours ahead from each hour of its last week, against assuming they stay as they are. Only six hours in which the heating water or the outdoor temperature changed by 1 °C or more are compared: where neither did, the rooms staying as they are is right by construction. Six hours with one left out (a room aired) aren't compared either, so a week, with the household's working days and free days in it, gives enough to evaluate by where two days of airing a room or two a day may not. Nothing is claimed while the heating has only followed the weather (what it gives and what the house loses can't be told apart then) or while the rooms have hardly moved; and a fit is only searched for with a time constant of 3 to 500 hours, a house's. While the heating stop keeps heating off half the time or more, a model that had been validated is retained, frozen, and still used; once heating is back, it stays in use until there are hours enough to evaluate it again.

**Internal heat gains**: people, cooking and computers warm a house too, so an empty house cools more than a model learned with someone always home expects. Alongside the house model, a second one has that heat as a term, learned from the hours whose occupancy is known (see [Whether anyone is home](#whether-anyone-is-home)): each hour from what was concluded by then, an absence from when it began, so a day labeled at home until an absence was concluded counts as away once it is. Before Thermaestro concluded anything, the hot water drawn that the tank's learner stored is assessed by the same rules, each conclusion counted as known only once the day it rests on was read (an hour after it ends); a day the tank wasn't read isn't known, nor is what follows it until a draw or a day's quiet, and an absence is never dated back into it. An hour not known is left out, and nothing is learned before some hours had nobody home. It is evaluated on the same last week as the house model, against both the rooms staying as they are and the house model, with the hours with time away and those at home shown apart; it is used instead only once it is better than the house model by the same margin, with at least six of its comparisons with time away. **What it has learned** shows how much warmer the household keeps the rooms. A plan with it expects whoever was last concluded home or away to stay so, and the household away while an **Away** asked for lasts, home after it.

**The pump's curve**, per climate system, is learned from the same days, with or without a room sensor: how the supply temperature the pump calculates follows the outdoor temperature and the heating offset, every hour the pump may heat, however short its runs (a pump that doesn't report its calculated supply: the supply measured in the hours the compressor heated the house for at least half the hour), that is, how many degrees one step of the offset adds. It needs the offset to have stayed at two values or more for 12 hours each, as moving heat by price does, and is evaluated on its last four days against the curve alone. Where nothing has moved the offset, what a step does is taken as the pump's maker documents it (2.5 °C for Nibe's pumps, as their installer manuals state), and only the curve's slope is learned, evaluated against a supply that doesn't follow the outdoor temperature. Once validated, a climate system without a room sensor whose heating takes two hours or more to show (radiators, or anything slower, by the answer under House) heats ahead of the weather: the offset is set now to what the curve would need for the outdoor temperature forecast that many hours ahead, by at most three steps, added to the price shift and kept within the household's bound for that system. It is never raised during quiet hours or over a power limit.

**The heating water**, the mean of the supply and the return, is learned over every hour the pump may heat, running or not: how it follows the outdoor temperature and the offset, how much of it carries over from one hour to the next (a slab holds its water for hours), and how much warmer the supply runs than it while the compressor heats. The house model is driven by this water, so the optimizer steers the rooms through it. It is fitted on following the water six hours ahead, as the optimizer follows it: a slab's water barely moves in an hour, and fitted only an hour ahead it can come out holding nearly all of it, with an offset step worth twice what the curve gives, so that the optimizer would believe the floor can hardly be warmed ahead. It is evaluated the same way on the last four days, against the same fit without the offset.

**The compressor's electricity**, per pump, is learned from the house's power reading once a day is over. When the compressor starts, the house's power rises by what it draws, its circulation pumps with it; when it stops, it falls by as much. Each step is the mean over five minutes after the start or stop less the five minutes before, the minute and a half right at it left out; a start or stop with another one, or the auxiliary heater, within six and a half minutes isn't read. The draw is the median of the last four weeks' steps, for heating, making hot water and heating the pool apart, each once observed ten times, so the household's own load coming and going doesn't count. It is evaluated on the last two days' steps against the 2 kW the planner otherwise reckons a hot-water charge draws; once validated, the planner uses it instead, to keep a charge it starts under a power limit. How often the compressor starts is shown too, as the mean of the last seven days. Where an electricity meter on the pump's supply is set up (under Sensors; most pumps have none), the draw is read from that instead, once there are enough stretches: the energy it counted over each stretch the compressor ran on one purpose (heating, hot water, the pool), from ten minutes on, its first two minutes left out, less what the pump draws while idle. Between two of the meter's readings it is taken to rise evenly. With no household load in it, and switches from heating to hot water counted too, it needs far fewer days; it also shows what the pump uses a day, and how much of it while the auxiliary heater ran. Both need the compressor's state, the pump's demand and a power reading (an electricity meter on the pump's supply, or the whole house's) to have passed their checks.

**The COP**, per pump, is how much heat a kWh of electricity gives, described as a share of the ideal (Carnot's) between the brine coming in (the outdoor air, for a pump without brine) and the water made: Nibe's own figures for the F1245 come to about half of it. It starts from the documented figures (under House) and is learned once the compressor's draw has been validated, each day once over:

- **making hot water**, from charges with no draw near them and an observed stop (a charge whose tank got less heat than the electricity counted had one, which the tank's sensors couldn't see while it warmed): the tank's rise (the mean of its two sensors, from readings each took once it had settled 15 minutes after the charge; a charge is left out where either sent none in the ten minutes after, before the next charge or a draw began, and within the day, where its draws were looked for: one that settles after midnight, or on a day the tank's learner passed over for a gap or didn't read, is left out) times its heat per degree, plus its standing loss, against the electricity a meter on the pump's supply counted, or where there is none, what the compressor drew while it ran on hot water;
- **the brine**, from the same charges: what didn't come from electricity came from the ground, so the brine's heat per degree of its drop, its flow in effect, is measured without knowing the brine pump's flow;
- **heating**, from the hours the compressor heated the house, once the brine has been validated: the ground's heat from the brine's drop, plus the draw, against the draw. A pump without brine (air to water) has nothing that measures its heat: its heating COP stays as documented or entered, and its hours are read for what the radiators or floor give. A pump without a tank of its own has its heating hours read the same.

Where a brine flow is entered for the pump (under the pump's settings), the heat taken from the ground is estimated from it, and that estimate is each heating hour's heat from the brine instead: the brine's W per kelvin then comes from the entered flow, as the hours show it, not from the charges. Each is evaluated on every charge or hour from the ones before it only, against the documented figure (or, with none, the median observed). As the tank's heat is reckoned from two sensors, the COP read from it can come out a little low. The COP is stored for the optimizer; the brine can be pinned in W per kelvin.

**What the radiators or floor give**, per climate system with a room sensor, in kW per degree of water over the room, and **what they store**, in kWh per degree of their own water: what heating the house costs. A slab in the floor stores many kWh per degree, and heats the rooms with them as it cools; radiators store little. Nothing measures the heat, but in the hours the compressor heated it can be worked out, from its electricity (as metered, else the draw times how long it ran) and its COP there; in the hours it didn't heat at all, it is none. They are learned only where the pump heats one climate system, since the heat can't be split between two, and evaluated on the last four days against the mean heat of the hours before. The output can be pinned.

**A pool** is learned from its temperature, the outdoor temperature and the hours the compressor ran on it, once a day is over: how many degrees an hour of the compressor's heat gives it, and how much of its lead over the outdoor temperature it loses an hour. It is evaluated on its last four days against the pool staying as it was.

**How far the forecasts miss**, per weather provider, from what Weather stores (its temperature forecast 1, 6, 24 and 48 hours ahead alongside the outdoor reference measured then, see Weather): the **bias**, how far it runs warm or cold on average at each lead time, is evaluated on the last week against the forecast as given, with the bias from the weeks before; once validated, the planner takes it off the temperature it heats ahead for (in between the lead times, by straight lines). The **spread**, how far the forecast missed nine times in ten over 30 days, is shown; nothing plans with it yet (the optimizer keeps a fixed 1 °C margin on hot water marked must).

**Suggested from the week**: once a tank's week has been validated, the hours when hot water is drawn most, week after week, that no hot-water time covers yet, are offered as hot-water times: "Hot water at 50 °C by 07:00 on Monday, Tuesday, …", at the tank's hot-water preset where there is one, else at its stop temperature. **Ask for it** asks for it as a permanent intent, as the Intents page would, with your rights; **Not now** doesn't offer it again for eight weeks. Nothing is applied unless asked for.

**What it has learned** lists each value, how many observations it rests on, and its state; the week is drawn hour by hour. A learned model is used only once it has shown it predicts better than a simple guess; until then the answer given at setup, or the planner's own rule, applies. A validation remains valid until a test with enough to evaluate by fails: when there has been too little since to evaluate a model again (warm days the compressor hardly ran, days nobody was home), it stays validated, and the value that was validated stays in use and says when it was last validated. What was learned since (a hot-water draw observed for the first time, another day of the week) continues to learn alongside it, and is used once a test validates it. Other inputs (another meter, another sensor) start it over. The week is evaluated each day before it learns from it, against a flat guess, on what is drawn in each three hours of the day: a household's times move by an hour or so from day to day, and the plan needs how much is drawn by when. The standing loss is evaluated on its last two days, fitted on the days before, against what the planner assumes without it: a fall of half a degree an hour. It is validated only where it predicts the quiet hours' falls better than that. Once both have been validated, the planner reckons how warm the tank's top will be by a hot-water deadline from them, instead of assuming it falls half a degree an hour. A few figures are used as observed: how long the tank's charges take (used to choose the cheapest time for one), when the pump's periodic hot-water increase was last observed, and the warmest a charge has made the top. **Pin** sets a number to use instead (a duration in minutes, the standing loss as its fall an hour at 50 °C), and learning continues alongside it; pinning an empty field lifts it. **Start over** forgets what was learned. Both are recorded in the audit log.

### From NibePi

Choose NibePi's `config.json` and **Read it**. The page shows what it would make: the pump's connection, the MQTT broker and Home Assistant discovery, the location and its time zone, sensors and rooms, and prices (the spot price for NibePi's area, or Tibber), with the MQTT password and the Tibber token stored in the secrets file. NibePi's VAT and fees are offered unticked, since they may be out of date. Untick what you don't want, and **Make it**: the password is asked again, and each part is made as its own topic would make it. If NibePi's broker ran on NibePi's own host, the page says whether one answers on Thermaestro's.

**NibePi's hot-water profile**, below, reads `vv_ai_profile.json`, NibePi's learned week of hot-water use, in the time zone NibePi ran in, and shows it hour by hour; **Start the week from it** makes it where the tank's week starts (see [Coming from NibePi](nibepi.md)).

**Every key in the file** lists what became of each setting, and why one was left out. Nothing is written to the pump. `thermaestro import nibepi config.json` shows the same on the host, and makes nothing. The guide is [Coming from NibePi](nibepi.md).

**The pump's settings after NibePi**, below, is for once NibePi is stopped: say so with **NibePi is stopped**, then **Read the pump's settings**. Each register NibePi is known to change, that the pump has, is listed with what NibePi did, its value now, its factory default and, where NibePi stored it, its value before NibePi. Keep it (nothing to do), or set it to its default, its value before NibePi, NibePi's own heating offset, or a value you enter: each change needs the password again (`device.write`), and is read back and recorded. For the heating offset and the hot-water mode, **Thermaestro puts it back to** sets what Thermaestro restores them to instead. **Compare every setting** reads every setting the pump lets be changed, about a second each, and lists those that differ from the factory default, with the same choices. Only a pump on Nibe's bus, not yet an S-series pump. Over plain NibeGW the settings are read and listed, and none is changed: set them in the pump's menus, or connect through the Thermaestro gateway protocol first.

## What the household wants: the Intents page

**Intents** in the menu says what applies now, lists what has been asked for, with when each ends and who asked, and takes new requests. Each one asked for folds out to show what it holds: its comfort ranges, temperatures and times, the presets it picks, how much it matters, its state and when it was asked. **Change** under it opens a form filled in with what it holds; **Save** changes it in place, checked as a new request would be. Whoever may end an intent may change it. What Thermaestro first took from how the pump runs is marked; **Keep it** makes it the household's own, as changing it does.

- **Temporary** (also on the overview): warmer or cooler, until the pattern next changes, at most a day; a bath by a time; one extra charge of hot water now; a fireplace; away until a time, with a preset for each climate system; guests; control paused for up to 48 hours, which restores what Thermaestro changed so the pump runs on its built-in control. Each ends by itself, and **End** ends it sooner.
  - It shows once there is something to control: a climate system or a hot-water tank. After a restart, that is once the pump has been read.
  - The usual ones are buttons: **Warmer**, **Cooler**, **Extra hot water**, **Away** and **Fireplace**.
  - Anything else can be said in words, in English, Swedish or German: "a bath at 19:30", "borta till söndag", "Gäste bis morgen 18 Uhr", "lite varmare till 22", "control paused for 2 days". Thermaestro reads it with rules of its own (nothing is sent anywhere) and answers with what it understood, as a form to check and change; nothing is asked until **Ask for it**. What it can't tell, such as when you're back, is left for you to fill in, and what it doesn't understand is answered with examples.
- **Always:** comfort, as a comfort range on a weekly pattern of presets (or, for a climate system without a room sensor, how far price may move its heat); hot water ready by times, and the lowest it may get; cost and comfort: whether to shift by price, and the priority order; the auxiliary heater; the pool; a power limit; quiet hours.
- **The priority order** says what yields when not everything can be met. Its rows, by default in this order: rooms not below their comfort range, hot water that must be ready, hot water that should be ready, rooms not above their comfort range, the power limit, the pools' temperature ranges, and price. The minimum hot-water temperature always comes first. You may place price anywhere below hot water that must be ready: what comes after price is met only where the price allows, so a hot-water time you can't do without should be one that *must* be ready. The page says which rows come after price. **Shift by price** turns price off altogether: the rooms are then kept in the middle of their range, and the hot water's charging is left to the pump.
- **Presets:** the household's own named comfort ranges and hot-water tops. **Change** under each one renames or moves it; every intent that names it follows. A preset used by an intent can't be removed.

Asking answers at once: until when it applies, what it sets aside, and what the house can't do ("no room sensor: normal heat, shifted by price within a bound instead of a comfort range"). Where [the optimizer](optimizer.md) plans it, the answer also says what a plan made with it makes of it: ready by its time, or about how late and how warm the water would be at its time instead ("Ready about 40 minutes late, at 20:10; or 46 °C at 19:30"), a room that won't reach its comfort range and how warm it will be, another request that yields to it, and that the plan firms up once tomorrow's prices are out. The answer is in your language. The household's group may make temporary requests; changing what always applies needs more rights ([the rights](api.md#rights)).

Where [the optimizer](optimizer.md) plans an intent, its state says how it stands in the plan: **at risk** where the plan expects a miss (a room below its comfort range for an hour or more, once its heat has had time to show, or the hot water short at a deadline), **yielding** where the miss is a higher-priority intent's doing, named ("Yields to comfort: the plan has the hot water at 46 °C at 19:30, short of 50 °C"). A bath is evaluated at its time: met if the water is hot enough then, and until then the plan keeps it so, however early it got there; not hot by then, it is met once it is, or missed an hour after. For an intent that has ended, what came of it is stored: a bath missed says how warm the water was at its latest, and warmer, guests or away whether its rooms stayed in their comfort range, and if not, for how many minutes they didn't.

## Whether anyone is home

The overview says whether anyone seems to be home, why, and since when, from what the house shows. The house learns internal heat gains from it (see Learned), and a plan with that model expects it to hold; nothing heats less while nobody is home yet, and **Away** on the Intents page stays what the household asked, whatever this says.

- **A burglar alarm** in Home Assistant, added as a sensor measuring Alarm: armed for away, or vacation, is nobody home at once; armed for the night, or with someone home, is someone home; disarmed or set off is someone there. While it is armed for away, a presence sensor or hot water drawn doesn't end the absence (a pet; a person would have set the alarm off). A short gap in what is known of it, such as Home Assistant restarting, doesn't end it either, if the alarm is still armed for away once known again; hot water drawn meanwhile does, and so does activity spread over half an hour.
- **Presence, occupancy and motion sensors:** one turning on is activity, for a moment; one that stays on is activity for as long as it does, never quiet. Activity spread over half an hour is someone home, so a sensor on for half an hour is too. One stuck on keeps the house from being concluded empty from quiet (an alarm armed for away still is).
- **Hot water drawn**, from the tank's readings once they are usable (see Learned): someone home.
- **Nobody home from quiet:** 12 hours in which every source above was observed and showed nothing, the household's quiet hours not counted; 24 hours where the house has only one of them. A source not observed (Home Assistant away, a sensor unavailable, Thermaestro stopped) starts the count again: no sign of anyone isn't a sign of nobody, unless everything that could show someone was observed.

Each source is listed under it, with whether it is observed. The same is in [the API](api.md#endpoints) (`GET /occupancy`).

## What Thermaestro decides: the Plan page

**Plan** in the menu shows what the planner decided in its last round, for each setting: what it asked, why (in household terms, with what it serves: the hot water's minimum temperature, a ranked intent, or price), whether the optimizer decided it, and what became of it. Then:

- **The plan ahead:** the optimizer's plan for the next two days as a chart (the price, dashed where it is estimated; the rooms each climate system is planned to keep; the tank; the outdoor temperature; what the pump will use), and what the plan leaves short, in the order things yield.
- **Alongside the rules:** what each planner asked in the last slot, the one driving in bold; how many changes each asked for in the last week; and how the optimizer's predictions of the rooms came out one, three and six hours ahead.
- The hot-water deadlines ahead with the cheapest time to charge for each, the house's power against its limit (the household's, or the grid company's where lower, with why), what shadow would have done, and every change asked in the last day.

Both planners decide every 15 minutes; [the optimizer](optimizer.md) says how it plans.

## What happened: the Events page

**Events** in the menu lists what happened that you may want to know, as it stands now and over the last week. Each is raised once while it lasts and cleared when it ends:

- an intent at risk, or yielding, in the plan;
- a room below its comfort range for over half an hour (the 30 minutes a comfort range may be missed), once its heat has had time to show since the comfort range last rose;
- the hot water below its minimum temperature;
- a climate system whose rooms have no fresh temperature, so its offset is left to the pump meanwhile;
- a setting released after a change Thermaestro didn't make;
- every setting restored to its original value because the planner stopped answering, said once the heating offset has walked back too;
- a setting Thermaestro couldn't restore, until it is;
- a plugin, a device or a feed of prices or weather missing for over an hour, or asking for something;
- a device's own warnings, such as the brine near the pump's alarm limit;
- something in Thermaestro that failed: planning, learning a part, writing the history, a page or the API. It says what failed, the error, and an ID that is also in Thermaestro's log alongside the details. It clears when that part next works; one that has no next time, such as a step of stopping, is over at once, and is sent at most once an hour.

A page that fails says so instead of showing an error from the server: "Something went wrong on Thermaestro's side", with the ID. A page made of parts shows the parts that work and says which couldn't be shown.

From 07:00 the top of the page sums up the day before, midnight to midnight in the house's time: what the pump used and what it cost; of that, what went to hot water (while the pump's demand was hot water), what it cost, and the price paid per kWh against the day's mean price, which is what Thermaestro controls, while the kWh follow the hot-water mode and the household's use; each intent that ended, with what came of it; each temporary request that ran, with what the pump used while it ran and what that cost; and the minutes each room was below its comfort range and the hot water below its minimum temperature. The energy comes from an electricity meter on the pump's supply where one is set up; else it is estimated for the time the compressor ran, from its learned draw, or until that has been validated, from the maker's figures, and the summary says which. What a request used is what the pump used while it ran, not how much more than without it: that needs a reference, still to be built. A summary waits for the pump to be read after a restart, and for the day's prices until noon, then is made without the cost. Days missed while Thermaestro wasn't running are summed up once it runs again, up to a week back; a day before it ran isn't. Where nothing measures the pump's electricity, the summary leaves it out rather than say 0. Summaries are stored for 90 days.

The household sees its own: intents and rooms. Those who may read the settings (Administrators) see the house's workings too, and in the summary how many changes Thermaestro asked for and how often the compressor started.

### Notifications

Nothing is sent to anyone until they turn it on, each on their own page (under their name in the menu), **Notifications**:

- **What:** one's own requests at risk, yielding or missed; everyone's, for those who may end anyone's; a room below its comfort range; the daily summary, all of it in the notification as the Events page shows it; and for those who may read the settings, the house's workings (minimum temperatures, released settings, plugins, device warnings, what failed in Thermaestro). What a user may turn on follows their rights.
- **Where:** a Home Assistant notification target, such as the phone the Home Assistant app runs on, listed from the Home Assistant set up under **Setup → External**; and an MQTT topic of their own while discovery is on ([the topic](mqtt.md#notifications)). Either, or both.
- Each is sent as it happens, again if what it says changes, and once more when it is over, in the user's language. At most ten an hour reach one person; the rest are held back, and the Events page has them.
- **Send a test** sends one now. What couldn't be sent in the last week, and why, is listed below it.

## Users and groups

**System → Users** has three groups to start with:

- **Administrators:** everything;
- **Household:** see the values, and make temporary requests (warmer, a bath, away, guests) once that is built;
- **Viewers:** see the values.

Groups can be changed and added, with rights named after what they allow. The page lists them.

Each user's own page, under their name in the menu, has the language and formats, where they are logged in, and API tokens. A token carries only the rights given to it, never more than its user's. With one, `thermaestro status` prints what Thermaestro reads, on the machine itself (`docker compose exec -e THERMAESTRO_TOKEN thermaestro thermaestro status` in Docker):

```
THERMAESTRO_TOKEN=<token> thermaestro status
```

The pages that show how things stand (the overview, the pump, prices, weather, intents, the plan, events and System → Health) keep themselves current: every minute while they are in view, and at once when you come back to them. A form being filled in isn't touched. A page left open still logs out after 12 hours unused.

**Wall displays.** For a screen that shows Thermaestro all the time, such as a tablet on the wall, the account page makes a display link (with the right `wall_displays.own`, which Administrators have). Give it a name and the rights it needs, usually just seeing the values and the plan. Open the link in that screen's browser within a day; it works once, and that browser then stays logged in, without a password typed on it, until you revoke the display on the account page or change your password. A display can't make changes that need a password.

## Checking on it

- **System → Health:** each plugin's state, restarts and health counters, and the HTTPS certificate's fingerprint.
- **System → Audit log:** every change, and who made it. `thermaestro audit verify` checks the log's chain on the host.
- The overview lists what needs attention, and **Events** what happened.
