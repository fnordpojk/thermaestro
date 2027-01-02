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

The gateway in it does what `gateway/tests/test_late.py` and `test_power_loss.py` show the real one to do. The write path doesn't keep these rules yet.

`core/registers.py`, which nothing uses yet, is to keep them. It is tried in two ways:

- **Against `delivery.py`:** it learns what the model learns, in everything the model can come to know. That finds where the two differ, and never what both leave out.
- **On a device by itself (`loop.py`):** the function decides what is sent, everything it lets through is done, and the register, the gateway's entries and whose each value is are the judge. There is no second description of the rules to agree with. It has what `delivery.py` lacks: several entries for one register, one change after another, a restoration by steps, blocks and their protection, and requests that make no sense.

## The gateway's own restoration, and the same number: exceptions to I6

Each holds only under its own conditions. `loop.py` checks those, not how the outcome looks: anything else that is written over is a violation. For each there are tests of its nearest neighbors, which must be refused.

A change made at the device's own display **between the gateway's own reading and its write** may be written over without anyone being told. So may the same number set there **in the seconds before Thermaestro's own change**, which is later restored as if Thermaestro's. The household has accepted this.

- **A few seconds are at most 5,** from when the device is handed the gateway's read request until it is handed the write. After that the gateway reads again. Tested in both gateways, at the limit and past it.
- **It covers only what the gateway wasn't told.** If the pump states another value, to anyone, or another write passes through, while the gateway's own write waits, that write is withdrawn and the register is read again. Tested in both, by each way it can be told, before the write is queued, while it waits, and right before it is handed over.
- A gateway without that limit isn't covered.
- The search (`run.py`) excuses nothing by it. `loop.py` leaves out a change that nobody is told of in that moment, and has the one that the pump states.

**Someone sets the very number of Thermaestro's, where Thermaestro's is there or was just lost,** and nothing can tell the two apart: they choose the number that is there already; or set another and then that one, with no reading in between; or Thermaestro's own was lost or not kept, and they set its number before the next reading. Later it is restored as if it were Thermaestro's, or changed by it once more and then restored. The household has accepted this too, for as long as Thermaestro has the setting changed, and nothing wider.

- **It holds only where nobody could have known.** The gateway restores nothing unless the last write it passed on to the register was a request of the entry's own client, of the entry's value, **and the pump has stated no other value since, to anyone.** Tested in both gateways. One that doesn't look at both isn't covered.
- `loop.py` names each way it comes about, and the tests hold those names to a list.

**Another program's write right before Thermaestro's own isn't restored by the gateway alone.** Thermaestro reads 45, another program sets 50 through the gateway, and Thermaestro's own 15, sent before it was told of that, is accepted after it. By I6 the 50 is the one to restore, and nobody has read it. So **Thermaestro restores neither: it asks a person,** and the setting stays as it is until they answer; a release for protection doesn't wait for that. But if Thermaestro is gone for the timeout there is nobody to ask, and **the gateway restores the 45.** The household has accepted that, and nothing wider.

- **It holds only for the gateway alone, and only where it goes by Thermaestro's own write as the last one:** nothing else was passed on since, and the pump has stated no other value. Its nearest neighbors are left alone: another write since, or another value read since. Of a block, its own rule below holds. Tested in both gateways.
- `loop.py` names it by itself, and finds a function that goes only by who came last. What is told of once the restoration is on its way is the exception at the display's: nobody can know it then.
- The other choice was to leave Thermaestro's value until Thermaestro is back.

**The gateway passes on a write that replaces Thermaestro's value, loses power before it has stored that, and someone sets Thermaestro's number then.** It is restored as if it were Thermaestro's. The household has accepted this as well, and nothing wider.

- **It holds only for a gateway that stores it at once,** and tries again every 10 seconds where that failed; and only if no other value was read since. Tested in both gateways. Usually storing takes a moment; while the gateway's storage fails, it lasts until that works again.
- The other choice was a gateway that writes nothing while it can't store, and then a block could stay for as long as its storage fails.

**A block that Thermaestro never activated is released for protection.** The household has accepted this as well, and nothing wider. Thermaestro's own request is lost, someone sets the very same block before the next reading, and that is read as Thermaestro's. Thermaestro tries to restore it, which the device accepts and doesn't do. The block is still there, and is then released for protection. The first of the three conditions, that Thermaestro activated it, isn't so, and nothing it was told shows that. It holds only while nothing read or told has shown another value since Thermaestro's request, and only for a release that is needed now. `loop.py` names it by itself. The other choice was to take only the device's own acceptance for an activation: then a block whose answer was lost waits for a person, however cold the tank.

**A reading that the gateway couldn't store is forgotten.** The household has accepted this as well. The device states another value than Thermaestro's while the gateway's storage is failing. The gateway passes that on, and loses power before it could store it. Then someone sets Thermaestro's number, and Thermaestro stays away: it is restored as if it were Thermaestro's. It holds only for a gateway that tries again every 10 seconds, only until its storage works, and **only with a loss of power in between**: a gateway that goes on running forgets nothing, also of what it learned before it could read what it had stored. The other choice was a gateway that holds readings back while it can't store: then nothing can be restored either. `loop.py` leaves it out, as it can't fail to store for longer.

**The gateway releases a block of the household's own.** The household has accepted this as well, and nothing wider. Thermaestro is gone for the timeout. Thermaestro's block was activated, as far as the gateway knows (below), and no reading that counts ("When a reading counts") has shown another value since. Meanwhile a release did work, and someone set the very same block before the next reading. It holds for blocks only, never for an ordinary setting such as the heating offset. `loop.py` names it by itself. The other choice was a block that stays for as long as Thermaestro is gone.

**The same, where another value was read too soon to count.** The household has accepted this as well, and nothing wider. Someone sets another value within 10 seconds after Thermaestro's block was over, it is read within them too, and they set the very same block again before any later reading. Theirs is released. Its nearest neighbors aren't: another value read once the 10 seconds are over ends the block, and an ordinary setting is left after any other value. Tested in both gateways, a microsecond before the limit and at it. `loop.py` leaves it out. The other choice was to count every reading of another value: then a block of Thermaestro's own that was read too soon stays for as long as Thermaestro is gone.

**The gateway takes a reading of a block for its activation.** The household has accepted this as well, under these conditions and no wider. The gateway heard no answer to Thermaestro's block, and a later reading shows it. If Thermaestro's own was never done and someone set the very same block before that reading, theirs is released. Each condition has a test in both gateways that fails without it:

| Condition | Its nearest neighbor, which isn't released on it |
|---|---|
| the gateway handed the pump Thermaestro's own write | one still waiting, or dropped; a person's or another program's |
| the pump didn't refuse it | refused |
| what was read is from after the write could show: 10 seconds after it was over | read before that, and answered after |
| the exact value, on that very register, in full | another number; the register beside it; half of the value |
| nothing since shows that it ended, or that someone else wrote | another value stated, or another write passed on, before that reading |
| the entry is marked as one that only releases | the heating offset, or any other ordinary setting |

It is stored like an acceptance that was heard, lasts through failed releases and restarts, and ends with a reading of another value. The gateway keeps the two apart (`accepted`, `read`). `loop.py` names what it releases of someone else's by itself.

## When a reading counts

"Accepted" doesn't say that the pump shows it yet. A reading taken too soon after a write can show the value from before it, and be wrong both ways: that a block never came, or that a release did nothing. **How long it can last isn't known**, only that it hasn't been seen to last long. Both gateways and Thermaestro's side (`Over.applies_in`) take 10 seconds, counted from when the write was over: answered, or given up on. **A reading counts from that very microsecond on,** in both gateways, in Thermaestro's function and in the models alike; one from a microsecond before doesn't. What something else says was so *at* a moment, such as a start or a report, is another matter: only a reading from after that moment is newer. That is a requirement on the pump, not a known fact: measurements say how it has been, and prove no upper bound.

| | A reading from before that |
|---|---|
| of the block, after Thermaestro's write of it | doesn't say that it was activated |
| of another value, after Thermaestro's write of the block | doesn't say that it ended |
| after someone else's write to the register or one beside it | the gateway writes nothing on it, and reads again |
| while the gateway's own release was out, or right after it | says nothing of what came of that. The report's time is when that write was over, never when the pump took it |
| **of another value, after Thermaestro's write of an ordinary setting** | **counts all the same: the gateway then leaves that setting.** If it was only too soon, and Thermaestro is gone for good, its value stays |

The last row errs on the side of not writing over anyone, as decided for ordinary settings. The household has accepted what it costs: the setting may stay changed for as long as Thermaestro is gone. The price of the others is that a release may wait that long for a reading, and that a change made at the display within those 10 seconds isn't seen as one if it is read only then: should they set the very same block again after it, theirs is released, which the household has accepted (above).

**Whether a reading counts is settled by when it was asked for,** never by what has happened since. So the gateway keeps what it knows of others' writes for as long as the reading that is out may not show them, also when something else is written meanwhile.

**When a write was over, and what follows from that, are two things.** Often it is known only between which moments a write was over (`Over`): an answer that comes with no time says "by now", and nothing of how long ago. Each question takes the end that permits the least:

| Question | Goes by |
|---|---|
| From when on must it show? | the latest it can have been over, and the 10 seconds |
| Who came last? | Thermaestro did only if the **earliest** its own can have been over is later than the **latest** the other's can |
| Did Thermaestro's change end? | it may have, if another value was read once its own can have shown, by the **earliest**. Then nothing is restored or released on its account |
| What is there now? | the latest reading, if it is from after all must show |
| Is what was read before still what to restore? | not if anyone has written something else since, and that reading needn't have shown it, by the **latest** it can have been over. Then a person is asked, though Thermaestro came last for certain |

**Two rules hold over all of that,** and are tried as such (`histories.py`): a time that is missing never adds to what may be done; and the order in which the same things are learned makes no difference to it. So a reading that says nothing of now isn't thrown away: what it says of then is kept, for as long as it may matter.

`Over` checks itself as it is made, so none of them says something that can't be. An event with a bare number for a time, or with none, is refused.

## Who restores, and when

Thermaestro and its gateway can both restore a register. **Neither takes for granted that the other has stopped,** and I4 has no exception here either.

| | The gateway may write | Thermaestro may write |
|---|---|---|
| **Begins** | once no session of Thermaestro's has said anything for the timeout. A session's lease is shorter than that, so nothing sent before can still come in | once the gateway has said that it has one session, this one; and then, for a register, that every entry of it is armed, or, where one is reported, once its acknowledgment is confirmed |
| **Ends** | with any message of Thermaestro's that the gateway takes. What the pump hasn't taken is withdrawn there and then | never by itself. It sends nothing on a session that is lost |
| **In between** | a write that the pump has taken can't be withdrawn. Until it is over, the entry is counted neither as armed nor as reported, and can't be armed, disarmed or acknowledged | it sees that one is missing, and waits for the report |

An entry that only releases a block stays armed through all of this. If Thermaestro is gone again, the gateway goes on, acknowledged or not. **The acknowledgment of a report hands the register back, and shows nothing of it:** the next release takes a reading from after the gateway's write was over and could show. The rules are tried in `loop.py`, in both gateways' own tests, and with Thermaestro's `learn` on the Python gateway's real code (`test_core_registers_gateway.py`, and `joint.py` below). A gateway that goes on although Thermaestro is back is found.

## Where nothing would restore

The other side of the same rules: while Thermaestro is gone, its value may stay, also a block that protection needs gone. **That breaks no promise above, and is reported apart.** `loop.py` gives the cause of every such state, with the shortest way to it, and the tests hold the causes to this list.

**For a block, the gateway goes on until it reads that it is released.** Once Thermaestro has been gone for the timeout, it releases one of Thermaestro's that was activated, by the pump's answer or a later reading, with no other value stated since, though it can't tell whose it is by now. It takes no answer for a release, reads again, and tries again: after 10 seconds, then twice as long each time, at most 15 minutes. Both gateways do, in their source; none is installed.

| Cause | An ordinary setting | A block |
|---|---|---|
| The pump accepted a later write, and didn't do it: Thermaestro's own release, a person's change, or someone else's | stays | released |
| The pump accepted the gateway's restoration, and didn't do it | stays | released, tried again |
| The gateway heard no answer from the pump | stays | released, tried again |
| The gateway couldn't read what it had stored for a while | restored once it can | released once it can |
| The gateway passed on a write, and lost power before storing that | stays | stays where that write activated the block: known when the choice was made, and no choice ended it |
| The gateway lost all it had | stays | the same |
| The gateway never heard that the pump accepted the block, and has read it since. Then a release, Thermaestro's or its own, is accepted and not done | stays | released |
| **The same, but something else was sent there, and not done, before anything read the block** | stays | **stays.** The conditions the household set leave it out: a write in between |
| **The pump showed the earlier value for a moment after Thermaestro's change, and it was read then** | **stays** | released: too soon to count |
| A person said that all is well, or that it may stay | stays | stays: it is what they chose |

An ordinary setting, such as the heating offset, stays as it is wherever it can't be told whose it is, as decided for those.

What the pump did and what the gateway knows of it are apart in `loop.py`: the block may be there with its answer lost. As long as nothing else is sent to the register, the gateway releases it all the same, as the last write is Thermaestro's. `infers=False` in `loop.py` is a gateway that takes no reading for an activation: the tests hold that the block then stays, and that no block of someone else's is released on one.

Outside the table: a gateway without power or without contact with the pump, for as long as that lasts.

## What the models leave out

Agreement between code and model says nothing of what neither has. This is what each of the two has of the world; a change to either changes this table.

| In the world | `delivery.py` | `loop.py` |
|---|---|---|
| A datagram lost, late, twice, or after its sender is gone | represented | simplified: a request comes or not, and may until it is ruled out |
| What rules a late one out: the answer to a cancel, one session left | represented | **assumed**: that it is over is told only when it is |
| Thermaestro killed at any moment, any number of times | represented | represented |
| Storage failing, and killed then | represented | **excluded**: what it knows is stored |
| The gateway losing power, or its file | represented | represented |
| The gateway failing to store | represented | simplified: what it has just passed on may be lost with a loss of power. That storing fails for longer, or in part, is **excluded**; in the gateways' own tests, at each step |
| The gateway can't read what it had stored, and later can | **excluded** | represented: what is said and written meanwhile, and what clients do. Thermaestro is granted nothing then |
| What the pump accepted, apart from what the gateway heard of it | **excluded** | represented, for a block |
| What the pump has done, apart from what it shows yet | **excluded** | represented with `lags`: after any write the earlier value may be read until the pump has done it. A reading after that, but still too soon to count, is **excluded**; in `timed.py`. **Together with a gateway that can't read what it had stored: excluded** |
| The gateway's own write: waiting, taken by the pump, over | **excluded**: it is one step | represented. What becomes of one that was taken comes before anything else |
| The gateway trying again; Thermaestro back at any point of it, and gone again | **excluded** | represented, for a block. **How long it waits, and other registers in its queue, are excluded**; in the gateways' own tests |
| Whose the last write was that the gateway passed on, by which it restores | **excluded**: it restores whatever has the number, so more than it does | represented |
| What the pump has stated since, to anyone | **excluded**, the same | represented: at once, and in order, also while the gateway's write waits. When it was asked, and a write under way meanwhile: in `timed.py` |
| An answer lost; accepted, and not kept | represented | represented |
| "Refused" when it was carried out | excluded (A2) | excluded (A2) |
| Several values of Thermaestro's on one register, with an entry each | **excluded**: one value | represented: two, and a step between |
| Sibling entries with different fates; triggered one after another | **excluded** | represented |
| The count of entries, not saying which is missing | represented, with another register's entry | represented for one register; another's is left out |
| A report, an answer or a write without a time | simplified: no times at all | represented for a report after the gateway has lost power; else **excluded**. In `timed.py` and `histories.py` |
| Someone else's change, at the display or through the gateway | represented, once or twice; not told of | represented, once, and twice from two of the states in `FROM`; told of or not |
| The same number set by someone else | represented; what can't be told apart is listed | the same, by cause |
| A person's requests, and their word that all is well | represented | represented: one request |
| A person's word that a value is Thermaestro's | **excluded** | represented, **assumed true** of what they were shown |
| A person takes time to answer, and something changes meanwhile | **excluded** | represented |
| The same evidence, learned in another order | **excluded** | represented with `stamps` for a report and the readings around it; else **excluded**; in `histories.py`, for every small history. `test_core_registers.py` tries every order of a person's word with readings, answers and reports |
| Why something is restored, and to what | **excluded** | represented: a stop and the minimum temperature |
| Requests that make no sense | **excluded** | represented: wrong targets, no reason, wrong kind |
| Which reading counts, by when it was taken | simplified: read when nothing is under way | simplified: before or after the last word, no more. To the microsecond: in `timed.py` |
| A reading that is wrong, or says a wrong time | excluded (A3) | excluded (A3) |
| How long anything takes, and how much comes in meanwhile | **excluded**, so no rule can rest on it. Nor is any limit in time shown: that requests without end don't hold up the gateway's next try at its storage is in the gateways' own tests | the same |
| Something else written to another register meanwhile | **excluded** | **excluded**; in `timed.py`, to the registers beside and to one further off |
| Two settings on one register; several registers for one setting; two devices | **excluded** | **excluded** |
| Two people; two programs with entries of their own | **excluded** | **excluded** |
| The value read as something slightly else than what was written (rounding) | **excluded** | **excluded** |

## The model against the real code

`loop.py` and the code can each be right by itself and still disagree. `joint.py` takes the same named steps through both: `loop.py`'s model on one side; the Python gateway's real code, its real sessions, a clock and Thermaestro's `learn` on the other. What happens, and what the pump holds, the model says. After every step the rest is compared: what the gateway holds and goes by, all that Thermaestro knows, and what it may do next. Any difference fails.

- **By name,** always run: a reading taken while the gateway's release is out, then its report and the acknowledgment, after which nothing may be released without another reading; the same with a reading taken before the pump shows what it accepted; a block whose answer was lost, with Thermaestro's release or the gateway's own accepted and not done; each condition for taking a reading for an activation. The gateway's write refused, unanswered, or its report lost: `test_core_registers_gateway.py`.
- **At random,** from a seed: 400 runs of 30 steps in every test run, thirty thousand at night.
- **Planted faults** show that a difference would be found: among them a report timed when the pump took the write, and a reading that counts at once.

It isn't in it: a gateway that can't read what it had stored, a write by someone else while Thermaestro's own request is under way (in `timed.py`), a write by someone else while the gateway's is late, and Thermaestro hearing that an earlier request is over while the gateway is at an entry. Nor is any time but before and after: that is the next one's.

## By the clock

The models above have an order of events and no times. `timed.py` has the times, to the microsecond. It runs the Python gateway's real code and Thermaestro's `learn` on one series of steps, and judges each by itself: no second description of the rules, only what was so on the pump (`Facts`) and what Thermaestro was told (`Told`). Each has one thing it must never do: write on a reading that may not show someone else's write, or restore or release a value that may be theirs.

- **What it has that the others don't:** writes to other registers while a reading is out, beside it and further off; writes by others told of with no time; and steps placed right at a limit, a microsecond before it and a microsecond after.
- **At random** it draws those moments far more often than others: 4,000 runs in every test run, 300,000 at night. What it finds is reduced to the fewest steps.
- **In order:** what is written elsewhere while a reading is out, for each register, limit and moment; another value read at each of the three moments, then the former one, in every order of learning.
- **The C++ gateway** is given the same steps. What the Python one holds after each is in `testvectors/failsafe-runs.txt`, and the C++ one has to have the same. A test holds the file to the Python code.
- **It leaves out** restarts, a failing storage, a person, Thermaestro coming back to a gateway that is restoring, and more than one value of Thermaestro's: the others have those.

## Every small history

`histories.py` has neither a gateway nor chance. A history is a few facts, each with the moment it was so: Thermaestro's own change, others' writes, readings. The function learns them **in every order there is**, and **with each choice of times left out**. Three things have to hold:

- what may be done in the end is the same in every order;
- with a time left out, nothing is permitted that isn't with it;
- with one change of Thermaestro's, it is what `right` says. That knows what was so, and nothing of how the function goes about it. Where a time was left out it tries each moment that can have been, and permits only what all of them do.

| | In every test run, all of them | At night |
|---|---|---|
| From one change | up to one write by others and one reading, or two readings: 2,280 histories | all 26,730 with a write and two readings, or two writes and a reading |
| After more: a second change, a new session before or after the answer, a restoration, each thing the gateway can report with and without its time | up to one write and one reading: 4,800 | all 19,680 with two readings, or two writes and a reading; every fifth of the 60,480 with a write and two readings |

The values are Thermaestro's own, the one to restore, another, and a second of Thermaestro's. The moments are those at each limit, a microsecond to either side of it, and some between.

- **What isn't kept changes nothing:** the function drops evidence that can't matter any more. The same histories are tried with nothing dropped, and compared.
- **Planted faults are found** among those of every test run: that the latest a write can have been over is taken for when it was; that a reading from before all shows is passed over; two more of each kind; and that what was read before is restored because Thermaestro came last.
- **It leaves out** four facts or more beside Thermaestro's own, a person's word, what the gateway itself does, and whatever the last column doesn't name.

## What each promise rests on

For the correction, not for today's write path, which breaks them in the ways `known.json` lists. *Search* is `run.py` on the whole write path: until the correction is part of that, what only the search can show **isn't verified** for it.

| | Shown by the models | Needs tests of its own | Not verified yet for the correction |
|---|---|---|---|
| **I1** | `delivery.py`; `loop.py` with two values | the table of `test_core_registers.py` | – |
| **I2** | that storing first is enough: `delivery.py` | – | that it is stored so: tables, transactions, loading |
| **I3** | – | – | all of it: `learn` is given one register, and doesn't know which |
| **I4** | `delivery.py`; `loop.py`, with the gateway's releases | what rules a request out, on the real gateways: `test_late.py`; handing over: `test_releasing.py`, `test_core_registers_gateway.py` | that nothing goes around `learn`; the gate |
| **I5** | both | – | – |
| **I6** | both, but for what is listed below | the gateways' 5 seconds, and writes that pass meanwhile | the reading right before a write, and its 10 seconds |
| **I7** | that it comes to an end where all works: both, from a sample of the states | – | **within what time**, and that anything is tried again |
| **I8** | that nothing owed is dropped: both | how it is described: `test_the_four_ways_a_restoration_is_known` | what is said on the pages, in the log, in results |
| **I9** | – | – | all of it |
| **I10** | – | – | all of it |
| **I11** | both | a person's word is never a reading: `test_core_registers.py` | the same in the database and the log |
| **I12** | `loop.py`: only what was there before is restored | the table | where a value was chosen, or came from an earlier version |
| **I13** | – | – | all of it: the gate |
| **I14** | – | – | all of it |
| **I15** | – | – | all of it |
| **I16** | `loop.py`: from a sample of the states, a person can have it back | – | the same for the planner |
| **I17** | storage down, for one register: `delivery.py` | – | one failure and several settings |
| **I18** | – | that a start or a new session drops nothing: the table | migrations, pruning, new descriptions |
| **I19** | no change that can't be stored: `delivery.py` | – | other failures |
| **I20** | `loop.py`: no activation while a release is due; a block known to be activated is released without a person | the three conditions: `test_core_registers.py` | the reasons themselves: their readings, their order, and that they act at once |

## How far they are tried

Two different things, and a report has to give both: **what a model has** (above), and **how much of that was tried**.

- **All of it:** every state there is within the bounds a test names: how many values, changes by others and requests by a person; and every small history, as its table says. `delivery.py` with one change by others and two datagrams under way, more at night. `loop.py` with one value: nobody else, a block, and a gateway that restores nothing; at night with someone else or a person.
- **As far as named:** two values, steps, a block with two values, and a person who takes their time, the nearest states first. Nothing is said of what is further away.
- **From where it matters** (`FROM` in `test_writepath_loop.py`): the same, but starting from states many steps in: two values where either may be there, a person being asked or having said, a release that wasn't done, Thermaestro's or the gateway's; Thermaestro back while the pump has the gateway's write; a write of the gateway's that waits; an acceptance the gateway never heard, and one that someone has written after; a value that doesn't show yet; a gateway that lost power, or can't read what it had. This goes further along those ways than a search from the start, and no further beside them.
- **A sample:** what it all comes to in the end is tried from every so-manyth state.
- **That a fault would be found** is tried by planting some: rules left out of `delivery.py`, and faults in `learn` and in the gateway for `loop.py`, `joint.py`, `timed.py` and `histories.py`.

## What no rule prevents

- Someone changes the register after the reading that a request rests on.
- Someone changes it between the gateway's own reading and its restoration: the exception above.
- A person says that a value is Thermaestro's, and it isn't. Their word is only of the value they were shown, and ends with the first reading of another.
- A block the household has set is released for the minimum temperature or a pause, if Thermaestro had activated the same one and nothing that was read or told has shown it to end. The household has accepted this.
- Someone sets the very number of Thermaestro's where that is, or was just lost; or where the gateway lost power before it had stored that it was replaced: the exceptions above.

## The files

- `known.json`: every way known to break a promise, each with the shortest case. **They are open defects.** `python -m writepath.search release` fails while it holds any.
- `elsewhere.json`: defects shown by a test of the real code that this search can't reach, each with that test, which is expected to fail. They hold a release up as those in `known.json` do.
- `bounded.json`: for each case every test run tries, by its own name, what it breaks. A case may stop breaking something, never start to. Its name comes from its steps, not from its place in a list. A case that is killed is also named by where: after which step, and which commit or request since, counted. A change to the write path can add such places, take them away or store something else there: the test fails and says which, until the lists are found anew.
- `reached.json`: for each thing that went wrong before, a case in which it comes about.

## What isn't tried

By the search: more than one device; a setting that changes several registers in one request; what is learned being lost while it is stored; migrations; changes to the configuration; two people; the gateway's own code and the real plugin, but for what `elsewhere.json` lists; clocks that jump. By the models: "What the models leave out".
