{ config, lib, pkgs, ... }:
# game-watcher (tools/game-watcher): per-game firewall rules and CPU pinning, GPU
# guards, and the CPU registry's presence policy (cpu-registry.nix).
let
  cfg = config.me.gameWatcher;
  toml = pkgs.formats.toml { };
  game-watcher = pkgs.mkCranePackage {
    pname = "game-watcher";
    version = "0.1.0";
    src = ../tools/game-watcher;
  };
  configFile = toml.generate "game-watcher.toml" cfg.settings;
in
{
  options.me.gameWatcher = {
    enable = lib.mkEnableOption "game-watcher";
    settings = lib.mkOption {
      type = toml.type;
      default = { };
      description = "game-watcher.toml; see tools/game-watcher/src/config.rs.";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.game-watcher = {
      description = "Per-game firewall and service manager";
      after = [ "network-online.target" "nixos-fw.service" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      # iptables/ip6tables for firewall manipulation; systemd for systemctl.
      path = [ pkgs.iptables pkgs.systemd ];
      serviceConfig = {
        Type = "simple";
        ExecStart = "${game-watcher}/bin/game-watcher --config ${configFile}";
        Restart = "on-failure";
        RestartSec = "5s";
        Environment = [
          # nvml-wrapper dlopens libnvidia-ml.so.1 at runtime.
          "LD_LIBRARY_PATH=/run/opengl-driver/lib"
          "RUST_LOG=info,game_watcher=debug"
        ];

        # Runs as root: needs CAP_NET_ADMIN for firewall and to manage other units
        # via systemctl. CAP_SYS_PTRACE lets us read other users' /proc/<pid>/cmdline.
        # CAP_SYS_NICE lets us sched_setaffinity other users' processes (cpu_affinity).
        User = "root";
        AmbientCapabilities = [ "CAP_NET_ADMIN" "CAP_SYS_PTRACE" "CAP_SYS_NICE" ];
        CapabilityBoundingSet = [ "CAP_NET_ADMIN" "CAP_SYS_PTRACE" "CAP_SYS_NICE" ];

        # Hardening
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        ProtectKernelTunables = true;
        ProtectControlGroups = true;
        RestrictSUIDSGID = true;
        RestrictNamespaces = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        NoNewPrivileges = true;
      };
    };
  };
}
