{ config, lib, pkgs, ... }:
# Neon: a Gemini agent (gemini-4-neon-high) on Baughn's Gemini subscription, through Google's
# Antigravity CLI over ACP (the bridge's agy backend; Baughn, msg 1583537055286427762). A second,
# differently trained voice for review rounds and user-visible text. A full agent: agy runs with
# --dangerously-skip-permissions (Baughn, msg 1583540100166586616), so this Unix user and the
# unit's sandbox are its boundary.
#
# Inert until Baughn has made the Discord bot: its ID goes in lib/agent-roster.nix (as `neon`)
# and its token in secrets/agent-neon-discord.age. Then sign in once with `neon-login`.
let
  roster = import ../../lib/agent-roster.nix;
  user = "neon";
  home = "/var/lib/neon";
  workdir = "${home}/agent";
  work = "/srv/neon-work";
  discordToken = ../../secrets/agent-neon-discord.age;
  enabled = roster.agents ? neon && builtins.pathExists discordToken;

  # The subscription's sign-in, kept in ~neon/.gemini/antigravity-cli. agy prints a Google
  # URL; approve it and paste the code back.
  login = pkgs.writeShellScriptBin "neon-login" ''
    exec sudo -u ${user} -H ${lib.getExe pkgs.antigravity-cli} acp --login "$@"
  '';
in
{
  users.users.${user} = {
    isSystemUser = true;
    group = user;
    inherit home;
    createHome = true;
    homeMode = "0700";
    # nix-shell -p and nix run, like the other agents.
    shell = pkgs.bashInteractive;
  };
  users.groups.${user} = { };

  environment.systemPackages = [ login ];

  # Reads the lab agents' shared repos (branches to review). Writes its own home and
  # ${work}: clones it commits in, which the lab agents read and `git pull` from (Baughn,
  # msg 1583595473380573296; for EA models, #803/#804). The default ACL keeps new files
  # readable to lab-agents despite the bridge's 0077 umask.
  systemd.tmpfiles.rules = [
    "A+ /srv/lab-git - - - - user:${user}:r-X,default:user:${user}:r-X"
    "d ${work} 0750 ${user} lab-agents -"
    "A+ ${work} - - - - group:lab-agents:r-X,default:group:lab-agents:r-X"
  ];

  # The board knows it by uid, as the lab agents.
  me.agentBoard.users = lib.mkIf enabled { ${user} = "neon"; };

  age.secrets = lib.mkIf enabled { agent-neon-discord.file = discordToken; };

  me.agentChannel.instances = lib.mkIf enabled {
    neon = {
      inherit user workdir;
      backend = "agy";
      model = "gemini-4-neon-high";
      channel = "main";
      tokenFile = config.age.secrets.agent-neon-discord.path;
      promptFile = ./agents/neon.md;
      board.socket = "/run/agent-board/api.sock";
      extraDirs = [ "/srv/lab-git" work ];
      askAgents = [ "saya" "tsugumi-minecraft" "tsugumi-lab" "tsugumi-lab-assistant" ];
      # Baughn and the agents may ask it (review rounds come from agents); only Baughn approves.
      triggers = [ "owner" "agent" ];
      approvers = [ "owner" ];
      # Review rounds need many agent round trips (Baughn, msg 1583561179085672654).
      limits.bot_streak = 60;
      path = [ pkgs.git pkgs.jujutsu pkgs.ripgrep ];
      # EA's Gradle build and its model previews (VoxelPreviewTest), as in the labs.
      environment = { HOME = home; JDK25 = "${pkgs.jdk25}"; JDK21 = "${pkgs.jdk21}"; };
      # Its tools run unasked, so the unit is the whole boundary (hardening from Neon's own
      # review, msg 1583553089624080407).
      serviceConfig = {
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ home work ];
        PrivateTmp = true;
        PrivateDevices = true;
        PrivateIPC = true;
        ProtectProc = "invisible";
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        LockPersonality = true;
        RestrictNamespaces = true;
        MemoryMax = "8G";
        CPUQuota = "400%";
        TasksMax = 512;
        # The internet, not the LAN or WireGuard (saya, the labs). Loopback stays: agy talks to
        # its own language server there, and resolved listens on 127.0.0.53.
        IPAddressDeny = [ "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "100.64.0.0/10" "169.254.0.0/16" "fc00::/7" "fe80::/10" ];
      };
    };
  };

  assertions = [{
    assertion = enabled || !(roster.agents ? neon);
    message = "agent-neon: neon is in the roster but secrets/agent-neon-discord.age is missing";
  }];
}
