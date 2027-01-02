# NixOS configuration

## Status

Today this repo configures two NixOS machines, one nix-darwin machine, plus a rescue image.
The repo is checked out on several of them — run `hostname` to see which machine you are on.

- **saya** — Desktop (NixOS, x86_64-linux). CachyOS kernel, NVIDIA GPU, KDE Plasma 6.
- **tsugumi** — Server (NixOS, x86_64-linux). ZFS storage, WireGuard hub, web/media/game/bot services.
- **saya-installer** — Netboot rescue/installer image for saya. Built as a separate
  `nixosConfigurations` output (not in `deploy.toml`) and covered by a VM test in
  `tests/saya-installer-vm.nix` (`nix flake check`).
- **kaho** — Laptop (nix-darwin, aarch64-darwin). macOS with home-manager, homebrew for
  GUI apps, Determinate Nix (`nix.enable = false`). Built as `darwinConfigurations.kaho`;
  entirely self-contained under `machines/kaho/` — it does not import `modules/`.

Former machines: **v4**, an IPv4-proxy VPS forwarding to tsugumi, was dropped
(flake in May 2026, remaining files in June 2026). Its config and the v4proxy
Rust crate live on in git history if a successor appears; `modules/ssh-auth.nix`
(the OTP module only v4 enabled) is kept in-tree but currently unused.

Multi-platform support was scaffolded once and removed: the abstraction
(`mkPlatformModule`, paired `nixos.nix` / `darwin.nix` files) wasn't paying
for itself. Now that kaho exists it is deliberately self-contained instead:
`modules/` stays NixOS-only, and kaho keeps its own config (including its own
home-manager setup) under `machines/kaho/`. Extract something into a shared
cross-platform module only when the duplication actually hurts.

## Architecture

### 1. Machine configurations (`machines/<name>/default.nix`)
Machine-specific settings: hardware, networking, hostname, and values for
custom module options. Each machine imports `modules` (all shared modules)
plus its own `hardware-configuration.nix` and any machine-only feature
files (e.g. `machines/saya/steam.nix`).

### 2. Shared modules (`modules/<name>.nix`)
Each module is a single flat NixOS module that declares options under
`me.*` and provides `config` behind those options. `modules/default.nix`
is just an `imports` list that pulls them all in.

### 3. Rust tools (`tools/<name>/`)
Each tool is a Cargo crate built with crane via `pkgs.mkCranePackage`
(overlay defined in `flake.nix`, implementation in `lib/mk-crane-package.nix`).
Tools are wired into machines by `machines/<machine>/<tool>.nix` or a
`modules/<tool>.nix` module. `nix develop` provides a Rust toolchain and a
`check-rust-tools` script that runs `cargo test` across every crate.

One deliberate exception: `tools/agent-bridge/` is Python, because it is built
on the Claude Agent SDK (Python). It is a `buildPythonApplication` whose
checkPhase runs pytest and `mypy --strict`; see `docs/agent-channel-design.md`.

### What to modularize

There is exactly one machine of each type (one desktop, one server, one
laptop). Settings specific to a machine *type* are effectively
machine-specific and belong in the machine config — no module needed. Only
extract into a module when the config is genuinely shared (or shareable)
across machines.

- **Module-worthy:** shell/zsh setup, CLI tools, nix settings, DNS, SSH, home-manager, magic-reboot
- **Machine-specific:** desktop environment, GPU drivers, boot loader, game clients, server services

## Build & Deploy

- **NixOS deployment:** use `deploy` (the `tools/nix-deploy` tool), which reads
  `deploy.toml`. `deploy tsugumi` targets the server, `deploy saya` targets the
  desktop, and bare `deploy` deploys all listed machines in order.
  Use `deploy --mode switch tsugumi` for noninteractive activation without rebooting.
  After completing and validating a requested NixOS configuration change, deploy
  it to the affected machine unless the user asks to leave it undeployed.
- **saya desktop changes:** restart the display manager with
  `sudo systemctl restart display-manager` after deploying if needed.
- **VCS sync:** `./push.sh` (squash into the running "Bumps" commit, set master, git push),
  `./pull.sh` (fetch + rebase onto trunk).
- **kaho (local):** `./deploy-kaho.sh` on kaho itself (wraps `sudo darwin-rebuild switch --flake .#kaho`).
- **Tests:** `nix flake check` builds the machines and runs the VM tests in `tests/`
  (x86_64-linux only; on kaho, verify with `nix build .#darwinConfigurations.kaho.system`).

## KWin debugging (temporary)

saya currently uses KWin from nixpkgs. The local `kwin/` source override and
`kwin.patch` entry in the saya overlay in `flake.nix` are commented out.
The `kwin-bug/drm-atomic-log.nix` import and `drm-atomic-log.enable` setting
in `machines/saya/default.nix` are also commented out, so DRM ioctl logging
is disabled.

The NVIDIA atomic-modeset investigation files remain — see
`kwin-bug/README.md` and `kwin-bug/TODO.md`. Don't touch `kwin/`,
`kwin-6.6.3-original/`, or `kwin.patch` unless working on that bug. When the
fix lands upstream, remove the unused override and logging configuration.

## Flake structure

```
flake.nix                  # inputs, machine list, packages, checks, devShell, nixosConfigurations, darwinConfigurations
machines/
  kaho/default.nix         # nix-darwin system config (packages, homebrew, user)
  kaho/home.nix            # home-manager for svein on darwin (zsh, jj, ssh, agenix)
  kaho/zsh-sunaku-theme.nix
  kaho/claude/             # ~/.claude files (CLAUDE.md, agents)
  kaho/terminfo/           # xterm-ghostty terminfo, built at HM activation
  saya/default.nix
  saya/hardware-configuration.nix
  {saya,tsugumi}/cpu.nix   # who gets the V-cache cores (modules/cpu-registry.nix)
  saya/<feature>.nix       # ganbot, game-watcher, steam, restic, stationeers, nix-deploy
  saya/agents.nix          # the saya agent-channel identity (user in agent-user.nix, prompt in agents/)
  saya/agent-ship.{nix,py} # agent-ship@<commit>: push + deploy a saya-agent commit after Baughn's approval
  saya/agent-printer.nix   # PrintAgent (saya-printer): owner-only, drives the Prusa via prusa.py; inert until its secrets exist
  saya-installer/default.nix
  tsugumi/default.nix
  tsugumi/hardware-configuration.nix
  tsugumi/<service>.nix    # caddy, minecraft, monitoring, redis, rendezvous, ...
  tsugumi/agents.nix       # tsugumi agent-channel identities (prompts and skills in agents/)
  tsugumi/lab-merge.nix    # the lab agents' merge queue: own user, command socket, runner unit (script in lab-merge/)
  tsugumi/discord-login.{nix,py} # login with Discord for dad.brage.info (Caddy forward_auth), for a list of accounts
  tsugumi/agent-board.nix  # the agents' message board: API socket (uid identity), HTML at agents.brage.info
modules/
  default.nix              # plain imports list
  agenix.nix
  agent-channel.nix        # Discord agent bridges (me.agentChannel.instances)
  boot-failsafe.nix        # me.bootFailsafe: a new generation that isn't reachable falls back to the last good one
  cachy-kernel.nix         # CachyOS kernel + tuning, heavily stripped config
  cli-tools.nix
  cloudflare-dyndns.nix
  discord-notify.{nix,py}  # discord-notify: services post to the agent channel via the watchdog webhook
  dns.nix
  firejail.nix
  home-manager.nix
  kernel-modules.nix       # hard-block blacklisted modules via modprobe install rules
  magic-reboot.nix         # keyed magic-packet emergency reboot, on by default
  mdns.nix
  minecraft-lab.nix        # the labs (me.minecraft.labs.<name>): user, clone socket, pasta netns + nft fence,
                           # minecraft-lab@ units; scripts incl. minecraft-storage.py in minecraft-lab/
  nix.nix
  nix-build-balancer.nix
  nix-deploy.nix           # me.deploy.rebootPatterns: when deploy recommends boot over switch
  punch.nix                # Discord-authorized game access (see docs/punch-design.md)
  remote-builds.nix
  security.nix
  shell.nix
  ssh-auth.nix             # OTP-gated SSH password auth (currently unused)
  ssh.nix
  svein.nix
  wireguard.nix
  zfs.nix
lib/
  ssh-keys.nix             # shared authorized-key lists for explicit users
  agent-roster.nix         # Discord IDs of the agent channel's humans and agents
  pasta-network.nix        # a fenced network namespace for one user's units (the labs, lab-merge)
  mk-crane-package.nix     # crane wrapper behind pkgs.mkCranePackage
  stationeers-access.nix   # punch access spec for the Stationeers server on saya
tools/                     # Rust crates: agent-board, aniwatch, bugcatcher, easel, game-watcher, irc-tool,
                           # magic-reboot, nix-build-balancer, nix-deploy, rolebot, victron-monitor;
                           # plus agent-bridge (Python)
  easel/                   # painting CLI for Claude; skill/ is installed to ~/.claude/skills/easel
                           # via home-manager, and given to every agent-channel agent
tests/
  *-vm.nix                 # NixOS VM tests (agent-channel, minecraft-*, punch, saya-installer, ...)
  test_*.py                # unit tests for the Python helper scripts
secrets/
  agenix-rules.nix
  *.age
kwin-bug/                  # NVIDIA modeset bug investigation (see above)
archive/                   # retired code kept for reuse, not imported (each dir has a README)
agents/rust.md             # Rust code-quality guidelines for AI agents
```

## Conventions

- Module options live under the `me.*` namespace (e.g. `me.wireguard.peers`).
- Options use `mkEnableOption` / `mkOption` with sensible defaults.
- Machine configs should be thin: set option values, import hardware config, done.
- No `with pkgs;` at module level — use `pkgs.foo` explicitly for clarity. Exception:
  `with pkgs;` is fine inside a package list (e.g. `environment.systemPackages = with pkgs; [ ripgrep htop ];`)
  where the scope is obvious and limited.
- Modules that apply identical config to every machine can be unconditional (no
  `me.X.enable` toggle); add a toggle when a machine actually wants the module off.
  This is now tested against saya and tsugumi, but still revisit before
  adding darwin support for kaho.
- Keep nixpkgs on unstable channel.

## Practical advice

- This repository uses Jujutsu. Prefer `jj` for history/status/log operations when practical; use Git only when a workflow specifically needs it.
  Note: even read-only `jj` commands may write snapshots into `.git/objects`, so Codex needs sandbox escalation for them. These are automatically granted.
  Note: `jj help [command]` for flags, `jj help -k [possible values: bookmarks, config, filesets, glossary, revsets, templates, tutorial]` for other info.
- Assume this repository was written by an absent-minded programmer in a hurry. The docs
  do not necessarily match reality, and if you spot a mismatch you should always ask
  which to fix.
