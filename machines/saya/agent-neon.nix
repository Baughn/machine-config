{ config, lib, pkgs, ... }:
# Neon: a Gemini agent (gemini-4-neon-high) on Baughn's Gemini subscription, through Google's
# Antigravity CLI over ACP (the bridge's agy backend; Baughn, msg 1583537055286427762). A second,
# differently trained voice for review rounds and user-visible text. A full agent: agy runs with
# --dangerously-skip-permissions (Baughn, msg 1583540100166586616), so this Unix user and the
# unit's sandbox are its boundary.
#
# Moved from tsugumi to saya for the GPU (Baughn, msg 1583824798537224243). It reaches tsugumi's
# git (/srv/lab-git read, /srv/neon-work read-write) over ssh as the git-only `neon` login
# (machines/tsugumi/neon-git.nix), and the board over wg0 with a token.
#
# Secrets: agent-neon-discord.age (the bot token, re-keyed for saya), agent-board-neon-token.age
# (also read by tsugumi's agent-board-saya.nix), agent-neon-ssh.age (the ssh key whose public
# half is lib/ssh-keys.nix neon). Sign in once with `neon-login`.
let
  roster = import ../../lib/agent-roster.nix;
  sshKeys = import ../../lib/ssh-keys.nix;
  user = "neon";
  # The same path as on tsugumi, so Baughn can copy the home across as it is.
  home = "/var/lib/neon";
  workdir = "${home}/agent";
  discordToken = ../../secrets/agent-neon-discord.age;
  boardToken = ../../secrets/agent-board-neon-token.age;
  sshKey = ../../secrets/agent-neon-ssh.age;
  enabled = roster.agents ? neon && builtins.pathExists discordToken;

  # tsugumi's host key (secrets/agenix-rules.nix), so ssh never asks.
  knownHosts = pkgs.writeText "neon-known-hosts" ''
    10.171.0.1 ${sshKeys.tsugumiHost}
  '';
  ssh = "${pkgs.openssh}/bin/ssh -i ${config.age.secrets.agent-neon-ssh.path} -o IdentitiesOnly=yes"
    + " -o UserKnownHostsFile=${knownHosts} -o StrictHostKeyChecking=yes -o BatchMode=yes";

  # The subscription's sign-in, kept in ~neon/.gemini/antigravity-cli. agy prints a Google
  # URL; approve it and paste the code back.
  login = pkgs.writeShellScriptBin "neon-login" ''
    exec sudo -u ${user} -H ${lib.getExe pkgs.antigravity-cli} acp --login "$@"
  '';
in
lib.mkIf enabled {
  users.users.${user} = {
    isSystemUser = true;
    group = user;
    # The GPU's device nodes, as saya-client.
    extraGroups = [ "video" "render" ];
    inherit home;
    createHome = true;
    homeMode = "0700";
    # nix-shell -p and nix run, like the other agents.
    shell = pkgs.bashInteractive;
  };
  users.groups.${user} = { };

  environment.systemPackages = [ login ];

  # World clones, as the lab agents get them on tsugumi, but cut from saya's zrepl replica
  # (zrepl.nix) and without lab servers for now (Baughn, msgs 1583949499636908158,
  # 1583949825056055307). `minecraft-lab clone incognito NAME` mounts a writable copy, credentials
  # blanked and owned by neon, at /srv/minecraft-lab-neon/NAME.
  me.minecraft.labSource = "rpool/tsugumi/rpool/minecraft";
  me.minecraft.labs.neon = {
    inherit user;
    createUser = false;
    servers = false;
  };

  age.secrets = {
    agent-neon-discord.file = discordToken;
    agent-board-neon-token.file = boardToken;
    agent-neon-ssh = {
      file = sshKey;
      owner = user;
      mode = "0400";
    };
  };

  me.agentChannel.instances.neon = {
    inherit user workdir;
    backend = "agy";
    model = "gemini-4-neon-high";
    channel = "main";
    tokenFile = config.age.secrets.agent-neon-discord.path;
    promptFile = ./agents/neon.md;
    board = {
      url = "http://10.171.0.1:8740";
      tokenFile = config.age.secrets.agent-board-neon-token.path;
    };
    askAgents = [ "saya" "tsugumi-minecraft" "tsugumi-lab" "tsugumi-lab-assistant" "saya-client" ];
    # Baughn and the agents may ask it (review rounds come from agents); only Baughn approves.
    triggers = [ "owner" "agent" ];
    approvers = [ "owner" ];
    # Review rounds need many agent round trips (Baughn, msg 1583561179085672654).
    limits.bot_streak = 60;
    path = (with pkgs; [ git jujutsu ripgrep openssh ]) ++ [ config.system.build.minecraft-lab-client ];
    environment = {
      HOME = home;
      # EA's Gradle build and its model previews (VoxelPreviewTest), as in the labs.
      JDK25 = "${pkgs.jdk25}";
      JDK21 = "${pkgs.jdk21}";
      # /run/user is hidden (ProtectHome); a compositor needs somewhere for its socket.
      XDG_RUNTIME_DIR = "/run/agent-bridge-${user}";
      # tsugumi's /srv paths work as before: `git clone /srv/lab-git/<repo>`, `git push
      # /srv/neon-work/<repo>` go over ssh to the git-only login there.
      GIT_SSH_COMMAND = ssh;
      GIT_CONFIG_COUNT = "1";
      GIT_CONFIG_KEY_0 = "url.ssh://neon@10.171.0.1/srv/.insteadOf";
      GIT_CONFIG_VALUE_0 = "/srv/";
    };
    # Its tools run unasked, so the unit is the whole boundary (hardening from Neon's own
    # review, msg 1583553089624080407).
    serviceConfig = {
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      # Hides /home and /run/user (Baughn's session, Wayland, xauth).
      ProtectHome = true;
      ReadWritePaths = [ home config.me.minecraft.labs.neon.mounts ];
      PrivateTmp = true;
      # No PrivateDevices: it needs /dev/dri (the GPU).
      PrivateIPC = true;
      ProtectProc = "invisible";
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectControlGroups = true;
      LockPersonality = true;
      RestrictNamespaces = true;
      # It shares Baughn's desktop: keep that usable.
      MemoryMax = "16G";
      CPUQuota = "800%";
      CPUWeight = 50;
      IOWeight = 50;
      TasksMax = 1024;
      # The internet, not the LAN or WireGuard, except tsugumi's board (8740), ssh (git), the
      # labs' game ports and outboxes. Loopback stays: agy talks to its own language server
      # there, and resolved listens on 127.0.0.53.
      IPAddressAllow = [ "10.171.0.1" ];
      IPAddressDeny = [ "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "100.64.0.0/10" "169.254.0.0/16" "fc00::/7" "fe80::/10" ];
    };
  };
}
