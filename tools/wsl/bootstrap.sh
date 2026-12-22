#!/usr/bin/env bash
# wsl-bootstrap: point a NixOS-WSL instance at a NixOS configuration that lives
# in any git repository's flake (GitHub, GitLab, Gitea, Forgejo, plain git).
# Only git and nix talk to the forge; no forge CLI or API is used.
#
#   nix run github:jeirslab/fleetkit/unstable#wsl-bootstrap -- \
#     --repo URL [--user NAME] [--ref REF] [--host ATTR | --module ATTR] [...]
#
# It clones the repository into the user's home, writes a small wrapper flake
# to /etc/nixos that takes the clone as an input, adds fleetkit's WSL defaults
# (nixosModules.wsl), then switches to it. Run as root. See tools/wsl/README.md.
#
# Packaged with writeShellApplication (set -euo pipefail, git/ssh/jq on PATH);
# nix and nixos-rebuild are the instance's own.
set -euo pipefail

usage() {
  cat <<'EOF'
usage: wsl-bootstrap --repo URL [options]

  --repo URL         git URL of the flake: https://..., ssh://..., git@host:owner/repo
  --user NAME        the instance's default user, created by NixOS-WSL
                     (default: wsl.defaultUser of the configuration; forced if given)
  --ref REF          branch or tag to check out (default: the remote's HEAD)
  --host ATTR        nixosConfigurations.<ATTR> of the repo to build; it must
                     be a NixOS-WSL system (default: the only one there is)
  --module ATTR      build nixosModules.<ATTR> of the repo on top of NixOS-WSL
                     and --nixpkgs instead (for repos without a WSL host)
  --hostname NAME    host name with --module (default: nixos)
  --dir PATH         where to clone (default: /home/<user>/<repo name>)
  --credential-helper PATH
                     a git credential helper for the instance's git from now
                     on, e.g. Windows' Git Credential Manager under /mnt/c
  --https            reach the repo's host over https even where the flake says
                     ssh (git+ssh://git@host/..., git@host:... inputs), now
                     and in later rebuilds (git's url.<https>.insteadOf)
  --fleetkit REF     flake ref of fleetkit (default: github:jeirslab/fleetkit/unstable)
  --nixpkgs REF      nixpkgs with --module (default: github:NixOS/nixpkgs/nixos-unstable)
  --nixos-wsl REF    NixOS-WSL with --module (default: github:nix-community/NixOS-WSL/main)
  --no-switch        write /etc/nixos and build, but do not switch
  --debug            trace every command (bash -x, with times), print the
                     environment and the files written, and have nix print
                     build logs and evaluation traces (-L --show-trace)
  --log FILE         also write everything printed to FILE (appended), e.g. a
                     path under /mnt/c to read from Windows. Tokens are
                     redacted from the screen and the file in both modes
  -h, --help

environment:
  FLEETKIT_GIT_TOKEN  token for an https repository (any forge); also handed to
                      nix as an access token for that host. Used for this run
                      only: nothing stores it.
  FLEETKIT_GIT_USER   user name sent with the token (default: oauth2)
EOF
}

die() {
  printf 'wsl-bootstrap: %s\n' "$*" >&2
  exit 1
}
log() {
  if [ "$debug" -eq 1 ]; then
    printf '==> [%(%T)T] %s\n' -1 "$*" >&2
  else
    printf '==> %s\n' "$*" >&2
  fi
}
valid_user() { [[ "$1" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "not a valid user name: $1"; }
# A Nix string literal.
nix_str() { jq -Rn --arg s "$1" '$s'; }

user=""
repo=""
ref=""
host=""
module=""
hostname_=""
dir=""
cred_helper=""
https=0
fleetkit="github:jeirslab/fleetkit/unstable"
nixpkgs="github:NixOS/nixpkgs/nixos-unstable"
nixos_wsl="github:nix-community/NixOS-WSL/main"
switch=1
debug=0
logfile=""
args=("$@")

while [ $# -gt 0 ]; do
  case "$1" in
    --user) user="${2:?}"; shift 2 ;;
    --repo) repo="${2:?}"; shift 2 ;;
    --ref) ref="${2:?}"; shift 2 ;;
    --host) host="${2:?}"; shift 2 ;;
    --module) module="${2:?}"; shift 2 ;;
    --hostname) hostname_="${2:?}"; shift 2 ;;
    --dir) dir="${2:?}"; shift 2 ;;
    --credential-helper) cred_helper="${2:?}"; shift 2 ;;
    --fleetkit) fleetkit="${2:?}"; shift 2 ;;
    --nixpkgs) nixpkgs="${2:?}"; shift 2 ;;
    --nixos-wsl) nixos_wsl="${2:?}"; shift 2 ;;
    --https) https=1; shift ;;
    --no-switch) switch=0; shift ;;
    --debug) debug=1; shift ;;
    --log) logfile="${2:?}"; shift 2 ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[ -n "$repo" ] || { usage >&2; die "--repo is required"; }

# Tokens out of what is shown and logged: the one handed in, and anything shaped like a GitHub token.
redact() {
  local t="${FLEETKIT_GIT_TOKEN:-}" line
  while IFS= read -r line || [ -n "$line" ]; do
    [ -z "$t" ] || line="${line//"$t"/<redacted>}"
    printf '%s\n' "$line"
  done | sed -E 's/(gh[pousr]_|github_pat_)[A-Za-z0-9_]+/\1<redacted>/g'
}

# --debug and --log: run again with everything (stdout, stderr, the trace) through redact, and
# with --log into the file too. stdin stays the terminal, for the SSH key prompt.
if { [ "$debug" -eq 1 ] || [ -n "$logfile" ]; } && [ -z "${_WSL_BOOTSTRAP_LOGGED:-}" ]; then
  export _WSL_BOOTSTRAP_LOGGED=1
  if [ -n "$logfile" ]; then
    mkdir -p "$(dirname "$logfile")"
    printf '\n===== wsl-bootstrap %s =====\n' "$(date -Is)" >>"$logfile"
  fi
  set +e
  if [ -n "$logfile" ]; then
    "$BASH" "$0" "${args[@]}" 2>&1 | redact | tee -a "$logfile"
  else
    "$BASH" "$0" "${args[@]}" 2>&1 | redact
  fi
  status=${PIPESTATUS[0]}
  if [ -n "$logfile" ]; then
    printf '===== exit %s =====\n' "$status" >>"$logfile"
    printf '==> log: %s\n' "$logfile" >&2
  fi
  exit "$status"
fi

nix_debug=()
if [ "$debug" -eq 1 ]; then
  nix_debug=(-L --show-trace)
  log "debug: wsl-bootstrap ${args[*]}"
  {
    echo "--- system"
    uname -a
    nixos-version 2>&1 || true
    nix --version 2>&1 || true
    git --version 2>&1 || true
    id
    echo "WSL_DISTRO_NAME=${WSL_DISTRO_NAME:-} WSL_INTEROP=${WSL_INTEROP:-}"
    echo "token given: $([ -n "${FLEETKIT_GIT_TOKEN:-}" ] && echo yes || echo no), user: ${FLEETKIT_GIT_USER:-}"
    echo "--- disk and memory"
    df -h / /nix /tmp 2>&1 || true
    free -m 2>&1 || true
    echo "--- /etc/wsl.conf"
    cat /etc/wsl.conf 2>&1 || true
    echo
    echo "--- network"
    getent hosts github.com 2>&1 || echo "github.com does not resolve"
    echo "---"
  } >&2
  PS4='+ [\t] ${LINENO}: '
  set -x
fi
[ "$(id -u)" -eq 0 ] || die "run as root (wsl -d NixOS -u root ...)"
[ -z "$host" ] || [ -z "$module" ] || die "--host and --module are exclusive"
[ -z "$user" ] || valid_user "$user"
user_forced="$user"
[ -z "$cred_helper" ] || [ -x "$cred_helper" ] || log "warning: $cred_helper is not executable here (yet)"
[ -n "${WSL_DISTRO_NAME:-}" ] || [ -e /etc/wsl.conf ] || log "warning: this does not look like WSL"

# Flakes, whatever the instance's configuration says yet.
NIX_CONFIG="experimental-features = nix-command flakes${NIX_CONFIG:+
$NIX_CONFIG}"
export NIX_CONFIG
export GIT_TERMINAL_PROMPT=0

# --- the repository -----------------------------------------------------------

repo_name="$(basename "${repo%/}")"
repo_name="${repo_name%.git}"
repo_name="${repo_name##*:}"
[ -n "$repo_name" ] || die "cannot name the repository from $repo"

# The host part of the URL: https://h/..., ssh://u@h:p/..., u@h:path.
case "$repo" in
  *://*) repo_host="${repo#*://}"; repo_host="${repo_host%%/*}"; repo_host="${repo_host#*@}"; repo_host="${repo_host%%:*}" ;;
  *@*:*) repo_host="${repo#*@}"; repo_host="${repo_host%%:*}" ;;
  *) repo_host="" ;;
esac
case "$repo" in
  http://* | https://*) is_ssh=0 ;;
  ssh://* | *@*:*) is_ssh=1 ;;
  *) is_ssh=0 ;;
esac

[ "$https" -eq 0 ] || [ -n "$repo_host" ] || die "--https needs a URL with a host"
[ "$https" -eq 0 ] || is_ssh=0

# Git configuration for every git this run starts, the ones nix runs to fetch
# the flake's git inputs included (GIT_CONFIG_COUNT: nothing is written).
git_cfg=()
if [ -n "${FLEETKIT_GIT_TOKEN:-}" ]; then
  export FLEETKIT_GIT_USER="${FLEETKIT_GIT_USER:-oauth2}"
  # The token stays in the environment: never in a URL, argv or .git/config.
  # shellcheck disable=SC2016
  git_cfg+=(credential.helper "" credential.helper '!f() { test "$1" = get || exit 0; echo "username=$FLEETKIT_GIT_USER"; echo "password=$FLEETKIT_GIT_TOKEN"; }; f')
  if [ -n "$repo_host" ]; then
    NIX_CONFIG="$NIX_CONFIG
access-tokens = $repo_host=$FLEETKIT_GIT_TOKEN"
  fi
elif [ -n "$cred_helper" ]; then
  git_cfg+=(credential.helper "" credential.helper "\"$cred_helper\"")
fi
if [ "$https" -eq 1 ]; then
  # The flake's ssh inputs on the same host (git+ssh://git@host/..., git@host:...) over https.
  git_cfg+=("url.https://$repo_host/.insteadOf" "ssh://git@$repo_host/" "url.https://$repo_host/.insteadOf" "git@$repo_host:")
fi
n=0
for ((i = 0; i < ${#git_cfg[@]}; i += 2)); do
  export "GIT_CONFIG_KEY_$n=${git_cfg[i]}" "GIT_CONFIG_VALUE_$n=${git_cfg[i + 1]}"
  n=$((n + 1))
done
export GIT_CONFIG_COUNT="$n"

if [ "$is_ssh" -eq 1 ]; then
  # Root's own key, for the clone only; the user's SSH setup is the
  # configuration's business.
  key=/root/.ssh/wsl-bootstrap_ed25519
  mkdir -p /root/.ssh
  chmod 700 /root/.ssh
  if [ ! -f "$key" ]; then
    log "creating an SSH key for the clone ($key)"
    ssh-keygen -q -t ed25519 -N "" -C "wsl-bootstrap@$(cat /proc/sys/kernel/hostname)" -f "$key"
  fi
  export GIT_SSH_COMMAND="ssh -i $key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o BatchMode=yes"
fi

remote() { git "$@"; }

# Reachable? For SSH, ask for the key to be added (a deploy key or an
# account's key, on whichever forge) and try again.
probe="$(mktemp -d)"
trap 'rm -rf "$probe"' EXIT
tries=0
until remote ls-remote --symref "$repo" HEAD >"$probe/head" 2>"$probe/err"; do
  tries=$((tries + 1))
  cat "$probe/err" >&2
  if [ "$is_ssh" -eq 1 ] && [ -t 0 ] && [ "$tries" -le 5 ]; then
    printf '\nAdd this public key to %s (a read-only deploy key is enough):\n\n  %s\n\n' \
      "${repo_host:-the forge}" "$(cat "$key.pub")" >&2
    printf 'Press Enter once it is added (Ctrl-C to stop)\n' >&2
    read -r _
  elif [ "$is_ssh" -eq 0 ] && [ -z "${FLEETKIT_GIT_TOKEN:-}" ] && [ -z "$cred_helper" ]; then
    die "cannot read $repo; a private https repository needs FLEETKIT_GIT_TOKEN or --credential-helper"
  else
    die "cannot read $repo"
  fi
done

default_branch="$(sed -n 's|^ref: refs/heads/\([^[:space:]]*\)[[:space:]]*HEAD$|\1|p' "$probe/head")"
ref="${ref:-$default_branch}"
[ -n "$ref" ] || die "the remote has no HEAD; pass --ref"
remote ls-remote --exit-code "$repo" "$ref" >/dev/null || die "$repo has no ref $ref"
log "repository $repo at $ref"

# A re-run without --dir/--user reuses the checkout of the last run, when it is
# of the same repository.
if [ -z "$dir" ] && [ -z "$user" ] && [ -r /etc/nixos/wsl-bootstrap.env ]; then
  prev_dir="$(sed -n 's/^dir=//p' /etc/nixos/wsl-bootstrap.env)"
  if [ -n "$prev_dir" ] && [ -d "$prev_dir/.git" ] \
    && [ "$(git -c safe.directory="$prev_dir" -C "$prev_dir" remote get-url origin 2>/dev/null)" = "$repo" ]; then
    dir="$prev_dir"
    log "reusing $dir"
  fi
fi

# Until the user is known (it may come from the configuration), clone to a
# staging directory and move the checkout home afterwards.
if [ -n "$dir" ]; then
  work="$dir"
elif [ -n "$user" ]; then
  work="/home/$user/$repo_name"
else
  work="/var/tmp/wsl-bootstrap/$repo_name"
fi
mkdir -p "$(dirname "$work")"
if [ -d "$work/.git" ]; then
  log "$work exists; fetching (the checkout is left as it is)"
  remote -C "$work" fetch origin "$ref"
else
  [ ! -e "$work" ] || die "$work exists and is not a git checkout"
  remote clone --branch "$ref" "$repo" "$work"
fi

# --- which configuration ------------------------------------------------------

# Nix (libgit2) refuses a checkout root does not own, except one owned by SUDO_UID: a
# re-run against the user's own checkout reads it as `sudo` would.
own_checkout() {
  local uid
  uid="$(stat -c %u "$1")"
  if [ "$uid" != 0 ]; then export SUDO_UID="$uid"; else unset SUDO_UID; fi
}
own_checkout "$work"
target="git+file://$work"
attr_names() {
  nix eval "${nix_debug[@]}" --json "$target#$1" --apply builtins.attrNames 2>/dev/null | jq -r '.[]' || true
}

if [ -n "$module" ]; then
  attr_names nixosModules | grep -qxF "$module" \
    || die "$repo has no nixosModules.$module (it has: $(attr_names nixosModules | tr '\n' ' '))"
  sys_host="${hostname_:-nixos}"
  user="${user:-nixos}"
  log "building nixosModules.$module on NixOS-WSL as $sys_host"
else
  if [ -z "$host" ]; then
    # nixosConfigurations that are NixOS-WSL systems (evaluates every system a little).
    # shellcheck disable=SC2016
    pick='cs: builtins.filter (n: (builtins.tryEval (cs.${n}.config.wsl.enable or false)).value == true) (builtins.attrNames cs)'
    mapfile -t wsl_hosts < <(nix eval "${nix_debug[@]}" --json "$target#nixosConfigurations" --apply "$pick" | jq -r '.[]')
    case "${#wsl_hosts[@]}" in
      1) host="${wsl_hosts[0]}" ;;
      0) die "$repo has no NixOS-WSL nixosConfigurations (wsl.enable); pass --module ATTR to build a module on NixOS-WSL (modules: $(attr_names nixosModules | tr '\n' ' '))" ;;
      *) die "several NixOS-WSL hosts in $repo, pass --host: ${wsl_hosts[*]}" ;;
    esac
  else
    [ "$(nix eval "${nix_debug[@]}" --json "$target#nixosConfigurations" --apply "cs: cs.\"$host\".config.wsl.enable or false")" = true ] \
      || die "nixosConfigurations.$host is missing or not a NixOS-WSL system (wsl.enable)"
  fi
  sys_host="$(nix eval "${nix_debug[@]}" --raw "$target#nixosConfigurations.$host.config.networking.hostName")"
  sys_host="${sys_host:-$host}"
  if [ -z "$user" ]; then
    user="$(nix eval "${nix_debug[@]}" --raw "$target#nixosConfigurations.$host.config.wsl.defaultUser")"
    log "default user from the configuration: $user"
  fi
  log "building nixosConfigurations.$host (host name $sys_host)"
fi
valid_user "$user"
home="/home/$user"

dir="${dir:-$home/$repo_name}"
if [ "$work" != "$dir" ]; then
  [ ! -e "$dir" ] || die "$dir exists; pass --dir"
  mkdir -p "$(dirname "$dir")"
  mv "$work" "$dir"
  rmdir "$(dirname "$work")" 2>/dev/null || true
fi
own_checkout "$dir"
target="git+file://$dir"

# --- /etc/nixos ---------------------------------------------------------------

marker="# generated by fleetkit wsl-bootstrap"
if [ -e /etc/nixos/flake.nix ] && ! grep -qF "$marker" /etc/nixos/flake.nix; then
  backup="/etc/nixos.before-wsl-bootstrap.$(date +%s)"
  log "moving the existing /etc/nixos to $backup"
  mv /etc/nixos "$backup"
fi
mkdir -p /etc/nixos

local_lines=""
if [ -n "$user_forced" ]; then
  local_lines+="  wsl.defaultUser = lib.mkForce $(nix_str "$user_forced");
"
fi
if [ -n "$cred_helper" ]; then
  local_lines+="  # Windows programs run from Linux (the helper is a .exe); NixOS-WSL leaves it off.
  wsl.interop.register = lib.mkDefault true;
  # git asks this helper (e.g. Windows' Git Credential Manager) for credentials.
  programs.git.config.credential.helper = toString (pkgs.writeShellScript \"wsl-credential-helper\" ''
    exec $(nix_str "$cred_helper") \"\$@\"
  '');
"
fi
if [ "$https" -eq 1 ]; then
  local_lines+="  # The flake's ssh inputs on $repo_host over https (wsl-bootstrap --https).
  programs.git.config.url.$(nix_str "https://$repo_host/").insteadOf = [ $(nix_str "ssh://git@$repo_host/") $(nix_str "git@$repo_host:") ];
"
fi

cat >/etc/nixos/local.nix <<EOF
$marker: the instance's own settings, from its arguments.
{ lib, pkgs, ... }:
{
${local_lines}  programs.git.enable = lib.mkDefault true;
  # Root builds the user's checkout.
  programs.git.config.safe.directory = [ $(nix_str "$dir") ];
  # Rebuild from the checkout as it is (uncommitted changes to tracked files included).
  environment.systemPackages = [
    (pkgs.writeShellScriptBin "wsl-rebuild" ''
      set -e
      sudo nix flake update target --flake /etc/nixos
      sudo nixos-rebuild "''\${1:-switch}" --flake /etc/nixos#$sys_host
    '')
  ];
}
EOF

if [ -n "$module" ]; then
  cat >/etc/nixos/flake.nix <<EOF
$marker: nixosModules.$module of $repo on NixOS-WSL.
# Rebuild with \`wsl-rebuild\`; re-run wsl-bootstrap to change what it points at.
{
  inputs = {
    target.url = $(nix_str "$target");
    fleetkit.url = $(nix_str "$fleetkit");
    nixpkgs.url = $(nix_str "$nixpkgs");
    nixos-wsl.url = $(nix_str "$nixos_wsl");
    nixos-wsl.inputs.nixpkgs.follows = "nixpkgs";
  };
  outputs =
    { nixpkgs, nixos-wsl, fleetkit, target, ... }:
    {
      nixosConfigurations.$(nix_str "$sys_host") = nixpkgs.lib.nixosSystem {
        modules = [
          nixos-wsl.nixosModules.default
          fleetkit.nixosModules.wsl
          target.nixosModules.$(nix_str "$module")
          ./local.nix
          ({ lib, ... }: {
            wsl.enable = true;
            wsl.defaultUser = lib.mkDefault $(nix_str "$user");
            networking.hostName = lib.mkDefault $(nix_str "$sys_host");
            nixpkgs.hostPlatform = lib.mkDefault "$(uname -m)-linux";
            system.stateVersion = lib.mkDefault "$(nixos-version | cut -c1-5)";
          })
        ];
      };
    };
}
EOF
else
  cat >/etc/nixos/flake.nix <<EOF
$marker: nixosConfigurations.$host of $repo.
# Rebuild with \`wsl-rebuild\`; re-run wsl-bootstrap to change what it points at.
{
  inputs = {
    target.url = $(nix_str "$target");
    fleetkit.url = $(nix_str "$fleetkit");
  };
  outputs =
    { fleetkit, target, ... }:
    {
      nixosConfigurations.$(nix_str "$sys_host") = target.nixosConfigurations.$(nix_str "$host").extendModules {
        modules = [
          fleetkit.nixosModules.wsl
          ./local.nix
        ];
      };
    };
}
EOF
fi

rm -f /etc/nixos/flake.lock
printf 'user=%s\ndir=%s\nhost=%s\n' "$user" "$dir" "$sys_host" >/etc/nixos/wsl-bootstrap.env
if [ "$debug" -eq 1 ]; then
  for f in /etc/nixos/flake.nix /etc/nixos/local.nix /etc/nixos/wsl-bootstrap.env; do
    printf -- '--- %s\n' "$f" >&2
    cat "$f" >&2
    echo >&2
  done
fi

log "building /etc/nixos#$sys_host"
if [ "$switch" -eq 0 ]; then
  nixos-rebuild build "${nix_debug[@]}" --flake "/etc/nixos#$sys_host"
  rm -f result
  log "built; not switched (--no-switch)"
  exit 0
fi

if ! nixos-rebuild switch "${nix_debug[@]}" --flake "/etc/nixos#$sys_host"; then
  log "switch failed; making it the boot generation instead (applies on the next start)"
  nixos-rebuild boot "${nix_debug[@]}" --flake "/etc/nixos#$sys_host"
fi

# Lock the checkout again with the nix of the system just built: Nix versions can
# hash the same git tree differently (submodules), and later rebuilds use that one.
if [ -x /run/current-system/sw/bin/nix ]; then
  /run/current-system/sw/bin/nix flake update target --flake /etc/nixos >/dev/null 2>&1 \
    || log "warning: could not re-lock /etc/nixos with the new nix (wsl-rebuild does it)"
fi

mkdir -p "$home"
if id "$user" >/dev/null 2>&1; then
  chown -R "$user:$(id -gn "$user")" "$home"
else
  log "$user appears on the next start; then: chown -R $user:users $home"
fi

# One generation is enough here.
nix-collect-garbage -d >/dev/null 2>&1 || true

log "done. Restart the instance (wsl.exe -t \$WSL_DISTRO_NAME) so $user is the default user."
