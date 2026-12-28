#!/usr/bin/env bash
# The deploy runner on a real, scratch Proxmox: creates a container and a VM
# of a made-up estate (tests/lab) from images built here, then deploys releases
# onto them with --prove: a good one stays, one that is broken without any
# command failing goes back, one that cuts the guests off comes back by itself.
#
#   LAB_HOST=<address> tests/lab_e2e.sh up|good|broken|cutoff|stage|promote|down|all
#
# `stage` tries every staging method (docs/staging.md) on the container: a good
# release passes, a broken one does not, and the container itself keeps its
# release, its process and its data all along.
#
#   LAB_SSH_KEY    a private key that is root on the node (default ~/.ssh/id_ed25519)
#   LAB_NET        a /24 on LAB_BRIDGE that the node routes, .1 the node (default 10.60.0)
#   LAB_BRIDGE     default vmbr1
#   LAB_STAGE_NET, LAB_STAGE_BRIDGE  the same for staged guests (default 10.61.0,
#                  vmbr2); the node must not route it to LAB_NET
#   LAB_DATASTORE  an LVM-thin storage (default local-lvm)
#   LAB_DIR        where the estate, its state and its keys are kept between
#                  steps (default ${XDG_CACHE_HOME:-~/.cache}/fleetkit-lab)
#
# It uses the VM ids 9101, 9102 and 9111 and the API token root@pam!fleetkit-lab, and
# nothing else of the node. Not a gate: it needs that node.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
: "${LAB_HOST:?the address of a Proxmox node made for trials}"
KEY="${LAB_SSH_KEY:-$HOME/.ssh/id_ed25519}" NET="${LAB_NET:-10.60.0}" BRIDGE="${LAB_BRIDGE:-vmbr1}"
STORE="${LAB_DATASTORE:-local-lvm}" D="${LAB_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/fleetkit-lab}"
STAGE_NET="${LAB_STAGE_NET:-10.61.0}" STAGE_BRIDGE="${LAB_STAGE_BRIDGE:-vmbr2}"
ID="${LAB_STAGE_ID:-9111}" # vmid of the staged guest, which also makes its address; another one can run beside it
E="$D/estate"
[[ $ID == 9111 ]] || E="$D/estate-$ID"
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

estate() { # <release> [staging method] [promotion mode]: the estate repo at that release
  [[ $E == "$D/estate" ]] || cp -r "$D/estate/secrets" "$E/"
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
        lab = { host = "$LAB_HOST"; node = "$NODE"; net = "$NET"; bridge = "$BRIDGE"; datastore = "$STORE"; key = "$(cut -d' ' -f1-2 "$KEY.pub")"; stageNet = "$STAGE_NET"; stageBridge = "$STAGE_BRIDGE"; staging = "${2:-none}"; promotion = ${3:-null}; stageId = $ID; inherit images; };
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
  rm -f "$E/flake.lock" # nix writes none for a checkout with uncommitted changes, and would keep an old one
  nix flake update --flake "$E" 2>/dev/null
  git -C "$E" add -A
}

fk() { # fleetkit, with the lab's own keys and nothing of the caller's
  env -u PULUMI_BACKEND_URL SSH_CONFIG_FILE="$D/ssh_config" SOPS_AGE_KEY_FILE="$D/age.key" PULUMI_CONFIG_PASSPHRASE=lab \
    PULUMI_HOME="$D/pulumi-home" "$FK" --flake "$E" --state-dir "${STATE:-$D/state}" "$@"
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

staged() { # <method> <release> <passed|failed>
  say "$1 with the release $2: it must have $3"
  estate "$2" "$1"
  fk stage trial --json >"$D/$1-$2-$ID.jsonl" 2>"$D/$1-$2-$ID.err" || true
  jq -r 'select(.stage == "staging") | "\(.ts | floor | todate) \(.kind) \(.detail // .state // .method // "")"' "$D/$1-$2-$ID.jsonl"
  [[ $(jq -r 'select(.stage == "staging" and (.kind == "passed" or .kind == "failed")) | .kind' "$D/$1-$2-$ID.jsonl") == "$3" ]] \
    || { tail -n 5 "$D/$1-$2-$ID.err"; echo "FAIL: $1 with $2 has not $3"; exit 1; }
}
gone() { node "[ ! -e /etc/pve/lxc/$ID.conf ]" || { echo "FAIL: the staged guest is still there"; exit 1; }; }
stage() {
  local m was now pid='ps -o pid=,lstart= -p $(lxc-info -n 9101 -pH)'
  was=$(page 21)
  node "pct exec 9101 -- /bin/sh -c 'echo kept >/var/lib/lab-data'; $pid" >"$D/pid"
  for m in ${METHODS:-throwaway copy clone}; do
    staged $m next passed; gone
    staged $m broken failed; gone
  done
  for m in ${KEEPING:-standing replica}; do
    staged $m next passed
    [[ $(node "curl -s -m 3 http://$STAGE_NET.$((ID - 9100))/") == next ]] || { echo "FAIL: the $m guest does not run beside production"; exit 1; }
    staged $m broken failed # in place, and it goes back
    [[ $(node "curl -s -m 3 http://$STAGE_NET.$((ID - 9100))/") == next ]] || { echo "FAIL: the $m guest did not go back"; exit 1; }
    node "pct stop $ID; pct destroy $ID --purge" >/dev/null
  done
  now=$(node "$pid")
  [[ $(page 21) == "$was" && $now == "$(cat "$D/pid")" ]] || { echo "FAIL: production changed: $(page 21), init $now"; exit 1; }
  echo "$NET.21 still says $was, and never restarted"
}

promoted() { # <release> <promotion mode, as Nix> <the status box must end in> [options]
  local out="$D/promote-$1" want=$3
  say "promote the release $1, declared $2${4:+, $4 $5}: box must end $want"
  estate "$1" clone "$2"
  fk deploy trial --no-infra --on box --promote ${4:+"$4" "$5"} --json >"$out.jsonl" 2>"$out.err" || true
  jq -r 'select(.stage == "staging" or .stage == "promotion" or .kind == "proven") | "\(.ts | floor | todate) \(.stage) \(.kind) \(.name // .detail // .why // "")"' "$out.jsonl"
  [[ $(jq -rs 'last | .nodes.box.state // "staging \(.staging.box.state)"' "$out.jsonl") == "$want" ]] \
    || { tail -n 5 "$out.err"; echo "FAIL: box did not end $want"; exit 1; }
}
snaps() { node "pct listsnapshot 9101 | grep -oE 'fleetkit_[0-9]{14}' || true"; }
promote() { # the same guest with data waits without `automatic` and is promoted with it, in place
  # What must stay: its data, its keys, its network card, and the running container itself.
  local same='pct exec 9101 -- /bin/sh -c "PATH=/run/current-system/sw/bin; cat /var/lib/lab-data /etc/machine-id /etc/ssh/ssh_host_ed25519_key.pub"; pct config 9101 | grep net0; ps -o pid=,lstart= -p $(lxc-info -n 9101 -pH)'
  node "pct exec 9101 -- /bin/sh -c 'echo kept >/var/lib/lab-data'; for s in \$(pct listsnapshot 9101 | grep -oE 'fleetkit_[0-9]{14}'); do pct delsnapshot 9101 \$s; done"
  local was before; was=$(page 21) before=$(node "$same")
  promoted next null waiting
  [[ $(page 21) == "$was" && -z $(snaps) ]] || { echo "FAIL: production changed while it waited"; exit 1; }
  promoted next '"automatic"' healthy
  [[ $(page 21) == next && $(snaps | wc -l) == 1 ]] || { echo "FAIL: $(page 21), snapshots: $(snaps)"; exit 1; }
  local first; first=$(snaps)
  promoted broken '"automatic"' "staging failed"
  [[ $(page 21) == next && $(snaps) == "$first" ]] || { echo "FAIL: a failed staging changed production"; exit 1; }
  promoted good null waiting
  promoted good null healthy --approve "$(jq -rs 'last | .nodes.box.approve' "$D/promote-good.jsonl")"
  [[ $(page 21) == good && $(snaps | wc -l) == 1 && $(snaps) != "$first" ]] || { echo "FAIL: $(page 21), snapshots: $(snaps)"; exit 1; }
  [[ $(node "$same") == "$before" ]] || { echo "FAIL: not the same guest any more"; diff <(echo "$before") <(node "$same"); exit 1; }
  echo "the same container, data, keys and address all along"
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
  node 'grep -qs "fleetkit staging of trial%2Fbox" /etc/pve/lxc/9111.conf && { pct stop 9111; pct destroy 9111 --purge; }
        for i in 9101; do pct status $i >/dev/null 2>&1 && [ "$(pct config $i | sed -n "s/^hostname: //p")" = box ] && { pct stop $i; pct destroy $i --purge; }; done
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
  stage) stage ;;
  staged:*) IFS=: read -r _ m r want <<<"$step"; staged "$m" "$r" "$want" ;; # one run of it
  promote) promote ;;
  down) down ;;
  all) up; outcome good healthy; expect good; outcome broken rolled-back; expect good; outcome cutoff rolled-back; expect good; stage; promote ;;
  *) echo "up, good, broken, cutoff, stage, promote, down or all" >&2; exit 2 ;;
  esac
done
echo PASS
