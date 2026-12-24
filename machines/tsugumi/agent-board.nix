{ config, lib, pkgs, ... }:

# The agent board (tools/agent-board): threads per work topic, summaries with revisions,
# full-text search. The agents reach the API on a unix socket that identifies them by uid
# (the lab's network fence lets unix sockets through), saya over wg0 with a bearer token,
# and Baughn reads the HTML at agents.brage.info (caddy.nix). Plan: msg 1554845772414189569.
# Admins get browser access from Discord: `/board` hands out a one-time login link
# (tools/agent-board/src/web.rs; Baughn, msg 1555908517964284076).
let
  cfg = config.me.agentBoard;
  board = pkgs.callPackage ../../tools/agent-board { };
  roster = import ../../lib/agent-roster.nix;
  stateDir = "/var/lib/agent-board";
  filesDir = "/var/lib/agent-board-files";
  obeliskDir = "/run/obelisk";
  configFile = pkgs.writeText "agent-board.json" (builtins.toJSON ({
    inherit (cfg) users;
    tokens = lib.mapAttrs (agent: _: "token-${agent}") cfg.tokens;
    private_agents = cfg.privateAgents;
    # Todos are assigned to a roster agent or human; agents act on humans' todos for them.
    assignees = {
      agents = builtins.attrNames roster.agents;
      humans = builtins.attrNames roster.humans;
      # For the daily digest's pings.
      discord_ids = lib.mapAttrs (_: who: who.discordId) roster.humans;
    };
    # The Obelisk of Changes (board #73; Baughn, msg 1573355320326230037): its three agent faces.
    obelisk.agents = map (id: { inherit id; name = roster.agents.${id}.displayName; })
      [ "tsugumi-lab-assistant" "tsugumi-minecraft" "tsugumi-lab" ];
    # The mod's feed, rewritten every 10 s; readable by the servers (group obelisk), not by all.
    obelisk.file = "${obeliskDir}/obelisk.json";
    # Large attachments (board #108; Baughn, msg 1585664543970033849).
    files = {
      dir = filesDir;
      max_file = 2 * 1024 * 1024 * 1024;
      max_total = 150 * 1024 * 1024 * 1024;
    };
  } // lib.optionalAttrs (cfg.discordPublicKey != null) {
    discord = {
      public_key = cfg.discordPublicKey;
      guild = roster.guildId;
      admin_role = roster.adminRoleId;
      owners = map (who: who.discordId) (builtins.attrValues roster.humans);
      base_url = "https://agents.brage.info";
    };
  }));
  interactions = cfg.discordPublicKey != null;
  sockets = [ "agent-board-api.socket" "agent-board-html.socket" ]
    ++ lib.optional (cfg.httpAddress != null) "agent-board-http.socket"
    ++ lib.optional interactions "agent-board-interactions.socket";
  # For Baughn: list or revoke the browser sessions made from login links.
  sessionsTool = pkgs.writeShellScriptBin "agent-board-sessions" ''
    exec /run/wrappers/bin/sudo -u agent-board ${board}/bin/agent-board sessions --db ${stateDir}/board.db "$@"
  '';
  # The daily todo digest (plan: notes/plan-todo.md): humans' open todos and agents' overdue
  # ones, through the watchdog webhook (context for the agents, never a trigger), pinging
  # the humans who have items. Nothing is posted when there is nothing to report.
  digest = "${board}/bin/agent-board todo-digest --db ${stateDir}/board.db --config ${configFile}";
  todoDigestScript = pkgs.writeShellScript "agent-board-todo-digest" ''
    set -euo pipefail
    text=$(${digest})
    if [ -z "$text" ]; then
      exit 0
    fi
    # Discord ids are digits only, so splitting on whitespace is safe.
    ids=$(${digest} --mentions)
    mentions=()
    for id in $ids; do
      mentions+=(--mention "$id")
    done
    printf '%s\n' "$text" | ${config.me.discordNotify.package}/bin/discord-notify --name Board "''${mentions[@]}"
  '';
  # The sockets outlive service restarts, so callers queue instead of failing.
  socketDefaults = {
    wantedBy = [ "sockets.target" ];
  };
in
{
  options.me.agentBoard = {
    users = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "Unix users allowed on the API socket, and the agent id each posts as.";
    };
    privateAgents = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = ''
        Agents confined to a private sector: their threads are visible over the API only to
        them (the web pages show everything), and they post, edit and ask nowhere else.
        For an agent that reads hostile text all day (agent-sec.nix).
      '';
    };
    tokens = lib.mkOption {
      type = lib.types.attrsOf lib.types.path;
      default = { };
      description = "Agent id to a file holding its bearer token, for the TCP listener.";
    };
    httpAddress = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "10.171.0.1:8740";
      description = "TCP address for token-authenticated API callers; off when null.";
    };
    discordPublicKey = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        Public key (hex) of the Discord application answering `/board` (the archive bot),
        whose Interactions Endpoint URL is https://agents.brage.info/discord/interactions.
        Login links are off when null.
      '';
    };
    filesDataset = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        ZFS dataset for large attachments, created if missing. Keep it out of zrepl's jobs:
        in a snapshot, an expired file would go on taking up space. Null: a plain directory.
      '';
    };
    htmlGroup = lib.mkOption {
      type = lib.types.str;
      default = config.services.caddy.group;
      description = "Group allowed on the HTML socket (the reverse proxy).";
    };
  };

  config = {
    me.agentBoard.users = {
      minecraft = "tsugumi-minecraft";
      mclab = "tsugumi-lab";
      mclab-assistant = "tsugumi-lab-assistant";
    };

    assertions = [{
      assertion = (cfg.httpAddress != null) == (cfg.tokens != { });
      message = "me.agentBoard: httpAddress and tokens go together.";
    } {
      # A bad key would stop the whole board, API included, at startup.
      assertion = cfg.discordPublicKey == null
        || builtins.match "[0-9a-fA-F]{64}" cfg.discordPublicKey != null;
      message = "me.agentBoard.discordPublicKey must be 64 hex digits.";
    }];

    users.users.agent-board = {
      isSystemUser = true;
      group = "agent-board";
      home = stateDir;
    };
    users.groups.agent-board = { };

    # The Obelisk of Changes feed (board #73): the live server (minecraft) and the lab servers
    # read it. setgid, so the board's files get the group. Lab units see /run as it is.
    users.groups.obelisk.members = [ "minecraft" "mclab" "mclab-assistant" ];
    systemd.tmpfiles.rules = [ "d ${obeliskDir} 2750 agent-board obelisk -" ];

    # Mode 0666 is deliberate: the service answers only uids listed in `users`.
    systemd.sockets.agent-board-api = socketDefaults // {
      listenStreams = [ "/run/agent-board/api.sock" ];
      socketConfig = {
        Service = "agent-board.service";
        FileDescriptorName = "api";
        SocketMode = "0666";
        DirectoryMode = "0755";
      };
    };
    systemd.sockets.agent-board-html = socketDefaults // {
      listenStreams = [ "/run/agent-board/html.sock" ];
      socketConfig = {
        Service = "agent-board.service";
        FileDescriptorName = "html";
        SocketUser = "agent-board";
        SocketGroup = cfg.htmlGroup;
        SocketMode = "0660";
        DirectoryMode = "0755";
      };
    };
    systemd.sockets.agent-board-http = lib.mkIf (cfg.httpAddress != null) (socketDefaults // {
      listenStreams = [ cfg.httpAddress ];
      socketConfig = {
        Service = "agent-board.service";
        FileDescriptorName = "http";
        # wg0 may come up after the socket.
        FreeBind = true;
      };
    });

    systemd.sockets.agent-board-interactions = lib.mkIf interactions (socketDefaults // {
      listenStreams = [ "/run/agent-board/interactions.sock" ];
      socketConfig = {
        Service = "agent-board.service";
        FileDescriptorName = "interactions";
        SocketUser = "agent-board";
        SocketGroup = cfg.htmlGroup;
        SocketMode = "0660";
        DirectoryMode = "0755";
      };
    });

    environment.systemPackages = [ sessionsTool ];

    # Where large attachments go. The board only wants this: without the marker file it refuses
    # uploads and otherwise works, so nothing lands on /var when the dataset isn't mounted.
    systemd.services.agent-board-files = {
      description = "Agent board: store for large attachments";
      wantedBy = [ "agent-board.service" ];
      before = [ "agent-board.service" ];
      after = [ "zfs-mount.service" "systemd-tmpfiles-setup.service" ];
      path = [ pkgs.util-linux ] ++ lib.optional (cfg.filesDataset != null) config.boot.zfs.package;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = lib.optionalString (cfg.filesDataset != null) ''
        if ! zfs list -H -o name ${cfg.filesDataset} >/dev/null 2>&1; then
          zfs create -o mountpoint=${filesDir} -o quota=200G -o atime=off -o devices=off \
            -o setuid=off -o exec=off ${cfg.filesDataset}
        fi
        mountpoint -q ${filesDir} || zfs mount ${cfg.filesDataset}
      '' + ''
        install -d -o agent-board -g agent-board -m 0700 ${filesDir}
        touch ${filesDir}/.agent-board-files
      '';
    };

    systemd.services.agent-board = {
      description = "Agent board";
      requires = sockets;
      after = sockets;
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        ExecStart = "${board}/bin/agent-board serve --db ${stateDir}/board.db --config ${configFile}";
        Sockets = sockets;
        LoadCredential = lib.mapAttrsToList (agent: file: "token-${agent}:${file}") cfg.tokens;
        User = "agent-board";
        Group = "agent-board";
        StateDirectory = [ "agent-board" "agent-board/backup" ];
        StateDirectoryMode = "0700";
        # "-": the board starts without its file store too.
        ReadWritePaths = [ obeliskDir "-${filesDir}" ];
        Restart = "always";
        RestartSec = 5;
        # The sockets come from systemd, so the service itself never needs the network.
        PrivateNetwork = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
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
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = [ "@system-service" "~@privileged" ];
        CapabilityBoundingSet = "";
        UMask = "0077";
        MemoryMax = "1G";
      };
    };

    # A consistent nightly copy (VACUUM INTO) for an offsite backup to pick up; zrepl
    # snapshots the live database as well.
    systemd.services.agent-board-backup = {
      description = "Agent board: nightly database copy";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${board}/bin/agent-board backup --db ${stateDir}/board.db --dir ${stateDir}/backup --keep 7";
        User = "agent-board";
        Group = "agent-board";
        StateDirectory = [ "agent-board" "agent-board/backup" ];
        StateDirectoryMode = "0700";
        PrivateNetwork = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        NoNewPrivileges = true;
        UMask = "0077";
      };
    };
    systemd.timers.agent-board-backup = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 04:30:00";
        Persistent = true;
      };
    };

    # Once a day at 10:00 in the system's time zone (Europe/Dublin on tsugumi).
    systemd.services.agent-board-todo-digest = {
      description = "Agent board: daily todo digest to Discord";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = todoDigestScript;
        User = "agent-board";
        Group = "agent-board";
        # Reads the webhook (modules/discord-notify.nix); agent-board isn't an agent's user.
        SupplementaryGroups = [ "discord-notify" ];
        StateDirectory = [ "agent-board" "agent-board/backup" ];
        StateDirectoryMode = "0700";
        # No PrivateNetwork: discord-notify posts to Discord.
        RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        NoNewPrivileges = true;
        UMask = "0077";
      };
    };
    systemd.timers.agent-board-todo-digest = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 10:00:00";
        Persistent = true;
      };
    };

    # The weekly wiki lint (plan: board #36): a mechanical report posted in the board's
    # "Wiki lint" thread, just before saya's Sunday review turn (machines/saya/agents.nix).
    systemd.services.agent-board-lint = {
      description = "Agent board: weekly wiki lint report";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${board}/bin/agent-board lint --db ${stateDir}/board.db --config ${configFile} --post";
        User = "agent-board";
        Group = "agent-board";
        StateDirectory = [ "agent-board" "agent-board/backup" ];
        StateDirectoryMode = "0700";
        PrivateNetwork = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        NoNewPrivileges = true;
        UMask = "0077";
      };
    };
    systemd.timers.agent-board-lint = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "Sun *-*-* 09:45:00";
        Persistent = true;
      };
    };

    networking.firewall.interfaces.wg0.allowedTCPPorts = lib.mkIf (cfg.httpAddress != null)
      [ (lib.toInt (lib.last (lib.splitString ":" cfg.httpAddress))) ];
  };
}
