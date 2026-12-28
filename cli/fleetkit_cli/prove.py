"""Proven deployments (docs/pulumi.md, "Proven deployments"): in place of
`colmena apply switch`, each node activates the new system on trial, checks
itself, and keeps it only when it passed and could be reached again; otherwise
the node goes back to its previous generation by itself, also when its network
is gone (activate.sh, which this module sends over SSH).

What a node declares about it is nixos/deploy.nix. A node's outcome:

  healthy          it runs the expected toplevel, its checks passed twice, it
                   was reached afterwards, and the system is its profile
  unhealthy        it did not pass and still runs the new system (it declares
                   rollback = false), or could not go back
  rolled-back      it did not pass and runs the previous system again
  unknown          it did not answer in time

Only healthy is success. An exit code is never taken for one.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from . import nixos
from .events import Emitter
from .settings import Settings

SCRIPT = Path(__file__).with_name("activate.sh")
FINAL = ("healthy", "unhealthy", "rolled-back", "rollback-failed")
# What activate.sh allows an activation (RuntimeMaxSec) beyond the node's own timeouts.
ACTIVATION = 900
_ANSWER = re.compile(r"^fleetkit:(\S+) (\S*) ?(.*)$", re.M)


class ProveError(nixos.NixosError):
    """Some node is not healthy. `result` has every node's outcome."""

    def __init__(self, message: str, nodes: dict[str, dict[str, Any]]):
        super().__init__(message)
        self.result = {"nixos": "unproven", "nodes": nodes}


def selected(on: list[str], nodes: dict[str, list[str]]) -> list[str]:
    """Colmena's --on: a node name or an @tag, each a glob; empty: every node.
    A name that selects nothing is refused: nothing deployed is not a success."""
    out: set[str] = set()
    for pat in (p.strip() for x in on for p in x.split(",")):
        hit = {n for n, tags in nodes.items()
               if (any(fnmatch.fnmatchcase(t, pat[1:]) for t in tags) if pat.startswith("@")
                   else fnmatch.fnmatchcase(n, pat))}
        if not hit:
            raise nixos.NixosError(f"--on {pat} selects no node of the hive")
        out |= hit
    return sorted(out if on else nodes)


def _eval(s: Settings, f: str, expr: str) -> Any:
    try:
        p = subprocess.run([s.colmena, "eval", "-f", f, "--impure", "-E", expr], cwd=s.flake,
                           capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise nixos.NixosError("colmena eval of the nodes took over 1800 s")
    if p.returncode != 0:
        raise nixos.NixosError(f"colmena eval of the nodes exited {p.returncode}: {p.stderr[-500:]}")
    return json.loads(p.stdout)


def describe(s: Settings, f: str) -> dict[str, dict[str, Any]]:
    """How each node of the hive is reached, and how long its trial may take.
    No toplevel is evaluated."""
    return _eval(s, f, "{ nodes, ... }: builtins.mapAttrs (_: n: { "
                       "inherit (n.config.deployment) tags targetHost targetUser targetPort privilegeEscalationCommand; "
                       "keys = n.config.deployment.keys != { }; "
                       "timeout = let d = n.config.fleetkit.deploy or { }; in "
                       "(d.checkTimeout or 120) + (d.confirmTimeout or 120); }) nodes")


def toplevels(s: Settings, f: str, names: list[str]) -> dict[str, str]:
    # The names reach Nix as data (a file), never as code.
    data = Path(f).with_suffix(".prove.json")
    data.write_text(json.dumps(names))
    return _eval(s, f, f"{{ nodes, lib, ... }}: lib.genAttrs (builtins.fromJSON (builtins.readFile {json.dumps(str(data))})) "
                       "(n: nodes.${n}.config.system.build.toplevel.outPath)")


def ssh_command(node: dict[str, Any], script: str) -> list[str]:
    """As Colmena connects (SSH_CONFIG_FILE, targetUser, targetPort, the
    privilege escalation), on a connection of its own every time: a shared one
    from before the activation would prove nothing. `inside` turns the script
    into one that runs it in a guest of that node (staging.py)."""
    if node.get("inside"):
        script = node["inside"](script)
    cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10",
           "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3", "-o", "ControlPath=none"]
    if os.environ.get("SSH_CONFIG_FILE"):
        cmd += ["-F", os.environ["SSH_CONFIG_FILE"]]
    if node.get("targetPort"):
        cmd += ["-p", str(node["targetPort"])]
    user = node.get("targetUser")
    cmd += [f"{user}@{node['targetHost']}" if user else node["targetHost"], "--"]
    if user != "root":
        cmd += node.get("privilegeEscalationCommand") or []
    return [*cmd, "bash", "-c", shlex.quote(script)]


def ask(node: dict[str, Any], script: str, stdin: str = "", timeout: float = 120) -> dict[str, str]:
    """-> {state, running, detail} of the node's last answer; {error} when it gave none."""
    try:
        p = subprocess.run(ssh_command(node, script), input=stdin, capture_output=True, text=True, errors="replace",
                           timeout=timeout)
        out, err = p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        out, err = nixos._text(e.stdout), f"no answer in {timeout:.0f} s"  # noqa: SLF001
    said = _ANSWER.findall(out)
    if not said:
        return {"error": " ".join(err.split())[-300:] or "it said nothing"}
    return dict(zip(("state", "running", "detail"), said[-1]))


def running(about: dict[str, dict[str, Any]], names: list[str]) -> dict[str, dict[str, str]]:
    """What each node runs now: {name: {running, ...}}, or {error} for one that gave no answer."""
    with ThreadPoolExecutor(max_workers=16) as pool:
        return dict(zip(names, pool.map(lambda n: ask(
            about[n], 'echo "fleetkit:live $(readlink -e /run/current-system)"'), names)))


def trial(node: dict[str, Any], did: str, top: str, previous: Optional[str],
          say: Callable[[dict[str, Any]], None] = lambda a: None,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Activate `top`, which the node already has, on trial and wait until the
    node has settled. -> {state, expected, previous, running, detail}, the
    state one of the four at the top of this file."""
    file = f"/run/fleetkit/{did}.sh"
    end = clock() + ACTIVATION + node["timeout"] + 120
    r = {"state": "starting", "expected": top, "previous": previous, "running": None, "detail": ""}

    def heard(a: dict[str, str]) -> None:
        if a.get("state") and a["state"] != r["state"]:
            say(a)
        r.update(a)

    heard(ask(node, f"mkdir -p -m 700 /run/fleetkit && cat >{file} && bash {file} start {did} {top}"
              f"{' strict' if node.get('strict') else ''}",
              SCRIPT.read_text()))
    while r["state"] not in FINAL and r["state"] not in ("busy", "absent", "unknown") and clock() < end:
        heard(ask(node, f'if [ -e {file} ]; then bash {file} settle {did} 20; else '
                        f'echo "fleetkit:unknown $(readlink -e /run/current-system) '
                        f'the node knows nothing of the activation (restarted?)"; fi'))
        if r["state"] not in FINAL:
            sleep(1)
    error = r.pop("error", None)
    if r["state"] == "healthy" and r["running"] != r["expected"]:
        r.update(state="unhealthy", detail=f"runs {r['running']}, not what was deployed")
    elif r["state"] in ("rollback-failed", "absent"):
        r["state"] = "unhealthy"
    elif r["state"] == "busy":
        r["state"] = "unknown"
    elif r["state"] not in FINAL:
        r.update(state="unknown", detail=r["detail"] or f"no outcome in time (last: {r['state']}; {error or ''})")
    return r


def run(s: Settings, hive: str, ev: Emitter, on: Optional[list[str]] = None, where: Path | None = None,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
        first: Callable[[dict[str, str]], None] = lambda tops: None) -> dict[str, dict[str, Any]]:
    """Deploy the nodes and prove each. -> {node: {state, expected, previous,
    running, detail}}; ProveError unless all are healthy. `first` gets the
    toplevels right before the first activation; what it raises stops them all."""
    ev.check()
    f = nixos.hive_file(s, hive, where)
    about = describe(s, f)
    names = selected(on or [], {n: a["tags"] for n, a in about.items()})
    if not names:
        return {}
    local = [n for n in names if not about[n]["targetHost"]]
    if local:
        raise nixos.NixosError(f"{', '.join(local)} has no targetHost: it cannot be proven from here")
    # Built and copied first, by Colmena, and nothing activated: a build or a
    # copy that fails leaves every node as it was.
    nixos.apply(s, hive, ev, "push", names, where)
    if any(about[n]["keys"] for n in names):
        nixos.apply(s, hive, ev, "keys", names, where)
    tops = toplevels(s, f, names)
    before = running(about, names)
    silent = [f"{n} ({before[n]['error']})" for n in names if "error" in before[n]]
    if silent:
        raise nixos.NixosError(f"nothing was activated: no answer from {', '.join(silent)}")
    ev.check()
    first(tops)
    # From here on a cancel changes nothing: each node settles by itself, and
    # this only waits for it.
    did = uuid.uuid4().hex[:12]

    def prove(n: str) -> dict[str, Any]:
        # Its time starts here: it may have waited for a free worker.
        r = trial(about[n], did, tops[n], before[n]["running"],
                  lambda a: ev.emit("nixos", "node", hive=hive, node=n, **a), clock, sleep)
        ev.emit("nixos", "proven", hive=hive, node=n, **r)
        return r

    with ThreadPoolExecutor(max_workers=16) as pool:
        out = dict(zip(names, pool.map(prove, names)))
    bad = [n for n in names if out[n]["state"] != "healthy"]
    if bad:
        raise ProveError("; ".join(f"{n} is {out[n]['state']}: {out[n]['detail']}" for n in bad), out)
    return out


def status(state: str, result: Optional[dict[str, Any]], preview: bool = False) -> str:
    """A job's state in the words of deployment tracking. `applied`: every
    stage ran and nothing says whether it works. `previewed`: nothing changed."""
    if preview and state == "succeeded":
        return "previewed"
    if state in ("queued", "interrupted", "cancelled"):
        return {"interrupted": "unknown"}.get(state, state)
    if state == "running":
        return "deploying"
    nodes = [n["state"] for n in ((result or {}).get("nodes") or {}).values()]
    if state == "succeeded":
        return "healthy" if nodes and all(x == "healthy" for x in nodes) else "applied"
    if "unhealthy" in nodes or "rolled-back" in nodes:
        return "unhealthy"
    return next((x for x in ("unknown", "waiting") if x in nodes), "failed")
