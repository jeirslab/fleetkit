"""prove.py with stand-ins for the hive's evaluation and for the nodes. What the
node itself does (activate.sh) is tested on a real NixOS: tests/activate.nix."""
import json

import pytest

from fleetkit_cli import nixos, pipeline, prove
from fleetkit_cli.events import Emitter
from fleetkit_cli.jobs import JobManager
from fleetkit_cli.pipeline import DeployRequest

NEW, OLD = "/nix/store/new-web", "/nix/store/old-web"


def node(**kw):
    return {"tags": ["lxc"], "targetHost": "192.0.2.1", "targetUser": "root", "targetPort": None,
            "privilegeEscalationCommand": ["sudo", "-H", "--"], "keys": False, "timeout": 240, **kw}


@pytest.fixture
def hive(monkeypatch, estate):
    """The nodes; `says`: what each answers, in order (the last one repeats)."""
    class H:
        nodes = {"web": node(tags=["lxc", "front"]), "db": node(tags=["vm"])}
        says, colmena, scripts, now, tick = {}, [], [], 0.0, 60
    h = H()
    monkeypatch.setattr(prove, "describe", lambda s, f: h.nodes)
    monkeypatch.setattr(prove, "toplevels", lambda s, f, names: {n: f"/nix/store/new-{n}" for n in names})
    monkeypatch.setattr(nixos, "apply", lambda s, hive, ev, goal, on, where=None: h.colmena.append((goal, on)))

    def ask(about, script, stdin="", timeout=120):
        name = next(n for n, v in h.nodes.items() if v is about)
        h.scripts.append((name, script))
        if "fleetkit:live" in script:
            return {"state": "live", "running": f"/nix/store/old-{name}", "detail": ""}
        said = h.says.get(name, [("healthy", f"/nix/store/new-{name}", "")])
        a = said.pop(0) if len(said) > 1 else said[0]
        return {"error": a} if isinstance(a, str) else dict(zip(("state", "running", "detail"), a))
    monkeypatch.setattr(prove, "ask", ask)

    def tick(seconds=0):
        h.now += h.tick
    h.run = lambda on=None: prove.run(estate.s, "mini", Emitter(lambda e: None), on, estate.tmp,
                                      clock=lambda: h.now, sleep=tick)
    return h


def test_healthy_only_when_every_node_is(hive):
    hive.says["web"] = [("activating", OLD, ""), "timed out", ("waiting", NEW, ""), ("healthy", NEW, "")]
    out = hive.run()
    assert {n: r["state"] for n, r in out.items()} == {"web": "healthy", "db": "healthy"}
    assert out["web"]["previous"] == OLD and out["web"]["expected"] == NEW
    assert hive.colmena == [("push", ["db", "web"])]  # colmena activates nothing


@pytest.mark.parametrize("said, state", [
    (("rolled-back", OLD, "check http failed"), "rolled-back"),
    (("unhealthy", NEW, "check http failed"), "unhealthy"),
    (("rollback-failed", NEW, "no way back"), "unhealthy"),
    (("healthy", OLD, ""), "unhealthy"),         # it does not run what was deployed
    (("busy", OLD, "another activation"), "unknown"),
    (("unknown", OLD, "restarted"), "unknown"),
    ("no route to host", "unknown"),             # never an answer: not a success
    (("checking", NEW, ""), "unknown"),          # never an end
])
def test_anything_else_is_a_failure(hive, said, state):
    hive.says["web"] = [said]
    with pytest.raises(prove.ProveError) as e:
        hive.run(["web"])
    assert e.value.result["nodes"]["web"]["state"] == state and f"web is {state}" in str(e.value)


def test_a_node_that_does_not_answer_before_stops_everything(hive, monkeypatch):
    monkeypatch.setattr(prove, "ask", lambda *a, **k: {"error": "no route"})
    with pytest.raises(nixos.NixosError, match="nothing was activated"):
        hive.run()


def test_selection_is_colmenas(hive):
    nodes = {n: a["tags"] for n, a in hive.nodes.items()}
    assert prove.selected([], nodes) == ["db", "web"]
    assert prove.selected(["@fr*", "d?"], nodes) == ["db", "web"]
    assert prove.selected(["web,db"], nodes) == ["db", "web"]
    with pytest.raises(nixos.NixosError, match="selects no node"):
        prove.selected(["wbe"], nodes)


def test_keys_go_up_before_the_activation(hive):
    hive.nodes["web"]["keys"] = True
    hive.run(["web"])
    assert [g for g, _ in hive.colmena] == ["push", "keys"]


def test_ssh_connects_as_colmena_does(monkeypatch):
    monkeypatch.setenv("SSH_CONFIG_FILE", "/etc/ssh-lab")
    cmd = prove.ssh_command(node(targetUser="deploy", targetPort=2222), "echo 'a b'")
    assert "ControlPath=none" in cmd and cmd[cmd.index("-F") + 1] == "/etc/ssh-lab" and cmd[cmd.index("-p") + 1] == "2222"
    assert cmd[cmd.index("deploy@192.0.2.1"):][1:5] == ["--", "sudo", "-H", "--"]
    assert "sudo" not in prove.ssh_command(node(), "true")


def test_answers_are_read_among_other_output(monkeypatch):
    monkeypatch.setattr(prove, "ssh_command", lambda n, script: ["sh", "-c", script])
    assert prove.ask(node(), "echo motd; echo fleetkit:rolled-back /nix/store/x check a failed: b") == {
        "state": "rolled-back", "running": "/nix/store/x", "detail": "check a failed: b"}
    assert prove.ask(node(), "echo gone >&2; exit 255") == {"error": "gone"}
    assert prove.ask(node(), r"printf 'fleetkit:healthy /nix/store/x cut \303'")["state"] == "healthy"  # half a letter


def test_a_node_that_waited_for_a_worker_has_its_whole_time(hive):
    hive.nodes = {f"n{i:02}": node() for i in range(40)}
    # The first 16 hold every worker for 1040 of the 1260 seconds; the others need 480 more.
    hive.says = {n: [*[("checking", OLD, "")] * (14 if i < 16 else 5), ("healthy", f"/nix/store/new-{n}", "")]
                 for i, n in enumerate(hive.nodes)}
    hive.tick = 5
    assert {r["state"] for r in hive.run().values()} == {"healthy"}


def test_when_a_deploy_is_proven(estate, monkeypatch):
    did = []
    monkeypatch.setattr(prove, "run", lambda *a, **k: did.append("prove") or {"web": {"state": "healthy"}})
    monkeypatch.setattr(nixos, "run", lambda *a, **k: did.append("colmena"))

    def go(**kw):
        return pipeline.run(estate.s, DeployRequest(estate="mini", infra=False, **kw), Emitter(lambda e: None))
    assert "nodes" not in go() and go(prove=True)["nodes"]["web"]["state"] == "healthy"
    go(prove=True, goal="boot"), go(prove=True, preview=True)
    estate.s.prove = True  # the server's setting: a request cannot switch it off
    go(prove=False)
    assert did == ["colmena", "prove", "colmena", "colmena", "prove"]


def test_a_jobs_status(tmp_path):
    def runner(req, ev):
        if req.on == ["bad"]:
            raise prove.ProveError("web is rolled-back", {"web": {"state": "rolled-back"}, "db": {"state": "healthy"}})
        if req.on == ["gone"]:
            raise prove.ProveError("web is unknown", {"web": {"state": "unknown"}})
        if req.on == ["broken"]:
            raise RuntimeError("no build")
        return {"nodes": {"web": {"state": "healthy"}}} if req.prove else {}

    m = JobManager(tmp_path, runner)

    def status(**kw):
        j = m.submit(DeployRequest(estate=str(kw), **kw))
        while j.state in ("queued", "running"):
            j.wait_events(len(j.events), 0.1)
        on_disk = json.loads((tmp_path / "jobs" / f"{j.id}.json").read_text())["status"]
        assert on_disk == j.record()["status"]
        return j.state, on_disk
    assert status() == ("succeeded", "applied")
    assert status(preview=True) == ("succeeded", "previewed")
    assert status(prove=True) == ("succeeded", "healthy")
    assert status(on=["bad"]) == ("failed", "unhealthy")
    assert status(on=["gone"]) == ("failed", "unknown")
    assert status(on=["broken"]) == ("failed", "failed")
