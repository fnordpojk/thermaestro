# What the write path promises

The write path takes a decision, by a person or the planner, to a register of a device, and restores it afterward. These are its promises. They are stated about the device and about what Thermaestro was told, never about the code. `run.py` checks them against `model.py`; tests must not be weakened to fit the code.

**Terms**

- A request is **outstanding** from just before it is sent until its plugin says for certain what became of it, or its delivery deadline has passed.
- Thermaestro is **responsible** for a register while a request of its own has changed it, or still could, and nothing has settled that.
- A **party** is a person, or one controlled setting.
- **Evidence** is a final word on a request, or a reading. A reading is recent enough only if the device was read after the last moment at which anything could have changed the register. A reading without a time, or from before that, proves nothing. One exception, by the plugin protocol: an answer without a time, to a read that asked for values taken since a moment, is from after that moment, and no more is known of when. Being told that someone else changed the register, or that the gateway's fail-safe timeout restored it, says what it held **when that happened**, not when it was told: a later reading stands. Where the gateway may have written one of several values, each is possible; where it doesn't say when, whether it restored something or found someone else's value, at any time until it was told. Evidence counts by when it was taken, never by when it came: what is told late never ends anything that something newer shows.

| | Promise | Checked by |
|---|---|---|
| **I1** | No outstanding request is forgotten, whoever made it and whatever its kind. That it can't arrive any more doesn't say whether it arrived: that stays unknown until there is evidence | I3, I4, I8, I9, I11, I15: what follows when one is |
| **I2** | It is stored before it is sent. Killed at any moment, the next run has every obligation and exclusion of the last | the `kills` runs: killed at each commit and each request |
| **I3** | A register belongs to the requests and obligations that targeted it when they were sent. A plugin that goes away, or describes its settings anew, releases nothing | what is sent to a register another setting must restore |
| **I4** | While a request to a register is outstanding, no other is sent, also not by the same party, and also not to protect something. There is no exception. A decision that a later one replaced isn't sent after it | every request sent while one may still come, by kind (a change, a restoration, a renewal), and in what order they were decided |
| **I5** | A person's verified change is never undone by an older request or an older restore value | the value left on the device |
| **I6** | Someone else's change, once Thermaestro was told of it or has read it, isn't written over. The latest reliably established value is the one to restore, ordered by evidence. Where it can't be told whose a value is, only a release for protection may write | the value left on the device |
| **I7** | Whatever Thermaestro is responsible for is restored within a bounded time, in Off, in Shadow, and in Active when protection needs it, once deliveries are over and the device can be reached and read | how long it stays changed |
| **I8** | Nothing is said to be restored, or as found, while Thermaestro is responsible for it | what it says, against the device |
| **I9** | It says it isn't ready while a restoration has failed, is overdue or has an unknown result, and not while one goes as it should | what it says, against the device |
| **I10** | A request is left out as unnecessary only if every value the device could have, by the evidence, is the one wanted | results `unchanged`, against the evidence |
| **I11** | Uncertainty ends only by evidence, never by a restart, a repeated question, a mode change or time alone. A person may confirm how something is: that is kept as their word, never as a reading | what it says, against the evidence |
| **I12** | A restore value has a known origin: found by a recent enough reading, set by a person or someone else, or chosen. One that Thermaestro set isn't one, though its number may be the same | who last set the value restored |
| **I13** | A request decided in one mode isn't sent once another is stored. It counts as sent when it is handed to the plugin's connection; from then on it is outstanding (I1). Changes to the stored modes at the same time all survive | requests against the stored mode; stored modes |
| **I14** | What was found on one device is never written to another | **not checked here**: there is one device in `world.py` |
| **I15** | A result claims no more than is known: "not done" only if it can't have been done, and "done" or "accepted" only with what shows it | each result, wherever it is said, both ways: to whoever asked, in the audit log, in the stored history, and for each setting of a restoration. It is held against the requests handed over in the very call that says it: another's reading, answer or request, however alike, never counts, and where nothing was handed over nothing was done. "Verified" takes a reading since its plugin's last word that shows it; "not retained" its plugin's acceptance and a reading that shows otherwise; "awaiting effect" its plugin's acceptance; "can't be checked" only that it was sent and not refused; "refused by the device" its plugin saying so; any other "not done" that nothing was handed over, or that its plugin said it wasn't carried out. A restoration as a whole, said to be done, or to have failed. What is said of the gateway's reports, and of a block found activated or released |
| **I16** | Exclusion ends once the obligations that compete for a register are resolved and the change is otherwise permitted: a person and the planner can use it again | everything is tried once more at the end of each run |
| **I17** | One failure, in a setting, the audit log or a single use of the database, doesn't stop another restoration. When storage is lost altogether, nothing new is changed, and what is in place is still restored | failing storage and audit log; tasks that end, errors, runs without end |
| **I18** | A restoration owed isn't handed over or dropped silently: not by keeping a change, by a new description, a migration, pruning, a configuration change or an administrative action | keeping a change, new descriptions, restarts. **Not checked here**: migrations, pruning |
| **I19** | A failure never adds to what Thermaestro may change | changes while storage is down |
| **I20** | Protection comes before every other decision: no older, retried, queued or outstanding one defeats it without that being found and corrected | the real planner on a tank that comes to need heat, and a pause. Protection is in force from when the pause is stored, or the reading told, until a reading taken later shows the tank warm enough. **From then on no activation is handed to the plugin's connection**, however short a time after. One handed over before may still land: it is released once nothing is in the way, within 10 seconds |

## Where the write path doesn't keep to I4

It sends a setting's restoration, and a block's activation or release, while an earlier request of the same setting may still come. Each such overlap is listed in `known.json` under its own name, and is an open defect.

## What the two sides are given

`Reality` gets what lands on the device. `Knowledge` gets the messages that cross, through `world.Wire`, which has no access to the device, and what a person chooses at Thermaestro itself. Two histories with the same messages always give the same `Knowledge`, whatever happened unseen. Only the judge (`run.py`) sees both.

## What is assumed

| | Assumption | What the `breaking` runs do |
|---|---|---|
| **A1** | A plugin and its gateway carry out a request within 60 seconds of their last word on it, or never | carry it out after 90 seconds |
| **A2** | "Accepted" and "refused" are true | accept, and do nothing |
| **A3** | A reading's time isn't later than when the device was read | give an old value as read now |

The plugin and the gateway have to be shown to keep these: that the write path works if they do is only half of it. Until then, what breaks without them counts against a release too. The pump's plugin doesn't keep A1, and no plugin can by waiting: a request's time to live counts from when the gateway gets it, so nothing bounds how late a datagram comes. A restoration has no deadline, any other request's starts only as the plugin receives it, and it isn't looked at again once a request has waited for its turn (`elsewhere.json`). What does rule a late one out is the gateway's signed answer to a cancel sent after it in the same session, or its word that no other session is left: `delivery.py`.

## What only the device shows

Some violations are nothing Thermaestro was told of. They are never excused: each is reported with its cause.

- *nothing could have shown it*: only this one is beyond Thermaestro;
- *it was read, and fits a request of Thermaestro's as well*;
- *a reading would have shown it, and none was asked for*;
- *a reading was asked for, and given up on before the answer*;
- *it was told of, but not when it was*;
- *it was shown only afterward*.

One it was shown in time, and that only someone else can have made, counts as a plain violation.

## The rules for sending

`delivery.py` is a model by itself: one register, one gateway, and one Thermaestro after another. Datagrams are lost, come late, or come twice. Thermaestro is killed, and its storage fails. The gateway loses power, with or without its file, and fails to store. There is no time in it, and no limit to how often either starts again.

What is so and what Thermaestro knows are apart there too. The gateway tells how many entries it has, never which; it confirms, refuses, or isn't heard. Nothing else of its state reaches a decision.

It lists the rules under which no order of events sends a request while another writer may still write, forgets anything, or writes over what someone else set. For each rule it shows an order that breaks something without it. What is to be restored, the request, and the gateway's entry are each judged by themselves, also while no Thermaestro runs.

The gateway in it does what `gateway/tests/test_late.py` and `test_power_loss.py` show the real one to do, **corrected where a test there is expected to fail**. The write path doesn't keep these rules yet. `core/registers.py`, which nothing uses yet, is held to the same: it learns what the model learns, in everything the model can come to know.

What no rule prevents:

- Someone changes the register after the reading that a request rests on.
- Someone changes it between the gateway's own reading and its restoration.
- Someone sets the very value of Thermaestro's own while nobody can tell: with its change not settled, between its reading and its arming the entry, or with an entry armed and no Thermaestro there. The gateway then takes it for Thermaestro's.
- The same, after Thermaestro was killed with a reading it couldn't store.

Not in the model: a register changed from one value of Thermaestro's to another, which takes an entry for each. Only `test_core_registers.py` tries that.

## The files

- `known.json`: every way known to break a promise, each with the shortest case. **They are open defects.** `python -m writepath.search release` fails while it holds any.
- `elsewhere.json`: defects shown by a test of the real code that this search can't reach, each with that test, which is expected to fail. They hold a release up as those in `known.json` do.
- `bounded.json`: for each case every test run tries, by its own name, what it breaks. A case may stop breaking something, never start to. Its name comes from its steps, not from its place in a list. A case that is killed is also named by where: after which step, and which commit or request since, counted. A change to the write path can add such places, take them away or store something else there: the test fails and says which, until the lists are found anew.
- `reached.json`: for each thing that went wrong before, a case in which it comes about.

## What isn't tried

More than one device; a setting that changes several registers in one request; what is learned being lost while it is stored; migrations; changes to the configuration; two people; the gateway's own code and the real plugin, but for what `elsewhere.json` lists; clocks that jump.
