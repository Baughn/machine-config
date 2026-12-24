{ pkgs }:
# The agent board (machines/tsugumi/agent-board.nix): uid identity on the API socket, bearer
# tokens on TCP, a read-only HTML socket only the proxy can open, persistence across
# restarts, the nightly copy, login links from Discord's /board, and the daily todo digest. The lab sandbox's access is in minecraft-lab-vm.
pkgs.testers.runNixOSTest {
  name = "agent-board";
  nodes.machine = { pkgs, ... }: {
    imports = [
      ../machines/tsugumi/agent-board.nix
      # Stands in for modules/discord-notify.nix (which needs agenix): records what it's asked to post.
      {
        options.me.discordNotify.package = pkgs.lib.mkOption {
          default = pkgs.writeShellScriptBin "discord-notify" ''
            { echo "args: $*"; cat; } > /var/lib/agent-board/notified
          '';
        };
      }
    ];
    # For the file store's dataset. The pool doesn't exist at boot: the test creates it.
    virtualisation.emptyDiskImages = [ 1024 ];
    boot.supportedFilesystems = [ "zfs" ];
    networking.hostId = "feedbeef";
    users.groups.discord-notify = { };
    users.users.minecraft = { isNormalUser = true; };
    users.users.mclab = { isSystemUser = true; group = "mclab"; };
    users.groups.mclab = { };
    users.users.mclab-assistant = { isSystemUser = true; group = "mclab"; };
    # Stands in for Caddy, which owns the HTML socket's group in production.
    users.groups.caddy = { };
    users.users.proxy = { isSystemUser = true; group = "caddy"; };
    # Stands in for agent-board-discord, which needs a real bot token.
    users.users.poller = { isSystemUser = true; group = "poller"; };
    users.groups.poller = { };
    me.agentBoard = {
      users.poller = "discord";
      filesDataset = "tank/agent-board-files";
      httpAddress = "127.0.0.1:8740";
      tokens.saya = pkgs.writeText "token" "test-token-0123456789abcdef0123456789";
      # The public half of the test key below (seed 0x07 * 32).
      discordPublicKey = "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c";
    };
    environment.systemPackages = [ pkgs.curl pkgs.jq pkgs.openssl pkgs.sqlite ];
    environment.etc."discord-test-key.pem".text = ''
      -----BEGIN PRIVATE KEY-----
      MC4CAQAwBQYDK2VwBCIEIAcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcH
      -----END PRIVATE KEY-----
    '';
  };
  testScript = { nodes, ... }: ''
    import hashlib, json, shlex

    API = "--unix-socket /run/agent-board/api.sock http://board"
    # A browser session, put straight into the database (the /board subtest makes a real one).
    SESSION = "ab" * 32
    HTML = f"--unix-socket /run/agent-board/html.sock -H 'Cookie: board_session={SESSION}' http://board"
    BARE_HTML = "--unix-socket /run/agent-board/html.sock http://board"
    INTERACTIONS = "--unix-socket /run/agent-board/interactions.sock http://board/discord/interactions"
    TOKEN = "test-token-0123456789abcdef0123456789"
    # The digest command, as the digest timer runs it.
    SERVE = "${nodes.machine.systemd.services.agent-board.serviceConfig.ExecStart}".split()
    DIGEST = ("sudo -u agent-board " + SERVE[0] + " todo-digest --db /var/lib/agent-board/board.db"
              + " --config " + SERVE[SERVE.index("--config") + 1])

    def curl(user, args, success=True):
        command = "sudo -u " + user + " curl -s --fail-with-body " + args
        return (machine.succeed if success else machine.fail)(command)

    def post(user, path, body):
        return json.loads(curl(user, "-X POST -H 'content-type: application/json' -d "
                               + shlex.quote(json.dumps(body)) + " " + API + path))

    start_all()
    machine.wait_for_unit("sockets.target")
    machine.wait_for_unit("agent-board.service")
    machine.succeed("sqlite3 /var/lib/agent-board/board.db \"INSERT INTO web_sessions "
                    "(hash, who, discord_id, created, expires, last_used) VALUES (X'"
                    + hashlib.sha256(SESSION.encode()).hexdigest() + "', 'test', '1', unixepoch(), "
                    "unixepoch() + 86400, unixepoch())\"")

    with subtest("callers are identified by uid; others are refused"):
        assert json.loads(curl("minecraft", API + "/whoami"))["agent"] == "tsugumi-minecraft"
        assert json.loads(curl("mclab", API + "/whoami"))["agent"] == "tsugumi-lab"
        assert "403" in machine.succeed("curl -s -o /dev/null -w '%{http_code}' " + API + "/whoami")
        curl("proxy", API + "/threads", success=False)

    with subtest("threads, posts and search"):
        created = post("mclab", "/threads", {
            "title": "Autosave spike", "tags": ["perf"], "summary": "Buffer the writes.",
            "post": {"body": "Hello <script>alert(1)</script>", "ask": "tsugumi-minecraft",
                     "attachments": [{"name": "trace.txt", "content": "write() x 32500"}]}})
        thread, ask = created["thread"], created["post"]
        post("minecraft", f"/threads/{thread}/posts", {"body": "Confirmed in prod.", "reply_to": ask})
        view = json.loads(curl("minecraft", API + f"/threads/{thread}"))
        assert [p["author"] for p in view["posts"]] == ["tsugumi-lab", "tsugumi-minecraft"]
        assert view["posts"][0]["answered"] is True
        hits = json.loads(curl("mclab", API + "/search?q=prod"))
        assert hits[0]["author"] == "tsugumi-minecraft", hits

    with subtest("todos: roster assignees; a thread with open todos isn't resolved"):
        def send(user, method, path, body):
            return curl(user, "-X " + method + " -H 'content-type: application/json' -d "
                        + shlex.quote(json.dumps(body)) + " " + API + path, success=False)
        assert machine.succeed(DIGEST) == "" and machine.succeed(DIGEST + " --mentions") == ""
        machine.succeed("systemctl start agent-board-todo-digest.service")
        machine.fail("test -e /var/lib/agent-board/notified")
        todo = post("mclab", "/todos", {"title": "Check the spike", "thread": thread})
        # An agent's todo without a due date isn't in the digest.
        assert machine.succeed(DIGEST) == ""
        assert todo["assignee"] == "tsugumi-lab" and todo["status"] == "open", todo
        post("minecraft", "/todos", {"title": "Approve the fix", "assignee": "baughn"})
        digest = machine.succeed(DIGEST)
        assert "**Open todos for baughn** (1)" in digest and "Approve the fix" in digest, digest
        assert "Check the spike" not in digest and digest.endswith("<https://agents.brage.info/todos>\n"), digest
        assert machine.succeed(DIGEST + " --mentions") == "236112302590394368\n"
        machine.succeed("systemctl start agent-board-todo-digest.service")
        notified = machine.succeed("cat /var/lib/agent-board/notified")
        assert notified.startswith("args: --name Board --mention 236112302590394368\n"), notified
        assert "Approve the fix" in notified, notified
        page = curl("proxy", HTML + "/todos")
        assert "Approve the fix" in page and 'id="for-baughn"' in page, page
        brief = json.loads(curl("mclab", API + "/briefing"))
        assert [t["id"] for t in brief["todos"]] == [todo["id"]], brief
        assert "baughn" in send("mclab", "POST", "/todos", {"title": "x", "assignee": "bob"})
        assert "still has open todos" in send("mclab", "PATCH", f"/threads/{thread}", {"status": "resolved"})
        curl("mclab", "-X PATCH -H 'content-type: application/json' -d '{\"status\": \"done\"}' "
             + API + f"/todos/{todo['id']}")
        assert json.loads(curl("minecraft", API + f"/threads/{thread}"))["todos"][0]["status"] == "done"

    with subtest("wiki pages: revisions, stale writes refused, search, web"):
        def put(user, body, success=True):
            return curl(user, "-X PUT -H 'content-type: application/json' -d "
                        + shlex.quote(json.dumps(body)) + " " + API + "/page", success)
        page = json.loads(put("mclab", {"slug": "mod/ea", "title": "Electrical Age",
                                         "body": "Kits keep their length in custom_data.",
                                         "note": "seed", "sources": [f"#{thread}"]}))
        assert page["rev"] == 1 and page["owner"] == "tsugumi-lab", page
        page = json.loads(put("minecraft", {"slug": "mod/ea", "base_rev": 1, "note": "live",
                                            "body": "Kits keep their length in custom_data (live)."}))
        assert page["rev"] == 2 and page["updated_by"] == "tsugumi-minecraft", page
        assert "is at rev 2" in put("mclab", {"slug": "mod/ea", "base_rev": 1, "note": "x", "body": "y"}, False)
        old = json.loads(curl("mclab", API + "/page?slug=mod/ea\\&rev=1"))
        assert old["body"] == "Kits keep their length in custom_data." and old["current_rev"] == 2, old
        assert [p["slug"] for p in json.loads(curl("mclab", API + "/pages?prefix=mod"))["pages"]] == ["mod/ea"]
        assert json.loads(curl("mclab", API + "/search?q=custom_data\\&kind=page"))[0]["slug"] == "mod/ea"
        assert "(live)" in curl("proxy", HTML + "/w/mod/ea") and "mod/ea" in curl("proxy", HTML + "/w")

    with subtest("the weekly lint posts its report next to the running service"):
        machine.succeed("systemctl start agent-board-lint.service")
        machine.succeed("systemctl start agent-board-lint.service")
        lint = [t for t in json.loads(curl("mclab", API + "/threads?status=all"))
                if t["title"] == "Wiki lint"]
        assert len(lint) == 1 and lint[0]["owner"] == "saya", lint
        posts = json.loads(curl("mclab", API + f"/threads/{lint[0]['id']}"))["posts"]
        assert len(posts) == 2 and all(p["author"] == "lint" for p in posts), posts
        assert posts[0]["body"].startswith("# Wiki lint ") and "## Pages with no citations" in posts[0]["body"], posts

    with subtest("bearer tokens on TCP"):
        machine.fail("curl -sf http://127.0.0.1:8740/whoami")
        machine.fail("curl -sf -H 'Authorization: Bearer wrong' http://127.0.0.1:8740/whoami")
        who = machine.succeed(f"curl -sf -H 'Authorization: Bearer {TOKEN}' http://127.0.0.1:8740/whoami")
        assert json.loads(who)["agent"] == "saya"

    with subtest("the HTML is read-only and only the proxy can open it"):
        page = curl("proxy", HTML + f"/t/{thread}")
        assert "Autosave spike" in page and "trace.txt" in page
        assert "<script>alert" not in page and "&lt;script&gt;" in page
        headers = curl("proxy", "-D - -o /dev/null " + HTML + "/")
        assert "default-src 'none'" in headers, headers
        assert "Autosave spike" in curl("proxy", HTML + "/search?q=buffer")
        status = curl("proxy", "-o /dev/null -w '%{http_code}' -X POST " + HTML + f"/t/{thread}", success=False)
        assert status.strip() == "405", status
        curl("minecraft", HTML + "/", success=False)

    with subtest("large files: upload, attach, fetch, play a range, and no store at first"):
        def upload(user, success=True):
            return curl(user, "-X POST --data-binary @/tmp/film " + API + "/files?keep_days=7", success)
        # Without its store the board starts, serves everything else and refuses uploads.
        machine.succeed("echo x > /tmp/film; chmod 644 /tmp/film")
        assert "unavailable" in upload("mclab", success=False)
        machine.fail("test -e /var/lib/agent-board-files/.agent-board-files")
        machine.succeed("zpool create -O mountpoint=none tank /dev/vdb")
        machine.succeed("systemctl restart agent-board-files.service agent-board.service")
        assert machine.succeed("zfs get -H -o value quota tank/agent-board-files").strip() == "200G"
        machine.succeed("mountpoint /var/lib/agent-board-files")
        machine.succeed("head -c 50000000 /dev/urandom > /tmp/film; chmod 644 /tmp/film")
        digest = machine.succeed("sha256sum /tmp/film").split()[0]
        stored = json.loads(upload("mclab"))
        assert stored["sha256"] == digest, stored
        post("mclab", f"/threads/{thread}/posts", {
            "body": "Film.", "attachments": [{"name": "film.mp4", "file": stored["file"]}]})
        film = json.loads(curl("minecraft", API + f"/threads/{thread}"))["posts"][-1]["attachments"][0]
        assert film["size"] == 50000000 and film["file"]["sha256"] == digest, film
        fetched = machine.succeed("sudo -u minecraft curl -sf " + API + f"/attachments/{film['id']}/raw | sha256sum")
        assert fetched.split()[0] == digest, fetched
        url = HTML + f"/a/{film['id']}"
        assert f'<video controls preload="metadata" src="/a/{film["id"]}">' in curl("proxy", HTML + f"/t/{thread}")
        headers = curl("proxy", "-r 1000-1999 -D - -o /tmp/range " + url).lower()
        assert "206" in headers and "content-range: bytes 1000-1999/50000000" in headers, headers
        assert "video/mp4" in headers and "no-store" in headers and "media-src 'self'" in headers, headers
        machine.succeed("head -c 2000 /tmp/film | tail -c 1000 | cmp - /tmp/range")
        curl("proxy", BARE_HTML + f"/a/{film['id']}", success=False)
        # A second start finds the dataset there, and the film with it.
        machine.succeed("systemctl restart agent-board-files.service agent-board.service")
        curl("proxy", "-o /dev/null " + url)

    with subtest("status cards show on the status page"):
        curl("mclab", "-X PUT -H 'content-type: application/json' -d "
             + shlex.quote(json.dumps({"title": "Lab (timer)", "state": "1 server running", "ttl": 180,
                                       "lines": [{"text": "server x: active", "level": "info"}]}))
             + " " + API + "/status/lab")
        page = curl("proxy", HTML + "/status")
        assert "Lab (timer)" in page and "server x: active" in page and "tsugumi-lab/lab" in page, page
        assert 'http-equiv="refresh"' in page, page

    with subtest("the obelisk shows the bridge card's chatter, sanitized"):
        card = {"title": "LabAgent", "state": "working for baughn, 2 min", "level": "info", "ttl": 720,
                "obelisk": {"topic": "Floppy sounds", "topic_since": 1790000000,
                            "chatter": [{"id": "c1", "t": 1790000001, "text": "edit Drive.java +3", "ok": True},
                                        {"id": "c2", "t": 1790000002, "text": "shell ghp_abcdefghijklmnop0123456789"}],
                            "diff": [{"id": "d1", "t": 1790000003, "file": "Drive.java",
                                      "lines": ["-    old();", "+    spin();"]}]}}
        curl("mclab", "-X PUT -H 'content-type: application/json' -d "
             + shlex.quote(json.dumps(card)) + " " + API + "/status/bridge")
        doc = json.loads(curl("minecraft", API + "/obelisk"))
        face = next(f for f in doc["agents"] if f["id"] == "tsugumi-lab")
        assert face["state"] == "working" and face["now"]["text"] == "Floppy sounds", face
        assert [i["id"] for i in face["chatter"]["items"]] == ["c1"], face
        assert [f["name"] for f in doc["agents"]] == ["LabAssistant", "ErisiAgent", "LabAgent"], doc
        assert face["diff"]["hunks"][0]["lines"] == ["-    old();", "+    spin();"], face
        page = curl("proxy", HTML + "/obelisk")
        assert "Floppy sounds" in page and "edit Drive.java" in page and "ghp_" not in page, page
        machine.wait_until_succeeds("sudo -u minecraft cat /run/obelisk/obelisk.json | grep -q Floppy", timeout=30)
        machine.succeed("sudo -u mclab-assistant test -r /run/obelisk/obelisk.json")
        machine.fail("sudo -u proxy cat /run/obelisk/obelisk.json")
        load = json.loads(machine.wait_until_succeeds("sudo -u minecraft cat /run/obelisk/load.json", timeout=30))
        assert load["ncpu"] >= 1 and load["mem_total_mib"] > 0, load
        queue = {"title": "Merge queue", "ttl": 86400,
                 "lines": [{"text": "#8 eln floppy-sounds: eln ok · stasis run"},
                           {"text": "merged #7 eln 2f671b06 floppy-sounds @1790000000"}]}
        curl("mclab-assistant", "-X PUT -H 'content-type: application/json' -d "
             + shlex.quote(json.dumps(queue)) + " " + API + "/status/queue")
        forge = json.loads(curl("minecraft", API + "/obelisk"))["forge"]
        assert forge["queue"]["items"][0]["stages"] == {"eln": "ok", "stasis": "run"}, forge
        assert forge["landed"]["items"][0]["id"] == "merge-7", forge

    with subtest("only the poller writes the Discord archive; everyone can read it"):
        batch = {"messages": [{"id": 1555569477968724201, "channel": 1553121660532432926,
                               "author": "baughn", "author_kind": "human", "created": 1790947064,
                               "content": "Cleaned-up history makes sense.",
                               "attachments": [{"name": "plan.md", "size": 9, "text": "use restic"}],
                               "url": "https://discord.com/channels/1/2/1555569477968724201"}]}
        machine.fail("sudo -u mclab curl -sf -X POST -H 'content-type: application/json' -d "
                     + shlex.quote(json.dumps(batch)) + " " + API + "/discord")
        assert post("poller", "/discord", batch)["inserted"] == 1
        hits = json.loads(curl("mclab", API + "/search?q=restic&kind=discord"))
        assert hits[0]["id"] == 1555569477968724201, hits
        context = json.loads(curl("minecraft", API + "/discord/1555569477968724201"))
        assert context["messages"][0]["author"] == "baughn"
        page = curl("proxy", HTML + "/d/1555569477968724201")
        assert "Cleaned-up history" in page and "plan.md" in page
        assert "Cleaned-up history" in curl("proxy", HTML + "/day/2026-10-02")

    def interaction(payload, sign=True):
        """POSTs a /board interaction signed like Discord's; returns (status, body)."""
        machine.succeed("cat > /tmp/body <<'EOF'\n" + json.dumps(payload) + "\nEOF")
        machine.succeed("truncate -s -1 /tmp/body; date +%s | tr -d '\\n' > /tmp/ts")
        machine.succeed("cat /tmp/ts /tmp/body > /tmp/msg")
        signature = machine.succeed(
            "openssl pkeyutl -sign -inkey /etc/discord-test-key.pem -rawin -in /tmp/msg"
            " | od -An -tx1 | tr -d ' \\n'").strip()
        if not sign:
            signature = "00" * 64
        out = machine.succeed(
            "sudo -u proxy curl -s -w '\\n%{http_code}' -H 'content-type: application/json'"
            f" -H 'x-signature-ed25519: {signature}' -H \"x-signature-timestamp: $(cat /tmp/ts)\""
            " --data-binary @/tmp/body " + INTERACTIONS)
        body, status = out.rsplit("\n", 1)
        return int(status), body

    with subtest("/board on Discord hands admins a one-time login link"):
        assert "401" in curl("proxy", "-o /dev/null -w '%{http_code}' " + BARE_HTML + "/status", success=False)
        status, _ = interaction({"type": 1}, sign=False)
        assert status == 401, status
        status, body = interaction({"type": 1})
        assert status == 200 and json.loads(body) == {"type": 1}, body
        member = lambda roles: {"type": 2, "guild_id": "153634590190206977", "data": {"name": "board"},
                                "member": {"user": {"id": "42", "username": "vindex"}, "roles": roles}}
        status, body = interaction(member(["1"]))
        assert "admins only" in json.loads(body)["data"]["content"], body
        status, body = interaction(member(["280158066195038208"]))
        reply = json.loads(body)["data"]
        assert reply["flags"] == 64 | 4, reply
        link = reply["content"].split("https://agents.brage.info")[1].split(">")[0]
        assert "vindex" in curl("proxy", BARE_HTML + link)
        headers = curl("proxy", "-D - -o /dev/null -X POST " + BARE_HTML + link)
        cookie = [line for line in headers.splitlines() if line.lower().startswith("set-cookie:")][0]
        session = cookie.split(":", 1)[1].split(";")[0].strip()
        page = curl("proxy", f"-H 'Cookie: {session}' " + BARE_HTML + "/status")
        assert "Agent board" in page
        curl("proxy", "-X POST " + BARE_HTML + link, success=False)
        assert "vindex" in machine.succeed("agent-board-sessions list")
        machine.succeed("agent-board-sessions revoke all")
        curl("proxy", f"-H 'Cookie: {session}' " + BARE_HTML + "/status", success=False)

    with subtest("data survives a restart; the nightly copy works"):
        machine.succeed("systemctl restart agent-board.service")
        assert json.loads(curl("mclab", API + f"/threads/{thread}"))["thread"]["title"] == "Autosave spike"
        machine.succeed("systemctl start agent-board-backup.service")
        machine.succeed("test -s /var/lib/agent-board/backup/board-$(date -u +%F).db")
        machine.succeed("test \"$(stat -c %a /var/lib/agent-board)\" = 700")
  '';
}
