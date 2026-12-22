{ pkgs }:
# modules/cpu-registry.nix with game-watcher: the static confinement, and batch units
# widening and narrowing with connections and keyboard use, without any restart.
pkgs.testers.runNixOSTest {
  name = "cpu-registry";
  nodes.machine = { pkgs, ... }: {
    imports = [ ../modules/cpu-registry.nix ../modules/game-watcher.nix ];
    virtualisation.cores = 4;
    me.cpu = {
      cacheCpus = "0-1";
      otherCpus = "2-3";
      interactive = [ "game.service" ];
      batch."work.slice".quota = { busy = "150%"; idle = "350%"; };
      batch."agent.service" = { };
      idleAfter = 5;
      presence = { tcpPorts = [ 25565 ]; tcpMinSeconds = 3; input = true; };
    };
    systemd.services = {
      game = { wantedBy = [ "multi-user.target" ]; serviceConfig.ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:25565,fork,reuseaddr EXEC:${pkgs.coreutils}/bin/cat"; };
      agent = { wantedBy = [ "multi-user.target" ]; serviceConfig.ExecStart = "${pkgs.coreutils}/bin/sleep infinity"; };
      job = { wantedBy = [ "multi-user.target" ]; serviceConfig = { Slice = "work.slice"; ExecStart = "${pkgs.coreutils}/bin/sleep infinity"; }; };
    };
    environment.systemPackages = [ pkgs.socat ];
  };
  testScript = ''
    def cpus(unit):
        pid = machine.succeed(f"systemctl show -P MainPID {unit}").strip()
        return machine.succeed(f"grep Cpus_allowed_list /proc/{pid}/status").split()[1]

    def wait_cpus(want, timeout=20):
        for unit in ("job", "agent"):
            machine.wait_until_succeeds(
                f"grep -qP 'Cpus_allowed_list:\\t{want}$' /proc/$(systemctl show -P MainPID {unit})/status", timeout=timeout)
        assert cpus("game") == "0-1", cpus("game")

    machine.wait_for_unit("multi-user.target")
    pids = [machine.succeed(f"systemctl show -P MainPID {u}") for u in ("game", "job", "agent")]

    with subtest("nobody there: batch units get every core and the higher quota"):
        wait_cpus("0-3")
        assert "3.5" in machine.succeed("systemctl show -P CPUQuotaPerSecUSec work.slice")

    with subtest("a ping is nobody, a lasting connection is"):
        machine.succeed("echo hi | socat -t0.2 - TCP:127.0.0.1:25565")
        machine.sleep(4)
        assert cpus("job") == "0-3"
        machine.succeed("systemd-run --unit=player socat TCP:127.0.0.1:25565 EXEC:'${pkgs.coreutils}/bin/sleep infinity'")
        wait_cpus("2-3")
        assert "1.5" in machine.succeed("systemctl show -P CPUQuotaPerSecUSec work.slice")
        machine.sleep(7)
        assert cpus("job") == "2-3"
        machine.succeed("systemctl stop player")
        wait_cpus("0-3")

    with subtest("so is typing"):
        machine.send_key("a")
        wait_cpus("2-3", timeout=4)
        wait_cpus("0-3")

    with subtest("without the daemon the batch units are confined"):
        machine.succeed("systemctl stop game-watcher")
        wait_cpus("2-3", timeout=2)

    assert pids == [machine.succeed(f"systemctl show -P MainPID {u}") for u in ("game", "job", "agent")]
  '';
}
