{ pkgs }:
# dad.brage.info's login (machines/tsugumi/discord-login.nix) behind a real Caddy, with a
# stand-in for Discord that gives each code its own account.
pkgs.testers.runNixOSTest {
  name = "discord-login";
  nodes.machine = { config, lib, pkgs, ... }: {
    imports = [ ../machines/tsugumi/discord-login.nix ];
    me.discordLogin = {
      enable = true;
      clientId = "1";
      clientSecretFile = toString (pkgs.writeText "test-only-secret" "fake-secret\n");
      users = [ "100" "200" ];
      discordApi = "http://127.0.0.1:9999";
    };
    # The same service after an account was taken off the list.
    specialisation.removed.configuration.me.discordLogin.users = lib.mkForce [ "100" ];
    services.caddy = {
      enable = true;
      extraConfig = ''
        http://dad.brage.info {
          ${config.me.discordLogin.caddyRoutes}
          handle /api/family/imap/search* {
            respond 403
          }
          handle {
            ${config.me.discordLogin.caddyAuth}
            reverse_proxy 127.0.0.1:8787
          }
        }
      '';
    };
    systemd.services.backend = {
      wantedBy = [ "multi-user.target" ];
      script = "exec ${pkgs.python3}/bin/python3 -u ${pkgs.writeText "backend.py" ''
        import base64, hashlib, json, threading, urllib.parse
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        NAMES = {"100": "Ola", "200": "Blåbær", "300": "Stranger"}

        class Base(BaseHTTPRequestHandler):
            def answer(self, status, value):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

        class Dadboard(Base):
            def do_GET(self):
                self.answer(200, {"user": self.headers.get_all("Remote-User"), "path": self.path})
            do_POST = do_DELETE = do_GET

        class Discord(Base):
            def do_POST(self):
                form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
                id, _, expected = form["code"].partition(":")
                good = expected == challenge and form["client_secret"] == "fake-secret"
                good = good and form["redirect_uri"] == "https://dad.brage.info/auth/callback"
                self.answer(200 if good else 400, {"access_token": id})
            def do_GET(self):
                id = self.headers["Authorization"].removeprefix("Bearer ")
                self.answer(200, {"id": id, "username": "user" + id, "global_name": NAMES[id]})

        threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 9999), Discord).serve_forever).start()
        ThreadingHTTPServer(("127.0.0.1", 8787), Dadboard).serve_forever()
      ''}";
    };
    networking.hosts."127.0.0.1" = [ "dad.brage.info" ];
    users.users.stranger.isNormalUser = true;
    environment.systemPackages = [ pkgs.curl ];
  };
  testScript = ''
    import json
    from urllib.parse import parse_qs, urlsplit

    SITE = "http://dad.brage.info"

    def get(path, *cookies, extra=""):
        """(status, headers, body)"""
        cookie = f"-H 'Cookie: {'; '.join(cookies)}'" if cookies else ""
        out = machine.succeed(f"curl -s -i {cookie} {extra} '{SITE}{path}'")
        head, body = out.replace("\r", "").split("\n\n", 1)
        lines = head.split("\n")
        return int(lines[0].split()[1]), [line.split(": ", 1) for line in lines[1:]], body

    def header(headers, name):
        return [value for key, value in headers if key.lower() == name]

    def start():
        """The browser's cookie, and what Discord is asked."""
        status, headers, _ = get("/auth/login")
        assert status == 302, status
        query = {k: v[0] for k, v in parse_qs(urlsplit(header(headers, "location")[0]).query).items()}
        [cookie] = header(headers, "set-cookie")
        for flag in ("__Host-", "Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            assert flag in cookie, cookie
        return cookie.split(";")[0], query

    def login(user):
        cookie, query = start()
        code = f"{user}:{query['code_challenge']}"
        return get(f"/auth/callback?code={code}&state={query['state']}", cookie)

    def session(user):
        status, headers, _ = login(user)
        assert status == 302 and header(headers, "location") == ["/"], (status, headers)
        [cookie] = [c for c in header(headers, "set-cookie") if "session" in c]
        return cookie.split(";")[0]

    machine.wait_for_unit("caddy.service")
    machine.wait_for_unit("discord-login.service")
    machine.wait_for_open_port(8787)
    machine.wait_for_open_port(9999)

    with subtest("without a login: pages go to it, the API refuses"):
        status, headers, _ = get("/")
        assert status == 302 and header(headers, "location") == ["/auth/login"], (status, headers)
        assert get("/api/family/overview")[0] == 401
        assert get("/", extra="-X POST")[0] == 401
        assert get("/", extra="-H 'Remote-User: Ola'")[0] == 302

    with subtest("an account on the list gets in, under its own name"):
        ola = session("100")
        status, _, body = get("/api/family/overview", ola, extra="-H 'Remote-User: Evil'")
        assert status == 200 and json.loads(body)["user"] == ["Ola"], body
        assert json.loads(get("/", session("200"))[2])["user"] == ["user200"]
        assert get("/api/family/imap/search?q=x", ola)[0] == 403

    with subtest("another account doesn't, and is told its number"):
        status, headers, body = login("300")
        assert status == 403 and "300" in body, (status, body)
        assert not [c for c in header(headers, "set-cookie") if "session" in c], headers

    with subtest("a login can't be finished from another browser or with a changed cookie"):
        cookie, query = start()
        other, _ = start()
        code = f"100:{query['code_challenge']}"
        assert get(f"/auth/callback?code={code}&state={query['state']}", other)[0] == 403
        assert get(f"/auth/callback?code={code}&state={query['state']}")[0] == 403
        assert get(f"/auth/callback?code={code}&state=x", cookie)[0] == 403
        assert get(f"/auth/callback?state={query['state']}", cookie)[0] == 403
        assert get("/auth/callback?code=100:wrong&state=" + query["state"], cookie)[0] == 502
        name, _, value = ola.partition("=")
        for bad in ("", "x", ".", "x.y", value[:-4], "A" + value, value.split(".")[0] + "."):
            assert get("/api/x", f"{name}={bad}")[0] == 401, bad

    with subtest("other sites can't send changes with the cookie"):
        assert get("/api/x", ola, extra="-X POST -H 'Origin: https://towers.brage.info'")[0] == 403
        assert get("/api/x", ola, extra="-X DELETE -H 'Origin: https://dad.brage.info'")[0] == 200

    with subtest("replayed logins can't flood Discord"):
        two = session("200")
        cookie, query = start()
        replay = f"/auth/callback?code=100:wrong&state={query['state']}"
        answers = [get(replay, cookie)[0] for _ in range(12)]
        assert answers[0] == 502 and answers[-1] == 429, answers

    with subtest("only Caddy reaches the service"):
        machine.fail("su stranger -c 'curl -sf --unix-socket /run/discord-login/http.sock http://x/verify'")

    with subtest("taking an account off the list ends its session; the others keep theirs"):
        assert get("/api/x", two)[0] == 200
        machine.succeed("/run/current-system/specialisation/removed/bin/switch-to-configuration test")
        machine.wait_for_unit("discord-login.service")
        assert get("/api/x", two)[0] == 401
        assert get("/api/x", ola)[0] == 200
  '';
}
