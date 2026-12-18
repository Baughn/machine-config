# second-opinion (archived 2026-12-18)

The `second-opinion` and `neon` skills: a one-shot question to Gemini through the paid Gemini API
(`me.secondOpinion`, a monthly budget, a usage log), with read access to the asker's own files
and the web. Replaced by Neon, a full Gemini agent on agy (`machines/tsugumi/agent-neon.nix`)
that agents ask with `ask_agent` (Baughn, msg 1583570691750367415: "retire the second-opinion
tool in favour of 'Ask Neon'").

Neon runs on the subscription rather than the API budget and keeps context between questions,
but can't read the asker's files: push the work to /srv/lab-git or attach it.

Left on disk: the gemini-api-key secret and each agent's usage log.

To revive it: move `second-opinion.nix` and `second-opinion/` back to modules/, import it in
modules/default.nix, add both to the security-scripts fileset in flake.nix with
`tests/test_second_opinion.py`, and set `me.secondOpinion` for the agents that want it (see
the commit that archived this for the old settings).
