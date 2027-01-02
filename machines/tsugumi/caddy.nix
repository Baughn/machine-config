{ config, lib, pkgs, ... }:

{
  imports = [ ./static-web.nix ./local-web-access.nix ];

  services.caddy = {
    enable = true;
    package = pkgs.caddy.withPlugins {
      plugins = [ "github.com/caddy-dns/cloudflare@v0.2.4" ];
      hash = "sha256-QSiwKqKvSxhksWBF4/MlBOpyXba5xOQ2sRwA0R7399E=";
    };
    email = "sveina@gmail.com";
    environmentFile = config.age.secrets."caddy.env".path;
    globalConfig = ''
      admin unix//run/caddy/admin.sock|0600
      persist_config off
      # ECDSA certificates only (Caddy's default, pinned): with no RSA certificate,
      # no RSA key exchange or signature can be negotiated. Baughn, msg 1575621553968910419.
      key_type p256
      # No HTTP/2 until Caddy ships golang.org/x/net >= 0.60 (GO-2026-6617 and friends:
      # unauthenticated HTTP/2 crash/DoS). Garibaldi's review, 2026-10-10; Baughn asked.
      servers {
        protocols h1 h3
      }
    '';
    extraConfig = ''
      (headers) {
        header Strict-Transport-Security "max-age=31536000; includeSubdomains"
        header X-Clacks-Overhead "GNU Terry Pratchett"
        header X-Frame-Options "allow-from https://madoka.brage.info"
        header X-XSS-Protection "1; mode=block"
        header Referrer-Policy "no-referrer-when-downgrade"

        encode zstd gzip
        handle_errors {
          header content-type "text/plain"
          respond "{http.error.status_code} {http.error.status_text}"
        }

        tls {
          dns cloudflare {env.CLOUDFLARE_API_TOKEN}
          resolvers 1.1.1.1
        }

        log {
          output stderr
          format console
        }
      }

      # Authelia portal
      auth.brage.info {
        reverse_proxy localhost:9091
      }

      (password) {
        forward_auth localhost:9091 {
          uri /api/verify?rd=https://auth.brage.info/
          copy_headers Remote-User Remote-Groups Remote-Email Remote-Name
        }
      }

      (localonly) {
        @denied not remote_ip 89.101.222.210/29
        abort @denied
      }

      (readonly-map) {
        @write not method GET HEAD
        respond @write "Method not allowed" 405
      }

      brage.info {
        import headers
        reverse_proxy unix//run/caddy-static/http.sock
      }

      # Asset URLs carry ?v=<content hash> (the lab's build), so they can be cached forever;
      # everything else, the page above all, revalidates so Cloudflare can't mix versions.
      towers.brage.info {
        import headers
        @versioned query v=*
        header @versioned Cache-Control "public, max-age=31536000, immutable"
        @unversioned not query v=*
        header @unversioned Cache-Control "no-cache"
        reverse_proxy unix//run/caddy-static/http.sock
      }

      # The EA handbook (eln-handbook.nix). Rendered from the lab's Markdown, which may hold
      # raw HTML, so no scripts, frames or forms; pages revalidate after each re-render.
      eln.brage.info {
        import headers
        header Content-Security-Policy "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        header Cache-Control "no-cache"
        reverse_proxy unix//run/caddy-static/http.sock
      }

      # Private bug reports from our mods' players (bugcatcher.nix).
      bugs.brage.info {
        import headers
        ${config.me.bugcatcher.caddyConfig}
      }

      ganbot.brage.info {
        import headers
        reverse_proxy http://saya.local:8485
      }

      combiner.brage.info {
        import headers
        import readonly-map
        reverse_proxy http://saya.local:8486
      }

      minecraft.brage.info {
        import headers
        reverse_proxy unix//run/caddy-static/http.sock
      }

      madoka.brage.info {
        import headers
        reverse_proxy /warmroast/* localhost:23000
        handle_path /images/* {
          # gallery-bot is Python: keep compressed request bodies away from its decoders.
          reverse_proxy localhost:24464 {
            header_up -Content-Encoding
          }
        }
        reverse_proxy unix//run/caddy-static/http.sock
      }

      map.brage.info {
        import headers
        import readonly-map
        reverse_proxy http://127.0.0.1:8123
      }

      incognito.brage.info {
        import headers
        import readonly-map
        reverse_proxy http://127.0.0.1:8124
      }

      # Blue Prince stream from saya (~/dev/blueprince/headless): public, view-only.
      # /bp/* is MediaMTX LL-HLS (unstripped: its redirects use absolute paths);
      # the rest is the viewer page + narrator digest.
      bp.brage.info {
        import headers
        handle /bp/* {
          reverse_proxy http://saya.local:8888
        }
        handle {
          reverse_proxy http://saya.local:8890
        }
      }

      comfyui.brage.info {
        import headers
        import password
        reverse_proxy http://saya.local:8188
      }

      # The agent board's read-only pages (agent-board.nix). Logins only through the one-time
      # link Discord's /board hands out; the board checks the session cookie itself. (The
      # Authelia path was dropped: it didn't work here. Baughn, msg 1562959079465287782.)
      agents.brage.info {
        import headers
        # Discord's signed /board commands; the board verifies the signature.
        handle /discord/interactions {
          reverse_proxy unix//run/agent-board/interactions.sock
        }
        handle {
          reverse_proxy unix//run/agent-board/html.sock
        }
      }

      status.brage.info {
        import headers
        import password
        reverse_proxy http://127.0.0.1:9090
      }

      alertmanager.brage.info {
        import headers
        import password
        reverse_proxy http://127.0.0.1:9093
      }

      znc.brage.info {
        import headers
        import password
        reverse_proxy https://znc.brage.info:4000 {
        }
      }

      obico.brage.info {
        import headers
        import password
        reverse_proxy http://localhost:3334
      }

      klipper.brage.info {
        import headers
        reverse_proxy /* http://10.92.71.49
        reverse_proxy /server/* http://10.92.71.49:7125 {
          header_up -Authorization
        }
        reverse_proxy /access/* http://10.92.71.49:7125 {
          header_up -Authorization
        }
        reverse_proxy /websocket http://10.92.71.49:7125 {
          header_up -Authorization
        }
        handle_path /moonraker/* {
          reverse_proxy http://10.92.71.49:7125 {
            header_up -Authorization
          }
        }
        import password
      }

      racer.brage.info {
        reverse_proxy http://localhost:5000
        import password
      }

      ar-innna.brage.info {
        import headers
        reverse_proxy unix//run/caddy-static/http.sock
      }

      todo.brage.info {
        import headers
        import password
        reverse_proxy http://localhost:3000
      }

      jellyfin.brage.info {
        import headers
        import password
        reverse_proxy http://localhost:8096
      }

      www.brage.info, tsugumi.brage.info {
        import headers
        redir https://brage.info/
      }

      store.brage.info {
        import localonly
        reverse_proxy http://localhost:5000
      }

      plex.brage.info {
        import headers
        reverse_proxy http://localhost:32400
      }

      dad.brage.info {
        import headers

        handle /api/tablet/* {
          reverse_proxy 127.0.0.1:8787
        }

        # SMS forwarded by Shortcuts on the iPhone, which can't pass the login below;
        # the server checks DADBOARD_SMS_TOKEN.
        handle /api/ingest/sms {
          reverse_proxy 127.0.0.1:8787
        }

        handle /healthz {
          reverse_proxy 127.0.0.1:8787
        }

        # Returns any mail in the mailbox. Only Fixer uses it, on loopback.
        handle /api/family/imap/search* {
          respond 403
        }

        ${lib.optionalString config.me.discordLogin.enable config.me.discordLogin.caddyRoutes}
        handle {
          ${if config.me.discordLogin.enable then config.me.discordLogin.caddyAuth else "import password"}
          reverse_proxy 127.0.0.1:8787
        }
      }
    '';
  };

  systemd.services.caddy = {
    wants = [ "caddy-static.service" ];
    after = [ "caddy-static.service" ];
    serviceConfig = {
      RuntimeDirectory = "caddy";
      RuntimeDirectoryMode = "0700";
      UMask = "0077";
      ExecReload = lib.mkForce [
        ""
        "${lib.getExe config.services.caddy.package} reload --config /etc/caddy/caddy_config --adapter caddyfile --address unix//run/caddy/admin.sock --force"
      ];
    };
  };

  # Open firewall for HTTP/HTTPS
  networking.firewall.allowedTCPPorts = [ 80 443 ];

  # Bind-mount filesystems to allow access.
  fileSystems = {
    "/srv/aquagon" = {
      device = "/home/aquagon/web";
      fsType = "none";
      depends = [ "/home/aquagon/web" ];
      options = [ "bind" ];
    };
    "/srv/minecraft" = {
      device = "/home/minecraft/web";
      fsType = "none";
      depends = [ "/home/minecraft/web" ];
      options = [ "bind" ];
    };
    "/srv/svein" = {
      device = "/home/svein/web";
      fsType = "none";
      depends = [ "/home/svein/web" ];
      options = [ "bind" ];
    };
    "/srv/svein/Anime" = {
      device = "/home/svein/Anime";
      fsType = "none";
      depends = [ "/home/svein/Media" ];
      options = [ "bind" ];
    };
    "/srv/svein/Movies" = {
      device = "/home/svein/Movies";
      fsType = "none";
      depends = [ "/home/svein/Media" ];
      options = [ "bind" ];
    };
    "/srv/svein/TV" = {
      device = "/home/svein/TV";
      fsType = "none";
      depends = [ "/home/svein/Media" ];
      options = [ "bind" ];
    };
    "/srv/svein/Sync" = {
      device = "/home/svein/Sync/Watched";
      fsType = "none";
      depends = [ "/home/svein/Sync/Watched" ];
      options = [ "bind" ];
    };
  };

  services.authelia = {
    instances.main = {
      enable = true;
      secrets.storageEncryptionKeyFile = config.age.secrets."authelia-storage-key".path;
      secrets.jwtSecretFile = config.age.secrets."authelia-jwt-key".path;
      settings = {
        theme = "light";
        default_2fa_method = "totp";
        log.level = "debug";
        #server.disable_healthcheck = true;
        authentication_backend = {
          file = {
            path = "/var/lib/authelia-main/users.yml";
          };
        };
        access_control.default_policy = "one_factor";
        session.domain = "brage.info";
        storage = {
          local = {
            path = "/var/lib/authelia-main/db.sqlite3";
          };
        };
        notifier.filesystem.filename = "/var/lib/authelia-main/notification.txt";
      };
    };
  };
}
