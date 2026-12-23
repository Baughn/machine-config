{ pkgs }:
# The merge queue's own user (machines/tsugumi/lab-merge.nix), with stub builds: a lab's branch lands
# and is handed over through the socket and the unit; neither lab can write the queue's state or
# handovers; a hook in the labs' repos doesn't run as the queue; the runner's network is fenced.
# What the queue does with branches is tested in lab_merge_commit_test.py. Not covered: real builds,
# the Lean check, GitHub.
let
  listener = port: "${pkgs.python3}/bin/python3 -m http.server ${toString port} --bind 0.0.0.0";
  # Stands in for the three repos' Gradle builds. EA's also tries the network from inside the gate.
  gradlew = pkgs.writeScript "gradlew" ''
    #!/bin/sh
    mkdir -p build/libs
    cp content.txt build/libs/eln-26.3-0.1.0-port.jar
    id -un > /var/lib/lab-merge/gate-user
    for url in 198.51.100.1:8000 127.0.0.1:35565 198.51.100.2:35565 192.168.1.1:8000; do
      if curl -sf --max-time 5 -o /dev/null http://$url/; then echo "$url yes"; else echo "$url no"; fi
    done > /var/lib/lab-merge/gate-network
  '';
in
pkgs.testers.runNixOSTest {
  name = "lab-merge";
  nodes = {
    internet = { lib, ... }: {
      virtualisation.vlans = [ 1 2 ];
      networking.interfaces.eth2.ipv4.addresses = lib.mkForce [{ address = "198.51.100.1"; prefixLength = 24; }];
      networking.firewall.enable = false;
      systemd.services.web = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig.ExecStart = listener 8000;
        serviceConfig.WorkingDirectory = "/etc";
      };
    };
    machine = { lib, pkgs, ... }: {
      imports = [ ../machines/tsugumi/minecraft-storage.nix ../modules/minecraft-lab.nix
                  ../machines/tsugumi/agent-board.nix ../machines/tsugumi/lab-merge.nix
                  # Stands in for modules/discord-notify.nix, which needs agenix.
                  { options.me.discordNotify.package = lib.mkOption {
                      default = pkgs.writeShellScriptBin "discord-notify" "cat > /dev/null"; }; } ];
      users.groups.discord-notify = { };
      users.groups.caddy = { };
      users.groups.lab-agents.members = [ "mclab" "mclab-assistant" ];
      users.users.minecraft.isNormalUser = true;
      users.users.stranger.isNormalUser = true;
      me.minecraft.labs.main.agent = "tsugumi-lab";
      me.minecraft.labs.assistant = { agent = "tsugumi-lab-assistant"; loginPort = 25667; };
      virtualisation.vlans = [ 1 2 ];
      virtualisation.memorySize = 2048;
      networking.interfaces.eth2.ipv4.addresses = lib.mkForce [{ address = "198.51.100.2"; prefixLength = 24; }];
      networking.defaultGateway = { address = "198.51.100.1"; interface = "eth2"; };
      networking.firewall.allowedTCPPorts = [ 35565 ];
      # minecraft-lab.nix refers to both; nothing here uses them.
      boot.supportedFilesystems = [ "zfs" ];
      networking.hostId = "feedbeef";
      services.zrepl = {
        enable = true;
        settings.jobs = [
          { name = "backup-sink"; type = "sink"; root_fs = "stash/zrepl";
            serve = { type = "local"; listener_name = "backup-sink"; }; }
          { name = "rpool"; type = "push"; filesystems."rpool/minecraft<" = true;
            connect = { type = "local"; listener_name = "backup-sink"; client_identity = "rpool"; };
            snapshotting.type = "manual";
            pruning = { keep_sender = [{ type = "last_n"; count = 1; }]; keep_receiver = [{ type = "last_n"; count = 1; }]; }; }
        ];
      };
      systemd.services.zrepl.wantedBy = lib.mkForce [ ];
      systemd.services.fake-rcon = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig.ExecStart = listener 35565;
        serviceConfig.WorkingDirectory = "/etc";
      };
      # As agents.nix and agent-channel.nix make them.
      users.groups.triggers.members = [ "lab-merge" ];
      systemd.tmpfiles.rules = [
        "d /srv/lab-git 2770 root lab-agents -"
        "d /var/lib/agent-triggers 0755 root root -"
        "d /var/lib/agent-triggers/tsugumi-minecraft 1730 minecraft triggers -"
        "d /var/lib/agent-triggers/tsugumi-lab 1730 mclab triggers -"
        "d /var/lib/agent-triggers/tsugumi-lab-assistant 1730 mclab-assistant triggers -"
      ];
      environment.systemPackages = [ pkgs.curl pkgs.git ];
    };
  };
  testScript = { nodes, ... }: let
    # How the lab agents call it: in their bridge's sandbox and network namespace.
    lab = nodes.machine.me.minecraft.labs.assistant;
    sandbox = pkgs.lib.concatStringsSep " " (pkgs.lib.concatLists (pkgs.lib.mapAttrsToList (key: value: map (v:
      "-p ${key}=${if builtins.isBool v then pkgs.lib.boolToYesNo v else toString v}") (pkgs.lib.toList value)) lab.serviceConfig));
  in ''
    import json
    import shlex

    start_all()
    internet.wait_for_unit("web.service")
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_open_port(35565)

    def user(name, command, success=True):
        run = f"sudo -u {name} env HOME=/tmp/home-{name} bash -c " + shlex.quote("set -e; umask 0022; " + command)
        return (machine.succeed if success else machine.fail)(run + " 2>&1")

    def state():
        return json.loads(machine.succeed("cat /var/lib/lab-merge/state.json"))

    def finished(number):
        with machine.nested(f"waiting for entry {number}"):
            for _ in range(60):
                entry = [e for e in state()["entries"] if e["id"] == number][0]
                if entry["status"] in ("merged", "rejected"):
                    machine.wait_until_succeeds("systemctl show -p ActiveState lab-merge | grep -q =inactive", timeout=30)
                    return entry
                machine.sleep(1)
        raise AssertionError(entry)

    APPROVAL = "--approval 1000000000000000001"
    GIT = "git -c user.name=t -c user.email=t@t -c safe.directory='*'"

    with subtest("setup: the labs' repos"):
        machine.succeed("install -d -o mclab /tmp/home-mclab", "install -d -o mclab-assistant /tmp/home-mclab-assistant",
                        "install -d -o stranger /tmp/home-stranger")
        for repo in ("eln", "stasis", "watershed"):
            user("mclab", f"mkdir -p /tmp/home-mclab/{repo}/spec; cd /tmp/home-mclab/{repo}; git init -q -b develop; "
                 "cp ${gradlew} gradlew; echo exit 0 > spec/check.sh; echo base > content.txt; echo build > .gitignore; "
                 f"git add -A; {GIT} commit -qm base; git init -q --bare --shared=group /srv/lab-git/{repo}.git; "
                 f"git remote add o /srv/lab-git/{repo}.git; git push -q o develop")

    with subtest("handovers from when the labs wrote them become read-only to them"):
        old = "/srv/lab-handover-queue/1-eln-old"
        machine.succeed("${pkgs.acl}/bin/setfacl -b /srv/lab-handover-queue", "chown root:lab-agents /srv/lab-handover-queue",
                        "chmod 2770 /srv/lab-handover-queue",
                        "${pkgs.acl}/bin/setfacl -m user:minecraft:r-x,default:user:minecraft:r-x /srv/lab-handover-queue")
        user("mclab", f"umask 0002; mkdir {old}; echo jar > {old}/old.jar; chmod 2775 {old}; chmod 664 {old}/old.jar")
        user("mclab-assistant", f"echo more >> {old}/old.jar")
        machine.succeed("systemd-tmpfiles --create --prefix=/srv/lab-handover-queue")
        for name in ("mclab", "mclab-assistant"):
            user(name, f"cat {old}/old.jar")
            user(name, f"echo x >> {old}/old.jar", success=False)
            user(name, f"touch {old}/new", success=False)
            user(name, f"chmod 777 {old}", success=False)
            user(name, "touch /srv/lab-handover-queue/new", success=False)
        machine.succeed(f"sudo -u minecraft cat {old}/old.jar")
        machine.fail(f"sudo -u stranger cat {old}/old.jar")

    def branch(name, text):
        user("mclab", f"cd /tmp/home-mclab/eln; git fetch -q o; git checkout -q -B {name} o/develop; echo {text} > content.txt; "
             f"{GIT} commit -qam {name}; git push -q o {name}")

    with subtest("a lab's branch lands, and is handed over"):
        branch("one", "first")
        def sandboxed(command):
            return machine.succeed("systemd-run --quiet --wait --pipe --collect -p User=${lab.user} ${sandbox} "
                                   "-p Environment=PATH=/run/current-system/sw/bin -- bash -c " + shlex.quote(command))
        machine.wait_for_unit("${lab.unit}-pasta.service")
        out = sandboxed(f"lab-merge enqueue eln one {APPROVAL} -m 'two\nlines'")
        assert "queued #1:" in out, out
        sandboxed("lab-merge run --detach")
        entry = finished(1)
        assert entry["status"] == "merged" and entry["by"] == "mclab-assistant", entry
        assert user("mclab", "git -C /srv/lab-git/eln.git show develop:content.txt").strip() == "first"
        folder = "/srv/lab-handover-queue/" + entry["handover"]
        machine.succeed(f"cd {folder} && sha256sum -c SHA256SUMS && grep -q 1000000000000000001 README.md")
        assert machine.succeed(f"stat -c %U {folder} {folder}/README.md").split() == ["lab-merge"] * 2
        user("mclab", f"cat {folder}/README.md")
        machine.succeed(f"sudo -u minecraft sh -c 'cd {folder} && sha256sum -c SHA256SUMS && cat README.md'")
        note = machine.succeed("cat /var/lib/agent-triggers/tsugumi-minecraft/*.json")
        assert "lab-handover" in note and "1000000000000000001" in note, note
        assert "MERGED" in machine.succeed("cat /var/lib/agent-triggers/tsugumi-lab-assistant/*.json")
        assert machine.succeed("stat -c %U /var/lib/agent-triggers/tsugumi-minecraft/*.json").strip() == "lab-merge"

    with subtest("the labs see the queue: status, log, card"):
        out = user("mclab", "lab-merge status")
        assert "runner: idle" in out and "#1 " in out, out
        assert "exit 0" in user("mclab", "lab-merge log 1")
        assert "runner started" in user("mclab", "cat /var/lib/lab-merge/logs/runner-*.log")
        user("mclab", "lab-merge card")
        cards = user("mclab", "curl -sf --unix-socket /run/agent-board/api.sock http://board/status")
        assert "Merge queue" in cards and '"lab-merge"' in cards, cards

    with subtest("the gate ran as the queue's user, on the internet but not the host or the LAN"):
        assert machine.succeed("cat /var/lib/lab-merge/gate-user").strip() == "lab-merge"
        network = machine.succeed("cat /var/lib/lab-merge/gate-network")
        assert network.splitlines() == ["198.51.100.1:8000 yes", "127.0.0.1:35565 no", "198.51.100.2:35565 no",
                                        "192.168.1.1:8000 no"], network
        # The fence holds outside the namespace too, and the namespace goes with the run.
        machine.succeed("curl -sf --max-time 5 -o /dev/null http://127.0.0.1:35565/")
        machine.fail("sudo -u lab-merge curl -sf --max-time 5 -o /dev/null http://127.0.0.1:35565/")
        machine.wait_until_succeeds("systemctl show -p ActiveState lab-merge-pasta | grep -q =inactive", timeout=30)

    with subtest("no lab can write the queue's state, handovers or triggers, or change its unit"):
        for name in ("mclab", "mclab-assistant"):
            for path in ("/var/lib/lab-merge/state.json", "/var/lib/lab-merge/new", "/srv/lab-handover-queue/new",
                         folder + "/README.md", "/var/lib/agent-triggers/tsugumi-minecraft/new.json"):
                user(name, f"echo x >> {path}", success=False)
            user(name, f"rm -rf {folder}", success=False)
            user(name, "cat /var/lib/lab-merge/run.lock", success=False)
            user(name, "systemctl restart lab-merge-control.socket", success=False)
            user(name, "systemctl start lab-merge-pasta", success=False)

    with subtest("bad requests are refused"):
        entries = len(state()["entries"])
        for args in ("enqueue eln one", f"enqueue eln nothing {APPROVAL}", f"enqueue eln ../one {APPROVAL}",
                     f"enqueue other one {APPROVAL}", f"enqueue eln {APPROVAL} -- --all", "run --github", "serve", ""):
            print(user("mclab", "lab-merge " + args, success=False))
        # `run` through the socket itself.
        raw = ("import socket; s = socket.socket(socket.AF_UNIX); s.connect(\"/run/lab-merge.sock\"); "
               "s.sendall(b\"[\\\"run\\\"]\\n\"); print(s.makefile().read())")
        out = user("mclab", f"${pkgs.python3}/bin/python3 -c '{raw}'")
        assert "invalid choice" in out and "exit: 2" in out, out
        user("stranger", "lab-merge status", success=False)
        user("stranger", "systemctl start lab-merge", success=False)
        assert len(state()["entries"]) == entries
        # The caller is whoever the kernel says it is.
        user("mclab", f"USER=mclab-assistant lab-merge enqueue eln one {APPROVAL}")
        assert state()["entries"][-1]["by"] == "mclab"
        assert "cancelled" in user("mclab", f"lab-merge cancel {state()['entries'][-1]['id']}")

    with subtest("hooks in the labs' repos don't run as the queue"):
        # All under /srv/lab-git: the runner has its own /tmp.
        user("mclab", "mkdir /srv/lab-git/hooks; cd /srv/lab-git/hooks; "
             "printf '#!/bin/sh\nid -un >> /srv/lab-git/hook-ran\n' > pre-receive; chmod 755 pre-receive; "
             "cp pre-receive post-receive; cp pre-receive update; cp pre-receive reference-transaction; "
             "cp * /srv/lab-git/eln.git/hooks/")
        machine.succeed("install -m 666 /dev/null /srv/lab-git/hook-ran")

        def ran():
            names = set(machine.succeed("cat /srv/lab-git/hook-ran").split())
            machine.succeed("truncate -s 0 /srv/lab-git/hook-ran")
            return names

        for number, setting in enumerate(("--unset-all core.hooksPath || true", "core.hooksPath /srv/lab-git/hooks")):
            user("mclab", f"git -C /srv/lab-git/eln.git config {setting}")
            branch(f"hook{number}", f"hook{number}")
            assert ran() == {"mclab"}
            user("mclab", f"lab-merge enqueue eln hook{number} {APPROVAL} --no-ship; lab-merge run")
            entry = finished(state()["entries"][-1]["id"])
            assert entry["status"] == "merged", entry
            names = ran()
            assert "lab-merge" not in names, names
            # The same push without the queue's precaution does run them, so this would be seen.
            machine.succeed("printf '[safe]\ndirectory = *\n' > /etc/test.gitconfig",
                            "sudo -u lab-merge env GIT_CONFIG_GLOBAL=/etc/test.gitconfig git -C /var/lib/lab-merge/work/eln "
                            f"push -q /srv/lab-git/eln.git HEAD:refs/heads/control{number}")
            assert ran() == {"lab-merge"}
  '';
}
