# Thermaestro gateway

A gateway between a Nibe heat pump's accessory bus and Thermaestro, for a Linux machine with an RS485 adapter, such as a Raspberry Pi next to the pump. It answers on the bus as a MODBUS40 accessory and passes the pump's traffic on over UDP. It can run alone, with Thermaestro on another machine.

It speaks two protocols:

- **Plain NibeGW**, as esphome-nibe does, on a read port and a write port.
- **The Thermaestro gateway protocol** on its control port. It reports what happened to every request, with timing from the bus, checks its input, keeps health statistics, and can require a pre-shared key. See [the protocol](../docs/gateway-protocol.md).

```
thermaestro-gateway /dev/ttyUSB0
```

`thermaestro-gateway --help` lists the options: the ports (read 9999, write 10000, control 10090 by default; 0 turns one off; with a key, the plain write port is off unless `--write-port` opens it, since it takes writes without the key), the addresses allowed to send requests, fixed forwarding targets, and the file with the control port's key. `--rtscts` turns on hardware flow control for an adapter wired for it, as openHAB's NibeGW program does by default; without it, there is none.

**Who gets the bus traffic.** A plain NibeGW client gets it for 2 minutes after the last datagram it sent to the read or write port; a `--target` gets it always. Give one for a client that may send nothing for longer. Home Assistant's Nibe integration, for one, sends nothing while everything it shows comes by LOG.SET; without a target its values would then arrive with gaps. Its target is its host and its listening port, 9999 unless changed.
**The fail-safe timeout.** With a key, a client may ask the gateway to put back what it changed if it goes offline. Once the client has said nothing for the time it asked for (15 minutes by default), the gateway reads each register it armed and writes the client's earlier value back, but only where the register still holds what the client wrote. What someone else changed meanwhile is left as it is, as far as the gateway can tell: the very number the client wrote, set by someone else at the pump, looks the same. An entry that only releases a block, such as one of hot-water charges, is tried again until the register is read as released, also where the gateway can't tell whose the block is by now, as long as it knows that the client's was activated: the pump accepted it, or was read to hold it later. Each client is known by an id it gives when it connects, the same every time, and has its own entries and its own silence: a second client that keeps talking (a test run beside Thermaestro, say) doesn't keep the first one's entries from being put back. The fail-safe timeout needs `--state-file PATH`, where it keeps what is armed through a restart of the gateway: an entry is saved there before the client is told it is armed. If the file can't be read or saved so that what it holds is certain, the gateway confirms nothing until it can. Without it, the gateway offers no fail-safe timeout, since a restart would forget what a client was told is armed. A state file in another form than this version writes, or holding a value it couldn't have written, stops the gateway from starting, saying what differs, so that nothing still to be put back is forgotten: convert it, or remove it once nothing in it is needed.

If the serial port fails, as when the adapter is unplugged, the gateway stops and exits with the error, so a service manager set to restart it (systemd's `Restart=on-failure`, Docker's `restart: unless-stopped`) starts it again.

**Status:** there is no release yet. Version 0.0.0 on PyPI is a placeholder that keeps the package name. The project lives at https://github.com/fnordpojk/thermaestro.

License: AGPL-3.0-or-later. Thermaestro is not affiliated with NIBE Energy Systems.
