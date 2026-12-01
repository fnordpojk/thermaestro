# Replaying a recording

A period of a running installation can be exported and the learners run over it again, day by day, as they would have run then: to see what they make of real data, to score the hot-water draws they find against what the household noted, and to check a change to a learner against weeks already recorded.

## Exporting

On the machine Thermaestro runs on, from its state directory's database (in Docker: `docker compose exec thermaestro thermaestro export /data/week.jsonl.gz`, then `docker compose cp thermaestro:/data/week.jsonl.gz .`):

```sh
thermaestro export week.jsonl.gz --days 14
```

`--days` is how far back from now; the raw history is stored for 14 days, its 15-minute aggregates far longer, but the learners need the raw readings. The file is gzip-compressed JSON lines: a header, then one record a line. It holds:

- what each plugin described of its devices (a unit's serial number left out);
- the configuration learning reads: the house's answers, rooms, sensors, the outdoor references, names, control, the documented figures, the climate and the weather choice; of the location, only its time zone and hemisphere;
- the history in the period, raw and as 15-minute aggregates;
- the forecasts' and prices' intervals, and the forecasts stored at lead times with what was measured then. Where a provider gives cloud cover but no sunlight, the sunlight worked out from it is in the file, since the coordinates aren't;
- what was decided (in Shadow, what would have been), with what the device showed;
- intents, presets, what had been learned, and how the inputs were evaluated;
- each climate system's hours as the house learner stored them, with the sun and wind as forecast then. Past forecasts are kept only a week, so for older days these hours are the only record of the sun the learner was given.

**Not in it:** accounts, sessions, API tokens, the audit log, secrets, and plugins' connection settings (hosts, ports, keys). Room, sensor and device names and MQTT topics are. Look through a file before sending it to anyone.

## Replaying

```sh
thermaestro replay week.jsonl.gz replayed/ --labels hot-water.csv
```

The replay loads the export into a new database in `replayed/` and steps through it a day at a time: at each day's end, an hour on, it adds what had been recorded by then, evaluates the inputs and runs every learner with the clock at that moment. The raw readings are stored as long as on the installation (14 days, or `--raw-days`) and older ones folded into 15-minute aggregates, so the learners get what they would have had then; the export's own aggregates come in day by day too. Nothing learns from what came after, so replaying fewer days (`--days 3`) gives the same values for those days. It needs no plugin and touches no device.

An export holds what was stored when it was made, so it is replayed only by a Thermaestro at the same database version: its header says which, and the replay refuses an export made at another, rather than skip or misread what a migration has since renamed or reshaped. Export the period again, or convert the file and its header's version.

Whether anyone was home is worked out as it would have been, minute by minute in between, with the readings added every five minutes and only what had been learned by then (see [Whether anyone is home](setup.md#whether-anyone-is-home)). Each conclusion is written with when what it concluded began, by the evidence, and when it was concluded.

Each day replayed is then labeled as the learners read it at the end, by its waking hours (07:00 to 22:00 in the house's time):
- **home**: someone was home at their start and at their end, out between or not (at work, at school);
- **away**: nobody was, at either; a visit in between (the cat sitter) leaves the day away;
- **departure** from home to away, and **return** from away to home;
- **unknown** where any waking hour isn't known.

Each conclusion counts from when what it concluded began, so an absence concluded after a quiet day is away from the last activity. Before the first conclusion, the draws the tank's learner stored are assessed by the same rules, as for a house whose only evidence is its hot water.

Then how the learners did by condition, each day evaluated with what they had learned by the night before it, validated or not:
- **the house**, per climate system: from each hour, six hours ahead, by the house model and by the one with internal heat gains, against what the rooms did; by whether anyone was away in those six hours, as concluded by the end. The model with internal heat gains is given who was home then, so this shows the house's physics, not how well an absence was foreseen;
- **the tank**: what would be drawn by the end of each three hours of a day, by the week and by the line by kind of day as each stood at its midnight, against what was drawn; by the day's kind, scored by the quantile loss at nine in ten (a line too low counting nine times what one too high does), with how often the draws stayed within the line.

The replay prints a line for each, for example:

```
house pump:hp1/cs1: away 81 h, off by 0.365 °C (with the household's heat 0.331 against 0.347, 42 h); home 130 h, off by 0.388 °C
tank pump:hp1/dhw, quantile loss: away 3 days, the week 0.228, by kind of day 0.379 (drawn within it 1.0); home 8 days, the week 0.682, by kind of day 0.273 (drawn within it 0.696)
```

What it writes to `replayed/`:

| file | what |
|---|---|
| `audit.json` | the export's SHA-256 and header, the days replayed, each point's coverage (first and last sample, how many, the hours between), whether anyone was home as concluded, each day's label (`conditions`), and the scorecard's totals |
| `occupancy.jsonl` | whether anyone was home: each conclusion, its state, why, when what it concluded began, when it was concluded, and its details |
| `conditions.json` | how the house and the tank learners did by condition (also in `audit.json` as `by_condition`): per climate system and condition, the hours, the house model's mean miss, and on the hours the model with internal heat gains had too, both misses; per tank and kind of day, the days, the week's and the line's quantile loss, and the share of blocks drawn within the line |
| `learned.jsonl` | every learned value after each day: its state, value, what is used, and why |
| `learned.json` | what was learned at the end, alongside what the installation had learned when it was exported |
| `inputs.json` | how each input was evaluated at the end |
| `scorecard.json` | with `--labels`: each label, found or not, and the draw it matched |
| `replay.db` | the replay's database, to look into |

## Labels for hot-water use

A CSV file with a header, `time,what` and, where known, `liters`; the time in the house's time zone:

```csv
time,what,liters
2026-10-14 07:15,shower,
2026-10-14 19:30,bath,120
2026-10-15 08:05,dishwasher,
```

A label is found where a draw started or peaked within an hour of it, each draw matching one label at most, the nearest first. The scorecard counts what was found, what was missed, and the draws no label explains: small draws nobody noted end up there, so the count of found and missed says more.
