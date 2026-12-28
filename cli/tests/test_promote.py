"""promote.py with stand-ins for the hive, the staging and the servers. The real
thing is tests/lab_e2e.sh `promote`; who decides is tests/staging.sh."""
import json

import pytest

from fleetkit_cli import nixos, pipeline, promote, prove, staging
from fleetkit_cli.events import Emitter
from fleetkit_cli.pipeline import DeployRequest

AUTO, ASK = {"mode": "automatic", "why": "declared for this guest"}, {"mode": "approval", "why": "it holds data, by default"}


def rule(mode, data=True, vmid=112, kind="lxc"):
    return {**mode, "data": data, "kind": kind, "vmid": vmid,
            "server": {"id": "north/anvil", "address": "10.3.0.10", "user": "root"}}


@pytest.fixture
def shop(monkeypatch, estate):
    class Shop:
        rules = {"till": rule(AUTO), "menu": rule(AUTO, data=False, vmid=111)}
        tops = {"till": "/nix/store/new-till", "menu": "/nix/store/new-menu"}
        live = {"till": "/nix/store/old-till", "menu": "/nix/store/old-menu"}
        # kept: snapshots on the server; exists: what the server says of the guest, whatever the guest answers
        methods = {"till": "clone", "menu": "throwaway"}
        feature, staged = 1, None
    h = Shop()
    h.did, h.events, h.kept, h.exists = [], [], {}, {"112", "111"}
    monkeypatch.setattr(prove, "describe", lambda s, f: {n: {"tags": []} for n in h.tops})
    monkeypatch.setattr(nixos, "hive_file", lambda s, hive, where: str(where / "hive.nix"))
    monkeypatch.setattr(promote, "_rules", lambda s, f: h.rules)
    monkeypatch.setattr(prove, "toplevels", lambda s, f, names: {n: h.tops[n] for n in names})
    monkeypatch.setattr(prove, "running", lambda about, names: {
        n: {"running": h.live[n]} if n in h.live else {"error": "no route"} for n in names})

    def stage(s, hive, ev, on, where, reuse):
        h.did.append(("stage", sorted(on)))
        if h.staged:
            raise staging.StagingError("till failed staging (clone): check page failed", {"till": {"state": "failed"}})
        return {n: {"state": "passed"} for n in on}
    monkeypatch.setattr(staging, "run", stage)
    monkeypatch.setattr(staging, "plans", lambda s, f, on: {n: {"method": h.methods[n]} for n in on})

    def server(at, script, timeout):
        what, i = script.splitlines()[-1], script.split("i=")[1].splitlines()[0]
        if "/feature" in what:
            return f'{{"hasFeature":{h.feature}}}' if i in h.exists else "absent"
        if "pvesh get" in what:
            return json.dumps([{"name": n, "description": d + "\n"} for n, d in h.kept.items()] + [{"name": "current"}])
        h.did.append((i, " ".join(what.split()[1:4])))
        if "pvesh set" in what:
            h.kept[what.split("/")[-2]] = what.split("'")[1]
        elif " delsnapshot " in what:
            del h.kept[what.split()[3]]
        elif i == h.says.get("snapshot"):
            raise nixos.NixosError("no space")
        else:
            h.kept[what.split()[3]] = what.split("'")[1]
        return ""
    monkeypatch.setattr(staging, "on_server", server)

    def switch(s, hive, ev, on, where, first):
        first({n: h.says.get("tops", h.tops)[n] for n in on})
        h.did.append(("switch", on))
        out = {n: {"state": h.says.get(n, "healthy"), "detail": ""} for n in on}
        if any(r["state"] != "healthy" for r in out.values()):
            raise prove.ProveError("till is rolled-back", out)
        for n in on:
            h.live[n] = h.tops[n]
        return out
    monkeypatch.setattr(prove, "run", switch)
    monkeypatch.setattr(pipeline, "_infra", lambda *a: h.did.append("infra"))

    def go(**kw):
        h.did.clear()
        return pipeline.run(estate.s, DeployRequest(estate="mini", **{"promote": True, **kw}), Emitter(h.events.append))
    h.go, h.s = go, estate.s
    h.live = dict(h.live)
    h.rules, h.says = dict(h.rules), {}
    return h


def wait(shop, match, **kw):
    with pytest.raises(promote.Waiting, match=match) as e:
        shop.go(**kw)
    assert prove.status("failed", e.value.result) == "waiting"
    return e.value.result["nodes"]


def switched(shop):
    return [d[1] for d in shop.did if d[0] == "switch"]


def test_automatic_goes_through_every_step(shop):
    out = shop.go()
    kinds = [d if isinstance(d, str) else d[0] for d in shop.did]
    # One snapshot, of the one with data, before the switch; and marked as healthy after it.
    assert kinds == ["stage", "infra", "112", "switch", "112"] and switched(shop) == [["menu", "till"]]
    assert list(shop.kept) == [out["nodes"]["till"]["snapshot"]] and list(shop.kept.values()) == [promote.HEALTHY]
    assert "snapshot" not in out["nodes"]["menu"] and out["staging"]["till"]["state"] == "passed"


def test_the_same_guest_without_it_waits_until_that_system_is_approved(shop):
    shop.rules["till"] = rule(ASK)
    nodes = wait(shop, "till waits for approval: it holds data.*approve till=new$")
    assert switched(shop) == [["menu"]] and shop.live["till"].endswith("old-till") and not shop.kept
    assert nodes["till"]["approve"] == "till=new" and nodes["menu"]["state"] == "healthy"
    # A newer one was built and shown to somebody else meanwhile: what this person saw is not it.
    shop.tops = {**shop.tops, "till": "/nix/store/newer-till"}
    wait(shop, "approve till=newer")
    wait(shop, "new was approved, which is not what waits now", approve=["till=new"])
    assert shop.go(approve=["till=newer"])["nodes"]["till"]["state"] == "healthy" and shop.kept
    for wrong, why in (("till", "say which system"), ("tlil=new", "not a guest of this deployment: tlil")):
        with pytest.raises(nixos.NixosError, match=why):
            shop.go(approve=[wrong])


def test_a_failed_staging_changes_nothing(shop):
    shop.staged = "failed"
    with pytest.raises(staging.StagingError) as e:
        shop.go()
    assert shop.did == [("stage", ["menu", "till"])] and e.value.result["staging"]["till"]["state"] == "failed"


def test_a_snapshot_that_cannot_be_taken_stops_all_and_leaves_none(shop):
    shop.rules["menu"] = rule(AUTO, vmid=111)
    shop.says["snapshot"] = "112"  # the second one
    with pytest.raises(nixos.NixosError, match="nothing was activated: no snapshot of till: no space"):
        shop.go()
    assert not switched(shop) and not shop.kept


def test_without_snapshots_a_person_decides_whatever_the_setting(shop):
    shop.feature = 0
    wait(shop, r"no snapshot can be taken first: its storage has none.*approve till=new\+no-snapshot")
    wait(shop, "new was approved", approve=["till=new"])  # not told that it goes without one
    assert shop.go(approve=["till=new+no-snapshot"])["nodes"]["till"]["state"] == "healthy" and not shop.kept


def test_the_snapshot_of_a_failed_promotion_stays(shop):
    shop.kept = {"fleetkit_20260101000000": promote.HEALTHY, "fleetkit_staging": "", "mine": promote.HEALTHY,
                 "fleetkit_20260102000000": promote.BEFORE}
    shop.says["till"] = "rolled-back"
    with pytest.raises(prove.ProveError, match="the data of till from before is in the snapshot fleetkit_"):
        shop.go()
    assert len(shop.kept) == 5
    failed = {n for n, d in shop.kept.items() if d == promote.BEFORE}
    shop.says = {}
    shop.go()
    assert "fleetkit_20260101000000" not in shop.kept and failed | {"mine", "fleetkit_staging"} <= set(shop.kept)


def test_only_what_was_staged_is_switched(shop):
    shop.says["tops"] = {**shop.tops, "till": "/nix/store/other"}
    with pytest.raises(nixos.NixosError, match="the system of till is not the one that was staged"):
        shop.go()
    assert not switched(shop) and not shop.kept


def test_a_node_the_model_says_nothing_about_waits(shop):
    shop.rules["till"] = promote.UNKNOWN
    wait(shop, "till waits for approval: the model says nothing")


def test_a_guest_that_does_not_answer_is_not_a_new_one(shop):
    del shop.live["till"]
    shop.go()
    assert shop.kept  # it exists on its server: its data gets the snapshot


def test_a_guest_that_does_not_exist_yet(shop):
    del shop.live["till"]
    shop.exists = {"111"}
    wait(shop, "till waits to be created: its staging .clone. starts from the guest itself", approve=["till=new"])
    assert shop.did[0] == ("stage", ["menu"]) and "infra" in shop.did and switched(shop) == [["menu"]]
    shop.methods = {**shop.methods, "till": "throwaway"}  # needs no original, and there is no data yet
    assert shop.go()["nodes"]["till"]["state"] == "healthy" and not shop.kept


def test_when_a_deploy_promotes(shop, monkeypatch):
    monkeypatch.setattr(nixos, "run", lambda *a, **k: shop.did.append("colmena"))
    shop.go(preview=True)
    assert shop.did == ["infra", "colmena"]
    shop.s.promote = True  # the server's setting: a request cannot pass by it
    shop.go(promote=False)
    assert shop.did[0][0] == "stage"
    with pytest.raises(nixos.NixosError, match="the goal boot would pass by staging"):
        shop.go(promote=False, goal="boot")
    shop.s.promote = False
    with pytest.raises(nixos.NixosError, match="approve goes with promote"):
        shop.go(promote=False, approve=["till=new"])
