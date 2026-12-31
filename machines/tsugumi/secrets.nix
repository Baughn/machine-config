{ config, lib, ... }:

{
  age.secrets = {
    "minecraft-access-discord-secret" = lib.mkIf config.me.punch.enable {
      file = ../../secrets/minecraft-access-discord-secret.age;
    };
    "wireguard-tsugumi".file = ../../secrets/wireguard-tsugumi.age;
    "caddy.env".file = ../../secrets/caddy.env.age;

    "authelia-storage-key" = {
      file = ../../secrets/authelia-storage-key.age;
      owner = "authelia-main";
    };
    "authelia-jwt-key" = {
      file = ../../secrets/authelia-jwt-key.age;
      owner = "authelia-main";
    };

    "rolebot-config.json" = {
      file = ../../secrets/rolebot-config.json.age;
      owner = "svein";
      mode = "0400";
    };
    "irc-tool.env" = {
      file = ../../secrets/irc-tool.env.age;
      owner = "svein";
      mode = "0400";
    };

    "redis-password" = {
      file = ../../secrets/redis-password.age;
      owner = "redis-default";
      group = "wheel";
      mode = "0440";
    };
    "redis-nixcheck-password" = {
      file = ../../secrets/redis-nixcheck-password.age;
      owner = "svein";
      mode = "0400";
    };

    "rendezvous.key".file = ../../secrets/rendezvous.key.age;
    "claude-api.key".file = ../../secrets/claude-api.key.age;
    "anidb-user".file = ../../secrets/anidb-user.age;
    "anidb-password".file = ../../secrets/anidb-password.age;

    "minecraft-watch-webhook".file = ../../secrets/minecraft-watch-webhook.age;

    "cloudflare-dyndns-token".file = ../../secrets/cloudflare-dyndns-token.age;

    "dadboard.env" = {
      file = ../../secrets/dadboard.env.age;
      # Root-owned: systemd reads EnvironmentFile as root before dropping to user `dadboard`,
      # keeping Gmail App Password and tablet bearer token unreadable by the Fixer AI agent.
      owner = "root";
      mode = "0400";
    };
    "dadboard-sms.env" = {
      file = ../../secrets/dadboard-sms.env.age;
      owner = "root";
      mode = "0400";
    };
    "dadboard-altibox-adbkey" = {
      file = ../../secrets/dadboard-altibox-adbkey.age;
      owner = "dadboard";
      mode = "0400";
    };
    "dadboard-altibox-adbkey.pub" = {
      file = ../../secrets/dadboard-altibox-adbkey.pub.age;
      owner = "dadboard";
      mode = "0444";
    };
    "dadboard-bundle-signing-key.pem" = {
      file = ../../secrets/dadboard-bundle-signing-key.pem.age;
      # Root-owned: only root preStart and dadboard-ship@ (after Svein's ✅) can sign bundles.
      owner = "root";
      mode = "0400";
    };
    "dadboard-cloudflared.env" = {
      file = ../../secrets/dadboard-cloudflared.env.age;
      owner = "root";
      mode = "0400";
    };
  };
}
