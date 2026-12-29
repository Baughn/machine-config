# agent-irc (archived 2026-12-29)

One IRC channel per agent: the bridge kept a connection to an IRC server, gave the agent
`irc_read` and `irc_send`, and a line naming its nick could start a turn. Used by Garibaldi
(tsugumi-sec) from 2026-11-28 to talk with Kim's agents in `#garibaldi` about how agents interact
and keep memories. Archived because the experiment had run its course (Baughn, msg
1587427826557132872).

- `irc.py`, `test_irc.py`: the client and its tests, from `tools/agent-bridge/`. The tests also
  cover the bridge's side, so they only run with the wiring back in place.
- `irc-relay.nix`: saya's one-port relay (wg1 10.171.0.6:6667 to Kim's server, 10.42.0.2:6667,
  which only saya's wg0 reaches), from `machines/saya/`.

The wiring isn't copied here: the `irc` option in `modules/agent-channel.nix`, the hooks in the
bridge (`bridge.py`, `config.py`, `session.py`, `acp_session.py`, `__main__.py`, `limits.py`),
Garibaldi's settings, port fence and prompt section, and the design notes. It came in with
0f443b59 and left with the commit that added this directory.

To revive it: revert that commit (`jj revert`), which also puts these files back in place. The
agent's unit must be allowed to reach the server; see `agent-sec.nix` there for the port fence.

Left on disk: Garibaldi's transcript, `/var/lib/agent-bridge/tsugumi-sec/irc.log` on tsugumi.
