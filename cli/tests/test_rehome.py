"""`fleetkit rehome` (rehome.py) with the fake engine: a guest moved by hand to
another node is dropped from state and adopted again on it, behind its checks,
and the saved state comes back when the adoption does not apply. The Proxmox
API is a stub (`fetch`). Offline."""
import json

import pytest
from click.testing import CliRunner

import fakes
from fakes import CT
from fleetkit_cli import forget, rehome
from fleetkit_cli.events import Emitter
from fleetkit_cli.main import cli

ENDPOINT = "https://pve.example:8006"
TOKEN = "root@pam!t=00000000-secret-token"
NEW = {"nodeName": "pve2", "vmId": 101}


@pytest.fixture
def lab(estate):
    """web was on pve1 (state), is declared on pve2 and really is on pve2; db is another guest in state."""
    p = fakes.program(web={"type": CT, "properties": NEW},
                      db={"type": CT, "properties": {"nodeName": "pve1", "vmId": 102}})
    p["resources"]["provider-proxmox"]["properties"]["apiToken"] = TOKEN
    w = estate.stack(p, adopt_ids={"web": "pve2/101", "db": "pve1/102"})
    w.in_state(p, "provider-proxmox")
    w.in_state(p, "web", "101", protect=True)
    w.state[fakes.urn(p, "web")]["inputs"] = {"nodeName": "pve1", "vmId": 101}
    w.in_state(p, "db", "102", protect=True)
    w.live[(CT, "pve2/101")] = dict(NEW)
    return estate, w, p


class Cluster:
    def __init__(self, **guests):
        self.guests, self.asked = {str(k[1:]): v for k, v in guests.items()}, []

    def __call__(self, endpoint, token, insecure):
        self.asked.append((endpoint, token, insecure))
        return dict(self.guests)


def go(estate, key="web", fetch=None, apply=False, events=None, **kw):
    return rehome.run(estate.s, "mini", "mini-guests", key, Emitter((events if events is not None else []).append),
                      apply=apply, fetch=fetch or Cluster(v101="pve2", v102="pve1"), **kw)


def test_report_changes_nothing(lab):
    estate, w, p = lab
    report = go(estate)
    assert (report["from"], report["to"], report["liveNode"], report["adoptId"]) == ("pve1", "pve2", "pve2", "pve2/101")
    assert report["rehomed"] is False and w.deleted == [] and w.unprotected == [] and w.calls == []
    assert w.state[fakes.urn(p, "web")]["inputs"]["nodeName"] == "pve1"
    assert "would drop this one entry" in "\n".join(rehome.text(report))
    assert estate.runs() == [] and not (estate.s.state_dir / "rehome").exists()


def test_apply_drops_and_adopts_on_the_new_node(lab):
    estate, w, p = lab
    events = []
    report = go(estate, apply=True, events=events)
    u = fakes.urn(p, "web")
    assert report["rehomed"] and report["adopt"]["applied"] and report["adopt"]["ok"]
    assert w.deleted == [u] and w.unprotected == [u] and w.imported == []
    assert w.state[u]["inputs"]["nodeName"] == "pve2" and w.state[u]["id"] == "101"
    # only this entry was touched
    assert w.state[fakes.urn(p, "db")]["protect"] is True and fakes.urn(p, "db") not in w.deleted
    imports = [c["imports"] for c in w.calls if c["imports"]]
    assert imports and all(i == {"web": "pve2/101"} for i in imports)
    backup = json.loads(open(report["backup"]).read())
    assert any(r["urn"] == u and r["inputs"]["nodeName"] == "pve1" for r in backup["deployment"]["resources"])
    assert oct(__import__("os").stat(report["backup"]).st_mode & 0o777) == "0o600"
    assert TOKEN not in json.dumps(events) and estate.runs() == []


def test_failed_adoption_puts_the_state_back(lab):
    estate, w, p = lab
    w.live[(CT, "pve2/101")] = {**NEW, "cores": 4}  # differs from the declaration: an update that is not accepted
    p2 = json.loads(json.dumps(p))
    p2["resources"]["web"]["properties"]["cores"] = 2
    estate.stack(p2, adopt_ids={"web": "pve2/101", "db": "pve1/102"})
    report = go(estate, apply=True)
    u = fakes.urn(p, "web")
    assert report["restored"] and not report["rehomed"] and not report["adopt"]["applied"]
    assert w.deleted == [u] and w.imported == [report["backup"]]
    assert w.state[u]["inputs"]["nodeName"] == "pve1" and w.state[u]["protect"] is True
    assert "put back" in "\n".join(rehome.text(report))


def test_exception_puts_the_state_back(lab):
    estate, w, p = lab

    def boom(*a, **k):
        raise RuntimeError("the engine died")
    with pytest.raises(RuntimeError, match="engine died"):
        go(estate, apply=True, adopt_run=boom)
    assert w.state[fakes.urn(p, "web")]["inputs"]["nodeName"] == "pve1" and len(w.imported) == 1


@pytest.mark.parametrize("guests,why", [
    ({"v101": "pve1"}, "is on pve1 at .* not on pve2"),
    ({"v102": "pve1"}, "not in the cluster"),
])
def test_guest_not_on_the_declared_node_is_refused(lab, guests, why):
    estate, w, p = lab
    with pytest.raises(rehome.RehomeError, match=why):
        go(estate, fetch=Cluster(**guests), apply=True)
    assert w.deleted == [] and w.calls == [] and not (estate.s.state_dir / "rehome").exists()


def test_already_recorded_is_refused(lab):
    estate, w, p = lab
    with pytest.raises(rehome.RehomeError, match="nothing to rehome"):
        go(estate, key="db", apply=True)
    assert w.deleted == []


def test_wrong_adoption_id_is_refused(lab):
    estate, w, p = lab
    estate.stack(p, adopt_ids={"web": "pve1/101"})
    with pytest.raises(rehome.RehomeError, match="adoption id"):
        go(estate, apply=True)
    assert w.deleted == []


def test_not_a_guest_and_not_in_state_are_refused(lab):
    estate, w, p = lab
    with pytest.raises(rehome.RehomeError, match="not a container or VM"):
        go(estate, key="provider-proxmox")
    with pytest.raises(rehome.RehomeError, match="not a resource"):
        go(estate, key="nope")
    del w.state[fakes.urn(p, "web")]
    with pytest.raises(rehome.RehomeError, match="is adopted, not rehomed"):
        go(estate)


def test_cli(lab, monkeypatch):
    estate, w, p = lab
    monkeypatch.setenv("PULUMI_CONFIG_PASSPHRASE", "p")
    monkeypatch.setattr(forget, "cluster_guests", Cluster(v101="pve2"))
    base = ["--flake", str(estate.repo), "--state-dir", str(estate.s.state_dir), "rehome", "mini", "mini-guests", "web"]
    r = CliRunner().invoke(cli, [*base, "--json"])
    assert r.exit_code == 0 and json.loads(r.stdout)["to"] == "pve2" and w.deleted == []
    r = CliRunner().invoke(cli, [*base, "--apply"])
    assert r.exit_code == 0 and "rehomed" in r.output and w.deleted == [fakes.urn(p, "web")]
    r = CliRunner().invoke(cli, [*base, "--apply"])
    assert r.exit_code == 1 and "nothing to rehome" in r.output
