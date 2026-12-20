# Thermaestro

Thermaestro plans a home's heating and hot water around electricity prices, the weather and what the household wants. The household states its intents, such as warm rooms or hot water by seven, and which of them yield when not all can be met. Thermaestro works out how, changes only the few settings each device offers, and checks that each change took effect.

It is brand-neutral: heat pumps, sensors, meters, price sources and weather forecasts come in through plugins. Nibe is the first. It is meant to replace NibePi, and is open source under the AGPL.

**Status:** Thermaestro runs alongside NibePi on a Nibe F1245. It ran there in Shadow from October, deciding and showing what it would change. Since 22 November 2026 the hot water is in Active mode: Thermaestro blocks the pump's built-in charges and releases the block in cheap hours. It ran a week that way with every write verified and no minimum temperature broken. The other settings are still in Shadow. Two planners, rules and an optimizer, and the safe way of changing settings are built and tested against a simulated house. Setup → Control switches each of a pump's settings to Off, Shadow or Active, the Intents page takes what the household wants, the Plan page shows what was decided and why, and Home Assistant gets buttons and states for it over MQTT. The pump test tool, which tries each setting on a real pump, has run on the test pump. Next: the heating offset, decided by cost across the comfort ranges, runs a week in Shadow before Active mode. There is no release yet; the Docker Compose file builds it from this repository.

## Features

Built today:

- **Nibe heat pumps.** F-series and related models through a gateway on the pump's accessory bus. The Thermaestro gateway protocol reports what happened to every request, and Thermaestro changes settings only through it. Plain NibeGW gateways such as esphome-nibe are read, with every setting in Shadow to try out. S-series over Modbus TCP, from Nibe's documentation, not yet tried on a real pump.
- **Every value with its quality.** A reading says whether it can be used, and why not, and its history is stored.
- **Room and outdoor sensors** from Home Assistant or MQTT, each with its reporting rhythm learned.
- **Electricity prices** without an account in much of Europe (Energy-Charts, Beneficial Apps' Nordic price sites, OMIE), from Tibber or ENTSO-E with your own token, and Octopus Agile in Great Britain. The price is built from its parts: spot price, surcharges, tax, grid fees and VAT. A grid company's rules are entered as data (a time-of-use price, a power charge, a subscribed power); Denmark's tariffs are read from Energi Data Service.
- **Weather** from MET Norway, SMHI or Open-Meteo, each scored against the house's own outdoor sensor, with Home Assistant as a fallback.
- **Home Assistant:** Thermaestro's state is published over MQTT, with discovery, and temporary requests ("warmer, please") come back the same way, with only the rights the administrator grants.
- **A web interface** in English, Swedish and German, with logins, users, groups and rights, and an API for every action. Its pages keep themselves current, and a wall display stays logged in with only the rights given to it.
- **A read-only probe** that reports what Thermaestro reads from a pump, for testers.
- **The pump test tool** (`thermaestro rig`), which tries each setting Thermaestro changes on a real pump, through the same code Active mode uses: it changes the setting, observes what the pump does, restores the original value, and records what happened. Read-only unless asked to write.
- **Intents:** what the household wants, in its own terms: permanent intents (warm rooms on a weekly pattern, hot water by a time, a minimum hot-water temperature, whether to shift by price, and where price and the pools stand in the priority order) and temporary requests ("warmer, please", a bath by 19:30, away until Sunday, control paused), stored, checked and ranked. Temporary requests are buttons, or said in words in English, Swedish or German, read by Thermaestro's own rules. The first intents are drafted from how the pump runs.
- **Whether anyone is home**, worked out from what the house shows (a burglar alarm, presence sensors, hot water drawn) and shown on the overview, with why and since when. No sign of anyone counts only where everything that could show someone was observed. The house model learns the household's internal heat gains from it, and the optimizer plans with them once validated; nothing heats less for an absence yet.
- **A rule-based planner** that decides every 15 minutes what each setting should be, and why: the curve offset steering the rooms by their median, with any room below its comfort range pulling the heat up, hot water kept above its minimum temperature and ready by its deadlines, heat moved to cheaper hours as far as the household allows. Behind a gateway with the fail-safe timeout, the hot-water tank is thermal storage: the pump's built-in charges are blocked, and the block is released in the cheapest hour before the tank is expected near its minimum temperature, once its standing loss and draws are validated (until then, in a cheap hour, or once the mean of the tank's top and its lower part nears the minimum); without the timeout, they are blocked only in expensive hours, three hours at most. Charges are blocked only while the pump's periodic increase runs at least every 7 days.
- **An optimizer** that plans the next two days at once from what has been learned: the house and the hot-water tank as heat storage, the COP at each hour's temperatures, prices past the published ones estimated, and what yields solved rank by rank in the household's priority order. It plans alongside the rules every 15 minutes, its decisions stored and shown alongside theirs, and drives once the household switches to it, only where its models are validated. With forecasts, prices and hot-water use as uncertain as a household's, on six simulated houses over three days it cost less than the rules in four, from 1 % to 28 % less, and about 3 % more in the other two, and kept the rooms in their comfort range as well (within a few hundredths of a degree-hour) or better in all six; on ten over a week it cost 4 % less in all, and left the rooms below their comfort range for 3 degree-hours against the rules' 35. Given the truth instead (the weather as it came, every price, each day's draws), it did hardly better: 0.6 % less over the week, so what is left to gain is in how well it knows a house, not in its forecasts. It isn't ready to drive yet.
- **Reports:** the answer as something is asked, from a plan made with it (ready by its time, or how late and how warm instead, a room short of its comfort range, what yields to it), how each intent stands in the optimizer's plan (at risk, or yielding to a higher-ranked intent, which it names), what came of one that ended, and an Events page of what happened: a room below its comfort range, the hot water below its minimum temperature, a setting released, a plugin missing, a device's warning. Each is raised once and cleared once, in the reader's language. At 07:00 the day before is summed up: what the pump used and what it cost, the price hot water paid per kWh against the day's mean, what each temporary request used while it ran, and what was met and missed. Notifications, to those who turn them on and only what their rights let them see: to a Home Assistant notification target such as their phone, or an MQTT topic of their own, in their language, once per change, at most ten an hour.
- **Safe changes:** one way to change anything, which takes control of a setting, checks the value, reads it back, limits how often it changes, and restores its original value, or the one the household chose, on shutdown or when something goes wrong. A person can also change one of the pump's settings directly, checked and read back the same way. In Shadow mode it decides the same and changes nothing, and each decision is set alongside what the pump showed at that moment, as charts, a table and CSV.
- **Control in the web UI and over MQTT:** each setting Off, Shadow or Active; what the household wants on an Intents page, each intent and preset changed in place, and as quick requests on the overview; a Plan page with what was decided and why, the house's power kept under the household's and the grid company's limits; Home Assistant buttons and states.
- **Coming from NibePi:** its `config.json` read into a draft of the pump's connection, the MQTT broker, sensors, rooms, location, prices and secrets, made once confirmed, with every setting accounted for. Once NibePi is stopped, the pump settings NibePi changed are read and compared with their factory defaults and their values before NibePi, to keep or set back one at a time, and every other setting can be compared with its default too. NibePi's learned hot-water profile can be where the tank's week starts.
- **Learning's groundwork:** each value a pump offers is checked against how its quantity behaves before anything learns from it, since an existing register isn't always a measurement; what is learned is stored across restarts, and the household can pin a number or start one over.
- **The house, learned** per climate system from its rooms, its water and the weather: how fast it loses heat, and how long its heating takes to show, which the planner then aims for instead of the setup answer. The pump's curve is learned too, how its supply and its water follow the weather and the offset (what a step of the offset does taken from the maker's manual until the offset has moved enough to learn it); a slow climate system without a room sensor then heats ahead of the forecast weather. So is what the radiators or floor give per degree, and how fast a pool warms and cools.
- **The compressor's electricity, learned** from an electricity meter on the pump's supply where one is set up (a pulse counter over MQTT or a Home Assistant entity), else the house's power reading: what it draws heating and making hot water, used under a power limit once validated, and how often it starts.
- **The COP, learned:** from the maker's figures (given by the plugin where it knows the model, else entered), then from hot-water charges and the brine's drop: how much heat a kWh gives heating and making hot water, and the brine's flow, measured rather than guessed. A pump without brine keeps the maker's figure for heating, since nothing measures its heat.
- **Replay:** a period of an installation exported (no accounts, secrets, addresses or coordinates) and the learners run over it again day by day, as they would have run then, with the hot-water use a household noted scored against the draws found.
- **The forecasts' misses, learned** per weather provider and lead time: a validated bias is taken off the temperature the planner heats ahead for, and the spread is shown.
- **The hot-water tank, learned:** its charges, its draws (from how its two temperatures fall outside the charges), its standing loss and a typical week of use, each day evaluated before it is learned from, and what is drawn on a day at home, away, leaving or coming back, planned with instead of the week once it has done better; once validated, the planner reckons with them before a hot-water deadline, and the hours of most use are offered as hot-water times, applied only if asked for.
- **Tested against a simulated house**, hot-water tank and pump over simulated days, with either planner driving: comfort and the hot-water minimum temperature hold, extreme prices buy neither cold nor heat, and Shadow decides as Active would.

Coming:

- **The learned models' validation**, so that the optimizer plans: the tank's standing loss and the house model, each tested in a way it can pass when it predicts well.
- **The heating offset**, decided by cost within the comfort ranges: a week in Shadow on the test pump before it goes Active.
- **The optimizer on the test pump:** alongside the rules for at least two weeks before the household decides whether it drives; recorded weeks replayed with both planners.
- NibePi's control settings as draft intents.
- Release images for amd64 and arm64, and packages for Raspberry Pi OS.

## Documentation

- [Setting it up](docs/setup.md)
- [Coming from NibePi](docs/nibepi.md)
- [Running it in Docker](docs/docker.md)
- [The read-only probe](docs/probe.md)
- [The pump test tool: trying a setting on a pump](docs/rig.md)
- [The optimizer](docs/optimizer.md)
- [Replaying a recording](docs/replay.md)
- [The HTTP API](docs/api.md)
- [MQTT and Home Assistant](docs/mqtt.md)
- [Writing a plugin](docs/plugins.md)
- [The gateway protocol](docs/gateway-protocol.md)
- [Developing Thermaestro](docs/development.md)

[Contributing](CONTRIBUTING.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Security policy](SECURITY.md)

## License

AGPL-3.0-or-later. Thermaestro is not affiliated with NIBE Energy Systems.
