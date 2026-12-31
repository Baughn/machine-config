{ pkgs, dadboard }:
# dadboard.service prepares its folder as root, but the folder belongs to `dadboard`: links left
# there must not let root change anything elsewhere. And Fixer (its bridge idles, `fake`) has a
# user of its own and can't reach dadboard's files.
pkgs.testers.runNixOSTest {
  name = "dadboard";
  nodes.machine = { lib, ... }: {
    imports = [
      ../machines/tsugumi/dadboard.nix
      ../machines/tsugumi/agent-dadboard.nix
      ../machines/tsugumi/local-web-access.nix
      ../modules/agent-channel.nix
    ];
    options.age.secrets = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule {
        freeformType = lib.types.attrsOf lib.types.anything;
        options.path = lib.mkOption { type = lib.types.str; default = "/var/lib/test/key.pem"; };
      });
    };
    config = {
      _module.args = { inherit dadboard; };
      networking.firewall.enable = true;
      environment.systemPackages = [ pkgs.git pkgs.sqlite ];
      users.users = lib.genAttrs [ "caddy" "silverbullet" "minecraft" ] (_: { isNormalUser = true; });
      me.agentChannel.claudeTokenFile = "/var/lib/test/env";
      me.agentChannel.instances.dadboard.fake = true;
      systemd.services.agent-bridge-dadboard.wantedBy = lib.mkForce [ ]; # after its clone exists
      age.secrets = lib.genAttrs [
        "agent-dadboard-discord" "dadboard-altibox-adbkey" "dadboard-altibox-adbkey.pub" "dadboard-bundle-signing-key.pem"
      ] (_: { }) // {
        "dadboard.env".path = "/var/lib/test/env";
        "dadboard-sms.env".path = "/var/lib/test/sms-env";
        "dadboard-cloudflared.env".path = "/var/lib/test/env";
      };
      systemd.tmpfiles.rules = [
        "d /var/lib/test 0700 root root -"
        "f /var/lib/test/env 0400 root root - DADBOARD_TABLET_TOKEN=x"
        "f /var/lib/test/sms-env 0400 root root - DADBOARD_SMS_TOKEN=smstoken"
        "f /var/lib/victim 0600 root root - secret"
        "d /var/lib/victimdir 0755 root root -"
      ];
      systemd.services.dadboard.wantedBy = lib.mkForce [ ]; # after the key exists
      systemd.services.dadboard-cloudflared.wantedBy = lib.mkForce [ ];
    };
  };
  testScript = ''
    def as_dadboard(command):
        machine.succeed(f"su -s /bin/sh dadboard -c '{command}'")

    machine.wait_for_unit("multi-user.target")
    machine.succeed("dadboard-server gen-key /var/lib/test/key.pem")
    machine.succeed("systemctl start dadboard.service")
    machine.wait_for_open_port(8787)
    machine.succeed("curl --fail -s http://127.0.0.1:8787/healthz")
    machine.wait_for_open_port(15555)
    machine.succeed("test $(stat -c %U /var/lib/dadboard/dadboard.sqlite) = dadboard")
    machine.succeed("test $(stat -c %a:%U /var/lib/dadboard/adb-home/.android/adbkey) = 600:dadboard")

    # An SMS needs its own token, and wakes Fixer without its text in the note
    # (before its bridge runs, which would take the note).
    def sms(token):
        return f"""curl --fail -s -H 'Authorization: Bearer {token}' --json '{{"sender":"Posten","text":"Pakken er klar"}}' http://127.0.0.1:8787/api/ingest/sms"""

    machine.fail(sms("x"))
    assert '"queued"' in machine.succeed(sms("smstoken"))
    machine.succeed("grep new-sms /var/lib/agent-triggers/dadboard/*.json")
    machine.fail("grep Pakken /var/lib/agent-triggers/dadboard/*.json")
    machine.succeed("rm /var/lib/agent-triggers/dadboard/*.json")

    # A link beside the database: the service starts, and the file stays root's.
    as_dadboard("ln -s /var/lib/victim /var/lib/dadboard/dadboard.sqlite-evil")
    machine.succeed("systemctl restart dadboard.service")
    machine.wait_for_open_port(8787)
    machine.succeed("test $(stat -c %U /var/lib/victim) = root")

    # A linked folder: the start fails instead of handing the folder over.
    machine.succeed("systemctl stop dadboard.service")
    as_dadboard("rm -r /var/lib/dadboard/adb-home; ln -s /var/lib/victimdir /var/lib/dadboard/adb-home")
    machine.fail("systemctl start dadboard.service")
    machine.succeed("test $(stat -c %U /var/lib/victimdir) = root")
    machine.succeed("rm /var/lib/dadboard/adb-home")

    def fixer(command):
        return f"su -s /bin/sh fixer -c '{command}'"

    # Without a clone the bridge would fetch one from GitHub.
    machine.succeed(fixer("cd /var/lib/fixer/agent && git init -q -b dadboard/topic dadboard"))
    machine.succeed("systemctl start agent-bridge-dadboard.service dadboard.service")
    machine.wait_for_open_port(8787)
    machine.succeed("test $(ps -o user= -p $(systemctl show -P MainPID agent-bridge-dadboard)) = fixer")

    # What the ship tool runs, with the bridge's own PATH.
    machine.succeed(fixer("cd /var/lib/fixer/agent/dadboard && git -c user.name=x -c user.email=x commit -q --allow-empty -m x"))
    path = machine.succeed("systemctl show -P Environment agent-bridge-dadboard | tr \" \" \"\\n\" | grep ^PATH=").strip()
    machine.succeed(fixer(f"env {path} agent-publish"))
    machine.succeed("test -s /var/lib/fixer/outbox/dadboard.bundle")

    # dadboard-ship sent a newer web app than this config has: a restart keeps it.
    def latest():
        return machine.succeed("sqlite3 /var/lib/dadboard/dadboard.sqlite 'select max(manifest_seq) from bundles'").strip()

    before = latest()
    machine.succeed("mkdir /tmp/app && echo new > /tmp/app/index.html")
    machine.succeed("dadboard-server sync-bundle /tmp/app /var/lib/test/key.pem /var/lib/dadboard/dadboard.sqlite 1")
    shipped = latest()
    assert int(shipped) == int(before) + 1, (before, shipped)
    machine.succeed("systemctl restart dadboard.service")
    machine.wait_for_open_port(8787)
    assert latest() == shipped

    # Only the API is Fixer's.
    machine.succeed(fixer("curl --fail -s http://127.0.0.1:8787/healthz"))
    machine.fail(fixer("curl --max-time 2 -s telnet://127.0.0.1:15555 < /dev/null"))
    machine.fail(fixer("ls /var/lib/dadboard"))
    pid = machine.succeed("systemctl show -P MainPID dadboard").strip()
    machine.fail(fixer(f"cat /proc/{pid}/environ"))
    machine.fail(fixer(f"kill {pid}"))

    # The server's note about new mail reaches Fixer's bridge, which can delete it from inside its sandbox.
    note = '{"source": "new-emails", "note": "x"}'
    machine.succeed(f"echo '{note}' > /tmp/note; chmod 644 /tmp/note")
    as_dadboard("cp /tmp/note /var/lib/agent-triggers/dadboard/a.json")
    bridge = machine.succeed("systemctl show -P MainPID agent-bridge-dadboard").strip()
    inside = f"nsenter -t {bridge} -m setpriv --reuid fixer --regid fixer --clear-groups "
    machine.fail(inside + "touch /var/lib/agent-triggers/x")
    machine.succeed(inside + "grep new-emails /var/lib/agent-triggers/dadboard/a.json")
    machine.succeed(inside + "rm -f /var/lib/agent-triggers/dadboard/a.json")
  '';
}
