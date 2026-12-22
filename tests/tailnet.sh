#!/usr/bin/env bash
# The managed Tailscale tailnet (tailnets.<t>.oauthClient, lib/tailnet.nix) on
# tests/fixtures/tailnet-mini. Checks the render of "ts" exactly, its Pulumi
# program against the pinned schema (tests/pulumi.py), that both credentials are
# references, the adoption ids; that "plain" has no stack and is refused; and
# that each declaration of tests/cases-tailnet.json is refused with its message.
# Evaluation only. Prints one JSON line: {"tailnet":"pass"|"fail"}; exit 0 iff pass.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FIX="$ROOT/tests/fixtures/tailnet-mini"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
status=pass
fail() {
  echo "FAIL tailnet: $*" >&2
  status=fail
}
render() { # fn estate [module]
  nix eval --impure --json "$ROOT#lib" --apply "l: l.$1 {
    fleet = l.fleet { modules = [ $FIX ${3:-} ]; };
    estate = \"$2\";
  }"
}

if render internal.tailnet ts >"$TMP/tf.json" && render mkTailnetPulumi ts >"$TMP/p.json"; then
  python3 "$ROOT/tests/pulumi.py" "$TMP/p.json" "$TMP/tf.json" || fail "the program does not match the schema or the render"
  python3 - "$TMP/tf.json" "$TMP/p.json" >&2 <<'PY' || fail "render"
import json, sys
tf, p = (json.load(open(f)) for f in sys.argv[1:])
policy = json.loads(tf["resource"]["tailscale_acl"]["policy"].pop("acl").replace("$${", "${"))
assert policy == {
    "tagOwners": {"tag:server": ["autogroup:admin"]},
    "acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}],
    "postures": {"posture:x": ["custom:v == '${a}'"]},
}, policy
assert tf["resource"] == {
    "tailscale_acl": {"policy": {}},  # neither overwrite_existing_content nor reset_acl_on_destroy
    "tailscale_device_tags": {"tags-web-1": {
        "device_id": "${data.tailscale_device.web-1.node_id}", "tags": ["tag:server"],
        "depends_on": ["tailscale_acl.policy"]}},
    "tailscale_dns_split_nameservers": {
        "split-lab-example-org": {"domain": "lab.example.org", "nameservers": ["192.0.2.53"]},
        "split-six-example-org": {"domain": "six.example.org", "nameservers": ["2001:db8::53"]}},
}, tf["resource"]
assert tf["provider"] == {"tailscale": {
    "oauth_client_id": '${data.sops_file.net.data["tailscale.client_id"]}',
    "oauth_client_secret": '${data.sops_file.net.data["tailscale.client_secret"]}'}}, tf["provider"]
assert tf["data"] == {"sops_file": {"net": {"source_file": "secrets/net.yaml"}},
                      "tailscale_device": {"web-1": {"name": "web-1.example.ts.net"}}}, tf["data"]
assert p["name"] == "ts-tailnet", p["name"]
PY
else
  fail "the estate ts does not render"
fi

out=$(nix eval --impure --json --expr "
  let
    kit = builtins.getFlake (toString $ROOT);
    s = kit.lib.pulumi.stacks {
      fleet = kit.lib.fleet { modules = [ $FIX ]; };
      modules = map (estate: kit.lib.pulumi.fromModel { inherit estate; tailnet = true; }) [ \"ts\" \"plain\" ];
    };
  in {
    names = builtins.attrNames s;
    ids = s.ts-tailnet.adoptIds;
    ask = builtins.attrNames s.ts-tailnet.adoptUnresolved;
    file = builtins.isString s.ts-tailnet.file;
  }")
[[ $out == '{"ask":["tags-web-1"],"file":true,"ids":{"policy":"acl","split-lab-example-org":"lab.example.org","split-six-example-org":"six.example.org"},"names":["ts-tailnet"]}' ]] \
  || fail "stacks: $out"

refused() { # name expect estate module
  if render mkTailnetPulumi "$3" "${4:-}" >/dev/null 2>"$TMP/err"; then
    fail "$1: evaluated, but must be refused"
  elif ! grep -Eq -- "$2" "$TMP/err"; then
    fail "$1: the error does not mention /$2/"
    tail -n 6 "$TMP/err" >&2
  fi
}
refused plain "none sets oauthClient" plain
n=0
while IFS=$'\t' read -r name expect module; do
  n=$((n + 1))
  echo "{ lib, ... }: { fleet.estates.ts.tailnets.main = { $module }; }" >"$TMP/$name.nix"
  refused "$name" "$expect" ts "$TMP/$name.nix"
done < <(python3 -c '
import json, sys
for c in json.load(open(sys.argv[1]))["negative"]:
    print(c["name"], c["expect"], c["module"], sep="\t")' "$ROOT/tests/cases-tailnet.json")
[[ $n -gt 0 ]] || fail "no negative case was read"
cat >"$TMP/second.nix" <<'NIX'
_: {
  fleet.estates.ts.tailnets.two = {
    kind = "tailscale";
    suffix = "two.ts.net";
    apiKeyRef = "sops:ts/net#tailscale/api_key";
    oauthClient = {
      idRef = "sops:ts/net#tailscale/client_id";
      secretRef = "sops:ts/net#tailscale/client_secret";
    };
  };
}
NIX
refused second "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["second"]["expect"])' "$ROOT/tests/cases-tailnet.json")" ts "$TMP/second.nix"

printf '{"tailnet":"%s"}\n' "$status"
[[ $status == pass ]]
