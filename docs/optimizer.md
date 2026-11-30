# The optimizer

Thermaestro has two planners. **The rules** look at the hours around now: warm the rooms toward the top of their comfort range while it is cheap, let them drift toward the bottom while it is expensive, charge the hot water in the cheapest window before it is needed. **The optimizer** plans the next two days at once, from what Thermaestro has learned of the house, the tank and the pump: how warm the rooms will be hour by hour, when the tank is charged, what the pump will use, and what that costs.

Both plan every 15 minutes. One drives, the one chosen under **Setup → Control**: the rules, until the household switches. The other's decisions are stored alongside, and the **Plan** page shows the two side by side. Thermaestro never switches planners by itself.

## What it needs

The optimizer plans an intent only once what it rests on has been learned and validated (see **Setup → Learned**):

- **a climate system:** how its rooms follow the heating and the weather, how its water follows the offset, and what its radiators or floor give and store; a room with a fresh temperature; the compressor's COP (learned, or as documented) and what it draws;
- **a hot-water tank:** its standing loss and its week of hot-water use, and its volume;
- **a pool:** how fast it warms and cools.

Whatever it can't plan yet stays with the rules, and so does everything when a plan fails or takes over 30 seconds, from waiting for its turn (an answer to something just asked may be planning) to its last solve. An answer gets the same 30 seconds; without the plan's, it says what the request itself does. Plans are solved one at a time: a solve cut off at 30 seconds continues until the solver's own limit, and the next slot's plan, finding it still running, leaves that slot to the rules. Evaluating the intents in a plan, which solves it again, has 30 seconds of its own, one at a time; cut off, the round continues without it. **Setup → Control** lists what it covers and why the rest is left out. A climate system without a room sensor stays with the rules too: nothing measures how its rooms answer.

## How it plans

The horizon is 48 hours in 15-minute slots. Where tomorrow's prices aren't published yet, the price is estimated from the same quarter of the week, by the clock, over the last four weeks, and the plan firms up when they come.

- **The house** follows its learned model hour by hour: the rooms pulled toward the heating water and the outdoor temperature, the building's mass behind them. The forecast's learned bias is taken off the outdoor temperature. Once the model with internal heat gains has beaten it (see [Learned](setup.md)), that one is used, with the household expected home or away as last concluded, away while an **Away** asked for lasts and home after it: with nobody home, staying in the comfort range takes more heat.
- **The water** follows the heating offset, keeping a share of where it was an hour before: a slab in the floor takes hours. The pump gives the heat the water hands the house and what warms the radiators or floor themselves; a slab cooling heats the rooms with heat stored earlier.
- **The compressor** serves one thing at a time: the heating, the tank or the pool share each slot. Its heat is its draw times its COP at that slot's brine and water temperatures. The auxiliary heater gives heat at a COP of 1, as the household's policy for it allows. Where neither of its settings is in Thermaestro's hands, the pump runs it on its own, and the plan counts it as the pump does: it gives what the compressor can't (the pump's degree minutes then run deep and start it), at most half its power, since the pump steps it up only as they deepen, and nothing while the pump's mean outdoor temperature is at its stop or above.
- **The tank** loses heat as learned and is drawn from as its week expects, or, once that has beaten the week, as nine days in ten of the kind ahead (at home, away, leaving, coming back) have drawn at most (see [Learned](setup.md)); **a pool** warms and cools as learned.

The plan stays where its models know the house: the offset no further than a step past what it was learned on, and, as with the rules, no more than three steps from the household's own (its restore value), raised at most a step an hour, and never far ahead of where the water can follow (beyond that, the pump's degree minutes run deep and its auxiliary heater starts; the plan counts that heat at a COP of 1). Each room is planned inside its comfort range by a margin of twice the house model's own error six hours ahead, from 0.25 to 0.75 °C.

Each plan starts from the rooms' mean over the last hour, as the house model was learned, not from the air as it swings with each run of the compressor. And it carries a drift: a share of how far the rooms came out from what the plan an hour before expected for them, so a model a little off is corrected by what it observes. The brine and the household's own load (the house's power less the pump's) are the last hour's means too, and the tank's temperatures as they stood a minute ago: everything measured is read only up to the last minute surely written, so a reading that came in a moment before the round or a moment after doesn't change the plan, and Shadow plans as Active would.

## Priority order

Every intent the household sets is soft, so a plan always exists and says what falls short. The plan is solved in stages, each keeping what the stages before it reached:

1. the hot water's minimum temperature, and what the pump physically can give;
2. the household's priority order: by default rooms not below their comfort range, hot water that must be ready, hot water that should be ready, rooms not above their comfort range, the power limit, the pools' temperature ranges, and price. The household places each row, price anywhere below hot water that must be ready. Price's stage is what the electricity costs, and only with shifting by price on: what comes after price is met only where it costs nothing more. Quiet hours and a fireplace come right after rooms not below their comfort range and hot water that must be ready, wherever those are in the order: no charge in quiet hours, and no heat raised in them or in a climate system with a fireplace on, unless the minimum temperature, a room below its comfort range or hot water that must be ready needs it. So a charge is planned before quiet hours rather than in them;
3. last, closeness to the middle of each comfort range: with price on, among plans that cost the same; with price off, or without prices, it decides, and nothing moves by price.

What each stage leaves short is shown on the Plan page, in its own unit: degree-hours below a comfort range, degrees short at a deadline, kWh over a limit; for quiet hours and a fireplace, the offset steps raised and the hours charged in them, together.

## How each intent stands

After each slot's plan, every intent it plans is evaluated against it, over the next day (further ahead, the forecast and the prices are guesses):

- **at risk** where the plan expects a miss: a room planned more than 0.1 °C below its comfort range for an hour or more, not counting the hours its heat needs to show (from when the comfort range last rose, or from now), or the hot water planned more than 0.3 °C short at a deadline;
- **yielding** where that miss is a higher intent's doing: the plan is solved once more with the short intent's stage ranked first, and if it is met then, the intent was yielding, to the stages above it that came out worse. An intent already ranked first can't yield: it is at risk;
- otherwise **active**, as planned met.

As something is asked for, the optimizer makes a plan with it, stored nowhere (it doesn't change the slot's plan, or how its predictions are checked), and the answer says what that plan makes of it: ready by its time; about how many minutes late and how warm the water would be at its time instead, the two choices there are; or not within two days. How late comes from the tank's own model charged from now, since a plan stops charging for a deadline once it has passed; where the tank could make it in time and the plan doesn't, something ranked above it comes first, and the answer says it is short. A room that won't reach its comfort range is named with how warm it will be and by when, another request that would yield to it is named, and where the deadline lies past the published prices, the plan firms up once tomorrow's are out.

An intent is changed, and sent as an event, only when its state or what it yields to changes: the plan's figures move every slot. The house's own measurements give what is missed: a room below its comfort range for over half an hour once its heat could show, the hot water below its minimum temperature, a bath not met by its latest. See [the Events page](setup.md#what-happened-the-events-page).

## From the plan to the settings

The heating offset takes whole steps, and every change is a write. Over the next four hours, the optimizer picks the steps that come closest to the plan, half a step either side counting as on it, each change costing a step held wrong for an hour and a half, and the last step counted as staying as long again past the four hours (so a step a little off the plan is put right, not kept round after round), and no more changes than what is left of half the day's write budget, after the changes since midnight, spread over the hours left. With a room below its comfort range now, the offset isn't lowered, and with one above it, it isn't raised, whatever the plan expects. A tank is charged with one extra charge where the plan charges it now for a hot-water deadline, and at once where the household asked for a boost now (any block on the pump's built-in charges released for it). For price, the tank is thermal storage: the pump's built-in charges are blocked while the plan charges it no sooner than an hour on, and the block is released once the plan charges it within the next slot, where the charge sensor is below the current mode's start, so the pump charges then (only with shifting by price on and prices; otherwise the pump's built-in thermostat applies). Behind a gateway with no fail-safe timeout, a block is held only while the tank's top is more than 5 °C above its minimum temperature, it is released whenever the plan charges soon, and it lasts three hours at most, as the rules' do, and then none begins until the pump has charged. Near its minimum temperature, every block is released, and below it a charge is started, whatever the plan. Nothing is blocked while the pump's periodic increase is off or set more than 7 days apart. A pool's start temperature is set just above where it is when the plan heats it now, and else at the bottom of its comfort range, where the pump heats it again by itself; a pool's heating is never switched off. The auxiliary heater is kept off where the plan doesn't use it, unless the household leaves it to the pump: its stop temperature set to −15 °C, no lower, so with the mean outdoor temperature below that the pump may still use it.

**Compressor starts** stay at the pace the pump keeps by itself: a charge that would start an idle compressor waits for it to run while the day's starts are ahead of the pace the pump kept on its own (learned from the last week), unless the hot water's minimum temperature, a room below its comfort range or hot water that must be ready needs it. A compressor that stopped within twenty minutes isn't started for price.

## Checking it

The **Plan** page shows the plan ahead as a chart (the price, the rooms, the tank, the pump's kW), what it leaves short, both planners' last decisions side by side with the one driving marked, how many changes each asked for, and how the optimizer's predictions of the rooms came out one, three and six hours ahead. [Replaying](replay.md) a recorded period runs the learners over it.
