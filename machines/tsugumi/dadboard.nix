{ config, lib, pkgs, dadboard, ... }:
# Dadboard: the family curation UI, signed UI bundles for the wall tablet, and the Altibox
# ADB tunnel (dad.brage.info, behind Caddy). The code comes from the dadboard flake input.
# Fixer, the family agent, has its own user and uses the API: see agent-dadboard.nix.
let
  package = pkgs.callPackage "${dadboard}/server" { };
  webAppDir = "${dadboard}/web/app";
  secret = name: config.age.secrets.${name}.path;
  discordSecret = ../../secrets/dadboard-discord-client-secret.age;
  hasFixer = builtins.pathExists ../../secrets/agent-dadboard-discord.age;
  # Wakes Fixer when mail or an SMS arrives (its triggerWriters).
  triggerDir = "/var/lib/agent-triggers/dadboard";

  prestart = pkgs.writeShellScript "dadboard-prestart" ''
    set -euo pipefail
    install -d -m 0750 -o dadboard -g dadboard /var/lib/dadboard
    install -d -m 0700 -o dadboard -g dadboard /var/lib/dadboard/adb-home /var/lib/dadboard/adb-home/.android
    install -m 0600 -o dadboard -g dadboard ${secret "dadboard-altibox-adbkey"} /var/lib/dadboard/adb-home/.android/adbkey
    install -m 0644 -o dadboard -g dadboard ${secret "dadboard-altibox-adbkey.pub"} /var/lib/dadboard/adb-home/.android/adbkey.pub
    # Signs and stores a new bundle if web/app changed, once per version of the flake input:
    # dadboard-ship sends Fixer's newer web/app to the tablet before the input is updated here,
    # and a restart in between must not send the old one again.
    if [ "$(cat /var/lib/dadboard/web-app-synced 2>/dev/null)" != ${webAppDir} ]; then
      ${package}/bin/dadboard-server sync-bundle ${webAppDir} ${secret "dadboard-bundle-signing-key.pem"} /var/lib/dadboard/dadboard.sqlite 1
      echo ${webAppDir} > /var/lib/dadboard/web-app-synced
    fi
    chown -h dadboard:dadboard /var/lib/dadboard/dadboard.sqlite*
  '';
in
{
  imports = [ ./discord-login.nix ];

  environment.systemPackages = [ package ];

  # Authelia's login stays until the secret exists.
  age.secrets = lib.mkIf config.me.discordLogin.enable {
    "dadboard-discord-client-secret".file = discordSecret;
  };
  me.discordLogin = {
    enable = builtins.pathExists discordSecret;
    clientId = "1586387636539494533"; # Fixer's application
    clientSecretFile = secret "dadboard-discord-client-secret";
    users = [
      "236112302590394368"
      "1587412783044108382"
    ];
  };

  # Its path in /run/agenix never changes, and the service reads it only at a start.
  systemd.services.discord-login = lib.mkIf config.me.discordLogin.enable {
    restartTriggers = [ "${discordSecret}" ];
  };

  users.users.dadboard = {
    isSystemUser = true;
    group = "dadboard";
    home = "/var/lib/dadboard";
  };
  users.groups.dadboard = { };

  systemd.services.dadboard = {
    description = "Dadboard family dashboard and tablet ops server";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    path = [ pkgs.android-tools pkgs.sqlite ];
    # systemd reads these only at a start, and their paths in /run/agenix never change.
    restartTriggers = [ "${../../secrets/dadboard.env.age}" "${../../secrets/dadboard-sms.env.age}" ];
    serviceConfig = {
      Type = "simple";
      User = "dadboard";
      Group = "dadboard";
      StateDirectory = "dadboard";
      StateDirectoryMode = "0750";
      # Root-only: DADBOARD_TABLET_TOKEN, DADBOARD_DISCORD_WEBHOOK_URL, the Gmail app password.
      # The second has only DADBOARD_SMS_TOKEN, which is also in the iPhone's Shortcut.
      EnvironmentFile = [ (secret "dadboard.env") (secret "dadboard-sms.env") ];
      Environment = [
        # The family API and adb have no login of their own: local-web-access.nix
        # keeps other local users off these ports (and adb's 5037). Change both.
        "DADBOARD_BIND=127.0.0.1:8787"
        "DADBOARD_ADB_TUNNEL_PORT=15555"
        "DADBOARD_DB=/var/lib/dadboard/dadboard.sqlite"
        "DADBOARD_ADB_HOME=/var/lib/dadboard/adb-home"
        "DADBOARD_FAMILY_CONTACTS=" # "Svein=+353 ...;Søster=+47 ..."
        "RUST_LOG=info,dadboard_server=info"
      ] ++ lib.optional hasFixer "DADBOARD_AGENT_TRIGGER_DIR=${triggerDir}";
      # Root, for the signing key. "!" and not "+", so that the sandbox below still applies:
      # the server parses strangers' mail and owns /var/lib/dadboard, where it could leave
      # links to files elsewhere.
      ExecStartPre = "!${prestart}";
      ExecStart = "${package}/bin/dadboard-server serve";
      Restart = "on-failure";
      RestartSec = "5s";

      ProtectSystem = "strict";
      ReadWritePaths = lib.optional hasFixer triggerDir;
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectKernelTunables = true;
      ProtectControlGroups = true;
      RestrictSUIDSGID = true;
      LockPersonality = true;
      NoNewPrivileges = true;
    };
  };

  # The tunnel is managed in Cloudflare's dashboard and goes to Caddy.
  systemd.services.dadboard-cloudflared = {
    description = "Cloudflare Tunnel connector for Dadboard (dashboard-managed)";
    after = [ "network-online.target" "caddy.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "simple";
      DynamicUser = true;
      EnvironmentFile = secret "dadboard-cloudflared.env"; # TUNNEL_TOKEN
      ExecStart = "${pkgs.cloudflared}/bin/cloudflared tunnel --no-autoupdate run";
      Restart = "always";
      RestartSec = "5s";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
    };
  };
}
