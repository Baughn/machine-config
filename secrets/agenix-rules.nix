let
  # Host keys — each machine's /etc/ssh/ssh_host_ed25519_key.pub
  saya = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHkaJd61/WV8hrah8wsuuTVmTBM4JsU1UWJMQyABaHVY root@saya";
  tsugumi = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBQ/0hKkb/+12T9ZzQ0lvu13JEL0RZJMxZ27WaQw9+3K";

  # User keys — for encrypting secrets during development
  svein = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGppkBITukYVejPl3BiRmCDSfdrItzM59XpwwK7W/mXH svein@saya";
  # kaho has no agenix-managed host key; home-manager decrypts with the user key.
  sveinKaho = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICeiqQnylmCVUzTNNcYRWKp/38dB5i3aGBs7ZB11MjkS svein@kaho.local";

  allKeys = [ svein sveinKaho saya tsugumi ];
in
{
  "wireguard-saya.age".publicKeys = [ svein saya ];
  "wireguard-tsugumi.age".publicKeys = [ svein tsugumi ];
  "magic-reboot.key.age".publicKeys = allKeys;

  "restic-password.age".publicKeys = [ svein saya ];

  "caddy.env.age".publicKeys = [ svein tsugumi ];
  "authelia-storage-key.age".publicKeys = [ svein tsugumi ];
  "authelia-jwt-key.age".publicKeys = [ svein tsugumi ];
  "rolebot-config.json.age".publicKeys = [ svein tsugumi ];
  "punch-saya-token.age".publicKeys = [ svein saya tsugumi ];
  "minecraft-access-discord-secret.age".publicKeys = [ svein tsugumi ];
  "minecraft-watch-webhook.age".publicKeys = [ svein saya tsugumi ];
  "agent-claude-token.age".publicKeys = [ svein saya tsugumi ];
  "agent-ea-pat.age".publicKeys = [ svein saya tsugumi ];
  "agent-tsugumi-minecraft-discord.age".publicKeys = [ svein tsugumi ];
  "agent-tsugumi-lab-discord.age".publicKeys = [ svein tsugumi ];
  "agent-tsugumi-lab-assistant-discord.age".publicKeys = [ svein tsugumi ];
  # Neon moved to saya (Baughn, msg 1583824798537224243).
  "agent-neon-discord.age".publicKeys = [ svein saya ];
  "agent-board-neon-token.age".publicKeys = [ svein saya tsugumi ];
  "agent-neon-ssh.age".publicKeys = [ svein saya ];
  "agent-tsugumi-security-discord.age".publicKeys = [ svein tsugumi ];
  "agent-saya-discord.age".publicKeys = [ svein saya ];
  "agent-saya-printer-discord.age".publicKeys = [ svein saya ];
  "prusa-printer.env.age".publicKeys = [ svein saya ];
  "gemini-api-key.age".publicKeys = [ svein saya tsugumi ];
  "agent-saya-client-discord.age".publicKeys = [ svein saya ];
  # agent-board-discord's read-only bot (machines/tsugumi/agent-board-discord.nix).
  "agent-board-discord.age".publicKeys = [ svein tsugumi ];
  "agent-board-saya-token.age".publicKeys = [ svein saya tsugumi ];
  "agent-board-saya-client-token.age".publicKeys = [ svein saya tsugumi ];
  "irc-tool.env.age".publicKeys = [ svein tsugumi ];
  "grafana-admin-password.age".publicKeys = [ svein tsugumi ];
  "redis-password.age".publicKeys = [ svein tsugumi ];
  "redis-nixcheck-password.age".publicKeys = allKeys;
  "rendezvous.key.age".publicKeys = [ svein tsugumi ];
  "claude-api.key.age".publicKeys = [ svein tsugumi ];
  "anidb-user.age".publicKeys = [ svein tsugumi ];
  "anidb-password.age".publicKeys = [ svein tsugumi ];

  "cloudflare-dyndns-token.age".publicKeys = [ svein saya tsugumi ];

  # Dadboard (machines/tsugumi/dadboard.nix)
  "dadboard.env.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-sms.env.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-discord-client-secret.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-altibox-adbkey.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-altibox-adbkey.pub.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-bundle-signing-key.pem.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-cloudflared.env.age".publicKeys = [ svein sveinKaho tsugumi ];
  "agent-dadboard-discord.age".publicKeys = [ svein sveinKaho tsugumi ];
  "agent-dadboard-gh-pat.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-ship-webhook.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-apk-config.json.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-apk-keystore.jks.age".publicKeys = [ svein sveinKaho tsugumi ];
  "dadboard-apk-keystore-pass.age".publicKeys = [ svein sveinKaho tsugumi ];
}
