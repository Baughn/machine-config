{ config, lib, pkgs, dadboard, ... }:
# dadboard-ship@<commit>: pushes Fixer's Dadboard commit to Baughn/dadboard main
# and immediately signs + OTA-pushes web/app updates to Dad's wall tablet after
# Svein's ✅ reaction in the private Discord channel.
#
# Inert until the 3 secrets exist:
#   secrets/agent-dadboard-discord.age
#   secrets/agent-dadboard-gh-pat.age
#   secrets/dadboard-ship-webhook.age
let
  roster = import ../../lib/agent-roster.nix;
  family = import ../../lib/agent-roster-family.nix;
  dadboardPkg = pkgs.callPackage "${dadboard}/server" { };
  discordToken = ../../secrets/agent-dadboard-discord.age;
  ghPat = ../../secrets/agent-dadboard-gh-pat.age;
  shipWebhook = ../../secrets/dadboard-ship-webhook.age;
  ready = builtins.pathExists discordToken
    && builtins.pathExists ghPat
    && builtins.pathExists shipWebhook;

  ship = pkgs.writeScriptBin "dadboard-ship" (
    "#!${pkgs.python3}/bin/python3 -I\n"
    + builtins.replaceStrings
      [ "@git@" "@node@" "@systemdRun@" "@dadboardServer@" "@bundle@" "@owner@" "@channel@" ]
      [ "${pkgs.git}/bin/git" "${pkgs.nodejs_24}/bin/node" "${pkgs.systemd}/bin/systemd-run" "${dadboardPkg}/bin/dadboard-server"
        "/var/lib/dadboard/outbox/dadboard.bundle"
        roster.humans.baughn.discordId
        family.channelId ]
      (builtins.readFile ./dadboard-ship.py)
  );
in
lib.mkIf ready {
  age.secrets = {
    "agent-dadboard-gh-pat" = {
      file = ghPat;
      owner = "root";
      mode = "0400";
    };
    "dadboard-ship-webhook" = {
      file = shipWebhook;
      owner = "root";
      mode = "0400";
    };
  };

  systemd.services."dadboard-ship@" = {
    description = "Push and OTA-publish Dadboard commit %i after Svein approves";
    restartIfChanged = false;
    stopIfChanged = false;
    path = [ pkgs.coreutils pkgs.git pkgs.nodejs_24 ];
    environment.SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
    serviceConfig = {
      Type = "oneshot";
      User = "root";
      SuccessExitStatus = 3; # refused (not an error)
      ExecStart = "${ship}/bin/dadboard-ship %i";
      StateDirectory = "dadboard-ship";
      StateDirectoryMode = "0755"; # Fixer reads <commit>.log
      LoadCredential = [
        "webhook:${config.age.secrets."dadboard-ship-webhook".path}"
        "discord-token:${config.age.secrets."agent-dadboard-discord".path}"
        "gh-pat:${config.age.secrets."agent-dadboard-gh-pat".path}"
        "bundle-key:${config.age.secrets."dadboard-bundle-signing-key.pem".path}"
      ];
      TimeoutStartSec = "75min";
      # Root, working in folders Fixer controls: whatever a link there points at stays read-only.
      ProtectSystem = "strict";
      ReadWritePaths = [ "/var/lib/dadboard" ];
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectKernelTunables = true;
      ProtectControlGroups = true;
      NoNewPrivileges = true;
    };
  };

  # Fixer (user `dadboard`) may start dadboard-ship@<40-hex-commit>.service; the unit checks everything itself.
  security.polkit.extraConfig = ''
    polkit.addRule(function (action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          subject.user == "dadboard" &&
          /^dadboard-ship@[0-9a-f]{40}\.service$/.test(action.lookup("unit")) &&
          action.lookup("verb") == "start") {
        return polkit.Result.YES;
      }
    });
  '';
}
