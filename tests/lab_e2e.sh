#!/usr/bin/env bash
# The deploy runner on a real, scratch Proxmox: creates a container and a VM
# of a made-up estate (tests/lab) from images built here, then deploys releases
# onto them with --prove: a good one stays, one that is broken without any
# command failing goes back, one that cuts the guests off comes back by itself.
#
#   LAB_HOST=<address> tests/lab_e2e.sh up|good|broken|cutoff|down|all
#
#   LAB_SSH_KEY    a private key that is root on the node (default ~/.ssh/id_ed25519)
#   LAB_NET        a /24 on LAB_BRIDGE that the node routes, .1 the node (default 10.60.0)
#   LAB_BRIDGE     default vmbr1
#   LAB_DATASTORE  an LVM-thin storage (default local-lvm)
#   LAB_DIR        where the estate, its state and its keys are kept between
#                  steps (default ${XDG_CACHE_HOME:-~/.cache}/fleetkit-lab)
#
# It uses the VM ids 9101 and 9102 and the API token root@pam!fleetkit-lab, and
# nothing else of the node. Not a gate: it needs that node.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
: "${LAB_HOST:?the address of a Proxmox node made for trials}"
KEY="${LAB_SSH_KEY:-$HOME/.ssh/id_ed25519}" NET="${LAB_NET:-10.60.0}" BRIDGE="${LAB_BRIDGE:-vmbr1}"
STORE="${LAB_DATASTORE:-local-lvm}" D="${LAB_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/fleetkit-lab}"
E="$D/estate"
mkdir -p "$E/secrets" && chmod 700 "$D"

cat >"$D/ssh_config" <<CFG
Host *
  IdentityFile $KEY
  IdentitiesOnly yes
  UserKnownHostsFile $D/known_hosts
  StrictHostKeyChecking accept-new
Host $NET.*
  ProxyCommand ssh -F $D/ssh_config -W %h:%p root@$LAB_HOST
CFG
node() { ssh -F "$D/ssh_config" -o BatchMode=yes "root@$LAB_HOST" "$@" </dev/null; }
say() { printf '\n== %s\n' "$*"; }

estate() { # <release>: the estate repo at that release
  rm -rf "$E/lab" && cp -r "$ROOT/tests/lab" "$E/lab"
  cat >"$E/flake.nix" <<NIX
{
  inputs.fleetkit.url = "git+file://$ROOT";
  outputs = { self, fleetkit, ... }:
    let
      inherit (fleetkit.inputs) nixpkgs;
      pkgs = import nixpkgs { system = "x86_64-linux"; };
      runs = release: [ { _module.args = { inherit release; }; } ];
      fleet = images: fleetkit.lib.fleet { modules = [ (import ./lab/estate.nix {
        lab = { host = "$LAB_HOST"; node = "$NODE"; net = "$NET"; bridge = "$BRIDGE"; datastore = "$STORE"; key = "$(cut -d' ' -f1-2 "$KEY.pub")"; inherit images; };
      }) ]; };
      first = fleetkit.lib.mkSystems { fleet = fleet { ct = "/nix/store/none"; vm = "/nix/store/none"; }; estate = "trial"; modules = runs "first"; inherit nixpkgs; };
      now = fleet { ct = "$D/images/ct.tar.xz"; vm = "$D/images/vm.qcow2"; };
    in {
      images.ct = first.box.config.system.build.tarball;
      images.vm = import (nixpkgs + "/nixos/lib/make-disk-image.nix") {
        inherit pkgs; inherit (pkgs) lib; inherit (first.machine) config;
        format = "qcow2"; partitionTableType = "legacy"; diskSize = "auto"; copyChannel = false;
      };
      pulumi = fleetkit.lib.pulumi.stacks {
        fleet = now;
        modules = [ ({ fleetkit, ... }: {
          imports = [ (fleetkit.lib.pulumi.fromModel { estate = "trial"; }) ];
          stacks.trial-guests.backend = { type = "local"; path = "guests"; };
        }) ];
      };
      hives.trial = fleetkit.lib.mkHive { fleet = now; estate = "trial"; modules = runs "$1"; inherit nixpkgs; };
    };
}
NIX
  [[ -d $E/.git ]] || git -C "$E" init -q
  git -C "$E" add -A
  nix flake update --flake "$E" 2>/dev/null
  git -C "$E" add -A
}

fk() { # fleetkit, with the lab's own keys and nothing of the caller's
  env -u PULUMI_BACKEND_URL SSH_CONFIG_FILE="$D/ssh_config" SOPS_AGE_KEY_FILE="$D/age.key" PULUMI_CONFIG_PASSPHRASE=lab \
    PULUMI_HOME="$D/pulumi-home" "$FK" --flake "$E" --state-dir "$D/state" "$@"
}
page() { node "curl -s -m 3 http://$NET.$1/ || echo nothing"; }
expect() { # <what the page must say>
  local g
  for g in 21 22; do
    [[ $(page $g) == "$1" ]] || { echo "FAIL: $NET.$g says '$(page $g)', not '$1'"; exit 1; }
    echo "$NET.$g says $1"
  done
}
outcome() { # <release> <the state every node must have>
  say "release $1: every guest must end $2"
  estate "$1"
  fk deploy trial --no-infra --prove --json >"$D/$1.jsonl" 2>"$D/$1.err" || true
  jq -r 'select(.kind == "node" or .kind == "proven") | "\(.ts | floor | todate) \(.node) \(.kind) \(.state) \(.detail)"' "$D/$1.jsonl"
  jq -s -e --arg s "$2" 'map(select(.kind == "proven")) | length == 2 and all(.state == $s)' "$D/$1.jsonl" >/dev/null \
    || { tail -n 5 "$D/$1.err"; echo "FAIL: $1 did not end $2"; exit 1; }
}

up() {
  say "images"
  mkdir -p "$D/images"
  estate first
  nix build "$E#images.ct" -o "$D/images/ct" &
  nix build "$E#images.vm" -o "$D/images/vm" &
  wait %1
  wait %2
  cp -fL "$D"/images/ct/tarball/*.tar.xz "$D/images/ct.tar.xz"
  cp -fL "$D"/images/vm/*.qcow2 "$D/images/vm.qcow2"
  say "a token for this run"
  [[ -f $D/age.key ]] || age-keygen -o "$D/age.key" 2>/dev/null
  node 'pveum user token remove root@pam fleetkit-lab >/dev/null 2>&1; pveum user token add root@pam fleetkit-lab --privsep 0 --output-format json' \
    | jq '{token: "\(."full-tokenid")=\(.value)"}' \
    | sops encrypt --age "$(age-keygen -y "$D/age.key")" --input-type json --output-type json --filename-override tf.json /dev/stdin >"$E/secrets/tf.json"
  git -C "$E" add -A
  say "create the container and the VM"
  ssh-add -q "$KEY"
  fk deploy trial --no-nixos --allow-create box --allow-create machine >"$D/up.log" 2>&1 || { tail -n 25 "$D/up.log"; exit 1; }
  for _ in $(seq 60); do [[ $(page 21)$(page 22) == firstfirst ]] && break; sleep 2; done
  expect first
}
down() {
  say "remove what this test made"
  node 'for i in 9101; do pct status $i >/dev/null 2>&1 && [ "$(pct config $i | sed -n "s/^hostname: //p")" = box ] && { pct stop $i; pct destroy $i --purge; }; done
        for i in 9102; do qm status $i >/dev/null 2>&1 && [ "$(qm config $i | sed -n "s/^name: //p")" = machine ] && { qm stop $i; qm destroy $i --purge; }; done
        rm -f /var/lib/vz/template/cache/fleetkit-lab.tar.xz /var/lib/vz/import/fleetkit-lab.qcow2
        pveum user token remove root@pam fleetkit-lab' >/dev/null 2>&1 || true
  rm -rf "$E" "$D/images" "$D/state" "$D/pulumi-home" "$D/age.key" "$D/ssh_config" "$D/known_hosts"
}

FK="${FLEETKIT:-$(nix build --no-link --print-out-paths "$ROOT#fleetkit")/bin/fleetkit}"
NODE="$(node hostname)"
for step in "${@:-all}"; do
  case $step in
  up) up ;;
  good) outcome good healthy && expect good ;;
  broken) outcome broken rolled-back && expect "${AFTER:-good}" ;;
  cutoff) outcome cutoff rolled-back && expect "${AFTER:-good}" ;;
  down) down ;;
  all) up; outcome good healthy; expect good; outcome broken rolled-back; expect good; outcome cutoff rolled-back; expect good ;;
  *) echo "up, good, broken, cutoff, down or all" >&2; exit 2 ;;
  esac
done
echo PASS
