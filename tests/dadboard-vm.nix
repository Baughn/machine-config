{ pkgs, dadboard }:
# dadboard.service prepares its folder as root, but the folder belongs to the user Fixer runs
# as: links left there must not let root change anything elsewhere.
pkgs.testers.runNixOSTest {
  name = "dadboard";
  nodes.machine = { lib, ... }: {
    imports = [ ../machines/tsugumi/dadboard.nix ];
    options.age.secrets = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule {
        options.path = lib.mkOption { type = lib.types.str; default = "/var/lib/test/key.pem"; };
      });
    };
    config = {
      _module.args = { inherit dadboard; };
      age.secrets = lib.genAttrs [
        "dadboard-altibox-adbkey" "dadboard-altibox-adbkey.pub" "dadboard-bundle-signing-key.pem"
      ] (_: { }) // {
        "dadboard.env".path = "/var/lib/test/env";
        "dadboard-cloudflared.env".path = "/var/lib/test/env";
      };
      systemd.tmpfiles.rules = [
        "d /var/lib/test 0700 root root -"
        "f /var/lib/test/env 0400 root root - DADBOARD_TABLET_TOKEN=x"
        "f /var/lib/victim 0600 root root - secret"
        "d /var/lib/victimdir 0755 root root -"
        "d /var/lib/agent-bridge/dadboard/triggers 0700 dadboard dadboard -"
      ];
      systemd.services.dadboard.wantedBy = lib.mkForce [ ]; # after the key exists
      systemd.services.dadboard-cloudflared.wantedBy = lib.mkForce [ ];
    };
  };
  testScript = ''
    def as_fixer(command):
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
    as_fixer("ln -s /var/lib/victim /var/lib/dadboard/dadboard.sqlite-evil")
    machine.succeed("systemctl restart dadboard.service")
    machine.wait_for_open_port(8787)
    machine.succeed("test $(stat -c %U /var/lib/victim) = root")

    # A linked folder: the start fails instead of handing the folder over.
    machine.succeed("systemctl stop dadboard.service")
    as_fixer("rm -r /var/lib/dadboard/adb-home; ln -s /var/lib/victimdir /var/lib/dadboard/adb-home")
    machine.fail("systemctl start dadboard.service")
    machine.succeed("test $(stat -c %U /var/lib/victimdir) = root")
  '';
}
