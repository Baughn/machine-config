{ config, ... }:

let
  sshKeys = import ../../lib/ssh-keys.nix;
  wireguardPeers = [
    {
      publicKey = "wjyoTvOuIvfM8NG8CDd2IiHouDp/c9G1Zx0WtFrGUgY=";
      allowedIPs = [ "10.171.0.6/32" ];
      persistentKeepalive = 25;
    }
    {
      publicKey = "6OMjCrzgoBe3iAnXGlhcce/za/poemekSpE95BuCmXc=";
      allowedIPs = [ "10.171.0.2/32" ];
      persistentKeepalive = 25;
    }
    {
      publicKey = "We6UVqoySg+bpp3tdVBpATZsdpuTH6/O1JeATcbfvVg=";
      allowedIPs = [ "10.171.0.4/32" ];
      persistentKeepalive = 25;
    }
    {
      publicKey = "S+U8WhWiLl9NOzvFb1QGZg6brrGpnAVp0dfrQ5PsrCk=";
      allowedIPs = [ "10.171.0.5/32" ];
      persistentKeepalive = 25;
    }
    {
      publicKey = "jNO3umuWeSEYCtXUXVvT8RAl6nDm5gIYIMwYhSVDFTw=";
      allowedIPs = [ "10.171.0.7/32" ];
      persistentKeepalive = 25;
    }
  ];
in
{
  imports = [
    ../../modules
    ./hardware-configuration.nix
    ./secrets.nix
    ./lan.nix
    ./caddy.nix
    ./eln-handbook.nix
    ./rolebot.nix
    ./irctool.nix
    ./aniwatch.nix
    ./cpu.nix
    ./minecraft.nix
    ./punch-remote.nix
    ./syncthing.nix
    ./silverbullet.nix
    ./nfs.nix
    ./monitoring.nix
    ./redis.nix
    ./rendezvous.nix
    ./dessplay-seeder.nix
    ./dessplay-oracle.nix
    ./victron-monitor.nix
    ./saya-agent.nix
    ./agent-board.nix
    ./bugcatcher.nix
    ./lab-merge.nix
    ./agent-board-discord.nix
    ./agent-board-saya.nix
    ./agent-sec.nix
    ./neon-git.nix
    ./dadboard.nix
    ./agent-dadboard.nix
    ./dadboard-ship.nix
  ];

  ## Boot
  boot = {
    loader = {
      systemd-boot = {
        enable = true;
        memtest86.enable = true;
        # Without a limit every generation keeps its kernel+initrd on the
        # 2G ESP, which fills it.
        configurationLimit = 10;
      };
      efi.canTouchEfiVariables = true;
    };
  };

  me.cachy-kernel.enable = true;
  # sched_ext's enable path can deadlock against PID 1's cgroup/PSI setup at
  # boot (hit 2026-07-21, kernel 7.1.3); a server doesn't need bpfland anyway.
  me.cachy-kernel.scheduler = null;

  me.punch = {
    enable = true;
    clientId = "1547287991494647939";
    guildId = "153634590190206977";
    clientSecretFile = config.age.secrets.minecraft-access-discord-secret.path;
  };

  ## Networking
  networking.hostName = "tsugumi";
  me.security.enable = true;
  me.discordNotify.enable = true;

  me.cloudflareDyndns = {
    enable = true;
    hostname = "brage.info";
    additionalHostnames = [ "v6.brage.info" ];
    zone = "brage.info";
    tokenFile = config.age.secrets."cloudflare-dyndns-token".path;
  };

  ## WireGuard
  me.wireguard = {
    enable = true;
    address = [ "10.171.0.1/24" ];
    privateKeyFile = config.age.secrets."wireguard-tsugumi".path;
    listenPort = 51820;
    peers = wireguardPeers;
  };

  # saya's client-tester agent joins lab servers over wg0 (Baughn, msg 1555925717873594463).
  me.minecraft.labs.main.remoteLogin = {
    address = "10.171.0.1:25666";
    allow = [ "10.171.0.6" ];
  };
  # Builds for it to test (EA port jars etc.) at http://10.171.0.1:8741/ (AdventurAgent, 2026-10-05).
  me.minecraft.labs.main.outbox = {
    port = 8741;
    allow = [ "10.171.0.6" ];
  };
  # LabAssistant's lab (agents.nix), for interruptions while LabAgent does long work
  # (Baughn, msgs 1563890365226950749, 1563890697965404163). Quota and memory are
  # Saya's defaults, smaller than main's. Memory doubled 2026-11-14 (Baughn, msg
  # 1571309405071474822; endfight was OOM-killed).
  me.minecraft.labs.assistant = {
    loginPort = 25667;
    remoteLogin = {
      address = "10.171.0.1:25668";
      allow = [ "10.171.0.6" ];
    };
    outbox = {
      port = 8742;
      allow = [ "10.171.0.6" ];
    };
    quota = "100G";
    memoryMax = "16G";
  };

  ## DessPlay Rendezvous
  services.rendezvous = {
    enable = true;
    passwordFile = config.age.secrets."rendezvous.key".path;
    anidbUserFile = config.age.secrets."anidb-user".path;
    anidbPasswordFile = config.age.secrets."anidb-password".path;
  };

  ## DessPlay Seeder
  services.dessplay-seeder = {
    enable = true;
    passwordFile = config.age.secrets."rendezvous.key".path;
    mediaRoots = [ "/home/svein/Sync/Watched" "/home/svein/Anime" ];
  };

  ## DessPlay Oracle
  services.dessplay-oracle = {
    enable = true;
    passwordFile = config.age.secrets."rendezvous.key".path;
    anthropicKeyFile = config.age.secrets."claude-api.key".path;
  };

  # Power management
  powerManagement.enable = true;
  powerManagement.powertop.enable = true;

  # Outside every zrepl job below, so expired files free their space.
  me.agentBoard.filesDataset = "stash/agent-board-files";
  me.bugcatcher.dataset = "stash/bugcatcher";

  ## ZFS replication with zrepl
  services.zrepl = {
    enable = true;

    settings = {
      jobs = [
        {
          name = "backup-sink";
          type = "sink";
          serve = {
            type = "local";
            listener_name = "backup-sink";
          };
          root_fs = "stash/zrepl";
        }
        {
          name = "stash";
          type = "snap";
          snapshotting = {
            type = "periodic";
            prefix = "zrepl_";
            interval = "15m";
          };
          filesystems = {
            "stash/encrypted<" = true;
            "stash/encrypted/short-term<" = false;
            "stash/minecraft" = true;
          };
          pruning = {
            keep = [
              { type = "last_n"; count = 4; }
              { type = "grid"; grid = "1x1h(keep=all) | 24x1h | 14x1d | 4x30d"; regex = "^zrepl_"; }
            ];
          };
        }
        {
          name = "rpool";
          type = "push";
          connect = {
            type = "local";
            listener_name = "backup-sink";
            client_identity = "rpool";
          };
          replication.protection.incremental = "guarantee_incremental";
          snapshotting = {
            type = "periodic";
            prefix = "zrepl_";
            interval = "15m";
            hooks = [{
              type = "command";
              path = "${config.system.build.minecraft-snapshot-hook}";
              filesystems."rpool/minecraft<" = true;
              timeout = "2m";
              err_is_fatal = true;
            }];
          };
          filesystems = {
            "rpool/minecraft/erisia/dynmap" = false;
            "rpool/minecraft/incognito/dynmap" = false;
            "rpool/minecraft/testing/dynmap" = false;
            "rpool/root/nix<" = false;
            "rpool<" = true;
          }
          # Lab clones are disposable, and each would be sent in full.
          // builtins.listToAttrs (map (lab: { name = "${lab.dataset}<"; value = false; })
            (builtins.attrValues config.me.minecraft.labs));
          pruning = {
            keep_sender = [
              { type = "last_n"; count = 4; }
              { type = "grid"; grid = "1x1h(keep=all) | 24x1h | 7x1d"; regex = "^zrepl_"; }
            ];
            keep_receiver = [
              { type = "grid"; grid = "1x1h(keep=all) | 24x1h | 14x1d | 4x30d"; regex = "^zrepl_"; }
            ];
          };
        }
        {
          # saya pulls the worlds from here (machines/saya/zrepl.nix; Baughn, Discord
          # 1583948482706935981). The rpool job above takes and prunes the snapshots; zrepl's
          # per-job replication cursors keep the two from tripping over each other.
          name = "saya";
          type = "source";
          serve = {
            type = "tcp";
            listen = "10.171.0.1:8894";
            # zrepl starts before wg0 has its address; one bad listener would stop every job.
            listen_freebind = true;
            clients."10.171.0.6" = "saya";
          };
          filesystems = {
            "rpool/minecraft<" = true;
            "rpool/minecraft/erisia/dynmap" = false;
            "rpool/minecraft/incognito/dynmap" = false;
            "rpool/minecraft/testing/dynmap" = false;
          };
          snapshotting.type = "manual";
        }
      ];
    };
  };
  networking.firewall.interfaces.wg0.allowedTCPPorts = [ 8894 ];

  # Environmental
  time.timeZone = "Europe/Dublin";

  i18n.defaultLocale = "en_US.UTF-8";

  # The *arr/qbittorrent stack is off (2026-10-10, sonarr.nix removed); its group may still own media.
  users.groups.sonarr.gid = config.ids.gids.sonarr; # the gid the sonarr module gave it

  users.users.svein = {
    uid = 1000;
    extraGroups = [ "wheel" "systemd-journal" "dialout" "sonarr" ];
    createHome = false;
  };

  users.users.minecraft = {
    isNormalUser = true;
    uid = 1018;
    createHome = false;
    linger = true;
    openssh.authorizedKeys.keys = sshKeys.minecraft;
  };

  # This value determines the NixOS release from which the default
  # settings for stateful data, like file locations and database versions
  # on your system were taken. It's perfectly fine and recommended to leave
  # this value at the release version of the first install of this system.
  # Before changing this value read the documentation for this option
  # (e.g. man configuration.nix or on https://nixos.org/nixos/options.html).
  system.stateVersion = "23.05"; # Did you read the comment?
}
