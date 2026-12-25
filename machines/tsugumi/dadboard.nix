{ config, lib, pkgs, dadboard, ... }:

{
  services.dadboard = {
    enable = true;
    package = pkgs.callPackage "${dadboard}/server" { };
    # The family API and adb have no login of their own: local-web-access.nix
    # keeps other local users off these ports (and adb's 5037). Change both.
    bind = "127.0.0.1:8787";
    adbTunnelPort = 15555;
    environmentFile = config.age.secrets."dadboard.env".path;
    adbPrivateKeyFile = config.age.secrets."dadboard-altibox-adbkey".path;
    adbPublicKeyFile = config.age.secrets."dadboard-altibox-adbkey.pub".path;
    bundleSigningKeyFile = config.age.secrets."dadboard-bundle-signing-key.pem".path;
    webAppDir = "${dadboard}/web/app";
    familyContacts = "";
    agentTriggerDir = lib.mkIf (builtins.pathExists ../../secrets/agent-dadboard-discord.age)
      "/var/lib/agent-bridge/dadboard/triggers";

    cloudflareTunnel = {
      enable = true;
      tokenEnvFile = config.age.secrets."dadboard-cloudflared.env".path;
    };
  };
}
