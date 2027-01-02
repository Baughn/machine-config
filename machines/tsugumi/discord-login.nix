{ config, lib, pkgs, ... }:

# Login with Discord for dad.brage.info, limited to a list of accounts (Baughn, msg
# 1588928741743267893). Authelia can't use Discord, and oauth2-proxy needs an ID token, which
# Discord's documentation doesn't promise. Modelled on modules/punch/server.py.
let
  cfg = config.me.discordLogin;
  socket = "/run/discord-login/http.sock";
  python = pkgs.python3.withPackages (p: [ p.aiohttp ]);
  settings = pkgs.writeText "discord-login.json" (builtins.toJSON {
    inherit (cfg) clientId users discordApi authorizeUrl;
    origin = "https://dad.brage.info";
    sessionSeconds = 90 * 24 * 60 * 60;
  });
in
{
  options.me.discordLogin = {
    enable = lib.mkEnableOption "the login with Discord, instead of Authelia's";
    clientId = lib.mkOption {
      type = lib.types.str;
      description = "Discord application; https://dad.brage.info/auth/callback must be among its redirects.";
    };
    clientSecretFile = lib.mkOption { type = lib.types.str; };
    users = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "[0-9]+");
      description = "IDs of the Discord accounts that may log in.";
    };
    discordApi = lib.mkOption {
      type = lib.types.str;
      default = "https://discord.com/api/v10";
    };
    authorizeUrl = lib.mkOption {
      type = lib.types.str;
      default = "https://discord.com/oauth2/authorize";
    };
    # Snippets for caddy.nix, also used by the VM test.
    caddyRoutes = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = ''
        handle /auth/* {
          reverse_proxy unix/${socket}
        }
      '';
    };
    caddyAuth = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = ''
        forward_auth unix/${socket} {
          uri /verify
          copy_headers Remote-User
        }
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.sockets.discord-login = {
      wantedBy = [ "sockets.target" ];
      listenStreams = [ socket ];
      socketConfig = {
        SocketUser = "root";
        SocketGroup = config.services.caddy.group;
        SocketMode = "0660";
        DirectoryMode = "0755";
      };
    };

    systemd.services.discord-login = {
      description = "Login with Discord (dad.brage.info)";
      requires = [ "discord-login.socket" ];
      after = [ "discord-login.socket" "network.target" ];
      wantedBy = [ "multi-user.target" ];
      environment.SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      serviceConfig = {
        ExecStart = "${python}/bin/python3 -I ${./discord-login.py} ${settings}";
        Restart = "always";
        RestartSec = 5;
        DynamicUser = true;
        StateDirectory = "discord-login"; # the key that signs the cookies
        StateDirectoryMode = "0700";
        LoadCredential = "client-secret:${cfg.clientSecretFile}";
        UMask = "0077";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        NoNewPrivileges = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectKernelLogs = true;
        ProtectControlGroups = true;
        ProtectClock = true;
        ProtectHostname = true;
        ProtectProc = "invisible";
        RestrictNamespaces = true;
        RestrictRealtime = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = [ "@system-service" "~@privileged" ];
        CapabilityBoundingSet = "";
        RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
        MemoryMax = "256M";
        TasksMax = 64;
      };
    };
  };
}
