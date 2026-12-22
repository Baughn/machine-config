{ config, ... }:
# Games on saya; the daemon is modules/game-watcher.nix.
{
  me.gameWatcher.enable = true;
  me.gameWatcher.settings = {
    poll_interval_ms = 1000;
    gpu_poll_interval_ms = 2000;

    # Pin every detected game (listed or not) to the V-cache CCD (7950X3D:
    # cores 0-7 + SMT siblings 16-23, the 96MB-L3 die). Games rarely scale
    # past 8 cores and mostly prefer the cache; Steam itself and shader
    # pre-compilation stay unpinned. Per-game cpu_affinity overrides this.
    default_cpu_affinity = config.me.cpu.cacheCpus;

    games = [
      {
        name = "stationeers";
        app_id = 544550;
        firewall = [
          { proto = "udp"; port = 27015; interface = "wg0"; ipv6 = true; }
          { proto = "udp"; port = 27016; interface = "wg0"; ipv6 = true; }
        ];
      }
      {
        name = "factorio";
        app_id = 427520;
        firewall = [
          { proto = "udp"; port = 34197; ipv6 = true; }
        ];
      }
      {
        # Captain of Industry — no firewall rules, but listed so the GPU guard
        # can detect it as an active game.
        name = "captain-of-industry";
        app_id = 1594320;
        firewall = [ ];
      }
      {
        name = "pacific-drive";
        app_id = 1458140;
        firewall = [ ];
      }
    ];

    gpu_guards = [
      {
        name = "stationeers-coi-comfyui";
        requires_any_of = [ "stationeers" "captain-of-industry" "pacific-drive" ];
        service = "comfyui.service";
        gpu_util_threshold_pct = 5;
        settle_seconds = 8;
        action = "restart";
        escalate = {
          when_triggers_exceed = 2;
          within_seconds = 600;
          action = "stop";
          applies_if_any_of = [ "stationeers" ];
        };
      }
    ];
  };
}
