{ config, lib, ... }:
# Which units get which CPUs, on machines where half the cores have a big L3
# cache (7950X3D: 96 MB against 32 MB). Interactive units (game servers) keep
# the cache cores to themselves while somebody is there; batch units get the
# other half then, and everything once nobody has been there for a while
# (Baughn, msg 1584949531982692485; measurements: wiki machine/tsugumi-cpu).
#
# The confined state is set statically here, so it also holds without
# game-watcher, which sees who is there and only ever changes the batch units.
# If this grows a scheduler, or picks machines, stop: that's Kubernetes.
let
  cfg = config.me.cpu;
  cpulist = lib.types.strMatching "[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*";
  unitName = lib.types.strMatching ".+\\.(service|slice)";

  # Static settings for units of one type (suffix), as systemd.services or .slices want them.
  static = suffix: section: units: lib.mapAttrs' (unit: settings:
    lib.nameValuePair (lib.removeSuffix suffix unit) { ${section} = settings; }
  ) (lib.filterAttrs (unit: _: lib.hasSuffix suffix unit) units);
  confined = lib.genAttrs cfg.interactive (_: { AllowedCPUs = cfg.cacheCpus; })
    // lib.mapAttrs (_: unit: { AllowedCPUs = cfg.otherCpus; }
      // lib.optionalAttrs (unit.quota != null) { CPUQuota = unit.quota.busy; }) cfg.batch;
in
{
  options.me.cpu = {
    cacheCpus = lib.mkOption { type = cpulist; default = "0-7,16-23"; description = "The cores with the big L3 cache."; };
    otherCpus = lib.mkOption { type = cpulist; default = "8-15,24-31"; description = "The rest."; };
    interactive = lib.mkOption {
      type = lib.types.listOf unitName;
      default = [ ];
      example = [ "minecraft@erisia.service" ];
      description = "Units that always run on cacheCpus.";
    };
    batch = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule {
        options.quota = lib.mkOption {
          type = lib.types.nullOr (lib.types.submodule {
            options.busy = lib.mkOption { type = lib.types.str; description = "While somebody is there."; };
            options.idle = lib.mkOption { type = lib.types.str; description = "While nobody is."; };
          });
          default = null;
          description = "The unit's CPUQuota, if it should change too. Set it only here, not on the unit.";
        };
      });
      default = { };
      example = { "lab-merge.slice".quota = { busy = "800%"; idle = "2400%"; }; };
      description = "Units (with their suffix) that use cacheCpus only while nobody is there.";
    };
    idleAfter = lib.mkOption { type = lib.types.ints.positive; default = 300; description = "Seconds without anyone before batch units get every core."; };
    presence = {
      tcpPorts = lib.mkOption { type = lib.types.listOf lib.types.port; default = [ ]; description = "A connection to one of these ports is somebody..."; };
      tcpMinSeconds = lib.mkOption { type = lib.types.ints.unsigned; default = 10; description = "...once it has lasted this long (server-list pings don't)."; };
      input = lib.mkOption { type = lib.types.bool; default = false; description = "Keyboard and mouse use is somebody. A running game always is."; };
    };
  };

  config = lib.mkIf (cfg.interactive != [ ] || cfg.batch != { }) {
    assertions = [{
      assertion = lib.all (unit: !(cfg.batch ? ${unit})) cfg.interactive;
      message = "me.cpu: a unit can't be both interactive and batch";
    }];
    systemd.services = static ".service" "serviceConfig" confined;
    systemd.slices = static ".slice" "sliceConfig" confined;
    me.gameWatcher.enable = true;
    me.gameWatcher.settings.cpu = {
      cache_cpus = cfg.cacheCpus;
      other_cpus = cfg.otherCpus;
      all_cpus = "${cfg.cacheCpus},${cfg.otherCpus}";
      idle_after_seconds = cfg.idleAfter;
      inherit (cfg) interactive;
      batch = lib.mapAttrsToList (unit: b: { inherit unit; } // lib.optionalAttrs (b.quota != null) { inherit (b) quota; }) cfg.batch;
      tcp_ports = cfg.presence.tcpPorts;
      tcp_min_seconds = cfg.presence.tcpMinSeconds;
      inherit (cfg.presence) input;
    };
  };
}
