{ config, lib, pkgs, ... }:
# Neon's git-only login (Neon itself runs on saya, machines/saya/agent-neon.nix, since Baughn
# moved it for the GPU, msg 1583824798537224243). Its key from saya may only run git-shell's
# fetch/push commands: it reads the lab agents' shared repos (/srv/lab-git) and writes its own
# clones in ${work}, which the lab agents read and `git pull` from (Baughn, msg
# 1583595473380573296; EA #803/#804). No shell, no forwarding.
let
  sshKeys = import ../../lib/ssh-keys.nix;
  user = "neon";
  work = "/srv/neon-work";
  # A push to the branch a clone has checked out updates its worktree (refused if dirty), so
  # the clones in ${work} keep working as they did when Neon committed there directly.
  gate = pkgs.writeShellScript "neon-git-gate" ''
    export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=receive.denyCurrentBranch GIT_CONFIG_VALUE_0=updateInstead
    exec ${pkgs.git}/bin/git-shell -c "$SSH_ORIGINAL_COMMAND"
  '';
in
{
  users.users.${user} = {
    isSystemUser = true;
    group = user;
    # No home: git-shell needs none (the old one moved to saya with Neon).
    home = "/var/empty";
    # sshd runs the forced command through the login shell.
    shell = pkgs.bashInteractive;
    openssh.authorizedKeys.keys = map (k: ''restrict,command="${gate}" ${k}'') sshKeys.neon;
  };
  users.groups.${user} = { };

  # The default ACL keeps new files readable to lab-agents despite git's umask.
  systemd.tmpfiles.rules = [
    "A+ /srv/lab-git - - - - user:${user}:r-X,default:user:${user}:r-X"
    "d ${work} 0750 ${user} lab-agents -"
    "A+ ${work} - - - - group:lab-agents:r-X,default:group:lab-agents:r-X"
  ];
}
