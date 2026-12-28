"""Staging (docs/staging.md): a new system runs in a guest that is not
production, passes the same trial and checks as in prove.py, and only then is
a candidate for production.

What each guest of an estate declares, and why a method is refused, is
modules/staging.nix; this reads the result from the hive. The staged guest is
made on the server itself and never enters Pulumi's state: it is recognised by
its description, and nothing else is ever stopped or destroyed.

A provider is a class with the operations of `Proxmox`. A method that needs
one it lacks is refused by the model, before anything runs.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import re
import shlex
import subprocess
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import nixos, prove
from .events import Emitter
from .settings import Settings

# These keep their guest: each new version is activated in it, in place.
KEEPS = ("standing", "replica")
COPYING = 24 * 3600  # seconds a copy of all data may take
SNAPSHOT = "fleetkit_staging"
RAW_OK = ("lxc.idmap", "lxc.apparmor.", "lxc.cap.")  # raw lines that say nothing of devices, mounts or networks


class StagingError(nixos.NixosError):
    """Some guest did not pass. `result` has every guest's outcome."""

    def __init__(self, message: str, staged: dict[str, dict[str, Any]]):
        super().__init__(message)
        self.result = {"staging": staged}


def _gib(size: Any) -> str:
    """A declared disk size (GiB, or "20G" / "4T" / "512M") as Proxmox's STORAGE:GiB takes it."""
    n, unit = re.fullmatch(r"([\d.]+)([MGT]?)", str(size)).groups()  # type: ignore[union-attr]
    return f"{float(n) * {'M': 1 / 1024, 'G': 1, '': 1, 'T': 1024}[unit]:g}"


def _ssh(server: dict[str, Any]) -> dict[str, Any]:
    """A server of the model as prove.ssh_command takes a node."""
    return {"targetHost": server["address"], "targetUser": server["user"],
            "privilegeEscalationCommand": ["sudo", "-n", "--"]}


def _run(node: dict[str, Any], script: str, timeout: float = 300, stdin: Any = "") -> str:
    """`script` on `node`, or in the guest it stands for (`inside`); an exit code is an error."""
    kw = {"input": stdin} if isinstance(stdin, str) else {"stdin": stdin}
    try:
        p = subprocess.run(prove.ssh_command(node, script), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, errors="replace", timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise nixos.NixosError(f"no end in {timeout:.0f} s: {script[:120]}")
    if p.returncode != 0:
        said = " ".join((p.stderr or p.stdout).split())[-500:]
        raise nixos.NixosError(f"exit {p.returncode}: {said or script[:120]}")
    return p.stdout


def on_server(server: dict[str, Any], script: str, timeout: float = 300) -> str:
    return _run(_ssh(server), script, timeout)


class Proxmox:
    """A staged container on Proxmox VE, made over SSH to its server."""

    def __init__(self, plan: dict[str, Any]):
        self.plan, self.at, self.of = plan, plan["staged"], plan["source"]
        self.id = str(self.at["vmid"])
        self.mark = f"fleetkit staging of {plan['guest']}"
        self.note = f"/var/lib/fleetkit/staging-{self.id}"  # on the server: whose the vmid is, from before it exists
        # What prove.ask takes for a node: a script runs in the staged guest.
        self.node = {**self._server(self.at), "inside": self._inside}

    @staticmethod
    def _server(x: dict[str, Any]) -> dict[str, Any]:
        return _ssh(x["server"])

    def _inside(self, script: str) -> str:
        return shlex.join(["pct", "exec", self.id, "--", "/bin/sh", "-c",
                           'PATH=/run/current-system/sw/bin:$PATH exec bash -c "$0"', script])

    def _run(self, node: dict[str, Any], script: str, timeout: float = 300, stdin: Any = "") -> str:
        return _run(node, script, timeout, stdin)

    def host(self, script: str, timeout: float = 300) -> str:
        return self._run(self._server(self.at), "set -euo pipefail\n" + script, timeout)

    def guest(self, script: str, timeout: float = 300, stdin: Any = "") -> str:
        return self._run(self.node, "set -euo pipefail\n" + script, timeout, stdin)

    def _config(self, x: dict[str, Any]) -> Optional[dict[str, str]]:
        """The live configuration of a container of a server; None: there is none by that id."""
        i = x["vmid"]
        out = self._run(self._server(x), f"[ ! -e /etc/pve/lxc/{i}.conf ] || pct config {i}")
        return dict(line.split(": ", 1) for line in out.splitlines() if ": " in line) or None

    def found(self) -> Optional[str]:
        """-> None, "ready", or "unfinished" (a run that died left it). Any
        other container by this id is not ours, and refused."""
        c = self._config(self.at)
        if c is None:
            return None
        said = urllib.parse.unquote(c.get("description", "")).strip()
        if said == self.mark:
            return "ready"
        # While Proxmox makes a container it has a lock and no description yet.
        if said == f"{self.mark}, unfinished" or (not said and c.get("lock") == "create" and self.host(
                f"cat {self.note} 2>/dev/null || true").strip() == self.mark):
            return "unfinished"
        raise nixos.NixosError(f"container {self.id} on {self.at['server']['id']} is not a staged guest of "
                               f"{self.plan['guest']} (its description says so): it is left alone")

    def destroy(self) -> None:
        if self.found():
            self.host(f"pct unlock {self.id} || true; pct set {self.id} --protection 0 || true\n"
                      f"! pct status {self.id} | grep -q running || pct stop {self.id}\n"
                      f"pct destroy {self.id} --purge 1\nrm -f {self.note}", 1800)

    def cut(self) -> None:
        """Off the network, stopped, and not started with its server."""
        if self.found():
            self.host(f"pct set {self.id} --onboot 0 --net0 {self._net(down=True)}\n"
                      f"! pct status {self.id} | grep -q running || pct stop {self.id}")

    def _net(self, down: bool) -> str:
        a = self.at
        opts = ["name=eth0", f"bridge={a['bridge']}", f"ip={a['address']}", "type=veth"]
        opts += [f"gw={a['gateway']}"] if a["gateway"] else []
        opts += [f"tag={a['vlan']}"] if a["vlan"] else []
        return ",".join(opts + ["link_down=1"] if down else opts)

    def make(self) -> None:
        """The staged guest, running, with its own address and its network off."""
        how, unfinished = self.plan["method"], shlex.quote(f"{self.mark}, unfinished")
        name, i, src = shlex.quote(self.at["name"]), self.id, self.of["vmid"]
        self.host(f"mkdir -p /var/lib/fleetkit\necho {shlex.quote(self.mark)} >{self.note}")
        # In the same breath as the copy: it must not come up as its original when the server restarts now.
        apart = f"pct set {i} --onboot 0 --net0 {self._net(down=True)}"
        if how == "throwaway":
            self._create(name, unfinished)
        elif how in ("clone", "standing"):
            self._disks()
            drop = f"! pct listsnapshot {src} | grep -qw {SNAPSHOT} || pct delsnapshot {src} {SNAPSHOT}"
            self.host(f"{drop}\npct snapshot {src} {SNAPSHOT}\ntrap '{drop}' EXIT\n"
                      f"pct clone {src} {i} --snapname {SNAPSHOT} --full 0 --hostname {name} --description {unfinished}\n"
                      f"{apart}", COPYING)
        else:
            out = f"vzdump {src} --mode snapshot --stdout --stdexcludes 0 --quiet 1"
            into = f"pct restore {i} - {self._disks()} --unique 1 --start 0 --hostname {name} --description {unfinished}"
            if self.of["server"]["id"] == self.at["server"]["id"]:
                self.host(f"{out} | {into}\n{apart}", COPYING)
            else:
                self._across(out, f"{into} && {apart}")
        self._detach()
        self.boot()
        if self.plan["prepare"]:
            self.guest(self.plan["prepare"], 3600)

    def ready(self) -> None:
        """It may be used from now on: found again by the next run, and started with its server if it is kept."""
        self.host(f"pct set {self.id} --onboot {int(self.plan['method'] in KEEPS)} --description {shlex.quote(self.mark)}")

    def connect(self) -> None:
        """The network on, and what failed without it started again."""
        self.host(f"pct set {self.id} --net0 {self._net(down=False)}")
        self.guest("systemctl reset-failed; systemctl start --no-block default.target; "
                   "timeout 120 systemctl is-system-running --wait || true", 180)

    def _create(self, name: str, description: str) -> None:
        d, a = self.plan["declared"], self.at
        if not d["template"]:
            raise nixos.NixosError(f"{self.plan['guest']} declares no template to create a throwaway guest from")
        features = [f"{k}={';'.join(v) if isinstance(v, list) else int(v)}" for k, v in d["features"].items() if v]
        args = ["pct", "create", self.id, d["template"], "--unprivileged", str(int(d["unprivileged"])),
                "--rootfs", f"{a['datastore']}:{_gib(d['rootSize'])}"]
        for n, m in enumerate(d["mounts"]):
            if not m["size"]:
                raise nixos.NixosError(f"{m['path']} of {self.plan['guest']} has no size, so it cannot be created")
            args += [f"--mp{n}", f"{a['datastore']}:{_gib(m['size'])},mp={m['path']}"]
        for flag, v in (("ostype", d["osType"]), ("features", ",".join(features)), ("cores", d["cores"]),
                        ("memory", d["memoryMiB"]), ("swap", d["swapMiB"])):
            args += [f"--{flag}", str(v)] if v not in (None, "") else []
        self.host(f"{shlex.join(args)} --hostname {name} --description {description}", 1800)

    def _disks(self) -> str:
        """The original's disks, as options that make the same ones on the
        target (a restore from a pipe must be told). A directory of the server
        is refused: a copy would write to what its original uses."""
        c = self._config(self.of)
        if c is None:
            raise nixos.NixosError(f"{self.plan['guest']} ({self.of['vmid']}) does not exist on "
                                   f"{self.of['server']['id']}: there is nothing to copy")
        mounts = {k: v.split(",") for k, v in c.items() if re.fullmatch(r"rootfs|mp\d+", k)}
        shared = [k for k, v in mounts.items() if v[0].startswith("/")]
        if shared:
            raise nixos.NixosError(f"{self.plan['guest']} mounts directories of its server ({', '.join(sorted(shared))}); "
                                   "a copy would write to them too")
        raw = sorted(k for k in c if k.startswith("lxc.") and not k.startswith(RAW_OK))
        if raw:
            raise nixos.NixosError(f"{self.plan['guest']} has raw settings a copy would share with it: {', '.join(raw)}")
        left = [k for k, v in mounts.items() if k != "rootfs" and "backup=1" not in v]
        if left and self.plan["method"] in ("copy", "replica"):
            raise nixos.NixosError(f"{', '.join(left)} of {self.plan['guest']} is not in its backups (backup=1), "
                                   "so a copy would lack its data")
        args = []
        for k, (_, *opts) in sorted(mounts.items()):
            size = next(o[5:] for o in opts if o.startswith("size="))
            args += [f"--{k}", ",".join([f"{self.at['datastore']}:{_gib(size)}", *(o for o in opts if not o.startswith("size="))])]
        return shlex.join(args)

    def _across(self, out: str, into: str) -> None:
        """A backup on one server, restored on another, through the runner."""
        failed: Optional[nixos.NixosError] = None
        with tempfile.TemporaryFile() as said:  # a pipe nobody reads would stop the backup once full
            with subprocess.Popen(prove.ssh_command(self._server(self.of), out), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=said) as p:
                try:
                    self._run(self._server(self.at), into, COPYING, p.stdout)
                except nixos.NixosError as e:
                    failed = e
                finally:
                    p.stdout.close()  # type: ignore[union-attr]  # a restore that failed ends the backup
            said.seek(0)
            why = " ".join(said.read().decode(errors="replace").split())[-400:]
        if p.returncode != 0 and why:  # the cause, when the restore only saw an early end
            raise nixos.NixosError(f"the backup of {self.plan['guest']} exited {p.returncode}: {why}"
                                   + (f"; the restore: {failed}" if failed else ""))
        if failed or p.returncode != 0:
            raise failed or nixos.NixosError(f"the backup of {self.plan['guest']} exited {p.returncode}")

    def _detach(self) -> None:
        """Nothing of the original but its disks' contents: no address, no other
        network, no device, hook or lock; and the limits of the target."""
        c, a = self._config(self.at) or {}, self.at
        gone = [k for k in c if re.fullmatch(r"(net[1-9]\d*|dev\d+)", k) or k in ("hookscript", "startup")]
        cap = {"cores": min(int(c.get("cores", a["cores"] or 0)), a["cores"]) if a["cores"] else None,
               "memory": a["memoryMiB"]}
        self.host(f"pct set {self.id} --protection 0\n"
                  f"pct set {self.id} --net0 {self._net(down=True)} --onboot 0 "
                  "--tags fleetkit-staging" + "".join(f" --{k} {v}" for k, v in cap.items() if v)
                  + (f" --delete {','.join(gone)}" if gone else ""))

    def connected(self) -> bool:
        return "link_down=1" not in (self._config(self.at) or {}).get("net0", "link_down=1")

    def running(self) -> bool:
        return "running" in self.host(f"pct status {self.id}")

    def boot(self) -> None:
        """Started with its network off."""
        self.host(f"pct set {self.id} --net0 {self._net(down=True)}\npct start {self.id}")
        self.host(f"for n in $(seq 60); do pct exec {self.id} -- /bin/sh -c '[ -e /run/current-system ]' </dev/null "
                  "&& exit 0; sleep 1; done; echo it did not start >&2; exit 1")
        # `degraded` is no reason to stop: units may miss the network that is off.
        self.guest("timeout 120 systemctl is-system-running --wait || true", 180)

    def apart(self) -> None:
        """Refuse to go on when the staged guest can open a connection to its original."""
        live = self._run(self._server(self.of), f"lxc-info -n {self.of['vmid']} -iH 2>/dev/null || true").split()
        addresses = sorted({a for a in [*self.of["addresses"], *live] if a and not a.startswith("fe80")})
        if not addresses and self.plan["method"] != "throwaway":
            raise nixos.NixosError(f"no address of {self.plan['guest']} is known, so nothing says that the staged guest "
                                   "cannot reach it")
        gw = self.at["gateway"]
        wait = f"for n in $(seq 15); do ping -c1 -W1 {gw} >/dev/null 2>&1 && break; sleep 1; done\n" if gw else ""
        # An address the staged guest has itself (a bridge inside it) is not the original.
        reached = self.guest(f"command -v ping timeout >/dev/null\n{wait}for a in {' '.join(addresses)}; do\n"
                             "  ! ip -o addr | grep -qF \" $a/\" || continue\n"
                             "  if ping -c1 -W2 $a >/dev/null 2>&1 || timeout 3 bash -c \"</dev/tcp/$a/22\" 2>/dev/null\n"
                             "  then echo $a; fi\ndone").split()
        if reached:
            raise nixos.NixosError(f"the staged guest reaches its original at {', '.join(reached)}, so it was stopped: "
                                   "the target's network must not reach production")

    def push(self, top: str) -> None:
        """What the guest lacks of the closure, through the server: no key and no network of the guest is needed."""
        paths = subprocess.run(["nix-store", "-qR", top], check=True, capture_output=True, text=True).stdout
        lacks = set(self.guest("xargs nix-store --check-validity --print-invalid", stdin=paths).split())
        send = [p for p in paths.split() if p in lacks]  # still in the order an import needs
        if not send:
            return
        with subprocess.Popen(["nix-store", "--export", *send], stdout=subprocess.PIPE) as p:
            try:
                self.guest("nix-store --import >/dev/null", COPYING, p.stdout)
            finally:
                p.stdout.close()  # type: ignore[union-attr]


PROVIDERS: dict[str, Callable[[dict[str, Any]], Any]] = {"proxmox": Proxmox}


def plans(s: Settings, f: str, on: list[str]) -> dict[str, dict[str, Any]]:
    """What the hive's guests declare: {name: plan}, those with a method that
    stages, or the ones `on` selects."""
    all_ = prove._eval(s, f, "{ nodes, ... }: builtins.mapAttrs (_: n: { inherit (n.config.deployment) tags; "  # noqa: SLF001
                             "plan = (n.config.fleetkit.deploy.model or { }).staging or null; "
                             "timeout = let d = n.config.fleetkit.deploy or { }; in "
                             "(d.checkTimeout or 120) + (d.confirmTimeout or 120); }) nodes")
    names = prove.selected(on, {n: a["tags"] for n, a in all_.items()})
    return {n: {**(all_[n]["plan"] or {"method": "none"}), "timeout": all_[n]["timeout"]} for n in names}


def build(s: Settings, f: str, names: list[str], where: Path) -> dict[str, dict[str, str]]:
    """Built here -> {name: {top: production's system, staged: the one to try}};
    the two differ only for a guest with a staging `module`."""
    data = Path(f).with_suffix(".staging.json")
    data.write_text(json.dumps(names))
    head = f"{{ nodes, lib, ... }}: let names = builtins.fromJSON (builtins.readFile {json.dumps(str(data))}); " \
           "staged = n: let m = (nodes.${n}.config.fleetkit.deploy.model or { }).module or null; in " \
           "(if m == null then nodes.${n} else nodes.${n}.extendModules { modules = [ m ]; }).config.system.build.toplevel; in "
    out = prove._eval(s, f, head + "lib.genAttrs names (n: { top = nodes.${n}.config.system.build.toplevel.outPath; "  # noqa: SLF001
                                   "staged = (staged n).outPath; drv = (staged n).drvPath; })")
    p = subprocess.run([s.colmena, "eval", "--instantiate", "-f", f, "--impure", "-E", head + "map staged names"],
                       cwd=s.flake, capture_output=True, text=True)
    if p.returncode != 0:
        raise nixos.NixosError(f"the staged systems do not evaluate: {p.stderr[-500:]}")
    for n in names:
        p = subprocess.run([s.nix, "build", "--out-link", str(where / f"staged-{n}"), f"{out[n].pop('drv')}^out"],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise nixos.NixosError(f"the system of {n} does not build: {p.stderr[-1500:]}")
    return out


@contextlib.contextmanager
def _alone(s: Settings, guest: str) -> Iterator[None]:
    """One run per staged guest, among the runs that share this state directory."""
    d = s.state_dir / "staging"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{guest.replace('/', '.')}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise nixos.NixosError(f"another run is staging {guest}")
        yield


def stage(plan: dict[str, Any], top: str, say: Callable[..., None], check: Callable[[], None] = lambda: None,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """One guest: `top` in its staged guest. -> {state: passed|failed, detail, previous, running}."""
    p, keeps = PROVIDERS[plan["provider"]](plan), plan["method"] in KEEPS
    have = p.found()
    if have and (have == "unfinished" or not keeps):
        say("destroy", why="left by a run that did not end")
        p.destroy()
        have = None
    kept = bool(have)

    def apart() -> None:
        try:
            p.apart()
        except BaseException:
            p.cut()
            raise

    try:
        check()
        if not have:
            say("make")
            p.make()
        elif not p.running():
            p.boot()
        if not have or not p.connected():
            p.connect()
        apart()
        p.ready()
        kept = keeps
        check()
        say("push")
        p.push(top)
        did = uuid.uuid4().hex[:12]
        node = {**p.node, "timeout": plan["timeout"], "strict": True}
        before = prove.running({"g": node}, ["g"])["g"].get("running")
        say("trial", system=top)
        r = prove.trial(node, did, top, before, lambda a: say("node", **a), clock, sleep)
        why = "" if r["state"] == "healthy" else f"{r['state']}: {r['detail']}"
        if not why and plan["soak"]:
            say("soak", seconds=plan["soak"])
            why = _soak(node, did, plan["soak"], check, clock, sleep)
            if why and keeps:
                prove.ask(node, f"bash /run/fleetkit/{did}.sh back {did} {shlex.quote(why[:300])}; "
                                f"bash /run/fleetkit/{did}.sh settle {did} 0", timeout=prove.ACTIVATION)
        if not why:
            apart()  # again: the new system may route differently
        now = prove.running({"g": node}, ["g"])["g"].get("running")
        return {"state": "failed" if why else "passed", "detail": why, "previous": before, "running": now}
    finally:
        if not kept or not keeps:
            say("destroy")
            try:
                p.destroy()
            except nixos.NixosError as e:  # the outcome stands; the next run destroys it first
                say("error", error=f"the staged guest is still there: {e}")


def _soak(node: dict[str, Any], did: str, seconds: int, check: Callable[[], None], clock: Callable[[], float],
          sleep: Callable[[float], None]) -> str:
    """The checks again and again for `seconds`. -> why it failed: twice in a row, one miss is not a fault."""
    end, missed = clock() + seconds, 0
    while True:
        check()
        a = prove.ask(node, f"bash /run/fleetkit/{did}.sh recheck {did}", timeout=600)
        missed = 0 if a.get("state") == "passing" else missed + 1
        if missed == 2:
            return f"passed at first, then not: {a.get('detail') or a.get('error')}"
        if clock() >= end and not missed:
            return ""
        sleep(5 if missed else min(60, max(5, seconds / 10)))


def run(s: Settings, hive: str, ev: Emitter, on: Optional[list[str]] = None, where: Path | None = None,
        reuse: bool = False) -> dict[str, dict[str, Any]]:
    """Stage the guests of the hive that declare a method (or those `on`
    selects). Production is not changed. -> {guest: {method, state, system,
    exact, detail, ...}}; StagingError when one did not pass. `reuse`: a system
    that passed last time, staged the same way, is not tried again (promote.py:
    the approval comes after the staging)."""
    ev.check()
    f = nixos.hive_file(s, hive, where)
    want = plans(s, f, on or [])
    out: dict[str, dict[str, Any]] = {
        n: {"method": "none", "state": "unstaged", "detail": "it declares no staging"}
        for n, p in want.items() if p["method"] == "none" and on}
    names = [n for n in sorted(want) if want[n]["method"] != "none"]
    tops = build(s, f, names, Path(f).parent) if names else {}
    # shortcut: one after the other; side by side when an estate stages many guests at once
    for n in names:
        ev.check()
        plan, began = want[n], time.monotonic()

        def say(kind: str, n: str = n, **kw: Any) -> None:
            ev.emit("staging", kind, guest=n, **kw)
        say("start", method=plan["method"], on=plan["staged"]["server"]["id"])
        r = {"method": plan["method"], "system": tops[n]["top"], "exact": tops[n]["top"] == tops[n]["staged"]}
        passed = s.state_dir / "staging" / f"{plan['guest'].replace('/', '.')}.passed.json"
        this = {"system": r["system"], "tried": tops[n]["staged"], "plan": plan}
        try:
            with _alone(s, plan["guest"]):
                if reuse and passed.exists() and json.loads(passed.read_text()) == this:
                    r |= {"state": "passed", "detail": "it passed before"}
                else:
                    passed.unlink(missing_ok=True)
                    r |= stage(plan, tops[n]["staged"], say, ev.check)
                    if r["state"] == "passed":
                        passed.write_text(json.dumps(this))
        except nixos.NixosError as e:
            r |= {"state": "failed", "detail": str(e)}
        out[n] = {**r, "seconds": round(time.monotonic() - began)}
        say(out[n]["state"], **{k: v for k, v in out[n].items() if k != "state"})
    bad = [n for n in names if out[n]["state"] != "passed"]
    if bad:
        raise StagingError("; ".join(f"{n} failed staging ({out[n]['method']}): {out[n]['detail']}" for n in bad), out)
    return out
