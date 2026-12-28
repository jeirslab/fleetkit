#!/usr/bin/env bash
# Staging (modules/staging.nix, docs/staging.md) on tests/fixtures/staging-mini,
# an estate of made-up names that stages a guest with every method. Checks that
#   - each method is accepted where the storage and the target offer it, and
#     the hive carries the plan the runner reads;
#   - each case of tests/cases-staging.json (the fixture plus one change) is
#     refused with its reason ("expect", an extended regular expression);
#   - the most specific promotion setting wins (modules/promotion.nix);
#   - a guest's system does not depend on how it is staged or promoted.
# Evaluation only. Prints one JSON line: {"staging":"pass"|"fail"}; exit 0 iff pass.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

nix eval --impure --json --expr "
  let
    kit = builtins.getFlake (toString $ROOT);
    inherit (kit.inputs) nixpkgs;
    model = more: kit.lib.fleet { modules = [ $ROOT/tests/fixtures/staging-mini ] ++ more; };
    fleet = model [ ];
    systems = f: kit.lib.mkSystems { fleet = f; estate = \"bakery\"; inherit nixpkgs; };
    plain = model [ ({ lib, ... }: { fleet.estates.bakery.staging = lib.mkForce { }; fleet.estates.bakery.promotion = lib.mkForce { }; }) ];
    top = f: (systems f).menu.config.system.build.toplevel.outPath;
    cases = (builtins.fromJSON (builtins.readFile $ROOT/tests/cases-staging.json)).negative;
    messages = c: map (a: a.message) (builtins.filter (a: !a.assertion)
      (kit.lib.mkFleet { modules = [ $ROOT/tests/fixtures/staging-mini (import (builtins.toFile \"case.nix\" c.module)) ]; }).config.assertions);
  in {
    methods = builtins.mapAttrs (_: n: n.config.fleetkit.deploy.model.staging.method) (systems fleet);
    same = top fleet == top plain;
    unstaged = plain.report.staging;
    promotion = map (more: builtins.mapAttrs (_: r: r.mode + (if r.data then \"+snapshot\" else \"\")) (model [ more ]).report.promotion.bakery) [
      { }
      { fleet.estates.bakery.promotion.default = \"automatic\"; }
      { fleet.estates.bakery.promotion.classes.data = \"automatic\"; }
      { fleet.estates.bakery.promotion = { default = \"automatic\"; classes.data = \"approval\"; }; }
      ({ lib, ... }: { fleet.estates.bakery.promotion.default = \"automatic\"; fleet.estates.bakery.staging.guests = lib.mkForce { menu.method = \"none\"; }; })
      { fleet.estates.bakery.promotion = { classes.data = \"automatic\"; guests.till.holds = [ \"hub\" ]; }; }
    ];
    carried = (systems fleet).ledger.config.fleetkit.deploy.model.promotion.mode;
    cases = map (c: { inherit (c) name expect; said = messages c; }) cases;
  }" >"$TMP/out.json" 2>"$TMP/err" || { tail -n 30 "$TMP/err" >&2; echo '{"staging":"fail"}'; exit 1; }

if python3 - "$TMP/out.json" >&2 <<'PY'; then
import json, re, sys
o = json.load(open(sys.argv[1]))
bad = []
want = {"menu": "throwaway", "till": "copy", "ledger": "clone", "oven": "standing", "stock": "replica", "sign": "none"}
if o["methods"] != want:
    bad.append(f"the hive carries {o['methods']}")
if not o["same"]:
    bad.append("a guest's system changes with how it is staged")
if o["unstaged"] != {}:
    bad.append(f"an estate that declares nothing reports {o['unstaged']}")
ask, ask_snap, auto, auto_snap = "approval", "approval+snapshot", "automatic", "automatic+snapshot"
want = [  # by default; the estate automatic; the class data automatic; the class over the estate, also for one
    # that does not say what it holds; without a word on staging nothing is automatic; a guest of two classes
    {"menu": auto, "till": ask_snap, "ledger": auto_snap, "oven": ask, "stock": ask, "sign": ask_snap},
    {"menu": auto, "till": auto_snap, "ledger": auto_snap, "oven": ask, "stock": auto, "sign": auto_snap},
    {"menu": auto, "till": auto_snap, "ledger": auto_snap, "oven": ask, "stock": ask, "sign": auto_snap},
    {"menu": auto, "till": ask_snap, "ledger": auto_snap, "oven": ask, "stock": auto, "sign": ask_snap},
    {"menu": auto, "till": ask_snap, "ledger": ask_snap, "oven": ask, "stock": ask, "sign": ask_snap},
    {"menu": auto, "till": ask_snap, "ledger": auto_snap, "oven": ask, "stock": ask, "sign": auto_snap},
]
for n, (got, exp) in enumerate(zip(o["promotion"], want, strict=True)):
    if got != exp:
        bad.append(f"promotion {n}: {got}, expected {exp}")
if o["carried"] != "automatic":
    bad.append(f"the hive carries the promotion {o['carried']}")
for c in o["cases"]:
    if not any(re.search(c["expect"], m) for m in c["said"]):
        bad.append(f"{c['name']}: expected /{c['expect']}/, got {c['said']}")
print("\n".join(f"FAIL {b}" for b in bad) or f"staging: ok ({len(o['cases'])} refusals)")
sys.exit(bool(bad))
PY
  echo '{"staging":"pass"}'
else
  echo '{"staging":"fail"}'
  exit 1
fi
