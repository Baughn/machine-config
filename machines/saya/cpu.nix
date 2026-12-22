{ config, lib, ... }:
# The agents keep off the V-cache cores while Baughn is at the desk or a game runs
# (modules/cpu-registry.nix). Nix builds stay unpinned, so his deploys aren't slowed;
# games are pinned by game-watcher.nix.
{
  me.cpu = {
    batch = lib.mapAttrs' (name: _: lib.nameValuePair "agent-bridge-${name}.service" { })
      config.me.agentChannel.instances;
    presence.input = true;
  };
}
