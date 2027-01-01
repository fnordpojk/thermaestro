# Test vectors

Byte-level test vectors for the Nibe MODBUS40 bus framing and the Thermaestro gateway protocol, written by `scripts/make-testvectors.py`. The Python gateway and esphome-nibe both test against them, so the two implementations agree byte for byte.

`failsafe-runs.txt` is written by `tests/test_writepath_timed.py`: runs in which a client has a block set and is gone, others write to its register, beside it and elsewhere, and readings are asked for right around the time a write can't but show. Each line says when (in microseconds since the gateway started), what, by whom (`own` is the client with the entry), the register and the value; and, after the colon, what the gateway has then: whether a reading and a write of its own wait for the pump, whether the entry's last write was its client's, how the block is known to have been activated, and the outcome reported. `-` is none.

## License

The files in this folder are available under either the GNU Affero General Public License, version 3 or later, or the MIT License (`LICENSE-MIT`), at your option. That lets projects under either license, such as esphome-nibe's MIT-licensed components, use them in their tests.

The rest of Thermaestro is licensed under AGPL-3.0-or-later only.
