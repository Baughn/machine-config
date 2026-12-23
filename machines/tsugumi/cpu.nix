{ config, lib, ... }:
# Who gets the V-cache cores (modules/cpu-registry.nix): the live servers, and the
# labs only while nobody is playing.
let
  labs = lib.filterAttrs (_: lab: lab.servers) config.me.minecraft.labs;
in
{
  me.cpu = {
    interactive = map (world: "minecraft@${world}.service") config.me.minecraft.autostart;
    batch = {
      # The merge queue (lab-merge.nix). 8 cores while players share the memory bus.
      "lab-merge.slice".quota = { busy = "800%"; idle = "2400%"; };
    }
    // lib.mapAttrs' (_: lab: lib.nameValuePair "${lab.slice}.slice" { }) labs
    # What the lab agents run themselves; their own CPUQuota is in agents.nix.
    // lib.mapAttrs' (_: lab: lib.nameValuePair "agent-bridge-${lab.agent}.service" { })
      (lib.filterAttrs (_: lab: lab.agent != null) labs);
    presence.tcpPorts = [ 25565 25566 ];
  };
}
