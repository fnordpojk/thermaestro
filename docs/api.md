# The HTTP API

Thermaestro's web UI and its JSON API run in the same server, over the same operations. Everything a page can change, the API can change too, under the same name and with the same rights; a test checks this.

## Where it is

- The API is under `/api/v1/`; paths below are relative to it.
- The server listens on port 8080 (HTTP) and, unless HTTPS is turned off, on 8443 (HTTPS, with the installation's own self-signed certificate). While HTTPS is on, plain HTTP answers the API with a `308` to HTTPS, except from the machine itself, unless the start-up file's `http = "serve"` says to serve it. The ports and the address are set in the start-up file's `web` section (`listen`, `port`, `https`, `https_port`).
- `GET /api/v1/openapi.json` gives the OpenAPI description to anyone logged in. It also lists the HTML pages' routes. There are no built-in docs pages.
- `GET /health` answers `{"status": "ok"}` without a login: the web UI is alive.
- `GET /ready`, without a login, says whether Thermaestro can control: `200` when the planner has sent a heartbeat within the watchdog's 5 minutes and made a whole round within 30 minutes; every device plugin (one with settings to change, or not described yet) is up, with a reading of its own taken within 10 minutes; the value history is being written; no loop of the write path (the watchdog, the leases' renewal, the retries of what couldn't be restored, the walks back, the restores of what is out of Active) or the planner has ended; and no setting's restore has failed, is overdue, or has a result that isn't known. One on its way back, such as a heating offset walking back over several changes, leaves it ready. `503` otherwise. The body says which: `{"ready": true, "planner": "running", "round_age_s": 412, "devices_down": 0, "inputs_stale": 0, "history": "writing", "tasks_down": 0, "unrestored": 0, "restoring": 0, "in_flight": 0}`; `planner` is `not yet`, `running`, `offline` or `none`, `history` `writing`, `stalled` (nothing written for three of its periods) or `not running`, `unrestored` counts the settings that keep it from being ready, `restoring` those on their way back, and `in_flight` changes sent whose fate isn't known yet. Counts only, no names.

## Logging in

There are two ways: a bearer token, or a session cookie.

### Tokens

Scripts, the command line and other programs use a token:

```
Authorization: Bearer thm_...
```

- A token belongs to a user and carries a list of rights. It can only carry rights the user has, and it acts with the rights that both the user and the token have.
- It is made on the account page or with `POST /api/v1/tokens`, and shown only once.
- It lasts 365 days unless another lifetime, 1 to 3650 days, is given.
- It stops working when it expires, is revoked, or its user is disabled or removed.
- A request with a token needs no CSRF token. Its cookies are ignored: a request with an `Authorization` header is never also taken as a session, and a header that isn't a valid bearer token means not logged in.

`thermaestro status`, on the machine itself, reads `/api/v1/status` with the token in the `THERMAESTRO_TOKEN` environment variable.

### Sessions

`POST /api/v1/login` with `{"name": ..., "password": ...}` sets the `thermaestro_session` cookie (HttpOnly, SameSite=Lax, Secure over HTTPS) and answers `{"csrf": "..."}`.

- A session ends after 12 hours unused, or 7 days after login at most.
- A request with the header `X-Thermaestro-Background: 1` doesn't count as use: the web UI's pages send it when they refresh what they show by themselves, so a page left open still logs out after 12 hours.
- Every unsafe request (anything but GET, HEAD and OPTIONS) with a session must:
  - send the CSRF token from the login answer, in the `X-CSRF-Token` header (a form may send it in the `csrf` field instead);
  - send an `Origin` header, or failing that a `Referer`, naming the host the request was sent to.
- `POST /api/v1/login` and `POST /api/v1/setup` take JSON only. If they carry an `Origin` or `Referer`, it must be this site's.
- Logins are limited to 30 attempts per client address in 5 minutes. After a wrong password, the user's next login is delayed: 1 second, doubling with each further failure, up to 15 minutes. After 100 failures in a row, the user is disabled. Setting a new password enables it again: another administrator can do it under **Users** (or `PUT /api/v1/users/{name}/password`), and on the host `thermaestro admin reset-password <name>` does it for any user, the last administrator included (in Docker: `docker compose exec thermaestro thermaestro admin reset-password <name>`).

### Wall displays

A wall display is a browser that stays logged in, such as a tablet on the wall showing the overview:

- It is made on the account page or with `POST /api/v1/displays`, by a user with `wall_displays.own`, with a name and a list of rights, which can only be rights the user has. The answer is its link, `https://HOST/wall-display/thd_...`, shown only once.
- The link is opened in the display's browser within a day, once. Its page asks before opening, so a chat program's or mail scanner's preview of the link doesn't use it up. `POST /api/v1/displays/open` with `{"link": ...}` does the same for a program, and answers `{"csrf": "..."}` like a login.
- The display's session never idles out or expires. Its cookie is set again with each page it loads, so a browser's own limit on cookies (400 days) doesn't end it either. It ends when the display is revoked, its user's password changes, or its user is disabled or removed.
- It acts with the rights that both the user and the display have, and can't make changes that need the password entered again. The audit log names it `display:<user>`.

### Entering the password again

Changes under `users.manage`, `secrets.manage`, `plugins.manage`, `settings.control` and `device.write` need the password entered in the last 15 minutes, and so do creating a token or a wall display and changing one's own password. A session that logged in longer ago gets `403` with `"confirm": true`; `POST /api/v1/confirm` with `{"password": ...}` renews it. A wrong password there counts as a wrong one at login: the next try, there or at login, is delayed the same way. Tokens don't need this.

## Rights

A user has the rights of its groups, plus its own. A new installation has three groups:

| Group | Rights |
|---|---|
| Administrators | `*` (every right) |
| Household | `points.read`, `intent.temporary.create`, `intent.temporary.create.away`, `intent.temporary.create.guests`, `plan.read` |
| Viewers | `points.read` |

`GET /api/v1/rights` lists every right with what it allows. The rights used by the endpoints below:

| Right | Allows |
|---|---|
| `points.read` | see devices, values and their history |
| `config.read` | see the installation's settings |
| `config.write` | change the installation's settings |
| `secrets.manage` | enter or replace secrets (never read them back) |
| `plugins.manage` | add, change and remove plugin instances |
| `users.manage` | add, change and remove users and their rights |
| `tokens.own` | create and revoke one's own API tokens |
| `wall_displays.own` | make and revoke one's own wall displays, which stay logged in |
| `audit.read` | read the audit log |
| `intent.temporary.create` | make a temporary request: warmer, a bath, a boost, a fireplace |
| `intent.temporary.create.away`, `.guests` | say the house is away, or has guests, until a date |
| `intent.pause.create` | stop Thermaestro changing the pump for up to 48 hours |
| `intent.standing.write` | set what the household always wants: comfort ranges, hot water, limits |
| `intent.presets.write` | add, change and remove presets |
| `intent.order.write`, `intent.price.write` | change what yields first, and turn shifting by price on or off |
| `intent.any.end` | end what someone else asked for |
| `plan.read` | see the intents, the presets and the plan, and why |
| `settings.control` | put controlled settings in Off, Shadow or Active, and set the values they are restored to ⚿ |
| `device.write` | change a device's settings directly, outside the controlled settings ⚿ |

## Answers and errors

Answers are JSON. Times are seconds since the epoch (`t`, `created`, `expires`), except where an ISO 8601 string is shown. Errors look like this:

```json
{"error": "not allowed: needs config.write"}
```

| Status | When |
|---|---|
| 400 | The request was refused: a wrong value, a wrong password, an unknown id. The `error` says why. |
| 401 | Not logged in, or the token isn't valid. |
| 403 | A missing right (`not allowed: needs ...`); the password must be entered again (`"confirm": true`); or a missing or wrong CSRF token, or another site's origin. |
| 404 | Not found, where an endpoint says so: a user, a register map. |
| 422 | The body or a query parameter doesn't match the endpoint's typed fields (FastAPI's own format, with `detail`). |
| 500 | Something failed on Thermaestro's side: `{"error": "something went wrong", "id": "3f9a2c41"}`. What failed is an event (`failure`, below) with the same `id`, and in the log. |

Many endpoints that change a setting take a free JSON object and check it themselves; a wrong one gets `400`, with the field named in `error`.

## Endpoints

The right in each table is what the endpoint requires; "logged in" means any user or token. A ⚿ marks the changes that need the password entered again in a session.

### Logging in and setup

| Method and path | Right | Body → answer |
|---|---|---|
| `POST /login` | none | `{name, password}` → `{csrf}`, and the session cookie |
| `POST /logout` | logged in | → `{status: "ok"}`; ends the session, if there is one |
| `POST /setup` | none | `{code, name, password}` → `{user}`: the first administrator, with the setup code. Works only while no user can manage users. |
| `POST /confirm` | logged in | `{password}` → `{status: "ok"}`; does nothing for a token |

The setup code is written to a file in the state directory, which only the service user can read, at every start until an administrator exists. It lasts 60 minutes and works once. `thermaestro setup-code` prints it, or a new one.

### Values and history

| Method and path | Right | Answer |
|---|---|---|
| `GET /status` | `points.read` | Every plugin instance: `id`, `plugin`, `state`, `failures`, `last_error`, `health`, and `points`, each with `path`, `label`, `category`, `unit`, `digits`, `value`, `quality`, `why`, `t` |
| `GET /occupancy` | `points.read` | Whether anyone is home, as concluded (nothing acts on it yet): `state` (`home`, `away`, `unknown`), `why` (`alarm`, `quiet`, `alarm_home`, `disarmed`, `draw`, `activity`, `start`, `no_sources`), `began` (when it began, by the evidence) and `concluded`, in seconds since the epoch, `args`, `observed_since` (activity during an absence, not yet enough for a return), and `sources`, each `source` (`alarm`, `presence`, `draws`), `known` and `why`; `null` where nothing assesses it |
| `GET /history/{instance}/{point}` | `points.read` | `[{t, value, text, quality}]`. Query: `start`, `end` (epoch seconds; default the last 24 hours), up to 31 days. `point` is the point's path, slashes included. |
| `GET /daily/{instance}/{point}` | `points.read` | `[{day, min, mean, max}]`: each day's lowest, mean and highest good value, in the house's time zone. Query: `days`, 1 to 400, default 30. |
| `GET /site` | `points.read` | `{rooms, outdoor, pinned}`: rooms and the outdoors as derived from the sensors |
| `GET /series` | `points.read` | Every series the plugins offer (prices, forecasts), and whether it holds what it should by now |

### Settings and plugins

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /config/location` | `config.read` | `{latitude, longitude, timezone}`, or `null` |
| `PUT /config/location` | `config.write` | `{latitude, longitude, timezone}` (an IANA zone, such as `Europe/Stockholm`) → the same. The weather providers move with it. |
| `GET /plugins` | `config.read` | `{id: {plugin, enabled, config}}` for every plugin instance |
| `PUT /plugins/{id}/pump` | `plugins.manage` ⚿ | A Nibe pump's connection → the instance's setting; (re)starts it. Fields: `host`; `protocol` (`nibegw`, `thermaestro-gw` or `modbus-tcp`); `read_port` (9999), `write_port` (10000), `control_port` (10090), `modbus_port` (502), `local_port` (0: any free port); `psk` (a secret's name, needed for `thermaestro-gw`); `model` (needed for `modbus-tcp`); `brine_flow`, `brine_flow_at`, `brine_mix`. |
| `GET /secrets` | `config.read` | The names of the secrets entered; never their values |
| `PUT /secrets/{name}` | `secrets.manage` ⚿ | `{value}` → `{status: "ok"}` |
| `GET /nibe/logset?model=F1245` | `config.read` | A `LOG.SET` file for a bus-family Nibe pump's USB logging; `404` for a model without a register map |
| `GET /names` | `points.read` | `{"<instance>:<path>": name}`: the household's own names for points and nodes |
| `PUT /names` | `config.write` | `{ref, name}`; `ref` is `<instance>:<path>`; an empty or `null` name brings back the built-in one |
| `GET /display` | `points.read` | `{categories, pinned}`: points moved to another category, and those pinned to the overview |
| `PUT /display` | `config.write` | `{ref, category, pinned}`; `category` is `primary`, `config`, `diagnostic` or `null` (as the plugin says); `pinned` `null` leaves it unchanged |

### Sensors and rooms

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /sensors` | `config.read` and `points.read` | `{id: {...sensor, reading}}`; `reading` is `{value, digits, quality, why, t}` or `null` |
| `POST /sensors` | `config.write` | A sensor → `201`, `{id, ...}`; the id is made from its name |
| `PUT /sensors/{id}` | `config.write` | A sensor → `{id, ...}` |
| `DELETE /sensors/{id}` | `config.write` | → `{status: "ok"}`; also removed as an outdoor reference |
| `GET /rooms` | `config.read` | `{id: {name, climate_system, own_device, steers}}` |
| `POST /rooms` | `config.write` | A room → `201`, `{id, ...}`; the id is made from its name |
| `PUT /rooms/{id}` | `config.write` | A room → `{id, ...}` |
| `DELETE /rooms/{id}` | `config.write` | → `{status: "ok"}`; its sensors stay, without a room |
| `GET /outdoor` | `config.read` | `{quantity: sensor_id}` |
| `PUT /outdoor` | `config.write` | `{"temperature": "north-wall"}` → the same. Without one for temperature, the pump's outdoor sensor is the reference. |

A sensor:

| Field | |
|---|---|
| `name` | required |
| `source` | `mqtt` or `point` |
| `topic`, `json_key` | for `mqtt`: the topic, and for a JSON payload the field with the value (dotted for a nested one); without `json_key` the payload is the number |
| `point` | for `point`: `<instance>:<path>`, such as `ha:sensor.bedroom_temperature` |
| `quantity` | default `temperature`: a Home Assistant device class, or a room point |
| `placement` | `room` (default), `outdoor` or `other` |
| `room`, `reference` | for a room sensor: its room's id, and whether it alone stands for the room |
| `freshness_s` | how long it may stay quiet before its value is stale; `null` learns it from how often it reports |
| `calibration_offset` | added to each value, default 0 |
| `per_kwh` | for an `energy` counter of pulses: how many make a kWh (`10000`); left out, its values are kWh (or Wh, where its plugin says so) |
| `meters` | for an `energy` counter on a heat pump's supply: the pump's unit, `pump:hp1` |

A room: `name`, `climate_system` (the climate system's node, such as `pump:hp1/cs1`), `own_device`: `unknown` (default), `none`, `simple_thermostat`, `smart_thermostat`, `radiator_valves` or `zone_controller`; and `steers`, default `true`: `false` for a room that is watched only, reported below its comfort range but never steering its climate system's heat nor learned from.

### MQTT, Home Assistant discovery and Home Assistant

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /mqtt` | `config.read` | `{config, state, error}` |
| `PUT /mqtt` | `config.write` | `{host, port, username, password, tls, enabled}` → the settings. `password` is a secret's name; enter the secret first with `PUT /secrets/mqtt.password`. |
| `GET /discovery` | `config.read` | `{config, state, devices}`: its configuration, and what is published now |
| `PUT /discovery` | `config.write` | `enabled`, `prefix` (default `homeassistant`), `base` (default `thermaestro`), `sensors`, `language` (`en`, `sv`, `de`) → the settings. The installation's `id` is made when discovery is first switched on. |
| `PUT /homeassistant/{id}` | `plugins.manage` ⚿, and `secrets.manage` ⚿ with a token | `{url, token}` → the instance's setting. `token` is a new long-lived access token, stored as the secret `<id>.token`; `null` keeps the one entered. The entities chosen so far are kept. |
| `GET /homeassistant/{id}/entities` | `config.read` | The entities worth reading: `entity_id`, `name`, `domain`, `device_class`, `unit`, `area`, `quantity`, `points` |
| `POST /homeassistant/{id}/sensors` | `config.write` and `plugins.manage` ⚿ | `[{entity, point, quantity, name, room, new_room, placement}]` → `201`, `{sensors: [ids]}`. `new_room` instead of `room` names a room to make, or to use where one has that name. |
| `GET /homeassistant/{id}/areas` | `config.read` | The areas of Home Assistant's entities that aren't a room yet |
| `POST /homeassistant/{id}/rooms` | `config.write` | `{areas: [names]}` → `201`, `{rooms: [ids]}`: a room of each area. Once made, a room doesn't follow changes in Home Assistant. |

### Prices

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /prices?day=YYYY-MM-DD` | `points.read` | What one more kWh costs in each 15-minute slot of a day (default today): `{day, unit, problems, warnings, slots, checks}`. Each slot has `start`, `end`, `total`, `missing` and `parts` (`layer`, `role`, `value`, `vat_added`, `fallback`, `carried_from`). `checks` compares the total with a supplier's own, where one is offered. |
| `GET /prices/sources` | `config.read` | `{id: {plugin, config, state, needs_user_action, error, area, currency}}` |
| `PUT /prices/sources/{id}` | `plugins.manage` ⚿ | `{plugin, config}` → the instance's configuration; (re)starts it. `plugin` is `tibber`, `entsoe`, `energy_charts`, `nordic_sites`, `omie`, `octopus_agile` or `energidataservice`. A token in the settings is a secret's name. |
| `GET /prices/spot` | `config.read` | `{zone, source, fallback}` |
| `PUT /prices/spot` | `plugins.manage` ⚿ | `{zone, source, fallback, currency}` → `{id, ...layer}`: take a bidding zone's spot price from one source, with another standing in. The sources a zone has are those Setup → Prices offers. Sources that need no account are set up for the zone, and removed once unused. |
| `GET /prices/layers` | `config.read` | `{id: layer}` |
| `POST /prices/layers` | `config.write` | A layer → `201`, `{id, ...}`; the id is made from its role |
| `PUT /prices/layers/{id}` | `config.write` | A layer → `{id, ...}` |
| `DELETE /prices/layers/{id}` | `config.write` | → `{status: "ok"}`; also removed from the VAT rule |
| `GET /prices/vat` | `config.read` | `{rate, applies_to}`, or `null` |
| `PUT /prices/vat` | `config.write` | `{rate, applies_to}`: the rate (`0.25` for 25 %) and the layers it is charged on, by id or role |
| `GET /prices/grid-rules` | `config.read` | `{id: rule}`: the grid company's rules entered |
| `POST /prices/grid-rules` | `config.write` | A rule → `201`, `{id, ...}`, the id made from the grid company's name. `type` is `tou` (a time-of-use price per kWh: `base`, and `rates`, each with `months`, `days`, `start`, `end` and `price`; the first that holds applies), `interval_peak` (a power charge: `window`, `interval_minutes`, `peaks`, `different_days`, `price_per_kw`) or `subscribed_power` (`kw`). Each has `owner`, `status` (`in_force`, `announced`, `paused`, `withdrawn`), `valid_from`, `valid_to`, `clock` (`civil`, or `normal` time all year), `unit`, `vat`, `note`, and `unknown`: the fields the grid company hasn't given. `days` is `all`, `working_days` (Monday to Friday except public holidays), `non_working_days`, `weekdays` or `weekends`. A time-of-use rule becomes a layer of the stack, role `grid.tou`. |
| `PUT /prices/grid-rules/{id}` | `config.write` | A rule → `{id, ...}` |
| `DELETE /prices/grid-rules/{id}` | `config.write` | → `{status: "ok"}`; its layer goes too |
| `GET /prices/denmark/companies` | `config.read` | Denmark's grid companies with a household tariff today, from Energi Data Service: `[{gln, company, tariff, note, codes}]`, `codes` being the tariff's and any rebate's |
| `PUT /prices/denmark` | `plugins.manage` ⚿ | `{gln, tariff}` from that list → `{added}`: an `energidataservice` source offering `grid` (`grid.tou`), `energinet` (`grid.transfer`) and `elafgift` (`tax.energy`), in DKK/kWh without VAT, each added as a layer where no layer has its role |

A layer: `role` (such as `spot` or `grid.fee`), `source` (`series` or `fixed`), `unit`, `vat` (`incl` or `excl`). A `series` layer names its `plugin` instance and `series`, and may list `fallbacks` as `<instance>:<series>`. A `fixed` layer gives its `value`.

### Weather

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /weather` | `points.read` and `config.read` | `{providers, choice}`: each provider with its terms, and for each quantity whether it gives it, derives it or lacks it |
| `PUT /weather/choice` | `config.write` | `{"main": "met", "quantities": {"irradiance.global": "open-meteo"}, "fallbacks": ["homeassistant:weather.forecast_home"]}` → the same |
| `GET /weather/forecast?hours=48` | `points.read` | Per quantity: `quantity`, `unit`, `source`, `derived`, `fallback`, `stale`, and `values` (`start`, `end`, `value`) from this hour on; `hours` 1 to 240 |
| `GET /weather/scores` | `points.read` | How each provider has done at this house over the last 30 days: `source`, `quantity`, `lead_h`, `n`, `bias`, `mae`, `enough` |
| `GET /weather/sources` | `config.read` | `{id: {plugin, config, state, needs_user_action, error}}` |
| `PUT /weather/sources/{id}` | `plugins.manage` ⚿ | `{"plugin": "met_norway"}`, `"smhi"`, or `{"plugin": "open_meteo", "model": "icon_seamless"}` → the instance's setting. It forecasts for the location. |
| `DELETE /weather/sources/{id}` | `plugins.manage` ⚿ | → `{status: "ok"}` |
| `PUT /weather/homeassistant/{id}` | `plugins.manage` ⚿ | `{"entity": "weather.forecast_home"}` → the Home Assistant instance's setting: read that weather entity's forecast |
| `GET /weather/climate` | `config.read` | `{annual_mean, monthly_spread, monthly_means, source, period}`, or `null` |
| `PUT /weather/climate` | `config.write` | `{"annual_mean": 7.5, "monthly_spread": 20.0}`, in °C and K → the climate |
| `POST /weather/climate/fetch` | `config.write` | → the climate from Open-Meteo's archive: the last ten whole years at the location |

### Users, groups, tokens and sessions

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /users` | `users.manage` | `[{name, groups, rights, disabled}]` |
| `POST /users` | `users.manage` ⚿ | `{name, password, groups}` → `201`, `{user}` |
| `PUT /users/{name}/groups` | `users.manage` ⚿ | `{groups}` → `{status: "ok"}` |
| `PUT /users/{name}/password` | `users.manage` ⚿; one's own: ⚿ only | `{password, end_sessions}` (`end_sessions` defaults to `true`) → `{status: "ok"}` |
| `DELETE /users/{name}` | `users.manage` ⚿ | → `{status: "ok"}` |
| `GET /groups` | `users.manage` | `{group: [rights]}` |
| `PUT /groups/{name}` | `users.manage` ⚿ | `{permissions}` → `{status: "ok"}`; makes the group if it is new |
| `DELETE /groups/{name}` | `users.manage` ⚿ | → `{status: "ok"}` |
| `GET /rights` | logged in | `{right: what it allows}` |
| `GET /account/preferences` | logged in | One's own language and formats |
| `GET /account/notifications` | logged in | One's own notifications: `wanted` (`conditions`, `home_assistant` `{instance, target}` or `null`, `mqtt`), `allowed` (the conditions one's rights let one turn on: `mine`, `everyone`, `rooms`, `summary`, `house`), `targets` (each Home Assistant's notification targets, `{instance, target, name}`), `topic` (one's MQTT topic, `null` while discovery is off), `limit` (an hour), and `recent` (the last week's, newest first: `{t, channel, event, outcome, detail}`, `outcome` `sent`, `failed` or `held`) |
| `PUT /account/notifications` | logged in | `{conditions, home_assistant, mqtt}` → the same, as stored. A condition one's rights don't allow, or a Home Assistant that isn't set up, is refused (`400`). Nothing is sent until something is turned on. |
| `POST /account/notifications/test` | logged in | A test now, to wherever one chose → what became of it, as in `recent` |
| `PUT /account/preferences` | logged in | `language` (`en`, `sv`, `de`), `region` (a country code, such as `SE`), `dates` (`iso`), `clock` (`24`, `12`), `decimal` (`point`, `comma`) → the same. A field left out follows the browser. |
| `GET /tokens` | `tokens.own` | One's own tokens: `[{id, name, permissions, created, expires, last_used}]` |
| `POST /tokens` | `tokens.own` ⚿ | `{name, permissions, days}` → `201`, `{token}`, shown this once |
| `DELETE /tokens/{token_id}` | `tokens.own`; another user's also `users.manage` | → `{status: "ok"}` |
| `GET /sessions?user=NAME` | logged in; another user's: `users.manage` | `[{id, created, last_seen, from, agent, display}]` (`display`: a wall display's name); without `user`, one's own |
| `DELETE /sessions/{user}/{session_id}` | logged in; another user's: `users.manage` | → `{status: "ok"}` |
| `GET /displays` | `wall_displays.own` | One's own wall displays: `[{id, name, permissions, created, link_expires, opened, last_seen}]` |
| `POST /displays` | `wall_displays.own` ⚿ | `{name, permissions}` → `201`, `{link}`, shown this once |
| `DELETE /displays/{display_id}` | `wall_displays.own`; another user's also `users.manage` | → `{status: "ok"}`; its browser is logged out |
| `POST /displays/open` | anyone, with the link | `{link}` → `{csrf}`, and the session's cookie |

The system keeps at least one enabled user who can manage users: a change that would leave none is refused.

### The audit log

| Method and path | Right | Answer |
|---|---|---|
| `GET /audit?limit=200` | `audit.read` | The newest entries first, 1 to 2000: `{t, who, from, what, why, outcome, details, prev}`. `t` is an ISO 8601 time; `prev` is the hash of the entry before, which chains the log. |

Every change through the API is in the audit log, with who made it and from which address, except one's own language and formats. Secrets' names may be in it, their values never.

### Events

| Method and path | Right | Answer |
|---|---|---|
| `GET /events?days=7` | `plan.read` | What is open, and what was over the last 1 to 90 days, oldest first: `[{id, key, kind, scope, audience, principal, text, message, args, raised, changed, cleared}]`. `key` names the condition (`minimum.broken:pump:hp1/dhw`); `text` is what it says in English, `message` the same marked for translation with its values in `args`; `raised`, `changed` (what it says, last) and `cleared` are seconds since the epoch, `cleared` `null` while it lasts and the same as `raised` for a moment. Events of `audience` `technical` (minimum temperatures, released settings, plugins, device warnings, failures) need `config.read` as well; `household` ones (intents, rooms) don't. A failure (`kind` `failure`, `key` `failure:<part>`) has in `args` what was being done (`what_label`), the error (`error`), its `id`, and where there is one, what it was done for (`where`); it clears when the part next works, or by hand (below). |
| `POST /events/{id}/clear` | `config.write` | Clears an open failure by hand: one whose part may never run again to clear it, as a form sent once. Only failures; another event, or one already cleared, is refused. Should the fault happen again, it is raised anew. Recorded in the audit log as `event.clear`, with the event's key and text. The Events page has a button for it. |
| `GET /summaries?days=7` | `plan.read` | The daily summaries of the last 1 to 90 days, newest first. Each is made from 07:00 for the day before, once the pump has been read and the day's prices are in (or at noon without them); days missed while Thermaestro wasn't running are made then too, up to a week back: `[{day, kwh, energy_from, cost, hot_water, currency, ended, temporary, rooms, minimums, writes, starts}]`. `kwh` and `cost` are the pump's for the day (`cost` `null` without prices; both `null` where nothing tells its electricity); `hot_water` the share while the pump's demand was hot water, `{kwh, cost, paid, mean}`: `paid` the price per kWh, `mean` the day's mean price (both `null` without prices; `hot_water` `null` where the demand wasn't read); `energy_from` says how: `meter` (an electricity meter on the pump's supply), `draw` (the compressor's learned draw for the time it ran) or `maker` (the maker's figures for that time); `ended` the intents that ended that day, `{kind, name, state, why, why_message, why_args}`; `temporary` each temporary request that ran, `{kind, name, kwh, cost}`, what the pump used while it ran; `rooms` and `minimums` the minutes below, `{name, minutes}`. `writes` (the changes the planner asked for) and `starts` (the compressor's) need `config.read`. |

### Intents and presets

What the household wants. A request is in household terms, one `kind` with only its own fields; the right it needs comes from the kind (above).

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /intents?ended=false` | `plan.read` | The open intents; with `ended=true`, the finished ones too |
| `POST /intents` | the kind's | A request → `201`, `{accepted, intent, messages, said}`. `messages` say when it ends, what it sets aside, what the house can't do, and where the optimizer plans it, what a plan made with it makes of it: ready by its time, how late or how warm instead, a room short of its comfort range, what yields to it. `said` is the same, each as `[message, values]` with the message marked for translation. A refused one has `accepted: false` and says why. |
| `PUT /intents/{id}` | as ending it, plus the kind's for the new contents | The whole request, as for `POST /intents` (`kind` may be left out; it can't change) → `{accepted, intent, messages, said}`. Changed in place: the same id, asker and time asked; checked as a new request would be; an open intent only. A seeded one becomes the household's own. Audited with before and after. |
| `DELETE /intents/{id}` | one's own: the kind's right; anyone's: `intent.any.end` | → the intent, finished |
| `POST /intents/understand` | `plan.read` | `{text}` → `{kind, request, missing}`: what was typed ("a bath at 19:30", "borta till söndag", "Gäste bis morgen"), read as a temporary request, in English, Swedish or German. Nothing is asked: send `request` to `POST /intents` once `missing` (`until`, `by`, `presets`) is filled in. `kind` is `null` when it wasn't understood. |
| `POST /intents/{id}/confirm` | `intent.standing.write` | → a seeded intent, now the household's own |
| `GET /intents/in-force` | `plan.read` | What applies now: `bounds` (`target`, `scope`, `low`, `high`, `value`, the edges' ranks, the intents behind it), `paused` (intent id → why), `control_paused_until`, `order` (the priority order, price and the pools among its rows), `price` (shifting by price on or off) |
| `GET /presets` | `plan.read` | `[{id, name, scope, low, high, top}]` |
| `PUT /presets/{id}` | `intent.presets.write` | `{"name": "Day", "scope": "pump:hp1/cs1", "low": 20.5, "high": 22}`, or a tank's `{"name": "Normal", "scope": "pump:hp1/dhw", "top": 50}` |
| `DELETE /presets/{id}` | `intent.presets.write` | Refused while an intent names it |

An intent's `state` is `received`, `rejected`, `scheduled`, `active`, `at_risk`, `giving_way`, `met`, `missed` or `finished`. `why` says what the state means here in English: why it was refused, what the plan expects it short by, what came of it. Where it was made from a message, `why_message` is that message, marked for translation, and `why_args` its values.

The requests, each with what it takes besides `kind` (times are ISO 8601 with an offset; `days` 0 Monday to 6 Sunday; spans `{days, start, end}` in local times):

| `kind` | Fields |
|---|---|
| `warmer` | `scope` (a climate system or room), `offset` (°C, negative for cooler), `until` (else the next change of the pattern, at most a day later) |
| `bath` | `scope` (the tank), `at_least` (°C), `by`, `strength` (`must`, the default, or `should`) |
| `guests` | `until`, `presets` (climate system → preset), `hot_water` (a tank preset) |
| `away` | `until`, `presets` |
| `control_paused` | `until`, at most 48 hours ahead |
| `fireplace`, `boost_now` | `scope` |
| `comfort_range` | `scope`, `pattern` (`[{preset, days, start, end}]`), `season` (`["10-01", "04-30"]`); or `no_sensor: true` with `steps` (1 to 5) |
| `hot_water_by` | `scope`, `deadlines` (`[{by, days, preset}]` or a `temp` instead of a `preset`), `strength` |
| `hot_water_minimum` | `scope`, `temp` |
| `priority_order` | `price` (`true` to shift by price), `order` (an order of `comfort_low`, `must_deadlines`, `should_deadlines`, `comfort_high`, `power_peak`, `pools`, `price`, with `price` anywhere after `must_deadlines`; an order without `pools` and `price` gets them last) |
| `auxiliary_policy` | `policy` (`pump`, `when_needed`, `not_when_expensive`, `limit`), `kw` with `limit` |
| `pool` | `scope`, `preset`, `spans` |
| `power_peak` | `kw`, `spans`; needs a whole-house power reading |
| `quiet_hours` | `spans` |

### Setup's answers about the house

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /rated` | `config.read` | What the household entered from its devices' documentation |
| `PUT /rated` | `config.write` | `{"liters": {"pump:hp1/dhw": 178}, "cop": {"pump:hp1/compressor.ep14": {"cop": 4.47, "source_c": 0, "supply_c": 35}}}`: a tank's volume, and a compressor's COP heating at the brine (or outdoor air) and supply temperatures its documentation states it for (0 and 35 °C by default), where the pump's plugin doesn't give them. It replaces what was there. |
| `GET /home` | `config.read` | The answers |
| `PUT /home` | `config.write` | `{"emitters": {"pump:hp1/cs1": "slab"}, "house": "average", "water": "well", "holidays": "SE", "holidays_as": 6, "past_deadline": "keep_heating"}`. Emitters: `radiators`, `fan_coils`, `floor_light` (underfloor heating in boards or grooves), `slab` (in a concrete slab), `radiators_and_floor_light`, `radiators_and_slab`, `unknown`; house: `poorly_insulated`, `average`, `well_insulated`, `low_energy`, `unknown`; water: `municipal`, `well`, `unknown`. A field left out takes its default. `check_emitters` lists the climate systems whose answer was plain floor heating, taken as a slab, to be checked; answering again clears it. |

### What has been learned

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /learned` | `config.read` | `{inputs, values, tanks, offers}`. `offers`: hot-water times a tank's validated week suggests, `{id, scope, part, by, days, drawn, request, text}`, where `request` is the permanent intent asking for it would make. `tanks`: each hot-water tank's last week as read, `{scope, part, days, gaps, draws, drawn, charges}`, `drawn` in degrees of the tank; `days` the days read, `gaps` those passed over because the tank's readings had a gap. A tank's week (`tank.demand`) also has `week`, seven rows of `{day, observed, hours}`, each hour `{value, shade}`. `inputs`: each value learning would use, `{instance, point, label, part, verdict, verdict_text, why, args, why_text, checked}`, where `verdict` is `usable`, `not_usable` or `not_yet`, `why` the reason as a message with `%(name)s` for each of `args`, and `why_text` it in the caller's language. `values`: each learned value, `{key, name, label, scope, part, kind, value, unit, shown, starting, pinned, used, state, why, why_text, n, since, updated, pinnable}`, where `kind` is `observed` (used as observed) or `model` (used once `state` is `validated`), `state` one of `starting`, `learning`, `validated`, `frozen`, `rejected`, and `used` what decisions use |
| `POST /learned/inputs/check` | `config.write` | Evaluate the inputs over the last week now → the `inputs` |
| `PUT /learned/pin` | `config.write` | `{"key": "tank.charge_s@pump:hp1/dhw", "value": 2700}`: use this number, in the value's own unit, instead of what was learned; `"value": null` lifts the pin. Refused for a value that isn't one number |
| `POST /learned/start-over` | `config.write` | `{"key": "tank.charge_s@pump:hp1/dhw"}`: forget what was learned; a pin stays |
| `POST /learned/offers/accept` | as asking for the intent | `{"id": "…"}`: ask for an offered hot-water time, as `POST /intents` with its `request` → that answer; refused (400) unless accepted |
| `POST /learned/offers/dismiss` | `config.write` | `{"id": "…"}`: not offered again for eight weeks |

### Coming from NibePi

| Method and path | Right | Body → answer |
|---|---|---|
| `POST /import/nibepi` | `config.write` | `{config}`, the text of NibePi's `config.json` → a draft, stored for this user for half an hour: `{token, line, items, secrets, rows, notes, timezone, localhost_broker, broker_answers}`. `items` are what it would make, each `{key, kind, id, body, what, optional}`; `secrets` the secrets it would store, by name only; `rows` every key in the file with what became of it (`carried`, `translated`, `left_out`) and why. Nothing is made. |
| `GET /import/nibepi/review` | `config.read` | The review of the pump's settings after NibePi: `{pump, why, stopped, rows, reading, compared, settings}`. `why` says why there is none (no Nibe pump on the bus); `rows` are the registers NibePi is known to change, each `{register, point, title, unit, did, kind, now, default, default_text, before, usual, differs, writable, low, high, step, names, setting, recommended}`; `reading` and `compared` say how far the reads have come (`done`, `total`, `finished`; `compared` also `unread` and its `rows`, those differing from the default); `settings`, per controlled setting over a listed register, its `baseline` and `choices` |
| `POST /import/nibepi/review/stopped` | `config.write` | NibePi is stopped: the review can read the pump |
| `POST /import/nibepi/review/read` | `config.write` | `{everything}`: read the listed registers, or with `everything: true` every one the pump lets be changed, in the background |
| `POST /import/nibepi/review/write` | `device.write` ⚿ | `{register, value}`: change one of the pump's settings, as `POST /devices/{instance}/write` does, and read it again; refused (400) unless it took |
| `POST /import/nibepi/profile/read` | `config.write` | `{profile, timezone, tank}`: the text of NibePi's `vv_ai_profile.json`, the time zone NibePi ran in (the house's if left out) and the tank (`instance:path`, the first if left out) → `{token, tank, timezone, empty, week, rows}`: the tank's week as it would start, in degrees of the tank, stored for this user for half an hour. Nothing changes |
| `POST /import/nibepi/profile/{token}` | `config.write` | Start the tank's week from it; refused once the week has been learned from a day or more (start it over first) |
| `POST /import/nibepi/{token}` | `plugins.manage` ⚿ | `{items, timezone, model}`: the `key`s of the items to make, the location's time zone, and an S-series pump's model when the draft has none → `{done, problems}`. Each is made as setup would make it; one refused doesn't stop the others. |

### Controlled settings and the plan

A controlled setting is a setting Thermaestro could change. Every controlled setting starts Off: Thermaestro reads and plans, and changes nothing. In Shadow it decides and records what it would do, and sends nothing; in Active it sends.

| Method and path | Right | Body → answer |
|---|---|---|
| `GET /settings` | `config.read` | `[{setting, described, kind, mode, unavailable, shadow_only, works, range, choices, competing, claimed, baseline, last, active, drift, change, standing, reads, failsafe, writes_today, budget}]`: `shadow_only` is why its connection lets it be in Shadow and not Active, as over plain NibeGW; `choices` are an enum setting's values; `competing` lists the device's built-in features that change the same, each with whether it's confirmed off; `baseline` is the value it is restored to, at first the value it was found at; `drift` why it was released after a change made elsewhere, and `change` which change that is, with what the device was last read to have, for `accept-drift`; `standing` how it stands on the device: `as_found` (or restored), `changed` (to be restored later), `restoring` (on its way back), `not_restored` (it failed or is overdue, and is tried again) or `unknown` (a change's result isn't known yet, or an earlier change may still reach the device); `reads` what the device was last read to have, for a block whether it is activated, `null` where that isn't known; `described` is false for one no plugin describes now that isn't Off or that Thermaestro still has changed: it can only be switched Off, and its `kind` is `null`; `failsafe` whether the device's gateway restores it to its original value if Thermaestro stops responding |
| `GET /control/planner` | `config.read` | `{planner, optimizer}`: which planner drives (`rules` or `optimizer`), and how the optimizer did in the last slot: `running`, `ok` (null before its first plan), `why`, `covered` (the controlled settings it decided for), `notes` (`[scope, why]` for each intent left to the rules), `stages`, `cost`, `seconds`, `widened` |
| `PUT /control/planner` | `settings.control` ⚿ | `{"planner": "optimizer"}`: which planner drives. The optimizer drives only the intents whose learned models have been validated; the rules the rest, and everything when a plan fails |
| `PUT /settings/{setting}/mode` | `settings.control` ⚿ | `{"mode": "shadow"}`: `off`, `shadow` or `control`. Leaving Active (`control`) restores the setting to its original value, by Thermaestro itself should the request be cut short. One no plugin describes now takes only `off`. A setting with `shadow_only` is refused `control`, with that reason. |
| `PUT /settings/{setting}/confirmed-off` | `settings.control` ⚿ | `{"features": ["Smart Price Adaption"]}`: these are switched off on the device |
| `POST /settings/{setting}/accept-drift` | `settings.control` ⚿ | `{"change": "…"}`, as `GET /settings` gives it: keep that change made elsewhere. Thermaestro takes control of the setting again from how it is now. Refused where the setting isn't released, is released for another change by now (also one that reads the same, or after a restart), while an earlier change of Thermaestro's may still reach the device, or where the device, read anew, has another value than was shown or can't be read: also over a connection that can't say when a value was read, as over plain NibeGW, and for a setting that no point shows |
| `PUT /settings/{setting}/baseline` | `settings.control` ⚿ | `{"value": 0}`: the value a setting is restored to, instead of the value it was found at; checked against its range or choices |
| `POST /devices/{instance}/write` | `device.write` ⚿ | `{"point": "hp1/x.nibe.47134", "value": 60, "why": "as before NibePi"}` → `{outcome, detail}`: one of the device's settings, outside the controlled settings, changed by a person: sent, read back, counted in the day's changes and audited. Refused for a setting Thermaestro has taken control of through a controlled setting in Active (change its baseline instead); a controlled setting in Shadow or Off over the same setting is taken control of afresh, from the new value, also when the result isn't known. It has its turn with every controlled setting that changes the same register: one started meanwhile waits until the write is read back, and after a write whose result isn't known, is refused for a minute. The device must offer it: on Nibe, a pump on the bus through the Thermaestro gateway protocol (plain NibeGW only reads), any writable register but the word order (48852) and one an activated block has changed, in the register's units and range. |
| `GET /plan` | `plan.read` | `{at, planner, optimizer, decisions, notices, ahead, house_kw, limit_kw, limit_why, order}`: the planner's last round, each decision (`setting`, `op`, `params`, `rank`, `reason` in English and `reason_text` in the caller's language, `planner`: `rules` or `optimizer`) with its `outcome`; `planner`, which drove; `optimizer`, how the optimizer did (as under `GET /control/planner`); `notices`, newest first, are what Shadow would have done (`text` in English, `op`, `params`, `why_text` in the caller's language); `ahead`, the hot-water deadlines to come, each with the cheapest time to charge for it (`charge_from`); the house's power and its limit: the household's, or the grid company's where lower, which `limit_why` names |
| `GET /plan/ahead` | `plan.read` | The optimizer's last plan, hour by hour from `t0` over 48 hours: `price` (null where unknown) and `estimated`, `outdoor`, `kw` (the pump's), `systems` (per climate system: `offset`, `room`, `heat`), `tanks` (`level`, `charge`), `pools` (`temp`, `heat`); `stages`, what it leaves short in each stage's unit; `cost`, `seconds`, `widened`; `covered`, the controlled settings it decided for; `notes`, `[scope, why]` for each intent left to the rules; `driving`. `{"at": null}` before its first plan |
| `GET /plan/alongside?days=7` | `plan.read` | The two planners side by side: `asked`, per controlled setting, what each (`rules`, `optimizer`) asked in the last slot planned (`op`, `params`, `rank`, `why` in English, `why_text` in the caller's language, `driving`); `changes`, how many each asked for in the last `days` (at most 30); `came_out`, per climate system, how far the optimizer's predictions of its rooms were off one, three and six hours ahead (`miss` in °C, over `n` plans) |
| `GET /plan/changes?hours=24` | `plan.read` | Every change asked in the last `hours` (at most 168), newest first: `{t, setting, op, params, who, why, why_text, mode, outcome, detail}`, made, shadowed or refused; `why` is in English, `why_text` in the caller's language (for a change made before reasons were stored in parts, the English) |
| `GET /shadow?days=7&setting=&day=` | `plan.read` | What Shadow would have done, newest first: `{t, setting, op, params, why, why_text, found}`, where `found` is what the device showed at that moment (point → `{value, unit}`: the point the controlled setting is checked by, and those it writes). Over the last `days` (at most 30), or one `day` (`YYYY-MM-DD`, the house's), for one `setting` or all |
| `GET /shadow.csv` | `plan.read` | The same as CSV: `time` (the house's zone), `setting`, `asked`, `value`, `the device showed` (`point=value unit` pairs), `why` |
| `GET /shadow/series?setting=…&days=7` | `plan.read`, `points.read` | For a chart: `pump`, the history of the point the controlled setting is checked by (`{t, value, text, quality}`), and `shadow`, what shadow would have had as steps `{t, value}`: a setting's value; a block's `activated` or `released`; a one-shot setting's `started`, then `null` after 15 minutes |

A controlled setting is written as `<instance>:<path>`, such as `pump:hp1/cs1/heating.offset`.
