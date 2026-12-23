# A network namespace with internet access for one unix user's sandboxed units, fenced off
# from this host and private addresses: the units <unit>-pasta and <unit>-fence. Used by the
# Minecraft labs (modules/minecraft-lab.nix) and the merge queue (machines/tsugumi/lab-merge.nix).
# A unit joins with NetworkNamespacePath = netns, bindsTo and after <unit>-pasta.service.
{ lib, pkgs }:
{ unit
, user
, netns            # where the namespace is bind-mounted
, fenceTable       # nftables table
, fenced           # IPv4 ranges out of reach (IPv6 is off entirely)
, description      # "the Minecraft lab", in the units' descriptions
, fenceFile ? "${unit}-fence.nft"
, forward ? null   # HOST-ADDRESS/HOST-PORT:NAMESPACE-PORT, TCP
, onDemand ? false # the namespace runs only while a unit bound to it does (so each run gets a new one)
}:
let
  # Output from the user's sockets (pasta carries every packet, so all of them) may
  # go to the internet only: not to this host, not to private ranges.
  # Replies on connections others opened (the port forward) pass. A positive
  # match and jump: packets without a socket (NDP, IGMP, WireGuard's kernel socket)
  # match no skuid and must fall through to accept, not reach the drops.
  fence = pkgs.writeText fenceFile ''
    table inet ${fenceTable}
    delete table inet ${fenceTable}
    table inet ${fenceTable} {
      chain output {
        type filter hook output priority filter; policy accept;
        meta skuid "${user}" jump lab
      }
      chain lab {
        ct direction reply accept
        meta nfproto ipv6 drop
        fib daddr type local drop
        ip daddr { ${lib.concatStringsSep ", " fenced} } drop
      }
    }
  '';
in
{
  "${unit}-fence" = {
    description = "Firewall for ${description}'s traffic";
    wantedBy = [ "multi-user.target" ];
    before = [ "${unit}-pasta.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${pkgs.nftables}/bin/nft -f ${fence}";
      ExecStop = "${pkgs.nftables}/bin/nft delete table inet ${fenceTable}";
    };
  };

  # User-mode networking: pasta runs as the user and makes the namespace
  # itself (it can't re-enter a root-owned one after dropping privileges),
  # so every packet leaves as a socket of that user's, which the fence
  # restricts. Nothing is forwarded from the host into the namespace but
  # `forward`, and nothing from the namespace to the host's ports. The
  # namespace is bind-mounted at `netns` for the other units.
  "${unit}-pasta" = {
    description = "Network namespace and internet access for ${description}";
    wantedBy = lib.optional (!onDemand) "multi-user.target";
    requires = [ "${unit}-fence.service" ];
    after = [ "${unit}-fence.service" "network-online.target" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.coreutils pkgs.util-linux ];
    unitConfig = lib.optionalAttrs onDemand { StopWhenUnneeded = true; };
    serviceConfig = {
      User = user;
      Group = user;
      RuntimeDirectory = "${unit}-pasta";
      # --config-net copies the host's IPv4 setup once, at start, but
      # network-online can come from IPv6 alone: on 2026-10-01 pasta
      # started 3 s before dhcpcd's IPv4 lease, and the namespace had no
      # route until a restart. Wait for an IPv4 default route first.
      ExecStartPre = pkgs.writeShellScript "minecraft-lab-wait-ipv4" ''
        for _ in $(${pkgs.coreutils}/bin/seq 60); do
          [[ -n $(${pkgs.iproute2}/bin/ip -4 route show default) ]] && exit 0
          ${pkgs.coreutils}/bin/sleep 1
        done
        echo "no IPv4 default route after 60 s" >&2
        exit 1
      '';
      ExecStart = lib.escapeShellArgs [
        "${pkgs.passt}/bin/pasta" "--foreground" "--quiet" "--config-net" "--ipv4-only" "--no-map-gw"
        "-t" (if forward == null then "none" else forward) "-u" "none" "-T" "none" "-U" "none"
        "--" "${pkgs.coreutils}/bin/sleep" "infinity"
      ];
      # pasta's command (sleep) runs in the new namespaces; find it by
      # host pid, and never bind the host's own namespace by mistake.
      ExecStartPost = "+${pkgs.writeShellScript "${unit}-netns" ''
        set -eu
        host=$(readlink /proc/1/ns/net)
        for _ in $(seq 100); do
          for pid in $(cat /proc/"$MAINPID"/task/*/children 2>/dev/null); do
            ns=$(readlink /proc/"$pid"/ns/net) || continue
            if [[ $ns != "$host" ]]; then
              mkdir -p /run/netns
              umount ${netns} 2>/dev/null || true
              touch ${netns}
              mount --bind /proc/"$pid"/ns/net ${netns}
              [[ $(stat -c %i ${netns}) == "''${ns//[^0-9]/}" ]]
              exit 0
            fi
          done
          sleep 0.1
        done
        echo "pasta's namespace not found" >&2
        exit 1
      ''}";
      ExecStopPost = "+-${pkgs.util-linux}/bin/umount ${netns}";
      Restart = "on-failure";
      RestartSec = "10s";
    } // lib.optionalAttrs onDemand {
      # sleep is its pid namespace's init and ignores SIGTERM: without this, stopping
      # takes the full 90 s, and the next run waits for it.
      KillMode = "mixed";
      TimeoutStopSec = "5s";
    };
  };
}
