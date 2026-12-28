"""`fleetkit unlock` (unlock.py) with the fake engine."""
import pytest

import fakes
from fakes import CT
from fleetkit_cli import guard, unlock
from fleetkit_cli.events import Emitter


@pytest.fixture
def lab(estate):
    p = fakes.program(web={"type": CT, "properties": {"nodeName": "pve1", "vmId": 101}})
    w = estate.stack(p)
    w.in_state(p, "web", "101", protect=True)
    return estate, w


def go(estate, apply=False):
    return unlock.run(estate.s, "mini", "mini-guests", Emitter(lambda e: None), apply)


def test_report_releases_nothing(lab):
    estate, w = lab
    assert go(estate)["unlocked"] is False and w.pulumi_cancel == 0


def test_apply_releases_and_keeps_the_state(lab):
    estate, w = lab
    before = dict(w.state)
    assert go(estate, True)["unlocked"] is True
    assert w.pulumi_cancel == 1 and w.state == before


def test_pending_operations_refuse(lab):
    estate, w = lab
    w.pending = [{"type": "creating", "resource": {"urn": "urn:pulumi:main::x::t::web"}}]
    with pytest.raises(guard.GuardError):
        go(estate, True)
    assert w.pulumi_cancel == 0


def test_a_state_that_changes_meanwhile_is_reported(lab, monkeypatch):
    estate, w = lab
    monkeypatch.setattr(fakes.FakeStack, "cancel", lambda self: w.state.clear())
    with pytest.raises(unlock.UnlockError):
        go(estate, True)
