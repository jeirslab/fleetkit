"""staging.py with a stand-in for the servers: every command it would run over
SSH is recorded and answered here. The real thing is tests/lab_e2e.sh `stage`."""
import json
import re

import pytest

from fleetkit_cli import nixos, prove, staging
from fleetkit_cli.events import Emitter

OLD, NEW = "/nix/store/old-till", "/nix/store/new-till"
MARK = "fleetkit staging of bakery/till"


def plan(method="clone", **kw):
    here = {"id": "north/anvil", "address": "10.3.0.10", "user": "root"}
    away = {"id": "south/hammer", "address": "10.4.0.10", "user": "root"}
    return {"kind": "lxc", "method": method, "guest": "bakery/till", "provider": "proxmox", "timeout": 240,
            "soak": 0, "prepare": "", "exact": True,
            "source": {"vmid": 112, "server": here, "addresses": ["10.3.0.12"]},
            "staged": {"vmid": 912, "server": away if method == "replica" else here, "name": "till-staging",
                       "address": "10.3.9.12/24", "gateway": "10.3.9.1", "bridge": "br9", "vlan": 9,
                       "datastore": "fast", "cores": 2, "memoryMiB": 1024},
            "declared": {"template": "plain:vztmpl/base.tar.zst", "osType": "nixos", "unprivileged": True,
                         "features": {"nesting": True}, "cores": None, "memoryMiB": None, "swapMiB": None,
                         "rootSize": 8, "mounts": [{"path": "/data", "size": "2T"}]}, **kw}


class Lab:
    """Containers by vmid, and what the staged one answers."""

    def __init__(self, monkeypatch):
        self.ct = {112: {"rootfs": "fast:vm-112-disk-0,size=8G", "mp0": "tank:vm-112-disk-1,mp=/data,backup=1,size=20G",
                         "net0": "name=eth0,ip=10.3.0.12/24", "net1": "name=eth1,ip=10.5.0.12/24", "cores": "4",
                         "dev0": "/dev/net/tun", "protection": "1"}}
        self.ran, self.fail, self.reaches, self.pushed = [], None, "", []
        self.trials = [{"state": "healthy", "detail": "", "running": NEW}]
        self.checks = [{"state": "passing"}]
        monkeypatch.setattr(staging.Proxmox, "_run", lambda p, *a: self.run(*a))
        monkeypatch.setattr(staging.Proxmox, "push", lambda p, top: self.pushed.append(top))
        monkeypatch.setattr(staging.Proxmox, "_across", lambda p, out, into: self.host(f"{out} | {into}"))
        monkeypatch.setattr(prove, "trial", lambda node, did, top, before, say, clock, sleep: self.trials.pop(0))
        monkeypatch.setattr(prove, "ask", self.ask)
        self.now = 0.0

    def ask(self, node, script, stdin="", timeout=120):
        if "recheck" in script:
            return self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]
        self.ran.append(script)
        return {"state": "live", "running": OLD, "detail": ""}

    def run(self, node, script, timeout=300, stdin=""):
        script = script.removeprefix("set -euo pipefail\n")
        if node.get("inside"):
            self.ran.append("in: " + script)
            return self.reaches if "/dev/tcp" in script else ""
        return self.host(script)

    def host(self, script):
        m = re.search(r"\|\| pct config (\d+)$", script)
        if m:
            c = self.ct.get(int(m[1]))
            return "".join(f"{k}: {v}\n" for k, v in c.items()) if c else ""
        self.ran.append(script)
        if self.fail and self.fail in script:
            raise nixos.NixosError(f"exit 1: {self.fail} went wrong")
        if re.search(r"pct (clone|restore|create)", script):
            self.ct[912] = {**(self.ct[112] if "create" not in script else {}), "description": f"{MARK}%2C unfinished"}
        if f"--description '{MARK}'" in script:
            self.ct[912]["description"] = MARK.replace("/", "%2F") + "%0A"
        if "pct destroy 912" in script:
            del self.ct[912]
        return ""

    def stage(self, **kw):
        def tick(seconds):
            self.now += seconds
        return staging.stage(plan(**kw), NEW, lambda kind, **k: None, clock=lambda: self.now, sleep=tick)

    def did(self, what):
        return [r for r in self.ran if what in r]


@pytest.fixture
def lab(monkeypatch):
    return Lab(monkeypatch)


@pytest.mark.parametrize("method, how", [
    ("throwaway", "pct create 912 plain:vztmpl/base.tar.zst"),
    ("copy", "vzdump 112 --mode snapshot"),
    ("clone", "pct clone 112 912 --snapname fleetkit_staging --full 0"),
    ("standing", "pct clone 112 912"),
    ("replica", "pct restore 912 -"),
])
def test_each_method(lab, method, how):
    r = lab.stage(method=method)
    assert r["state"] == "passed" and r["previous"] == OLD and lab.pushed == [NEW]
    assert len(lab.did(how)) == 1
    # Its own address before its first start, with the network off, and nothing else of the original.
    first = next(i for i, x in enumerate(lab.ran) if "--net0" in x)
    assert "ip=10.3.9.12/24" in lab.ran[first] and "tag=9,link_down=1" in lab.ran[first]
    assert first < next(i for i, x in enumerate(lab.ran) if x == "pct start 912")
    if method != "throwaway":
        assert "--delete net1,dev0" in lab.ran[first] and "--cores 2 --memory 1024" in lab.ran[first]
    assert (912 in lab.ct) == (method in staging.KEEPS)
    # The original is only read, or snapshotted.
    assert not [x for x in lab.ran if re.search(r"pct (set|stop|start|destroy|reboot) 112", x)]


def test_disks_of_a_copy_and_of_a_throwaway(lab):
    lab.stage(method="copy")
    assert "--mp0 fast:20,mp=/data,backup=1 --rootfs fast:8" in lab.did("pct restore")[0]
    lab.trials = [{"state": "healthy", "detail": "", "running": NEW}]
    lab.stage(method="throwaway")
    assert "--rootfs fast:8 --mp0 fast:2048,mp=/data" in lab.did("pct create")[0]


def test_a_failed_trial_is_destroyed_too_and_says_why(lab):
    lab.trials = [{"state": "rolled-back", "detail": "check page failed", "running": OLD}]
    r = lab.stage()
    assert r["state"] == "failed" and "check page failed" in r["detail"] and 912 not in lab.ct


@pytest.mark.parametrize("method", ["clone", "standing"])
@pytest.mark.parametrize("fail", ["pct start", "pct clone"])
def test_a_guest_that_was_not_finished_is_not_left(lab, method, fail):
    lab.fail = fail
    with pytest.raises(nixos.NixosError, match="went wrong"):
        lab.stage(method=method)
    assert 912 not in lab.ct and lab.pushed == []


def test_a_guest_of_somebody_else_is_never_touched(lab):
    for description in ("the owner's", f"{MARK}2", None):
        lab.ct[912] = {"hostname": "x", **({"description": description} if description else {})}
        with pytest.raises(nixos.NixosError, match="left alone"):
            lab.stage()
    assert lab.ran == []


def test_a_kept_guest_gets_the_next_version_in_place(lab):
    lab.ct[912] = {"description": MARK}
    assert lab.stage(method="standing")["state"] == "passed"
    assert not lab.did("pct clone") and not lab.did("pct destroy") and 912 in lab.ct
    # What a run that died left is not used.
    lab.ct[912], lab.trials = {"description": f"{MARK}, unfinished"}, [{"state": "healthy", "detail": "", "running": NEW}]
    lab.stage(method="standing")
    assert lab.did("pct destroy") and lab.did("pct clone")


def test_a_guest_that_reaches_its_original_is_stopped_before_anything_is_tried(lab):
    lab.reaches = "10.3.0.12\n"
    with pytest.raises(nixos.NixosError, match="reaches its original at 10.3.0.12"):
        lab.stage(method="standing")
    assert lab.did("pct stop 912") and lab.pushed == []


def test_directories_of_the_server_are_not_copied(lab):
    lab.ct[112]["mp1"] = "/srv/photos,mp=/photos"
    with pytest.raises(nixos.NixosError, match=r"mounts directories of its server \(mp1\)"):
        lab.stage()
    assert not lab.did("pct snapshot")


def test_soak(lab):
    assert lab.stage(soak=600)["state"] == "passed" and lab.now >= 600
    bad = {"state": "failing", "detail": "height 5 behind"}
    lab.trials = [{"state": "healthy", "detail": "", "running": NEW}] * 2
    lab.checks = [{"state": "passing"}, bad, {"state": "passing"}]  # one miss is not a fault
    assert lab.stage(soak=600)["state"] == "passed"
    lab.checks = [{"state": "passing"}, bad]
    r = lab.stage(method="standing", soak=600)
    assert r["state"] == "failed" and "height 5 behind" in r["detail"]
    assert lab.did(" back ")  # what keeps running goes back to the version that worked


def test_prepare_runs_with_the_network_off(lab):
    lab.stage(prepare="mask-users")
    order = [i for i, x in enumerate(lab.ran) if "link_down=1" in x or x.endswith("mask-users") or f"--description '{MARK}'" in x]
    assert len(order) == 3 and "link_down" not in lab.ran[order[2]]


def test_a_run_reports_every_guest(estate, monkeypatch):
    all_ = {"till": plan(), "menu": plan("throwaway"), "sign": {"method": "none", "timeout": 1}}
    monkeypatch.setattr(staging, "plans", lambda s, f, on: {n: p for n, p in all_.items() if not on or n in on})
    monkeypatch.setattr(staging, "build", lambda s, f, names, where: {
        n: {"top": NEW, "staged": NEW if n == "till" else "/nix/store/with-module"} for n in names})
    events = []

    def one(p, top, say, check):
        if p["method"] == "clone":
            raise nixos.NixosError("no space")
        return {"state": "passed", "detail": ""}
    monkeypatch.setattr(staging, "stage", one)
    with pytest.raises(staging.StagingError, match=r"till failed staging \(clone\): no space") as e:
        staging.run(estate.s, "mini", Emitter(events.append), None, estate.tmp)
    got = e.value.result["staging"]
    assert {n: r["state"] for n, r in got.items()} == {"till": "failed", "menu": "passed"}
    assert got["till"]["exact"] and not got["menu"]["exact"] and json.dumps(got)
    out = staging.run(estate.s, "mini", Emitter(events.append), ["sign", "menu"], estate.tmp)
    assert out["sign"]["state"] == "unstaged" and out["menu"]["state"] == "passed"
