# The pump test tool: trying a setting on a pump

`thermaestro rig` tries one of the settings Thermaestro changes on a Nibe pump, watches what the pump does, and restores the setting to its original value. It goes through the same code Thermaestro uses when a setting is Active: the tool takes control of the setting with its value recorded first, the change is checked and read back, and on the way out the setting is restored. So what it shows is what Active mode will do.

Run it before switching a setting to Active on a model or firmware where it hasn't been tried, or to report how a setting behaves on your pump.

It **writes nothing unless you give `--write`**. Without it, every step before a write runs (taking control of the setting, the checks, the value it would write) and the pump is only read, through a connection that has no way to send a write. With `--write`, it says what it will write and asks before the first change.

## Running it

```
thermaestro rig offset 192.0.2.10
thermaestro rig block 192.0.2.10 --write
```

The address and the connection options are the probe's ([probe.md](probe.md)): `--protocol`, `--key-file`, `--read-port`, `--write-port` (10000 by default), `--control-port`, `--local-port`, `--model`. `--write` needs `--protocol thermaestro-gw`: over plain NibeGW it only reads, as Thermaestro does.

The checks:

| check | what it does |
|---|---|
| `offset` | Sets climate system 1's heating offset one step up (down at +10), reads it back, and restores it. `--system N` for another climate system. |
| `mode` | Changes the hot-water mode, reads it back, and restores it. By default it goes one mode lower (Luxury to Normal, Normal to Economy), or from Economy to Normal; `--mode eco`, `normal` or `lux` names one. |
| `block` | Blocks the pump's built-in hot-water charges by lowering the current mode's start temperature: to 15 °C through a gateway with the fail-safe timeout, to 35 °C through one without it. It waits until the charge sensor falls below the real start temperature, where the pump would have started a charge, and watches 15 minutes more for one. Then it restores the start temperature and watches for the charge that should follow. |
| `boost` | Starts one extra charge of hot water and watches it until it ends. |
| `auxiliary` | Waits for the auxiliary heater to run, then sets its stop temperature as low as it goes, which keeps it off, and watches it stop. Then it restores the setting. `--setting max_power` tries the auxiliary heater's most power instead, set to 0. |
| `pool` | A pool's start and stop temperatures, each changed and restored. `--pool 2` for the second pool. |
| `periodic` | Whether the pump runs its periodic hot-water increase while the block keeps its charges from starting. `--due` says when the next one is due (`03:30`, or `2026-10-27 03:30`), by the real clock in the time zone the tool runs in, which it shows with the times it prints. In Docker that is usually UTC; `docker compose run --rm --no-deps thermaestro date` shows it. Menu 2.9.1 gives the date and time by the pump's built-in clock, which may be wrong: compare it with a correct clock first. The pump keeps that date in no register the tool can read. Half an hour before then it activates the block and keeps it active until a charge starts and takes the charge sensor to the periodic increase's stop temperature, less a degree, or until an hour after it was due. A tank still warm from an earlier charge shows nothing: only a charge observed during the check counts. It refuses a hot-water mode whose own stop reaches that temperature, since an ordinary charge couldn't be told from the periodic increase. Then it restores the start temperature, and if the increase wasn't observed, watches an hour more for it. A charge that began while the block was active and finished only after the release is reported as that: the block didn't keep it from starting. Run it with any other program that sets the hot-water mode (NibePi) stopped: the block lowers only the current mode's start temperature. |
| `restore` | Restores what a run that was stopped left changed (see below). |

`--minutes` (240 by default) is the longest a check waits for the pump to do something by itself: the tank to cool, the auxiliary heater to start. Ctrl-C ends a check at any time and restores everything.

Before the first write it asks whether the pump's built-in features that change the same settings are switched off: the hot-water schedule (menu 2.3), and on pumps that have it, Smart Price Adaption. A setting whose features aren't confirmed off isn't changed. Where a person has to evaluate the outcome, it asks "Did the pump do what you expected?". Answer `y` or `n`.

If Thermaestro itself runs against the same pump, keep the setting Off or in Shadow there while the pump test tool runs. If another program changes the setting during a check (NibePi, the pump's menu), the tool releases it and doesn't write over it, and the table says so.

**In Docker**, run it inside the container. Its files go to the data volume, `/data/rig`, by default:

```
docker compose exec thermaestro thermaestro rig block 192.0.2.10 --write
```

## What it writes down

The check ends with a table of its steps: what was asked or observed, what came of it, and `ok`, `FAILED` or `-` where there is nothing to evaluate. Its first line says whether anything was written to the pump: "wrote to the pump", "nothing was written" (with `--write`, when nothing needed to be), or "read-only". When everything went as it should on a run that wrote, it says so: that is evidence the setting works on this model and firmware.

The controlled settings Thermaestro marks as tried on the F1245 with firmware 9721R4 (the heating offset, the hot-water mode, the block and the one-time increase) were tried in October 2026, before the log was stored with Thermaestro's data by default. Those runs wrote theirs inside the container, and a rebuild removed them: what each controlled setting's description says was observed rests on the runs as reported then.

`--out DIR` gets them; by default it is `rig/` in Thermaestro's state directory (`/data/rig` in Docker, `/var/lib/thermaestro/rig` otherwise), so they are stored with Thermaestro's own data. Where that directory can't be made, as for a user who isn't Thermaestro's, the tool says so and asks for `--out`. It gets:

- **`rig-<check>-<model>-<time>.json`**, the log: the pump's model and firmware, how many writes it sent, the steps with their times, your answers, and the values watched, once a minute while it waits. It holds no network address or key, so it can be sent with an issue.
- **`rig-state/`**: what the tool has taken control of, stored while it runs. If the tool is killed before it restores them (a power cut, `kill -9`), no check starts until `thermaestro rig restore ADDRESS --out DIR --write` has restored them, with the same `DIR`. Without `--write`, `restore` only says what it would restore. Over the Thermaestro gateway protocol, the gateway's fail-safe timeout restores them by itself once the tool has stopped responding for its time (15 minutes by default); the gateway then notifies `restore` of that, and it writes nothing.
