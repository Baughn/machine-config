{ config, lib, pkgs, ... }:

# The lab agents' merge queue (wiki proc/merge-queue): gates branches of Electrical Age, Stasis and
# Watershed in /srv/lab-git, lands them on develop and hands the jars to ErisiAgent. It runs as its
# own user, so that neither lab can change what the queue runs, its state, or a handover (Baughn,
# msg 1585265851618037781; design: board #106). The labs reach it through a socket that names the
# caller by uid. What this doesn't stop: the gate runs the branch's own build as this user, and the
# labs own the bare repos. So ErisiAgent also checks Baughn's approval itself (agents.nix).
let
  cfg = config.me.labMerge;
  labs = lib.filterAttrs (_: lab: lab.servers && lab.agent != null) config.me.minecraft.labs;
  user = "lab-merge";
  stateDir = "/var/lib/lab-merge";
  socket = "/run/lab-merge.sock";
  netns = "/run/netns/lab-merge";
  repos = "/srv/lab-git";

  script = pkgs.writeScript "lab-merge.py" (
    "#!${pkgs.python3}/bin/python3 -I\n" + builtins.readFile ./lab-merge/lab-merge.py);

  # The agents' command: everything goes to the socket, except `run`, which polkit allows them.
  client = pkgs.writeScriptBin "lab-merge" ''
    #!${pkgs.python3}/bin/python3 -I
    import json, socket, subprocess, sys
    args = sys.argv[1:]
    if args[:1] == ["run"] and not {"-h", "--help"} & set(args):
        if set(args[1:]) - {"--detach"}:
            sys.exit("lab-merge: run takes only --detach (a landing always goes to GitHub too)")
        code = subprocess.run(["${config.systemd.package}/bin/systemctl", "start", "--no-block", "lab-merge.service"]).returncode
        if code == 0:
            print("runner started, if it wasn't working already. Check with: lab-merge status (output: ${stateDir}/logs/runner-DATE.log)")
        sys.exit(code)
    connection = socket.socket(socket.AF_UNIX)
    connection.connect("${socket}")
    connection.sendall(json.dumps(args).encode() + b"\n")
    reply = b"".join(iter(lambda: connection.recv(65536), b"")).decode(errors="replace")
    body, _, last = reply.rstrip("\n").rpartition("\n")
    if not last.startswith("exit: "):
        body, last = reply, "exit: 1"
    print(body, file=sys.stdout if last == "exit: 0" else sys.stderr)
    sys.exit(int(last.removeprefix("exit: ")))
  '';

  # A file, not GIT_CONFIG_COUNT: git drops that for the other end of a local fetch or push,
  # which is what checks safe.directory.
  gitConfig = pkgs.writeText "lab-merge.gitconfig" (''
    [safe]
      directory = ${repos}/*
  '' + lib.optionalString (cfg.githubCredential != null) ''
    [credential "https://github.com"]
      helper = ${cfg.githubCredential}
  '');

  environment = {
    HOME = stateDir;
    GIT_CONFIG_GLOBAL = gitConfig;
    LAB_MERGE_USERS = builtins.toJSON (lib.mapAttrs' (_: lab: lib.nameValuePair lab.user lab.agent) labs);
    LAB_MERGE_HANDOVER = cfg.handover;
  };
  sandbox = {
    User = user;
    Group = user;
    UMask = "0022";
    StateDirectory = "lab-merge";
    # The agents read the logs.
    StateDirectoryMode = "0755";
    ProtectSystem = "strict";
  };
in
{
  options.me.labMerge.handover = lib.mkOption {
    type = lib.types.str;
    readOnly = true;
    default = "/srv/lab-handover-queue";
    description = "Where the queue leaves jars for ErisiAgent; only the queue writes there.";
  };
  options.me.labMerge.githubCredential = lib.mkOption {
    type = lib.types.nullOr lib.types.path;
    default = null;
    description = "Git credential helper for pushing landed branches to GitHub; null: they aren't pushed.";
  };

  config = {
    users.users.${user} = {
      isSystemUser = true;
      group = user;
      home = stateDir;
      description = "Merge queue of the lab agents";
    };
    users.groups.${user} = { };
    # The bare repos, and the GitHub token.
    users.groups.lab-agents.members = [ user ];
    # The queue's card on the status page.
    me.agentBoard.users.${user} = "lab-merge";

    # The queue writes, the labs and minecraft (ErisiAgent) read. The labs could once write here, so
    # the ACL is spelled out, and Z takes over the handovers from then, which rollbacks may still
    # use (in group lab-merge the labs are only "others"). root owns the directory because tmpfiles
    # refuses a path that goes from one plain user's directory into another's.
    systemd.tmpfiles.rules = let
      acl = lib.concatStringsSep "," ([ "user::rwx" "user:${user}:rwx" "group::r-x" "user:minecraft:r-x" "mask::rwx" "other::---" ]
        ++ map (entry: "default:${entry}") [ "user::rwx" "group::r-x" "user:minecraft:r-x" "mask::r-x" "other::---" ]);
    in [
      "d ${cfg.handover} 2770 root lab-agents -"
      "a ${cfg.handover} - - - - ${acl}"
      "Z ${cfg.handover}/* - ${user} ${user} -"
    ];

    # LabAgent: 16 GB, 8 CPUs; the CPUQuota is in cpu.nix.
    systemd.slices.lab-merge.sliceConfig.MemoryMax = "16G";

    environment.systemPackages = [ client ];
    system.build.lab-merge-client = client;

    systemd.sockets.lab-merge-control = {
      description = "Merge queue commands";
      wantedBy = [ "sockets.target" ];
      socketConfig = {
        ListenStream = socket;
        SocketUser = "root";
        SocketGroup = "lab-agents";
        SocketMode = "0660";
        Accept = true;
        MaxConnections = 16;
      };
    };

    systemd.services = import ../../lib/pasta-network.nix { inherit lib pkgs; } {
      unit = "lab-merge";
      inherit user netns;
      fenceTable = "lab-merge-fence";
      fenced = config.me.minecraft.labs.main.fenced;
      description = "the merge queue";
      # A new namespace for each run, so it can't go stale between them.
      onDemand = true;
    } // {
      "lab-merge-control@" = {
        description = "Merge queue command";
        path = [ pkgs.git pkgs.coreutils ];
        inherit environment;
        serviceConfig = sandbox // {
          ExecStart = "${script} serve";
          StandardInput = "socket";
          StandardOutput = "socket";
          StandardError = "journal";
          RuntimeMaxSec = 60;
          PrivateNetwork = true;
          RestrictAddressFamilies = [ "AF_UNIX" ];
          ProtectHome = true;
          PrivateTmp = true;
          PrivateDevices = true;
          NoNewPrivileges = true;
          CapabilityBoundingSet = "";
        };
      };

      # In a unit of its own because a restart of the agent's bridge once killed a gate
      # halfway (LabAgent, msg 1573506711623438369).
      lab-merge = {
        description = "Merge queue runner";
        bindsTo = [ "lab-merge-pasta.service" ];
        after = [ "lab-merge-pasta.service" ];
        # A deploy leaves a running gate alone; the next run has the new version.
        restartIfChanged = false;
        path = with pkgs; [ git python3 bash coreutils findutils gnused gnutar gzip unzip which elan curl ];
        environment = environment // {
          JDK25 = "${pkgs.jdk25}";
          JDK21 = "${pkgs.jdk21}";
          USER = user;
          ELAN_HOME = "${stateDir}/elan/${builtins.unsafeDiscardStringContext (baseNameOf pkgs.elan)}";
          LAB_MERGE_RUNNER_LOG = "1";
          LAB_MERGE_GITHUB = lib.mkIf (cfg.githubCredential != null) "1";
        };
        # The labs' own sandbox, in a namespace of its own.
        serviceConfig = config.me.minecraft.labs.main.serviceConfig // sandbox // {
          NetworkNamespacePath = netns;
          Type = "oneshot";
          Slice = "lab-merge.slice";
          ExecStart = "${script} run";
          ReadWritePaths = [ repos cfg.handover "/var/lib/agent-triggers" ];
        };
      };
    };

    security.polkit.enable = true;
    security.polkit.extraConfig = ''
      polkit.addRule(function (action, subject) {
        if (action.id == "org.freedesktop.systemd1.manage-units" &&
            ${builtins.toJSON (lib.mapAttrsToList (_: lab: lab.user) labs)}.indexOf(subject.user) >= 0 &&
            action.lookup("unit") == "lab-merge.service" &&
            ["start", "stop"].indexOf(action.lookup("verb")) >= 0) {
          return polkit.Result.YES;
        }
      });
    '';
  };
}
