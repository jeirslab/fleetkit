"""Unlock: release the lock a dead run left on a stack (`pulumi cancel`).

On a self-managed backend `pulumi cancel` deletes the stack's lock files and
stops nothing: a run that is still alive goes on writing the state unguarded.
Pulumi has no listing of the locks; the refusal of the blocked command names
each holder (user, host, pid, time). Whoever unlocks has to know that run is
dead. A state with pending operations is refused: what that run left half done
is settled first (infra.refuse_pending).

Without apply it reports the state and changes nothing.
"""
from __future__ import annotations

from typing import Any

from . import backends, infra, render
from .events import Emitter
from .settings import Settings


class UnlockError(Exception):
    pass


def run(s: Settings, estate: str, stack: str, ev: Emitter, apply: bool = False) -> dict[str, Any]:
    """-> {estate, stack, resources, apply, unlocked}; GuardError when the state has pending operations."""
    st = render.stacks_of(s, estate, [stack])[stack]
    with render.Run(s, "unlock") as rundir:
        project = render.render(s, stack, st, ev, rundir)
        env = backends.env_for(s, stack, st["backend"], ev, st)
        real = infra.open_stack(s, project.wd, stack, env, ev, install=False)
        before = infra.exported(real)
        infra.refuse_pending(stack, before, lambda urn: urn.rsplit("::", 1)[-1])
        report = {"estate": estate, "stack": stack, "resources": len(before.get("resources") or []),
                  "apply": apply, "unlocked": False}
        if not apply:
            return report
        ev.check()
        real.cancel()
        ev.emit("unlock", "cancel", stack=stack)
        if infra.exported(real) != before:
            raise UnlockError(f"the lock of {stack} is released, but its state changed meanwhile: "
                              f"another run is writing it. Deploy nothing before that is settled")
        report["unlocked"] = True
    return report


def text(report: dict[str, Any]) -> list[str]:
    return [f"{report['stack']}: {report['resources']} resources in state, no pending operations",
            "  lock released; the state is unchanged" if report["unlocked"]
            else "  every lock of this stack would be released (--apply to do it). Only when the run that holds it is dead"]
