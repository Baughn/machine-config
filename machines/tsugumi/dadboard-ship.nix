{ config, lib, pkgs, dadboard, ... }:
# dadboard-ship@<commit>: pushes Fixer's Dadboard commit to Baughn/dadboard main
# and immediately signs + OTA-pushes web/app updates to Dad's wall tablet after
# Svein's ✅ reaction in the private Discord channel.
#
# A new version of the Android app is compiled without secrets (tools/dadboard-apk) and, after
# a separate ✅, signed and published to /var/lib/dadboard/apk for the tablet's supervisor app.
# Until its 3 secrets (dadboard-apk-*.age) exist, the app is only compiled.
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
  apkSecrets = {
    apk-config = ../../secrets/dadboard-apk-config.json.age;
    apk-keystore = ../../secrets/dadboard-apk-keystore.jks.age;
    apk-keystore-pass = ../../secrets/dadboard-apk-keystore-pass.age;
  };
  apkReady = lib.all builtins.pathExists (lib.attrValues apkSecrets);
  # The system's own nixpkgs, so the expression below stays valid as long as the system does.
  nixpkgsSource =
    if config.nixpkgs.flake.source != null then config.nixpkgs.flake.source else pkgs.path;
  androidPkgs = import pkgs.path {
    inherit (pkgs.stdenv.hostPlatform) system;
    config = { allowUnfree = true; android_sdk.accept_license = true; };
  };
  buildTools = (androidPkgs.callPackage ../../tools/dadboard-apk { src = dadboard; }).buildTools;
  apkExpr = pkgs.writeText "dadboard-apk.nix" ''
    { src }:
    (import ${nixpkgsSource} {
      system = "${pkgs.stdenv.hostPlatform.system}";
      config = { allowUnfree = true; android_sdk.accept_license = true; };
      overlays = [ ];
    }).callPackage ${../../tools/dadboard-apk} { inherit src; }
  '';
  ready = builtins.pathExists discordToken
    && builtins.pathExists ghPat
    && builtins.pathExists shipWebhook;

  ship = pkgs.writeScriptBin "dadboard-ship" (
    "#!${pkgs.python3}/bin/python3 -I\n"
    + builtins.replaceStrings
      [ "@git@" "@node@" "@systemdRun@" "@dadboardServer@" "@bundle@" "@owner@" "@channel@"
        "@nixBuild@" "@apkExpr@" "@buildTools@" ]
      [ "${pkgs.git}/bin/git" "${pkgs.nodejs_24}/bin/node" "${pkgs.systemd}/bin/systemd-run" "${dadboardPkg}/bin/dadboard-server"
        "/var/lib/fixer/outbox/dadboard.bundle"
        roster.humans.baughn.discordId
        family.channelId
        "${config.nix.package}/bin/nix-build" "${apkExpr}" buildTools ]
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
  } // lib.optionalAttrs apkReady (lib.mapAttrs'
    (name: file: lib.nameValuePair "dadboard-${name}" { inherit file; owner = "root"; mode = "0400"; })
    apkSecrets);

  systemd.services."dadboard-ship@" = {
    description = "Push and OTA-publish Dadboard commit %i after Svein approves";
    restartIfChanged = false;
    stopIfChanged = false;
    path = [ pkgs.coreutils pkgs.git pkgs.nodejs_24 pkgs.jdk17_headless ];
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
      ] ++ lib.optionals apkReady
        (map (name: "${name}:${config.age.secrets."dadboard-${name}".path}") (lib.attrNames apkSecrets));
      TimeoutStartSec = "150min"; # two approvals of up to an hour, and a build
      # Root, working in folders others control: whatever a link there points at stays read-only.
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

  # Fixer (user `fixer`) may start dadboard-ship@<40-hex-commit>.service; the unit checks everything itself.
  security.polkit.extraConfig = ''
    polkit.addRule(function (action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          subject.user == "fixer" &&
          /^dadboard-ship@[0-9a-f]{40}\.service$/.test(action.lookup("unit")) &&
          action.lookup("verb") == "start") {
        return polkit.Result.YES;
      }
    });
  '';
}
