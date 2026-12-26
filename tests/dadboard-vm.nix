{ pkgs, dadboard }:
# dadboard.service prepares its folder as root, but the folder belongs to `dadboard`: links left
# there must not let root change anything elsewhere. And Fixer (its bridge idles, `fake`) moves
# from that user to its own, keeps its files, and can't reach dadboard's.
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
      users.users = lib.genAttrs [ "caddy" "silverbullet" "minecraft" ] (_: { isNormalUser = true; });
      me.agentChannel.claudeTokenFile = "/var/lib/test/env";
      me.agentChannel.instances.dadboard.fake = true;
      systemd.services.agent-bridge-dadboard.wantedBy = lib.mkForce [ ]; # after its old files exist
      age.secrets = lib.genAttrs [
        "agent-dadboard-discord" "dadboard-altibox-adbkey" "dadboard-altibox-adbkey.pub" "dadboard-bundle-signing-key.pem"
      ] (_: { }) // {
        "dadboard.env".path = "/var/lib/test/env";
        "dadboard-cloudflared.env".path = "/var/lib/test/env";
      };
      systemd.tmpfiles.rules = [
        "d /var/lib/test 0700 root root -"
        "f /var/lib/test/env 0400 root root - DADBOARD_TABLET_TOKEN=x"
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

    # Fixer as it was: its files under dadboard's home, its bridge's state owned by dadboard.
    as_dadboard("cd /var/lib/dadboard; mkdir -p agent/notes agent/dadboard/.git .gemini/antigravity-cli")
    as_dadboard("cd /var/lib/dadboard; echo mine > agent/notes/handoff.md; echo token > .gemini/antigravity-cli/login")
    as_dadboard("ln -s /var/lib/test/env /var/lib/dadboard/agent/notes/link")
    machine.succeed("echo {} > /var/lib/agent-bridge/dadboard/old.json")
    machine.succeed("chown -R dadboard:dadboard /var/lib/agent-bridge/dadboard/old.json")
    machine.succeed("ln -s /var/lib/victim /var/lib/agent-bridge/dadboard/link")
    machine.succeed("systemctl start agent-bridge-dadboard.service dadboard.service")
    machine.wait_for_open_port(8787)

    def fixer(command):
        return f"su -s /bin/sh fixer -c '{command}'"

    machine.succeed("test $(ps -o user= -p $(systemctl show -P MainPID agent-bridge-dadboard)) = fixer")
    machine.succeed(fixer("grep mine /var/lib/fixer/agent/notes/handoff.md"))
    machine.succeed(fixer("grep token /var/lib/fixer/.gemini/antigravity-cli/login"))
    machine.succeed(fixer("test -w /var/lib/agent-bridge/dadboard/old.json"))
    machine.succeed("test $(stat -c %U /var/lib/victim) = root")
    machine.fail("ls /var/lib/fixer/dadboard.sqlite /var/lib/fixer/adb-home")
    machine.succeed("rm /var/lib/agent-bridge/dadboard/link")

    # Only the API is Fixer's.
    machine.succeed(fixer("curl --fail -s http://127.0.0.1:8787/healthz"))
    machine.fail(fixer("curl --max-time 2 -s telnet://127.0.0.1:15555 < /dev/null"))
    machine.fail(fixer("ls /var/lib/dadboard"))
    pid = machine.succeed("systemctl show -P MainPID dadboard").strip()
    machine.fail(fixer(f"cat /proc/{pid}/environ"))
    machine.fail(fixer(f"kill {pid}"))

    # The server's note about new mail reaches Fixer's bridge.
    note = '{"source": "new-emails", "note": "x"}'
    machine.succeed(f"echo '{note}' > /tmp/note; chmod 644 /tmp/note")
    as_dadboard("cp /tmp/note /var/lib/agent-triggers/dadboard/a.json")
    machine.succeed(fixer("grep new-emails /var/lib/agent-triggers/dadboard/a.json && rm -f /var/lib/agent-triggers/dadboard/a.json"))

    # A second start leaves Fixer's files alone.
    machine.succeed(fixer("echo newer > /var/lib/fixer/agent/notes/handoff.md"))
    machine.succeed("systemctl restart agent-bridge-dadboard.service")
    machine.succeed(fixer("grep newer /var/lib/fixer/agent/notes/handoff.md"))
  '';
}
