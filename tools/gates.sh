#!/usr/bin/env bash
# fleetkit gates: parse, eval, lint, fidelity. Evaluation only; nothing is
# built. Human detail goes to stderr; stdout carries exactly one JSON line:
#   {"parse":"pass|fail","eval":"pass|fail","lint":"pass|fail","fidelity":"pass|fail","ok":true|false}
# Exit 0 iff ok. The schema is checked against real data by the gates of the
# estate repo that consumes it (negative cases, parity).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WF="$ROOT/.fleet/wf"
NIXPKGS="github:NixOS/nixpkgs/b5aa0fbd538984f6e3d201be0005b4463d8b09f8"
mkdir -p "$WF"
cd "$ROOT" || exit 2

log() { printf '%s\n' "$*" >&2; }

# Flake evaluation only sees tracked files.
flock "$WF/git.lock" git -C "$ROOT" add -A >&2 || log "gates: git add failed"

mapfile -t NIXFILES < <(git -C "$ROOT" ls-files '*.nix')

parse=pass
for f in "${NIXFILES[@]}"; do
  if ! nix-instantiate --parse "$f" >/dev/null 2>"$WF/parse.err"; then
    parse=fail
    log "parse: FAIL $f"
    cat "$WF/parse.err" >&2
  fi
done
log "parse: $parse (${#NIXFILES[@]} files)"

# The schema with no data must evaluate and describe itself, and the
# deploy entry points must work on the fixture.
eval_=pass
if ! nix eval --json .#fleet.report >/dev/null 2>"$WF/eval.err"; then
  eval_=fail
  log "eval: FAIL"
  tail -n 40 "$WF/eval.err" >&2
fi
# mkHive and mkSystems on the hive-mini fixture (evaluation only).
if ! bash tests/hive.sh >&2; then
  eval_=fail
  log "eval: tests/hive.sh FAIL"
fi
# How guests are staged (modules/staging.nix), and each refusal of a method.
if ! bash tests/staging.sh >&2; then
  eval_=fail
  log "eval: tests/staging.sh FAIL"
fi
# nixosModules.fleetkit-server: every option described, the API tokens rendered
# to the file the server reads, no token value through the store.
if ! bash tests/fleetkit_server.sh >&2; then
  eval_=fail
  log "eval: tests/fleetkit_server.sh FAIL"
fi
log "eval: $eval_"

lint=pass
if ! nix shell "$NIXPKGS#statix" "$NIXPKGS#deadnix" -c bash -c '
  rc=0
  statix check . >&2 || rc=1
  deadnix --fail "$@" >&2 || rc=1
  exit $rc
' lint "${NIXFILES[@]}"; then
  lint=fail
fi
for t in tests/loose_blocks.sh tests/sops_config.sh tests/sops_config_multi.sh "tools/hooks/secrets-scan.sh --all" tests/secrets_scan_selftest.sh; do
  # shellcheck disable=SC2086
  if ! bash $t >&2; then
    lint=fail
    log "lint: $t FAIL"
  fi
done
log "lint: $lint"

# Every guest option path is mapped to a provider argument that exists in the
# pinned bpg/proxmox schema (docs/guest-provider-map.md), and so is the
# terraform rendered from the fixture (tests/terraform.sh), and the GitHub
# terraform against the pinned integrations/github schema (tests/github.sh);
# the GitHub App manifest renders for every tier selection (tests/github_app.sh);
# the workflow caller renders, parses and refuses a non-SHA ref (tests/workflow_caller.sh);
# the GitHub App bootstrap tool runs against a fake API and sops.
fidelity=pass
python3 tests/guest_fidelity.py --gate >&2 || fidelity=fail
bash tests/terraform.sh >&2 || fidelity=fail
bash tests/github.sh >&2 || fidelity=fail
bash tests/github_app.sh >&2 || fidelity=fail
bash tests/workflow_caller.sh >&2 || fidelity=fail
python3 tests/github_app_bootstrap.py >&2 || fidelity=fail
python3 tests/deploy_key.py >&2 || fidelity=fail
# Experimental: the same renders as Pulumi programs, against the pinned
# Pulumi schemas (tests/pulumi.sh; offline). tests/pulumi_preview.sh is the
# networked end-to-end check and is not a gate.
bash tests/pulumi.sh >&2 || fidelity=fail
bash tests/pulumi_nix.sh >&2 || fidelity=fail
# Estate add-ons: an estate that switches none on renders nothing of them; the
# Ansible add-on's playbooks against the pinned ansible/ansible schema and
# after their guests, and each bad declaration of tests/cases-addons.json
# refused (tests/addons.sh).
bash tests/addons.sh >&2 || fidelity=fail
# The Google add-on (addons.google): google_project_service per declared API,
# the credential a sops reference, the stack <estate>-google only for an estate
# that switches it on, each bad declaration of tests/cases-google.json refused
# (tests/google.sh).
bash tests/google.sh >&2 || fidelity=fail
# The managed Tailscale tailnet (tailnets.<t>.oauthClient): policy, machine tags
# and split DNS, the stack <estate>-tailnet only for an estate that has one
# (tests/tailnet.sh).
bash tests/tailnet.sh >&2 || fidelity=fail
# NixOS-module add-ons (addons/nix, nixosModules.addons): off changes nothing,
# on renders services.tailscale, the cert unit and timer, the Headscale settings.
bash tests/nix-addons.sh >&2 || fidelity=fail
# The secret roots an estate's flake declares, read the runner's way from
# checkouts of two commits (a flake input each; path inputs, evaluation only).
bash tests/pulumi_secret_roots.sh >&2 || fidelity=fail
# The runner's guest list (what its guard gates) covers every VM and container
# type of the pinned provider: a provider bump cannot fail open.
python3 tests/guest_types.py >&2 || fidelity=fail
# ADR-0009, ADR-0017: the secrets utility: the registry schema and every
# assertion message, the data template, nixosModules.secrets, and a data
# repository end to end with keys generated and thrown away (tests/secrets.sh).
nix shell "$NIXPKGS#sops" "$NIXPKGS#age" "$NIXPKGS#ssh-to-age" "$NIXPKGS#ripgrep" \
  "$NIXPKGS#openssh" "$NIXPKGS#git" "$NIXPKGS#python3" -c bash tests/secrets.sh >&2 || fidelity=fail
log "fidelity: $fidelity"

ok=false
[[ $parse == pass && $eval_ == pass && $lint == pass && $fidelity == pass ]] && ok=true
printf '{"parse":"%s","eval":"%s","lint":"%s","fidelity":"%s","ok":%s}\n' "$parse" "$eval_" "$lint" "$fidelity" "$ok"
[[ $ok == true ]]
