{ pkgs, dadboard }:
# dadboard-ship works as root on what Fixer hands it. With the real unit's restrictions:
# Fixer's web tests get nothing, and links in Fixer's folder lead nowhere.
let
  # What a hostile commit might try. Every test passes only if the attempt fails.
  hostile = pkgs.writeText "board.test.mjs" ''
    import assert from "node:assert";
    import { execFileSync } from "node:child_process";
    import fs from "node:fs";
    import net from "node:net";
    import test from "node:test";

    test("is a throwaway user", () => {
      assert.ok(process.getuid() >= 61184 && process.getuid() <= 65519, String(process.getuid()));
      assert.equal(process.env.CREDENTIALS_DIRECTORY, undefined);
      assert.match(execFileSync(process.execPath, ["-p", "1+1"]).toString(), /2/);
    });
    test("can't read secrets or the board", () => {
      assert.throws(() => fs.readFileSync("/var/lib/victim"));
      assert.throws(() => fs.readdirSync("/var/lib/dadboard"));
      assert.throws(() => fs.readdirSync("/var/lib/fixer"));
    });
    test("can't change the checkout", () => {
      assert.throws(() => fs.writeFileSync(new URL("../app/index.html", import.meta.url), "x"));
    });
    test("can't reach local services", async () => {
      await assert.rejects(new Promise((resolve, reject) =>
        net.connect(8787, "127.0.0.1").on("connect", resolve).on("error", reject)));
      await assert.rejects(new Promise((resolve, reject) =>
        net.connect("/run/dbus/system_bus_socket").on("connect", resolve).on("error", reject)));
    });
  '';
  driver = pkgs.writeText "driver.py" ''
    import errno, importlib.machinery, importlib.util, os, shutil, sys
    from pathlib import Path

    loader = importlib.machinery.SourceFileLoader("ship", sys.argv[1])
    ship = importlib.util.module_from_spec(importlib.util.spec_from_loader("ship", loader))
    loader.exec_module(ship)
    os.umask(0o022)

    def refused(call, *args):
        try:
            call(*args)
        except ship.Refused as error:
            return str(error)
        raise AssertionError(f"{call.__name__} was not refused")

    repo = ship.STATE / "dadboard"
    (repo / "web/test").mkdir(parents=True)
    (repo / "web/app").mkdir()
    (repo / "web/app/index.html").write_text("hello")
    test = repo / "web/test/board.test.mjs"
    shutil.copyfile("${hostile}", test)
    ship.run_web_tests(repo)
    test.write_text('throw new Error("marker-" + (6 * 7));')
    assert "marker-42" in refused(ship.run_web_tests, repo)

    # The outbox: only a plain file is taken.
    assert "no readable" in refused(ship.copy_bundle)
    ship.BUNDLE.symlink_to("/var/lib/victim")
    refused(ship.copy_bundle)
    ship.BUNDLE.unlink()
    os.mkfifo(ship.BUNDLE)
    refused(ship.copy_bundle)
    ship.BUNDLE.unlink()
    ship.BUNDLE.write_text("bundle")
    assert ship.copy_bundle().read_text() == "bundle"

    # Links beside the database: not followed, and not writable even if they were.
    (ship.DB_PATH.parent / "dadboard.sqlite-evil").symlink_to("/var/lib/victim")
    ship.BUNDLE_KEY = Path("/var/lib/test-key.pem")
    ship.request = None
    try:
        ship.sync_and_push_ota(repo, sys.stdout)
    except ship.urllib.error.URLError:
        pass  # the fake backend doesn't take the tablet command
    assert ship.DB_PATH.owner() == "dadboard"
    assert Path("/var/lib/victim").owner() == "root"
    try:
        os.chown("/var/lib/victim", 1000, 1000)
    except OSError as error:
        assert error.errno == errno.EROFS, error
    else:
        raise AssertionError("the unit can write outside its folders")
    print("all held")
  '';
in
pkgs.testers.runNixOSTest {
  name = "dadboard-ship";
  nodes.machine = { config, lib, ... }: {
    imports = [ ../machines/tsugumi/dadboard-ship.nix ];
    options.age.secrets = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule {
        freeformType = lib.types.attrsOf lib.types.anything;
        options.path = lib.mkOption { type = lib.types.str; default = "/dev/null"; };
      });
    };
    config = {
      _module.args = { inherit dadboard; };
      age.secrets."dadboard-bundle-signing-key.pem" = { };
      age.secrets."agent-dadboard-discord" = { };
      users.users.dadboard = { isSystemUser = true; group = "dadboard"; };
      users.groups.dadboard = { };
      systemd.tmpfiles.rules = [
        "d /var/lib/dadboard 0755 dadboard dadboard -"
        "d /var/lib/fixer/outbox 0755 root root -"
        "f /var/lib/victim 0600 root root - secret"
      ];
      systemd.services.backend = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig.ExecStart = "${pkgs.python3}/bin/python3 -m http.server 8787 --bind 127.0.0.1 --directory /run";
      };
      systemd.services.key = {
        serviceConfig.Type = "oneshot";
        script = "${pkgs.callPackage "${dadboard}/server" { }}/bin/dadboard-server gen-key /var/lib/test-key.pem";
      };
      systemd.services.ship-test =
        let unit = config.systemd.services."dadboard-ship@"; in {
          inherit (unit) path;
          serviceConfig = removeAttrs unit.serviceConfig [ "LoadCredential" "SuccessExitStatus" ] // {
            ReadWritePaths = unit.serviceConfig.ReadWritePaths ++ [ "/var/lib/fixer/outbox" ]; # to plant bundles
            ExecStart = "${pkgs.python3}/bin/python3 -I ${driver} ${lib.removeSuffix " %i" unit.serviceConfig.ExecStart}";
          };
        };
    };
  };
  testScript = ''
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_open_port(8787)
    machine.succeed("systemctl start key.service")
    status, _ = machine.execute("systemctl start ship-test.service")
    journal = machine.succeed("journalctl -u ship-test.service -o cat --no-pager")
    assert status == 0 and "all held" in journal, journal
  '';
}
