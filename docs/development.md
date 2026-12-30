# Developing Thermaestro

How the repository is laid out, how to run Thermaestro and its tests from a checkout, and how to change the files that are generated or translated.

## The repository

| Path | What it holds |
|---|---|
| `src/thermaestro/` | The core, its web UI and API, and the plugins that ship with it |
| `gateway/` | `thermaestro-gateway`, its own package: the gateway between a Nibe pump's RS485 bus and UDP, for a Linux machine. A uv workspace member, with its own tests in `gateway/tests/` |
| `tests/` | The core's tests, the fakes they run against, and the simulated house in `tests/plant/` |
| `testvectors/` | Byte-level vectors for the Nibe bus framing and the gateway protocol, shared with esphome-nibe |
| `scripts/` | Generators for checked-in files, and the license check |
| `docs/` | This and the other documentation |
| `Dockerfile`, `compose.yaml` | The container, built from source ([docker.md](docker.md)) |

The packages under `src/thermaestro/`:

| Package | What it does |
|---|---|
| `cap/` | The plugin protocol: the messages, the device model, the standard point names (`vocabulary.py`), the sockets, and the conformance suite for plugins ([plugins.md](plugins.md)) |
| `core/` | The daemon: the plugin host, the values and their history, sensors, weather, prices, MQTT and Home Assistant discovery, the house model, the write path (`executor.py`) and the audit log |
| `intents/` | What the household wants: intents, presets, how they resolve, and the intents' JSON Schema |
| `planner/` | The rule-based planner: what to ask of each controlled setting and why (`rules.py`, pure functions of a `Situation`), and the service that gathers the situation and asks the executor (`service.py`) |
| `store/` | The state database and its migrations, the configuration, secrets, the start-up file and the directory layout |
| `auth/` | Accounts, passwords, groups and permissions, user preferences, the setup code |
| `web/` | The web UI (FastAPI, Jinja2 templates, htmx) and the API ([api.md](api.md)), translations in `web/locale/` |
| `nibe/` | The Nibe plugin: register maps, the pump families, the transports (plain NibeGW, the Thermaestro gateway protocol, Modbus TCP), the probe ([probe.md](probe.md)) and the pump test tool (`nibe/rig/`, [rig.md](rig.md)) |
| `homeassistant/` | The Home Assistant plugin, over its WebSocket API |
| `energy_charts/`, `entsoe/`, `nordic_sites/`, `octopus_agile/`, `omie/`, `tibber/` | Price plugins |
| `met_norway/`, `smhi/`, `open_meteo/` | Weather plugins |

The plugins that ship are found through the `thermaestro.plugins` entry points in `pyproject.toml`.

## Getting set up

You need [uv](https://docs.astral.sh/uv/). Thermaestro needs Python 3.13 or later; CI uses 3.13.

```sh
uv sync --all-packages
```

`--all-packages` installs the gateway workspace member too, which the core depends on. `uv sync --python 3.13 --all-packages` matches CI's Python exactly.

### The command line

`uv run thermaestro --help` lists the commands:

| Command | What it does |
|---|---|
| `run` | Run Thermaestro |
| `setup-code` | Print the code for creating the first administrator in the web UI |
| `admin create NAME [--group G]`, `admin reset-password NAME` | Users, from the host: add one (in Administrators unless `--group` says otherwise), or set a password and enable the user |
| `audit verify [FILE]` | Check the audit log's chain |
| `status` | What Thermaestro reads, through its API; an API token in `THERMAESTRO_TOKEN` |
| `nibe-logset MODEL OUTPUT` | Write a LOG.SET for a Nibe bus pump, to copy to a USB stick |
| `probe HOST` | Read a Nibe pump, writing nothing to it ([probe.md](probe.md)) |
| `rig CHECK HOST [--write]` | Try a setting on a Nibe pump through the write path, and restore it; read-only without `--write` ([rig.md](rig.md)) |
| `import nibepi CONFIG` | Read NibePi's `config.json` and say what Thermaestro would make of it, changing nothing ([nibepi.md](nibepi.md)) |
| `export OUTPUT [--days N]` | Write a period of what was recorded, decided and learned, without accounts, secrets, addresses or coordinates ([replay.md](replay.md)) |
| `replay EXPORT OUT [--labels CSV]` | Run the learners over an export, day by day, as they would have run then ([replay.md](replay.md)) |

`--log-level` (before the command) sets the log level; the default is INFO.

The gateway has its own command: `uv run thermaestro-gateway --help`.

### Running it locally

Thermaestro reads its start-up file from the configuration directory and stores everything else in the state directory. They default to `/etc/thermaestro` and `/var/lib/thermaestro`. The variables `CONFIGURATION_DIRECTORY` and `STATE_DIRECTORY` move them, as systemd and the Docker image set them. To run from a checkout:

```sh
mkdir -p dev/config
cat > dev/config/thermaestro.toml <<'EOF'
[web]
listen = "127.0.0.1"
port = 8080
https = false
EOF
CONFIGURATION_DIRECTORY=$PWD/dev/config STATE_DIRECTORY=$PWD/dev/state uv run thermaestro run
```

The start-up file is optional; without it, the web UI listens on all addresses, on 8080 for HTTP and 8443 for HTTPS with a certificate of its own. `store/startup.py` lists every key.

On the first start, the database is created and migrated, and the log shows a setup code for creating the first administrator at `http://127.0.0.1:8080`. The code works once, for 60 minutes; `thermaestro setup-code`, with the same variables, shows it or makes a new one. The state directory and its files are made readable by your user only.

## Checks and tests

CI (`.github/workflows/ci.yml`) runs these for every push or pull request that changes more than the docs and the website (`docs/docker.md` counts as code: CI runs its backup and move). A push to `main` of a commit CI has already passed on its branch, as a fast-forward is, isn't run again. The sign-off check (`signoff.yml`) runs for every one. Run them before pushing:

```sh
uv lock --check
uv sync --locked --all-packages
uv run ruff format --check
uv run ruff check
uv run mypy
uv run python scripts/make-testvectors.py --check
uv run pytest -n auto --durations=25
```

- **ruff** formats and lints, with a line length of 100. The rule sets are in `pyproject.toml`, with the few per-file exceptions and why each is there.
- **mypy** runs in strict mode over `src`, `gateway/src`, both test folders and `scripts`.
- **pytest** runs `tests/` and `gateway/tests/`, with `-n auto` a worker per core (pytest-xdist), so a test mustn't depend on another's files, ports or order. Warnings are errors, and an `xfail` that passes fails. Async tests need no marker. CI splits the tests over four machines, and passes only if all four do. `TEST_PART=0/4` before the command runs the first of those parts.

`uv run pytest tests/test_core_values.py` runs one file, as usual.

CI also builds the container and starts it as `compose.yaml` does, and runs the backup and move in [docker.md](docker.md). A separate job checks licenses (below).

### The nightly run

Tests marked `@pytest.mark.nightly` are long simulated runs over many scenarios, and are left out by default. `.github/workflows/nightly.yml` runs them each night, and measures the coverage of all the other tests, which would double the time of every CI run:

```sh
uv run pytest -m nightly --durations=20
uv run pytest -n auto --cov
uv run coverage report --fail-under=94 --include=src/thermaestro/nibe/transport/tgw.py,src/thermaestro/core/executor.py,src/thermaestro/nibe/plugin.py,src/thermaestro/nibe/rig/checks.py
```

**Coverage** counts lines and branches in `thermaestro` and `thermaestro_gateway`, and prints what each file misses. The nightly run fails below 90 % in all. The write path has a floor of its own, 94 %: the gateway client, the executor, the Nibe plugin and the pump test tool's checks, which decide what reaches a pump. That floor is raised as their tests grow.

Among them, the optimizer against the rules on six seeded houses, and alongside them the optimizer given the truth: the weather as it comes, every price, each day's draws. Each night's warnings give all three for each house. A gap to the rules is reported, and only a loss far beyond what the optimizer has shown fails. Given the truth, the optimizer isn't a floor for a single house: acting on a model that is a little off, better information can cost more there. Only the sum over many houses says what perfect information would be worth.

### What the tests run against

Nothing in the tests reaches a real device or the internet. They use stand-ins:

| Stand-in | What it plays |
|---|---|
| `gateway/tests/simpump.py` | A Nibe bus pump on a pseudo-terminal: the MODBUS40 side of the bus, read and write tokens, LOG.SET pushes. `OtherClient` is another program on the same gateway. `tests/conftest.py` puts the Python gateway in front of it. |
| `tests/simspump.py` | A Nibe S-series pump: a small Modbus TCP server. Writes are recorded and never applied. |
| `tests/plant/` | A house, a hot-water tank and a pool behind a simulated Nibe pump, in simulated time. See below. |
| `tests/capfake.py` | One invented heat pump, for the plugin conformance suite. `flaws` makes it break one rule at a time. Run as a script, it connects to a core from its own process. |
| `tests/settingfake.py` | An invented device with one controlled setting of each kind, for the write path. It can accept a write but not keep it, refuse one, answer slowly, or be changed by someone else. |
| `tests/hafake.py` | Home Assistant's WebSocket API, as much as the plugin uses. |
| `tests/tibberfake.py`, `tests/entsoefake.py`, `tests/spotfake.py` | The price sources, in their real formats with invented values. `spotfake.py` covers Energy-Charts, Beneficial Apps' Nordic price sites, OMIE, Octopus and the ECB's rates. |
| `tests/weatherfake.py` | MET Norway, SMHI and Open-Meteo. |

**The plant** (`tests/plant/`) is for behavior tests of the whole core. A `Scenario` is drawn from a seed (`draw(seed, emitter=...)`), with the house's parameters taken from plausible ranges, so the core is never tested against its own assumptions. A scenario is plain data and can be saved as JSON to keep a failing case. The model (`plant/model.py`) heats it roughly as an F1245 in auto mode does. Each house is its air, its walls and its emitter, with the air following the walls as a room's does, so a room doesn't lose a degree in minutes when its heating stops. With a planner driving (`tests/test_planner_plant.py`), the house is run as a household lives in it: each day's hot-water draws differ a little, the next day's prices come out at 13:00 and are estimated beyond, and the optimizer's weather forecast is off by an error that grows with how far ahead it looks. Everything the pump shows or is sent is a register word, so a write over the bus takes effect.

- `plant/vloop.py` runs the test in simulated time: the event loop's clock jumps ahead whenever nothing is ready, so days pass in seconds. `simulate(main, start_time)` runs a coroutine that way.
- `plant/bus.py` is the pump's bus in process, encoded and parsed by the same code as the gateway.
- `plant/harness.py` runs the core against it: `async with running(Sim(scenario, tmp_path)) as sim:`, then `await sim.advance(seconds)`, `sim.value(point)`, `sim.plant`, `sim.bus.writes`. A `decide` callback stands in for the planner and asks for changes through `Sim.act`.
- `plant/planning.py` runs the real planner on it instead: rooms with the plant's sensors, the intents given, and the prices from `plant/market.py`, a seeded day-ahead series with optional extremes.

`tests/test_plant_stack.py` shows the pattern with a stand-in; `tests/test_planner_plant.py` with the planner; `tests/test_rig.py` runs the pump test tool's checks on the plant, its own small core over `plant/bus.py`.

`tests/test_web_lived_in.py` loads every page and every read of the API, in each language, over a house the plant has run for three days with an outage on the second, the learners run over what was recorded. None may answer with a server error, and no failure may be left open. A new page or endpoint is in it without more: its path parameters need a value in `PARAMS`. A test over an empty site shows a page renders; this one shows it renders with what a running installation collects.

## Generated files

These files are checked in and generated. Don't edit them by hand.

| File | Made by | Checked by |
|---|---|---|
| `testvectors/*.json` | `uv run python scripts/make-testvectors.py` | CI, with `--check` |
| `src/thermaestro/cap/data/thermaestro-cap-*.schema.json` | `uv run python scripts/make-capschema.py` | `tests/test_cap_schema.py` |
| `src/thermaestro/intents/data/intent.schema.json` | `uv run python scripts/make-intentschema.py` | `tests/test_intents.py` |
| `src/thermaestro/nibe/maps/data/bus.json`, `s-series.json` | `scripts/make-registermaps.py` | not in CI: the sources stay outside the repository |

Each script also takes `--check`, which fails if the checked-in file differs from what it would write.

- **The test vectors** are built with `struct` and `hmac` directly, not with the codec under test. esphome-nibe tests against the same files. They are available under the MIT License as well (`testvectors/README.md`).
- **The plugin protocol's schema** comes from the message types in `cap/`. Change a message, then run the script.
- **The register maps** need the source files: `--modbusmanager` (NIBE ModbusManager CSV exports), `--nibepi` (NibePi's `models/*.json`), `--nibe-lib` (the nibe library's `nibe/data`) and `--official` (Nibe's S-series register list as `pdftotext -layout` gives it). `src/thermaestro/nibe/maps/data/README.md` names the sources and their licenses.

### Vendored web files

`src/thermaestro/web/static/vendor/` holds htmx and uPlot, with their licenses. `vendor.json` pins each file's SHA-256, and `tests/test_web_vendor.py` fails if a file differs or isn't listed. Update a file and its hash together.

### License check

The runtime dependencies may be permissive, LGPL, MPL-2.0 or GPLv3/AGPLv3; GPLv2-only and EPL are not allowed. CI checks this in an environment without dev dependencies:

```sh
uv sync --locked --no-dev --all-packages
scripts/check-licenses.sh
uv sync --all-packages   # the dev dependencies back
```

A license string the script doesn't know fails the check, and needs a person to look at it.

## Translations

The web UI is in English, Swedish and German. The messages are marked in code with `_()`, `gettext`, `ngettext`, and `mark()` for text stored in a table and translated where it is shown (`web/i18n.py`, as in `web/labels.py`), and in templates with `{{ _("...") }}`. `babel.cfg` says which files are read.

The catalogs are in `src/thermaestro/web/locale/`: the template `messages.pot` and `sv/LC_MESSAGES/messages.po` and `de/LC_MESSAGES/messages.po`. Thermaestro reads the `.po` files when it starts, so there are no `.mo` files to compile.

After adding, changing or removing a message:

```sh
uv run pybabel extract -F babel.cfg -k mark --no-location --sort-output \
    -o src/thermaestro/web/locale/messages.pot src/thermaestro
uv run pybabel update -w 88 -i src/thermaestro/web/locale/messages.pot \
    -d src/thermaestro/web/locale
```

`-w 88` keeps the catalogs' current line wrapping. Then translate the new entries in both `.po` files, and clear any entry `pybabel update` marks `fuzzy`. `tests/test_web_i18n.py` fails if the template is missing a message from the code, still has one the code no longer uses, or if a language lacks a translation or has a fuzzy one.

## The database and its migrations

The state is one SQLite database (`store/database.py`). Its schema is versioned: `MIGRATIONS` is a tuple of SQL scripts, the database's `user_version` says how many have run, and on opening, each one not yet run runs once, in its own transaction. A database from a newer release is refused.

To change the schema, append a script to `MIGRATIONS`, with a comment saying what it is for. Never change one that has shipped.

- **Use `IF NOT EXISTS`** (`CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`) and `INSERT OR IGNORE`. The migration tests set an existing database's version back and open it again, so later migrations run a second time on tables that already exist.
- **A removed or renamed configuration field needs a migration.** The configuration is stored as JSON documents (the `config` table), and every configuration model forbids fields it doesn't know (`extra="forbid"` in `store/config.py`). A field left behind in the stored configuration makes it fail to load. Remove or rename it with `json_remove` or `json_set` in a migration, as migration 7 does, and add a test in `tests/test_store_database.py`: store the old shape, set `user_version` back to the version before (below 37, with the table renamed back to `settings`, as `back()` in that file does), open the database, and check the configuration loads.

## Conventions

- American English, in code, messages and documentation.
- Short commit messages: a subject line, and at most a few lines on why.
- Every commit signed off (`git commit -s`), as [CONTRIBUTING.md](../CONTRIBUTING.md) says. CI runs `scripts/check-signoff.sh` on the commits a push or pull request brings; to check a branch yourself, `scripts/check-signoff.sh main..HEAD`.
- Secrets live in the secrets file (`store/secrets.py`), never in settings. Their values never appear in a repr, a log line or an error message; logs name a secret only.
- A change that adds a translatable message updates the catalogs and both translations in the same commit, or the tests fail.
- **No error only in the log.** Where code catches an error and goes on, it hands it to `core.failures`: `failures.failed(part, what, error)` logs it with its traceback and raises it as an event, and `failures.worked(part)` clears it when that part next works (`moment=True` where there is no next time). The web UI and the API answer an error nothing else handled with an ID instead of a bare 500 (`web/failing.py`), and a page made of independent parts builds each through `Parts`, so one failing doesn't take the page with it.
- **The learners' rows are typed.** What the learners store in `learn_events` is written and read through `learn/records.py` only, each kind a model. A day passed over for a gap is its own model (`Gap`), so a reader that takes a day's counts has to tell the two apart, or the type check fails. A field added to a kind needs a default: rows are stored for 400 days.

## More

- [plugins.md](plugins.md): the plugin protocol, and writing a plugin
- [api.md](api.md): the HTTP API
- [mqtt.md](mqtt.md): the MQTT topics and Home Assistant discovery
- [gateway-protocol.md](gateway-protocol.md): the Thermaestro gateway protocol and the Nibe bus
- [probe.md](probe.md): the read-only probe
- [rig.md](rig.md): the pump test tool, trying a setting on a pump
- [docker.md](docker.md): running it in Docker
