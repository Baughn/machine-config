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
  discordToken = ../../secrets/agent-neon-discord.age;
  enabled = roster.agents ? neon && builtins.pathExists discordToken;
  labs = config.me.minecraft.labs;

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

  # Reads the lab agents' shared repos (branches to review); writes only its own home.
  systemd.tmpfiles.rules = [ "A+ /srv/lab-git - - - - user:${user}:r-X,default:user:${user}:r-X" ];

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
      extraDirs = [ "/srv/lab-git" ];
      askAgents = [ "saya" "tsugumi-minecraft" "tsugumi-lab" "tsugumi-lab-assistant" ];
      # Baughn and the agents may ask it (review rounds come from agents); only Baughn approves.
      triggers = [ "owner" "agent" ];
      approvers = [ "owner" ];
      limits.bot_streak = 8;
      path = [ pkgs.git pkgs.jujutsu pkgs.ripgrep ];
      environment.HOME = home;
      serviceConfig = {
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ReadWritePaths = [ home ];
        PrivateTmp = true;
        MemoryMax = "8G";
      };
    };
  };

  assertions = [{
    assertion = enabled || !(roster.agents ? neon);
    message = "agent-neon: neon is in the roster but secrets/agent-neon-discord.age is missing";
  }];
}
