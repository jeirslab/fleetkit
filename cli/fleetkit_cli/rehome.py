"""Rehome: record that a guest now lives on another node, without replacing it.

A guest that was moved by hand in Proxmox (`pct migrate`, restore from a
backup) is still in the stack's state under its old node. The declaration now
says the new one, and `node_name` is replace-forcing, so a deploy would plan
delete-replaced / create-replacement for a live guest. `fleetkit forget`
refuses (the program declares it, and the guest exists) and `fleetkit adopt`
skips what is already in state. This does the two in order, for one guest:

  1. the resource is declared (a Proxmox container or VM with a literal
     nodeName), is in state, and its state node differs from the declared one;
  2. the cluster (the provider's own endpoint and token, as forget reads
     them) reports its vmid, and on the DECLARED node: the guest really is
     there; and the stack's adoption id is `<declared node>/<vmid>`;
  3. with apply only: the state is saved (`pulumi stack export`, no secrets in
     clear, mode 0600, under <state dir>/rehome/), the entry is unprotected
     and dropped (`pulumi state delete`: nothing real is touched), and
     `adopt` imports it again by the new id, for this resource alone
     (`--accept-update` only when asked: an import that does not record cpu or
     memory plans an update that reboots a guest, unless the model sets
     adoption.unrecorded = "ignore"). adopt's own checks follow: the adopted
     guest is `same` in a preview of the real program and no guest is deleted
     or replaced, in this stack or any other;
  4. if anything fails before the import is applied, the saved state is
     imported back (`pulumi stack import`): the entry is where it was.

Without apply it reports what it would do and changes nothing.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import adopt, backends, forget, guard, infra, render
from .events import Emitter
from .guests import GUEST_TYPES
from .settings import Settings


class RehomeError(Exception):
    pass


def _node(side: dict[str, Any]) -> Optional[str]:
    v = side.get("nodeName", side.get("node_name"))
    return v if isinstance(v, str) and v else None


def _save(real: Any, s: Settings, stack: str) -> Path:
    out = real._run_pulumi_cmd_sync(["stack", "export"])  # noqa: SLF001 - no public call for it
    d = Path(s.state_dir) / "rehome"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{stack}-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(out.stdout)
    return path


def _restore(real: Any, path: Path, urn: str) -> None:
    real._run_pulumi_cmd_sync(["stack", "import", "--file", str(path)])  # noqa: SLF001
    if not any(x["urn"] == urn for x in infra.state(real)):
        raise RehomeError(f"{urn} is not in the state after importing {path}: restore it by hand from that file")


def run(s: Settings, estate: str, stack: str, key: str, ev: Emitter, apply: bool = False,
        accept_update: bool = False, fetch: Optional[Callable[[str, str, bool], dict[str, str]]] = None,
        adopt_run: Optional[Callable[..., dict[str, Any]]] = None) -> dict[str, Any]:
    """-> {estate, stack, key, urn, vmid, from, to, liveNode, adoptId, apply, rehomed, backup?, adopt?, restored?};
    RehomeError when refused."""
    fetch = fetch or forget.cluster_guests
    adopt_run = adopt_run or adopt.run
    st = render.stacks_of(s, estate, [stack])[stack]
    with render.Run(s, "rehome") as rundir:
        project = render.render(s, stack, st, ev, rundir)
        program = guard.load_program(project.wd)
        decl = (program.get("resources") or {}).get(key)
        if decl is None:
            raise RehomeError(f"{key} is not a resource of {stack}")
        if decl["type"] not in GUEST_TYPES:
            raise RehomeError(f"{key} is a {decl['type']}, not a container or VM: only a guest has a node to rehome")
        to = _node(decl.get("properties") or {})
        if not to:
            raise RehomeError(f"{key}: the declared nodeName is not a literal string, so the node to rehome to is unknown")
        urn = guard.urns(s.stack, program)[key]
        env = backends.env_for(s, stack, st["backend"], ev, st)
        real = infra.open_stack(s, project.wd, stack, env, ev, install=False)
        resources = forget._secret_state(real)  # noqa: SLF001
        for e in resources:  # a provider's inputs and outputs hold the token
            for side in ("inputs", "outputs"):
                tok = forget._first(e.get(side) or {}, "apiToken", "api_token")  # noqa: SLF001
                if isinstance(tok, str):
                    ev.secret(tok)
        r = next((x for x in resources if x["urn"] == urn), None)
        if r is None:
            raise RehomeError(f"{urn} is not in the state of {stack}: it is adopted, not rehomed (`fleetkit adopt`)")
        was = _node(r.get("inputs") or {}) or _node(r.get("outputs") or {})
        if was == to:
            raise RehomeError(f"{key} is recorded on {to} already: nothing to rehome")
        endpoint, token, insecure, vmid = forget.access(resources, r, ev,
                                                         lambda u: forget._from_program(s, st, program, u, ev))  # noqa: SLF001
        live = fetch(endpoint, token, insecure).get(vmid)
        if live != to:
            raise RehomeError(f"vmid {vmid} ({key}) is {'on ' + live if live else 'not in the cluster'} at {endpoint}, "
                              f"not on {to}, where the declaration puts it: move it first, or correct the declaration")
        aid = (st.get("adoptIds") or {}).get(key)
        if aid != f"{to}/{vmid}":
            raise RehomeError(f"{key}: the adoption id of the stack is {aid!r}, not '{to}/{vmid}'")
        report: dict[str, Any] = {"estate": estate, "stack": stack, "key": key, "urn": urn, "vmid": vmid,
                                  "from": was, "to": to, "liveNode": live, "adoptId": aid,
                                  "protected": bool(r.get("protect")), "apply": apply, "rehomed": False}
        if not apply:
            return report
        ev.check()
        backup = report["backup"] = str(_save(real, s, stack))
        ev.emit("rehome", "saved", stack=stack, path=backup)
        try:
            if report["protected"]:
                infra.unprotect(real, urn)
            real._run_pulumi_cmd_sync(["state", "delete", urn, "--yes"])  # noqa: SLF001
            ev.emit("rehome", "delete", stack=stack, urn=urn)
            report["adopt"] = adopt_run(s, estate, ev, stacks=[stack], resources=[key], apply=True,
                                        accept_update=[key] if accept_update else [])
        except BaseException:
            _restore(real, Path(backup), urn)
            raise
        if not report["adopt"]["applied"]:
            _restore(real, Path(backup), urn)
            report["restored"] = True
            return report
        report["rehomed"] = report["adopt"]["ok"]
    return report


def text(report: dict[str, Any]) -> list[str]:
    lines = [f"{report['stack']}: {report['key']} (vmid {report['vmid']}): state says {report['from']}, "
             f"declared and live on {report['to']}; adopt id {report['adoptId']}"]
    if report.get("adopt"):
        lines += adopt.text(report["adopt"])
    if report.get("restored"):
        lines.append(f"  adopt did not apply: the state was put back from {report['backup']}")
    elif report["rehomed"]:
        lines.append(f"  rehomed; the state before it is kept in {report['backup']}")
    elif report["apply"]:
        lines.append(f"  applied, but the check after it failed (see above); the state before is {report['backup']}")
    else:
        lines.append("  would drop this one entry from state and adopt it again on the new node "
                     "(--apply to do it); nothing real is touched")
    return lines
