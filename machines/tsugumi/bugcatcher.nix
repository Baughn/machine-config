{ config, lib, pkgs, ... }:

# bugs.brage.info: private bug reports from our mods (tools/bugcatcher, docs/bugcatcher.md;
# Baughn, msgs 1587488749116334265, 1587489951430221827). Anyone can upload a zip, within
# limits; nobody can read one over HTTP. The lab agents (group bugreports) read them on disk.
let
  cfg = config.me.bugcatcher;
  package = pkgs.callPackage ../../tools/bugcatcher { };
  dir = "/var/lib/bugcatcher";
  socket = "/run/bugcatcher/http.sock";
  bugcatcher = lib.getExe' package "bugcatcher";
  # What is new, at most one message per run. A failed post is repeated by the next run.
  announce = pkgs.writeShellScript "bugcatcher-announce" ''
    set -euo pipefail
    text=$(${bugcatcher} announce ${dir})
    [ -n "$text" ] || exit 0
    mention=()
    case "$text" in ⚠*) mention=(--mention-owner) ;; esac # a limit is reached: Baughn's to know
    printf '%s\n' "$text" | ${config.me.discordNotify.package}/bin/discord-notify --name Bugcatcher "''${mention[@]}"
    ${bugcatcher} announced ${dir}
  '';
  sandbox = {
    User = "bugcatcher";
    Group = "bugreports";
    UMask = "0027";
    ReadWritePaths = [ dir ];
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    NoNewPrivileges = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectClock = true;
    ProtectHostname = true;
    ProtectProc = "invisible";
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    LockPersonality = true;
    MemoryDenyWriteExecute = true;
    SystemCallArchitectures = "native";
    SystemCallFilter = [ "@system-service" "~@privileged" ];
    CapabilityBoundingSet = "";
  };
in
{
  options.me.bugcatcher = {
    projects = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "[a-z0-9]+");
      default = [ "eln" "stasis" ];
      description = "Projects that may be reported on: the last part of the URL, and in capitals the IDs' prefix.";
    };
    dataset = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        ZFS dataset for the reports, created if missing. Keep it out of zrepl's jobs: players
        are told that reports are deleted, and a snapshot would keep them. Null: a plain directory.
      '';
    };
    caddyConfig = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      description = "The body of the Caddy site block; also used by the VM test.";
      # header_up replaces whatever the client sent under that name.
      default = ''
        reverse_proxy unix/${socket} {
          header_up X-Origin-Address {remote_host}
        }
      '';
    };
  };

  config = {
    users.users.bugcatcher = {
      isSystemUser = true;
      group = "bugreports";
    };
    users.groups.bugreports = { };

    systemd.sockets.bugcatcher = {
      wantedBy = [ "sockets.target" ];
      listenStreams = [ socket ];
      socketConfig = {
        SocketUser = "bugcatcher";
        SocketGroup = config.services.caddy.group;
        SocketMode = "0660";
        DirectoryMode = "0755";
      };
    };

    systemd.services.bugcatcher-store = {
      description = "Bugcatcher: the reports' directory";
      after = [ "zfs-mount.service" ];
      path = [ pkgs.util-linux ] ++ lib.optional (cfg.dataset != null) config.boot.zfs.package;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = lib.optionalString (cfg.dataset != null) ''
        if ! zfs list -H -o name ${cfg.dataset} >/dev/null 2>&1; then
          zfs create -o mountpoint=${dir} -o quota=12G -o atime=off -o devices=off \
            -o setuid=off -o exec=off ${cfg.dataset}
        fi
        mountpoint -q ${dir} || zfs mount ${cfg.dataset}
      '' + ''
        install -d -o bugcatcher -g bugreports -m 0750 ${dir}
      '';
    };

    systemd.services.bugcatcher = {
      description = "Bug report uploads (bugs.brage.info)";
      requires = [ "bugcatcher.socket" "bugcatcher-store.service" ];
      after = [ "bugcatcher.socket" "bugcatcher-store.service" ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = sandbox // {
        ExecStart = "${bugcatcher} serve ${dir} ${lib.escapeShellArgs cfg.projects}";
        Restart = "always";
        RestartSec = 5;
        # The socket comes from systemd, so the service itself never needs the network.
        PrivateNetwork = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
        MemoryMax = "512M";
        TasksMax = 128;
      };
    };

    systemd.services.bugcatcher-announce = {
      description = "Bugcatcher: tell Discord about new reports";
      requires = [ "bugcatcher-store.service" ];
      after = [ "bugcatcher-store.service" ];
      serviceConfig = sandbox // {
        Type = "oneshot";
        ExecStart = announce;
        SupplementaryGroups = [ "discord-notify" ];
        # discord-notify posts to Discord.
        RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
      };
    };
    systemd.timers.bugcatcher-announce = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "5min";
        OnUnitActiveSec = "5min";
      };
    };
  };
}
