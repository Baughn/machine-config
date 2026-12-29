{ pkgs }:
# bugs.brage.info (machines/tsugumi/bugcatcher.nix) behind a real Caddy: the origin is
# Cloudflare's client or else the address Caddy sees, refusals reach a client that is still sending, and who can read what.
pkgs.testers.runNixOSTest {
  name = "bugcatcher";
  nodes.machine = { config, pkgs, ... }: {
    imports = [
      ../machines/tsugumi/bugcatcher.nix
      # Stands in for modules/discord-notify.nix (which needs agenix): the same script, posting to
      # a local listener that logs it, so the unit's sandbox is tested with it.
      {
        options.me.discordNotify.package = pkgs.lib.mkOption {
          default = pkgs.writeScriptBin "discord-notify" (
            "#!${pkgs.python3}/bin/python3 -I\n" + builtins.replaceStrings
              [ "@webhook@" "@owner@" ] [ "${pkgs.writeText "webhook" "http://127.0.0.1:9999/"}" "4242" ]
              (builtins.readFile ../modules/discord-notify.py));
        };
      }
    ];
    # The pool doesn't exist at boot: the test creates it.
    virtualisation.emptyDiskImages = [ 1024 ];
    boot.supportedFilesystems = [ "zfs" ];
    networking.hostId = "feedbeef";
    me.bugcatcher.dataset = "tank/bugcatcher";
    services.caddy = {
      enable = true;
      extraConfig = ''
        http://bugs.brage.info {
          ${config.me.bugcatcher.caddyConfig}
        }
      '';
    };
    systemd.services.discord.script = "exec ${pkgs.python3}/bin/python3 -u ${pkgs.writeText "discord.py" ''
      from http.server import BaseHTTPRequestHandler, HTTPServer
      class Handler(BaseHTTPRequestHandler):
          def do_POST(self):
              with open("/tmp/notified", "ab") as log:
                  log.write(self.rfile.read(int(self.headers["Content-Length"])) + b"\n")
              self.send_response(204)
              self.end_headers()
      HTTPServer(("127.0.0.1", 9999), Handler).serve_forever()
    ''}";
    networking.hosts."127.0.0.1" = [ "bugs.brage.info" ];
    users.groups.discord-notify = { };
    users.users.lab = { isNormalUser = true; extraGroups = [ "bugreports" ]; };
    users.users.stranger = { isNormalUser = true; };
    environment.systemPackages = [ pkgs.curl pkgs.python3 pkgs.zip ];
  };
  testScript = ''
    import json, re

    URL = "http://bugs.brage.info/v1/report/eln"
    DIR = "/var/lib/bugcatcher"

    def upload(file, extra="", url=URL):
        """(status, body) of one upload."""
        out = machine.succeed(f"curl -s -w '\\n%{{http_code}}' {extra} -X POST --data-binary @{file} {url}")
        body, status = out.rsplit("\n", 1)
        return int(status), body

    machine.wait_for_unit("caddy.service")
    machine.succeed("zpool create tank /dev/vdb")
    machine.succeed("systemctl reset-failed; systemctl restart bugcatcher-store bugcatcher")
    machine.wait_for_unit("bugcatcher.service")
    machine.succeed("echo hello > /tmp/a; cd /tmp && zip -q a.zip a")
    machine.succeed("(printf 'PK\\003\\004'; head -c 7900000 /dev/urandom) > /tmp/big.zip")
    machine.succeed("head -c 8000001 /dev/zero > /tmp/huge.zip; head -c 7000000 /dev/zero > /tmp/no.zip")

    with subtest("a report is stored on the dataset, for the lab only"):
        status, report = upload("/tmp/a.zip", "-H 'X-Report-Version: 0.2.0' -H 'X-Origin-Address: 192.0.2.7'")
        assert status == 201 and re.fullmatch("ELN-[2-9A-HJKMNP-TV-Z]{8}", report), (status, report)
        machine.succeed(f"mountpoint {DIR}; cmp /tmp/a.zip {DIR}/eln/{report}.zip")
        machine.succeed(f"su lab -c 'cat {DIR}/eln/{report}.zip {DIR}/eln/{report}.json' >/dev/null")
        machine.fail(f"su lab -c 'cat {DIR}/origin.key'")
        machine.fail(f"su lab -c 'rm -f {DIR}/eln/{report}.json'")
        machine.fail(f"su stranger -c 'ls {DIR}'")
        machine.fail("su stranger -c 'curl -sf --unix-socket /run/bugcatcher/http.sock http://x/'")
        first = json.loads(machine.succeed(f"cat {DIR}/eln/{report}.json"))
        assert first["version"] == "0.2.0" and first["commit"] is None, first

    with subtest("nothing can be read over HTTP"):
        for path in ("", "v1/report/eln", f"v1/report/eln/{report}", f"eln/{report}.zip"):
            code = machine.succeed(f"curl -s -o /dev/null -w '%{{http_code}}' http://bugs.brage.info/{path}")
            assert code in ("404", "405"), (path, code)

    with subtest("refusals arrive, also for large bodies"):
        assert upload("/tmp/huge.zip")[0] == 413
        assert upload("/tmp/no.zip")[0] == 415
        assert upload("/tmp/a.zip", "-H 'Transfer-Encoding: chunked'")[0] == 411
        assert upload("/tmp/a.zip", url="http://bugs.brage.info/v1/report/other")[0] == 404

    with subtest("the rate applies to the real address, whatever the client claims"):
        status, big = upload("/tmp/big.zip")
        assert status == 201, (status, big)
        second = json.loads(machine.succeed(f"cat {DIR}/eln/{big}.json"))
        assert second["origin"] == first["origin"], (first, second)
        for n in range(3):
            assert upload("/tmp/a.zip", f"-H 'X-Origin-Address: 192.0.2.{n}'")[0] == 201
        # Six attempts counted: five stored and the one that was no zip. A refused upload that
        # stalls holds no more than the address's two slots, so others still get in.
        assert upload("/tmp/big.zip", "-H 'X-Origin-Address: 192.0.2.99'")[0] == 429
        machine.succeed(
            "python3 -c 'import socket, time\n"
            "head = b\"POST /v1/report/eln HTTP/1.1\\r\\nHost: bugs.brage.info\\r\\nContent-Length: 8000000\\r\\n\\r\\n\"\n"
            "held = [socket.create_connection((\"127.0.0.1\", 80)) for _ in range(100)]\n"
            "for one in held: one.sendall(head)\n"
            "time.sleep(25)' >/dev/null 2>&1 & sleep 3"
        )
        assert upload("/tmp/a.zip", "--interface 127.0.0.3")[0] == 201
        # Behind Cloudflare it's the client Cloudflare names.
        assert upload("/tmp/a.zip", "-H 'CF-Connecting-IP: 192.0.2.8'")[0] == 201
        # A restart forgets nobody who has reports here.
        machine.succeed("systemctl restart bugcatcher")
        assert upload("/tmp/a.zip", "--interface 127.0.0.2")[0] == 201

    with subtest("notices go out once, and again if posting failed"):
        machine.fail("systemctl start bugcatcher-announce")
        machine.succeed(f"echo -n Full. > {DIR}/alert-full; systemctl start discord")
        machine.wait_for_open_port(9999)
        machine.succeed("systemctl start bugcatcher-announce; systemctl start bugcatcher-announce")
        [post] = map(json.loads, machine.succeed("cat /tmp/notified").splitlines())
        assert "8 new bug reports" in post["content"] and f"`{report}`: eln 0.2.0, 1 kB" in post["content"], post
        # An alert pings Baughn; reports alone don't.
        assert "Full." in post["content"] and post["allowed_mentions"]["users"] == ["4242"], post
        assert upload("/tmp/a.zip", "--interface 127.0.0.2")[0] == 201
        machine.succeed("systemctl start bugcatcher-announce")
        post = json.loads(machine.succeed("tail -n1 /tmp/notified"))
        assert "1 new bug report:" in post["content"] and post["allowed_mentions"]["users"] == [], post

    print(machine.succeed("systemd-analyze security bugcatcher.service --no-pager | tail -1"))
  '';
}
