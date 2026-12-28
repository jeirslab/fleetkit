"""Promotion (docs/staging.md, "Promotion"): production gets a system that
passed its staging, in place, by itself or after a person approved it.

  prepare   stages what changes, and says of each guest whether it goes on
  apply     switches the guests that go on, each proven (prove.py), after a
            snapshot of every one that holds data

Who decides is modules/promotion.nix. Neither mode skips a step. An approval
names the system it is for (`token`): whatever was built since waits again.
"""
from __future__ import annotations

import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any

from . import nixos, prove, staging
from .events import Emitter
from .settings import Settings

# A node of a site, or a hive from before the model said anything.
UNKNOWN = {"mode": "approval", "why": "the model says nothing about it", "data": True, "server": None}
COPIES = ("copy", "clone", "standing", "replica")  # methods that start from the guest itself
_NAME = re.compile(r"fleetkit_\d{14}")
BEFORE = "before fleetkit promoted a new system"
HEALTHY = "before a promotion by fleetkit that is healthy"  # only these are ever removed


class Waiting(prove.ProveError):
    """Nothing failed, and some guest waits for a person: the deployment is not done."""


def _rules(s: Settings, f: str) -> dict[str, dict[str, Any]]:
    out = prove._eval(s, f, "{ nodes, ... }: builtins.mapAttrs (_: n: "  # noqa: SLF001
                            "(n.config.fleetkit.deploy.model or { }).promotion or null) nodes")
    return {n: r or UNKNOWN for n, r in out.items()}


def token(top: str, snapshot: bool) -> str:
    """What an approval says: this system, and that it goes without a snapshot when none can be taken."""
    return Path(top).name.split("-")[0] + ("" if snapshot else "+no-snapshot")


def _tool(r: dict[str, Any], script: str) -> str:
    """On the guest's server: `$g` is pct or qm, `$i` the vmid, `$api` its path in Proxmox's API."""
    lxc = r["kind"] == "lxc"
    g, t, d = ("pct", "lxc", "lxc") if lxc else ("qm", "qemu", "qemu-server")
    head = f'set -euo pipefail\ng={g} i={int(r["vmid"])}\nconf=/etc/pve/{d}/$i.conf api="/nodes/$(hostname)/{t}/$i"\n'
    return staging.on_server(r["server"], head + script, 1800)


def _look(r: dict[str, Any]) -> tuple[bool, str]:
    """-> (it exists, why no snapshot of it can be taken or ""), as its server says: that it does not answer
    itself says neither."""
    if not r["server"]:
        return True, "fleetkit knows no server that could take one"
    has = _tool(r, '[ -e "$conf" ] || { echo absent; exit 0; }\n'
                   'pvesh get "$api/feature" --feature snapshot --output-format json').strip()
    if has == "absent":
        return False, ""
    return True, "" if json.loads(has).get("hasFeature") else "its storage has none"


def _approvals(approve: list[str], names: list[str]) -> dict[str, str]:
    out = {}
    for a in approve:
        n, eq, which = a.partition("=")
        if n not in names:
            raise nixos.NixosError(f"approved, but not a guest of this deployment: {n}")
        if not eq or not which:
            raise nixos.NixosError(f"approve {n}: say which system, as {n}=<what the waiting deployment said>")
        out[n] = which
    return out


def prepare(s: Settings, hive: str, ev: Emitter, on: list[str], approve: list[str], where: Path) -> dict[str, Any]:
    """Stage every guest that would change; production stays as it is. -> what
    `apply` needs. StagingError when one did not pass: then none goes on."""
    ev.check()
    f = nixos.hive_file(s, hive, where)
    about, rule = prove.describe(s, f), _rules(s, f)
    names = prove.selected(on, {n: a["tags"] for n, a in about.items()})
    approved = _approvals(approve, names)
    if not names:
        return {"go": [], "tops": {}, "wait": {}, "staging": {}, "data": {}}
    tops, live = prove.toplevels(s, f, names), prove.running(about, names)
    changed = [n for n in names if live[n].get("running") != tops[n]]
    seen = {n: _look(rule[n]) for n in changed}
    methods = {n: p["method"] for n, p in staging.plans(s, f, changed).items()} if changed else {}
    # There is nothing to copy yet; the Pulumi stage of this deployment may create it.
    early = [n for n in changed if not seen[n][0] and methods[n] in COPIES]
    tried = [n for n in changed if n not in early]
    staged = staging.run(s, hive, ev, tried, where, reuse=True) if tried else {}
    data = {n: rule[n] for n in tried if rule[n]["data"] and seen[n][0]}
    go, wait = [n for n in names if n not in changed], {}
    for n in changed:
        r, without = rule[n], seen[n][1] if n in data else ""
        this = token(tops[n], not without)
        if n in tried and (approved.get(n) == this or r["mode"] == "automatic" and not without):
            go.append(n)
            ev.emit("promotion", "approved" if n in approved else "automatic", node=n, system=tops[n], why=r["why"],
                    staging=staged[n]["state"])
            continue
        if n in early:
            detail = f"waits to be created: its staging ({methods[n]}) starts from the guest itself; deploy again then"
        else:
            why = r["why"] if r["mode"] == "approval" else "it is automatic"
            why += f"; it may hold data, and no snapshot can be taken first: {without}" if without else ""
            why += f"; {approved[n]} was approved, which is not what waits now" if n in approved else ""
            detail = f"waits for approval: {why}. To let it in: approve {n}={this}"
        wait[n] = {"state": "waiting", "expected": tops[n], "previous": live[n].get("running"),
                   "running": live[n].get("running"), "detail": detail, **({} if n in early else {"approve": f"{n}={this}"})}
        ev.emit("promotion", "waiting", node=n, **wait[n])
    return {"go": sorted(go), "tops": tops, "wait": wait, "staging": staged,
            "data": {n: r for n, r in data.items() if n in go and not seen[n][1]}}


def apply(s: Settings, hive: str, ev: Emitter, todo: dict[str, Any], where: Path) -> dict[str, dict[str, Any]]:
    """-> {node: outcome} as prove.run; Waiting when some wait and the others are healthy."""
    name = f"fleetkit_{time.strftime('%Y%m%d%H%M%S', time.gmtime())}"

    def first(tops: dict[str, str]) -> None:
        other = [n for n in tops if tops[n] != todo["tops"][n]]
        if other:
            raise nixos.NixosError(f"nothing was activated: the system of {', '.join(other)} is not the one that was "
                                   "staged (the Pulumi stage changed what it is built from); deploy again to stage it")
        # Every snapshot before any switch: one that cannot be taken stops them all.
        taken = []
        try:
            for n, r in todo["data"].items():
                ev.check()
                try:
                    _tool(r, f"$g snapshot $i {name} --description '{BEFORE}'")
                except nixos.NixosError as e:
                    raise nixos.NixosError(f"nothing was activated: no snapshot of {n}: {e}")
                taken.append(r)
                ev.emit("promotion", "snapshot", node=n, name=name)
            ev.check()
        except BaseException:
            for r in taken:
                with contextlib.suppress(nixos.NixosError):
                    _tool(r, f"$g delsnapshot $i {name}")
            raise

    nodes: dict[str, dict[str, Any]] = {}
    failed = None
    if todo["go"]:
        try:
            nodes = prove.run(s, hive, ev, todo["go"], where, first=first)
        except prove.ProveError as e:
            failed, nodes = e, e.result["nodes"]
    for n, r in todo["data"].items():
        nodes[n]["snapshot"] = name
        if nodes[n]["state"] == "healthy":
            _prune(r, n, name, ev)
    nodes.update(todo["wait"])
    if failed:
        kept = [n for n in todo["data"] if nodes[n]["state"] != "healthy"]
        raise prove.ProveError(str(failed) + (f"; the data of {', '.join(kept)} from before is in the snapshot {name}, "
                                              "which stays until a person removes it" if kept else ""), nodes)
    if todo["wait"]:
        raise Waiting("; ".join(f"{n} {r['detail']}" for n, r in todo["wait"].items()), nodes)
    return nodes


def _prune(r: dict[str, Any], node: str, new: str, ev: Emitter) -> None:
    """Of the promotions that were healthy only the last one's snapshot stays: old ones fill the storage. The one
    of a promotion that was not may be the only good copy of the data: it is never removed here."""
    try:
        for x in json.loads(_tool(r, 'pvesh get "$api/snapshot" --output-format json')):
            if x["name"] != new and _NAME.fullmatch(x["name"]) and x.get("description", "").strip() == HEALTHY:
                _tool(r, f"$g delsnapshot $i {x['name']}")
        _tool(r, f"pvesh set \"$api/snapshot/{new}/config\" --description '{HEALTHY}'")
    except nixos.NixosError as e:  # the promotion itself is done
        ev.emit("promotion", "error", node=node, error=f"an old snapshot was not removed: {e}")
