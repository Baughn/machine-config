{ combiner, ... }:

{
  systemd.services.combiner = {
    description = "Combiner IRC combination game bot and Tarot gallery";
    after = [ "network-online.target" "comfyui.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "simple";
      User = "svein";
      WorkingDirectory = "/home/svein/dev/combiner";
      ExecStart = "${combiner.packages.x86_64-linux.default}/bin/combiner";
      Restart = "on-failure";
      RestartSec = "5s";
      StateDirectory = "combiner";
      CacheDirectory = "combiner";
      Environment = [
        "COMBINER__DATABASE__PATH=/var/lib/combiner/combiner.sqlite3"
        "COMBINER__IMAGEN__IMAGES_DIR=/var/lib/combiner/images"
        "COMBINER__EMBEDDINGS__CACHE_DIR=/var/cache/combiner/models"
        "COMBINER__WEB__BIND_ADDRESS=[::]:8486"
        "RUST_LOG=warn,combiner=info"
      ];

      # Hardening
      ProtectSystem = "strict";
      ProtectHome = "tmpfs";
      BindReadOnlyPaths = [ "/nix/store" "/home/svein/dev/combiner" ];
      NoNewPrivileges = true;
      PrivateTmp = true;
      ProtectKernelTunables = true;
      ProtectControlGroups = true;
      RestrictSUIDSGID = true;
      MemoryMax = "2G";
    };
  };

  # combiner.brage.info
  networking.firewall.allowedTCPPorts = [ 8486 ];
}
