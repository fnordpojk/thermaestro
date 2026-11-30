"""`thermaestro rig`: the pump test tool, a controlled setting tried on a real Nibe pump,
through the core's own write path.

Each check takes control of a controlled setting as Thermaestro does when Active (the claim,
the baseline, the request, the readback), watches what the pump does, asks a person where
one must evaluate, restores the setting to its original value, and ends with a table and a
log. What it shows is what Active control will do, because it is the same code: the Nibe
plugin, the values and the executor, run as the daemon runs them.

**Read-only unless asked.** Without `write`, the transport has no way to write and the
controlled settings are in Shadow: everything before the send runs (the claim and its
baseline, the competing features, the preconditions, the range), and what would be written
is shown. With `write`, the check says what it will write and asks before the first change.

**Restored on every way out.** A check restores each controlled setting itself; one that
ends early (a failure, Ctrl-C) has the rest restored as it stops. What it took control of
(the claims, the hot-water block's release) is stored in the state directory, so a run that
was killed is restored later by `restore`, and no check starts until it has been.

The log names no address or key, as the probe's report doesn't, so a tester can send it.
"""

from .bench import FORMAT, Options, Report, RigError, Step, terminal_ask
from .checks import CHECKS, run

__all__ = ["CHECKS", "FORMAT", "Options", "Report", "RigError", "Step", "run", "terminal_ask"]
