{ config, lib, pkgs, ... }:
# Go back to a generation that is known to work when a new one doesn't boot into a system that
# can be reached and repaired remotely (Baughn, msg 1587761567078813757).
#
# systemd-boot gives each new generation a few tries (boot counting). boot-health decides
# whether a try succeeded: the listed units are up and the internet works. If so,
# systemd-bless-boot removes the entry's counter; the generation is proven, and nothing here
# acts on it again. If not, the machine reboots, and after the last try it boots the newest
# proven generation. Without a proven one to go to, it stays up as it is.
#
# An outage outside the machine looks the same as a broken network driver, so the tries are
# generous (tries × timeout). `touch /run/boot-failsafe-hold` stops the reboot without calling
# the boot good.
#
# Not covered: a kernel that hangs without panicking (the hardware watchdog is disabled in
# cachy-kernel.nix), a broken systemd-boot or firmware, and a system that reaches the internet
# but can't be reached from it. A hung shutdown is cut off by reboot.target after 30 minutes.
let
  cfg = config.me.bootFailsafe;
  # Set by systemd-boot only when the entry it booted has a counter.
  trial = "/sys/firmware/efi/efivars/LoaderBootCountPath-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f";
  healthy = "/run/boot-failsafe-healthy";
  hold = "/run/boot-failsafe-hold";
  entries = "${config.boot.loader.efi.efiSysMountPoint}/loader/entries";

  giveUp = pkgs.writeShellScript "boot-failsafe-give-up" ''
    # The newest generation without a counter, by the number in its entry's `version` line.
    newest=-1 proven=
    shopt -s nullglob
    for entry in ${entries}/nixos-*.conf; do
      [[ $entry == *+* ]] && continue
      while read -r key value _; do
        if [[ $key == version && $value =~ ^[0-9]+$ ]] && (( value > newest )); then
          newest=$value proven=''${entry##*/}
        fi
      done < "$entry"
    done
    if [[ -z $proven && -d ${entries} ]]; then
      echo "<3>no proven generation to go back to; staying up"
      exit 0
    fi
    # The counter's file name ends in +LEFT-DONE.conf. The variable is UTF-16.
    if [[ -n $proven && $(tr -d '\0' < ${trial}) == *+0-* ]]; then
      echo "<3>that was the last try; going back to generation $newest"
      bootctl set-oneshot "$proven" || true
    fi
    systemctl --no-block reboot "$@"
  '';
  tools = [ pkgs.coreutils config.systemd.package ];
in
{
  options.me.bootFailsafe = {
    enable = lib.mkEnableOption "going back to a proven generation when a new one doesn't come up";
    tries = lib.mkOption {
      type = lib.types.ints.positive;
      default = 3;
      description = "Boots a new generation gets.";
    };
    timeout = lib.mkOption {
      type = lib.types.ints.positive;
      default = 900;
      description = "Seconds a boot has to become healthy before the machine reboots.";
    };
    grace = lib.mkOption {
      type = lib.types.ints.positive;
      default = 180;
      description = "Seconds after `timeout` when a boot that never got to the health check is given up.";
    };
    units = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "sshd.service" ];
      description = "Units that must be active for a boot to count as healthy.";
    };
    urls = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "https://www.google.com/generate_204"
        "https://one.one.one.one/"
        "https://github.com/"
      ];
      description = "The internet works if any one of these answers.";
    };
  };

  config = lib.mkIf cfg.enable {
    boot.loader.systemd-boot = {
      bootCounting = {
        enable = true;
        inherit (cfg) tries;
      };
      # Every deploy adds an entry, but only a reboot proves one: keep enough of them that a
      # proven one is still there. Generations with the same kernel share its files.
      configurationLimit = 30;
    };

    # A failed initrd (the root pool doesn't import, say) panics instead of waiting for
    # someone at the console; the panic reboots. The sysctl kernel.panic comes too late.
    boot.kernelParams = [ "boot.panic_on_fail" "panic=30" ];

    # Started by systemd-bless-boot, which a generator adds on counted boots only.
    systemd.services.boot-health = {
      description = "Check that this new generation is reachable, or reboot";
      requiredBy = [ "boot-complete.target" ];
      before = [ "boot-complete.target" ];
      restartIfChanged = false;
      unitConfig.ConditionPathExists = trial;
      path = tools ++ [ pkgs.curl pkgs.util-linux ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        TimeoutStartSec = "infinity"; # the loop has its own limit
      };
      script = ''
        healthy() {
          problem="not all active: ${toString cfg.units}"
          for unit in ${lib.escapeShellArgs cfg.units}; do
            systemctl is-active --quiet "$unit" || return 1
          done
          problem="no internet"
          for url in ${lib.escapeShellArgs cfg.urls}; do
            curl --silent --show-error --fail --max-time 5 --output /dev/null "$url" && return 0
          done
          return 1
        }
        warned=
        while (( SECONDS < ${toString cfg.timeout} )); do
          if [[ -e ${hold} ]]; then
            echo "<4>held by ${hold}: not rebooting, and not calling this boot good"
            exit 1
          fi
          # Twice, so that a service that keeps crashing doesn't pass between two crashes.
          if healthy && sleep 10 && healthy; then
            touch ${healthy}
            echo "healthy after $SECONDS s"
            exit 0
          fi
          if [[ -z $warned ]] && (( SECONDS > ${toString (cfg.timeout / 2)} )); then
            warned=1
            wall "This new generation isn't healthy ($problem) and will reboot in about $(( (${toString cfg.timeout} - SECONDS) / 60 )) min. To keep it running: touch ${hold}" || true
          fi
          sleep 5
        done
        echo "<3>not healthy after $SECONDS s ($problem); giving up on this boot"
        ${giveUp}
        exit 1
      '';
    };

    # Failures that keep boot-health from starting or finishing: emergency mode, or a boot
    # stuck before basic.target. Independent of the rest of the boot, so it always runs.
    systemd.services.boot-deadline = {
      description = "Reboot if this new generation hasn't come up in time";
      wantedBy = [ "sysinit.target" "emergency.target" ];
      conflicts = [ "shutdown.target" ];
      before = [ "shutdown.target" ];
      restartIfChanged = false;
      unitConfig = {
        DefaultDependencies = false;
        ConditionPathExists = [ trial "!${healthy}" ];
        IgnoreOnIsolate = true;
      };
      # Not a oneshot: nothing may wait for it.
      serviceConfig.Type = "exec";
      path = tools;
      script = ''
        sleep ${toString (cfg.timeout + cfg.grace)}
        [[ -e ${healthy} || -e ${hold} ]] && exit 0
        echo "<3>still not up; giving up on this boot"
        ${giveUp} --force
      '';
    };

    systemd.services.boot-failsafe-notify = lib.mkIf config.me.discordNotify.enable {
      description = "Report generations that didn't come up";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      restartIfChanged = false;
      path = [ config.me.discordNotify.package pkgs.gnugrep pkgs.coreutils ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = "boot-failsafe";
        Restart = "on-failure";
        RestartSec = 60;
      };
      script = ''
        shopt -s nullglob
        reported=$STATE_DIRECTORY/reported
        touch "$reported"
        new=() versions=
        for entry in ${entries}/nixos-*+0-*.conf; do
          grep -qxF "''${entry##*/}" "$reported" && continue
          new+=("''${entry##*/}")
          versions+="$(grep -m1 '^version ' "$entry" | cut -d ' ' -f 2-)"$'\n'
        done
        (( ''${#new[@]} )) || exit 0
        discord-notify --name "boot failsafe" --mention-owner \
          "⚠️ **${config.networking.hostName} gave up on a new generation that didn't come up**"$'\n'"Generation: $versions""Now running: $(readlink /run/booted-system)"
        printf '%s\n' "''${new[@]}" >> "$reported"
      '';
    };
  };
}
