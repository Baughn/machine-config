{ pkgs, ... }:

# A second copy of tsugumi's Minecraft worlds (rpool/minecraft and its children, without dynmap),
# pulled from tsugumi's `saya` source job over wg1 (Baughn, Discord 1583948482706935981).
# tsugumi's `rpool` job takes the snapshots (with the save hook) and prunes them there; this job
# only pulls them and prunes its own copies.
#
# Received datasets land under rpool/tsugumi (mountpoint /srv/tsugumi, readonly), e.g.
# /srv/tsugumi/rpool/minecraft/incognito. The worlds hold live bot tokens and RCON passwords,
# so /srv/tsugumi is root-only.
#
# After a rollback on tsugumi (minecraft-storage rollback) this copy of that world has snapshots
# tsugumi no longer has, and its replication fails until they are destroyed here.
let
  root = "rpool/tsugumi";
in
{
  systemd.tmpfiles.rules = [ "d /srv/tsugumi 0700 root root -" ];

  # The receive root: readonly and inherited by everything received below it. canmount=off keeps
  # the root itself from covering /srv/tsugumi.
  systemd.services.zrepl-tsugumi-root = {
    description = "Create the receive root for tsugumi's zrepl replica";
    wantedBy = [ "zrepl.service" ];
    before = [ "zrepl.service" ];
    after = [ "zfs-import.target" "systemd-tmpfiles-setup.service" ];
    path = [ pkgs.zfs ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      if ! zfs list -H -o name ${root} >/dev/null 2>&1; then
        zfs create -o canmount=off -o mountpoint=/srv/tsugumi -o readonly=on -o atime=off ${root}
      fi
    '';
  };

  services.zrepl = {
    enable = true;
    settings.jobs = [
      {
        name = "tsugumi";
        type = "pull";
        connect = {
          type = "tcp";
          address = "10.171.0.1:8894";
        };
        root_fs = root;
        interval = "15m";
        replication.protection = {
          initial = "guarantee_resumability";
          incremental = "guarantee_incremental";
        };
        pruning = {
          # tsugumi's rpool job prunes its own snapshots.
          keep_sender = [{ type = "regex"; regex = ".*"; }];
          keep_receiver = [
            { type = "last_n"; count = 4; regex = "^zrepl_"; }
            { type = "grid"; grid = "1x1h(keep=all) | 24x1h | 7x1d"; regex = "^zrepl_"; }
          ];
        };
      }
    ];
  };
}
