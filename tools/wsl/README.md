# NixOS on WSL from any flake

Two helpers that turn a Windows machine into a NixOS-WSL development box
configured from a NixOS configuration in **any** git repository (GitHub,
GitLab, Gitea, Forgejo, plain git over SSH or HTTPS). Fleetkit carries the
tooling and a small set of defaults; the configuration itself is yours.

| piece | runs on | does |
|---|---|---|
| `install.ps1` | Windows | enables WSL 2 (asks to reboot if Windows needs it), downloads the latest NixOS-WSL release, checks its hash, installs it on a size-capped disk, then runs `wsl-bootstrap` inside it |
| `bootstrap.sh` (`nix run .#wsl-bootstrap`) | NixOS-WSL, as root | checks the repository with `git ls-remote`, clones it into the user's home, writes a wrapper flake to `/etc/nixos`, switches to it |
| `nixosModules.wsl` (`nixos/wsl.nix`) | the instance | flakes on, store optimised, every old generation collected daily, GC during builds when the disk runs low; all `mkDefault` |

The split: what WSL owns (the feature, the VHD's size and sparseness, where it
lives) is set from Windows; what is inside the instance (default user,
`/etc/wsl.conf`, nix settings, GC) is NixOS configuration, since NixOS-WSL
writes `/etc/wsl.conf` from `wsl.*` options and would overwrite hand edits.

## Quick start

From PowerShell (no admin needed unless WSL itself has to be installed; it
elevates itself then):

```powershell
irm https://raw.githubusercontent.com/jeirslab/fleetkit/unstable/tools/wsl/install.ps1 -OutFile install.ps1
.\install.ps1 -Repo https://github.com/you/infra.git
```

### Authentication

HTTPS and **Git Credential Manager** (GCM), which ships with Git for Windows:
one sign-in, no keys, any forge (GitHub and GitLab natively; Gitea, Forgejo and
the rest by user name and token). The installer installs Git with `winget` if it
is missing, asks GCM for the repository's host (GCM signs you in the first time,
otherwise it answers silently), and

- hands that token to the bootstrap for the first clone and build, through
  `WSLENV` (never a command line or `.git/config`); nix gets it as an
  `access-tokens` entry for that host, so private flake inputs there resolve too;
- passes `--https`: the flake's own `git+ssh://git@<host>/...` inputs on that
  forge are fetched over HTTPS with the same credential (git's
  `url.<https>.insteadOf`, kept for later rebuilds), so the instance needs no
  SSH key for private inputs;
- sets the instance's `credential.helper` to the Windows GCM
  (`/mnt/c/.../git-credential-manager.exe`), so git inside and outside WSL share
  one credential store from then on.

To skip GCM, set `FLEETKIT_GIT_TOKEN` (and optionally `FLEETKIT_GIT_USER`)
before running. SSH URLs work too: the bootstrap makes a key for the clone,
prints it, and waits for you to add it to the repository as a deploy key.

### Debug log

For a first run, or one that failed, add `-DebugLog`:

```powershell
.\install.ps1 -Repo https://github.com/you/infra.git -DebugLog
```

It writes `%USERPROFILE%\fleetkit-wsl-install-<time>.log` (or `-LogFile <path>`):
Windows, PowerShell and WSL versions, `.wslconfig`, free disk, every `wsl.exe`
call with its output and exit code, and the bootstrap run with `--debug`
(each command traced with its time, the generated `/etc/nixos` files, nix build
logs and evaluation traces). A script error ends up in it with its line. Tokens
are replaced by `<redacted>`, so the file can be shared. An elevated or resumed
(after a reboot) run appends to the same file.

Inside an instance, `wsl-bootstrap --debug --log FILE` does the same for the
bootstrap alone; `FILE` under `/mnt/c/...` is readable from Windows.

### Parameters

`-Distro` (`NixOS`), `-Location` (`%LOCALAPPDATA%\WSL\<Distro>`), `-VhdSize`
(`40GB`), `-Release` (`latest`), `-Repo`, `-User` (default: the host's
`wsl.defaultUser`), `-Ref`, `-Config`, `-Module`, `-Fleetkit`
(`github:jeirslab/fleetkit/unstable`), `-NoReboot`, `-DebugLog`, `-LogFile`. Without `-Repo` it only
installs NixOS-WSL.

## Inside an existing NixOS-WSL

```sh
sudo nix --extra-experimental-features 'nix-command flakes' \
  run github:jeirslab/fleetkit/unstable#wsl-bootstrap -- \
  --repo https://codeberg.org/you/infra [--user you] [--ref main] [--host wsl]
wsl.exe -t NixOS   # from Windows: the new default user applies on restart
```

`wsl-bootstrap --help` lists every option.

## What the repository has to provide

One of:

- **a NixOS-WSL host**: `nixosConfigurations.<name>` with `wsl.enable = true`
  (it imports NixOS-WSL's module itself). If there is exactly one, it is picked;
  otherwise pass `--host`/`-Config`. Its nixpkgs is the one used.
- **a module**: `nixosModules.<name>`, passed with `--module`/`-Module`. It is
  built on NixOS-WSL `main` and `nixos-unstable` (change with `--nixos-wsl`,
  `--nixpkgs`), so the newest NixOS is what you get.

Either way the bootstrap adds `nixosModules.wsl`. The default user is the
host's `wsl.defaultUser` unless `--user` is given, which then wins over the
repository. A minimal host:

```nix
nixosConfigurations.wsl = nixpkgs.lib.nixosSystem {
  modules = [
    nixos-wsl.nixosModules.default
    { wsl.enable = true; nixpkgs.hostPlatform = "x86_64-linux"; system.stateVersion = "26.05"; }
  ];
};
```

## Afterwards

`/etc/nixos/flake.nix` is a generated wrapper whose `target` input is the
clone (`git+file:///home/<user>/<repo>`, uncommitted changes to tracked files
included). Edit the clone, then:

```sh
wsl-rebuild          # nix flake update target + nixos-rebuild switch
wsl-rebuild boot     # or any nixos-rebuild verb
```

Re-run `wsl-bootstrap` to point the instance at another repository, ref or host;
without `--user`/`--dir` it reuses the last run's checkout.

`/etc/nixos` is root's: evaluate it with `sudo` (as `wsl-rebuild` does). For a
repository with submodules, Nix as root and as the user can hash the same commit
differently and refuse the other's lock ("NAR hash mismatch in input target");
`wsl-rebuild` re-locks first, so rebuilds are unaffected.

## Disk

The VHD is capped at `-VhdSize`. The installer asks for a sparse VHD (Windows
reclaims freed space), but current WSL refuses that unless forced with
`--allow-unsafe` because of a corruption risk, and the installer does not force
it. A non-sparse disk only grows; to hand space back after a big collection, run
`wsl --shutdown` and then, as admin, `Optimize-VHD -Mode Full` (Hyper-V module)
or `diskpart`'s `compact vdisk` on `<Location>\ext4.vhdx`. The defaults keep the store small: generations are not kept (`nix.gc.options =
"--delete-old"`, daily; the bootstrap also collects once at the end), and a
build that leaves less than 2 GiB free collects until 8 GiB are. Override any of
it in your host, for example `nix.gc.options = "--delete-older-than 7d";`.
Grow the disk later with `wsl --manage NixOS --resize 64GB`.
