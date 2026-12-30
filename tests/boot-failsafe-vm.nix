{ pkgs }:
# modules/boot-failsafe.nix: a generation that isn't healthy, stops in emergency mode or fails in
# the initrd, is retried and then left for a proven one; an outage never reboots a proven generation,
# nor any when there is no proven one to go to.
let
  common = { lib, pkgs, ... }: {
    imports = [ ../modules/boot-failsafe.nix ];
    # Stands in for modules/discord-notify.nix, which needs agenix.
    options.me.discordNotify = {
      enable = lib.mkOption { default = true; };
      package = lib.mkOption {
        default = pkgs.writeShellScriptBin "discord-notify" ''printf '%s\n' "$@" >> /var/notified'';
      };
    };
    config = {
      virtualisation.useBootLoader = true;
      virtualisation.useEFIBoot = true;
      boot.loader.systemd-boot.enable = true;
      boot.loader.efi.canTouchEfiVariables = true;
      boot.loader.timeout = 0;
      system.switch.enable = true;
      nix.enable = true;
      environment.etc."machine-id".text = "1234567890abcdef1234567890abcdef\n";
      services.openssh.enable = true;
      # The "internet".
      services.nginx = {
        enable = true;
        virtualHosts.localhost.locations."/".return = "204";
      };
      me.bootFailsafe = {
        enable = true;
        tries = 2;
        timeout = lib.mkDefault 120;
        grace = 15;
        urls = [ "http://localhost/" ];
      };
    };
  };
in
pkgs.testers.runNixOSTest {
  name = "boot-failsafe";
  nodes = {
    machine = { nodes, ... }: {
      imports = [ common ];
      system.extraDependencies = [
        nodes.untried.system.build.toplevel
        nodes.offline.system.build.toplevel
        nodes.emergency.system.build.toplevel
        nodes.initrd.system.build.toplevel
      ];
    };
    # Works, but never booted when the next one fails.
    untried = { pkgs, ... }: {
      imports = [ common ];
      environment.systemPackages = [ pkgs.hello ];
    };
    offline = { lib, ... }: {
      imports = [ common ];
      me.bootFailsafe.timeout = 15;
      services.nginx.enable = lib.mkForce false;
    };
    emergency = {
      imports = [ common ];
      me.bootFailsafe.timeout = 15;
      virtualisation.fileSystems."/broken" = {
        device = "/dev/disk/by-label/missing";
        fsType = "ext4";
        options = [ "x-systemd.device-timeout=2s" ];
      };
    };
    initrd = {
      imports = [ common ];
      virtualisation.fileSystems."/broken" = {
        device = "/dev/disk/by-label/missing";
        fsType = "ext4";
        neededForBoot = true;
        options = [ "x-systemd.device-timeout=2s" ];
      };
    };
  };
  testScript = { nodes, ... }: ''
    good = "${nodes.machine.system.build.toplevel}"
    machine.start(allow_reboot=True)

    def booted():
        return machine.succeed("readlink -f /run/booted-system").strip()

    machine.wait_for_unit("systemd-bless-boot.service")
    machine.succeed("test -e /run/boot-failsafe-healthy")
    assert booted() == good
    entries = machine.succeed("ls /boot/loader/entries")
    assert "+" not in entries, entries

    with subtest("a proven generation stays up without internet"):
        machine.reboot()
        machine.wait_for_unit("multi-user.target")
        machine.succeed("systemctl stop nginx")
        machine.fail("systemctl is-active boot-health.service boot-deadline.service")

    def forget_shell():
        """Drop what the shells of earlier boots left in the socket, so the next command reconnects."""
        assert machine.shell
        machine.shell.setblocking(False)
        try:
            while machine.shell.recv(65536):
                pass
        except BlockingIOError:
            pass
        machine.shell.setblocking(True)
        machine.connected = False

    def install(toplevel):
        machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {toplevel}")
        machine.succeed(f"{toplevel}/bin/switch-to-configuration boot")

    def falls_back(name, bad, reason, to):
        with subtest(f"{name}: falls back"):
            install(bad)
            machine.succeed("rm -f /var/notified; sync")
            machine.reboot()
            # It reboots by itself, twice; each time the test's shell goes away with it.
            for attempt in range(2):
                machine.wait_for_console_text(reason, timeout=180)
                machine.wait_for_console_text("Linux version", timeout=90)
            forget_shell()
            machine.wait_for_unit("multi-user.target")
            assert booted() == to
            machine.wait_until_succeeds("grep 'gave up on a new generation' /var/notified", timeout=60)
            entries = machine.succeed("ls /boot/loader/entries")
            assert "+0-2" in entries, entries

    offline = "${nodes.offline.system.build.toplevel}"
    untried = "${nodes.untried.system.build.toplevel}"
    install(untried)
    falls_back("offline", offline, "giving up on this boot", good)
    falls_back("emergency", "${nodes.emergency.system.build.toplevel}", "giving up on this boot", good)

    with subtest("a failure is reported once"):
        machine.succeed("rm /var/notified; systemctl restart boot-failsafe-notify; test ! -e /var/notified")

    # Nothing runs after a panic, so systemd-boot picks the newest one that isn't bad.
    falls_back("initrd", "${nodes.initrd.system.build.toplevel}", "Kernel panic", untried)

    with subtest("without a proven generation it stays up"):
        machine.succeed("rm /boot/loader/entries/nixos-*")
        install(offline)
        assert all("+2" in e for e in machine.succeed("ls /boot/loader/entries").split())
        machine.reboot()
        machine.wait_for_console_text("no proven generation to go back to; staying up", timeout=180)
        machine.wait_until_succeeds("test $(systemctl is-active boot-deadline) != active", timeout=60)
        assert booted() == offline
        machine.succeed("test $(cut -d . -f 1 /proc/uptime) -gt 30")

    with subtest("a held boot stays up, but isn't proven"):
        machine.reboot()
        machine.succeed("touch /run/boot-failsafe-hold")
        machine.wait_for_console_text("not rebooting, and not calling this boot good", timeout=60)
        machine.wait_until_succeeds("systemctl is-failed boot-health", timeout=30)
        machine.fail("systemctl is-active systemd-bless-boot")
        machine.succeed("ls /boot/loader/entries | grep +0-2")
  '';
}
