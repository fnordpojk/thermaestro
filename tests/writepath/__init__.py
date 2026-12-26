"""A search for sequences of events that break what the write path promises.

- `INVARIANTS.md` says what is promised, and what is assumed of the plugin and the gateway.
- `model` is the reference: what physically happened (`Reality`), and apart from it what Thermaestro
  was told (`Knowledge`). It knows nothing of the write path's code.
- `world` is a simulated device with its gateway and plugin, which reports to both.
- `events` is what can happen, and the orders it is made to happen in.
- `run` runs one sequence in simulated time, compares the write path with the model, and shortens a
  sequence that breaks something.
"""
