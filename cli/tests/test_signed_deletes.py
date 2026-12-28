"""INFRA-1476: a repository file the plan drops is deleted before the up in one
signed commit (createCommitOnBranch), not by the provider's unsigned DELETE."""
from __future__ import annotations

import pytest

from fleetkit_cli import github, infra
from fleetkit_cli.events import Emitter
from fleetkit_cli.github import GitHub, GitHubError

PROV = "urn:pulumi:s::p::pulumi:providers:github::provider-github"
FILE = "urn:pulumi:s::p::github:index/repositoryFile:RepositoryFile::infra_llm"


class FakeGitHub(GitHub):
    def __init__(self, token: str, present: set[str]):
        super().__init__(token)
        self.present, self.calls = present, []

    def _req(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/repos/o/infra":
            return {"default_branch": "unstable"}
        if "/contents/" in path:
            if path.split("/contents/")[1].split("?")[0] not in self.present:
                raise GitHubError(f"{method} {path}: 404 b'Not Found'")
            return {}
        if "/git/ref/heads/" in path:
            return {"object": {"sha": "head1"}}
        if path == "/graphql":
            return {"data": {"createCommitOnBranch": {"commit": {"oid": "c0ffee"}}}}
        raise AssertionError(path)


def test_delete_files_one_signed_commit_skips_missing():
    gh = FakeGitHub("t", {".github/workflows/a.yml"})
    assert gh.delete_files("o/infra", None, [".github/workflows/a.yml", "gone.yml"], "m") == "c0ffee"
    (_, _, body), = [c for c in gh.calls if c[1] == "/graphql"]
    i = body["variables"]["i"]
    assert i["branch"] == {"repositoryNameWithOwner": "o/infra", "branchName": "unstable"}
    assert i["expectedHeadOid"] == "head1"
    assert i["fileChanges"] == {"deletions": [{"path": ".github/workflows/a.yml"}]}
    assert not any(m == "DELETE" for m, _, _ in gh.calls)


def test_delete_files_nothing_left():
    gh = FakeGitHub("t", set())
    assert gh.delete_files("o/infra", "main", ["gone.yml"], "m") is None
    assert not any(p == "/graphql" for _, p, _ in gh.calls)


def test_signed_deletes_from_plan_and_state(monkeypatch, tmp_path):
    made = []
    monkeypatch.setattr(github, "GitHub", lambda token: made.append(FakeGitHub(token, {"llm.yml"})) or made[-1])
    program = {"resources": {"provider-github": {"properties": {"owner": "o", "token": "tok"}}}}
    changes = [{"urn": FILE, "type": infra.REPO_FILE, "op": "delete"},
               {"urn": "other", "type": infra.REPO_FILE, "op": "update"}]
    state = [{"urn": FILE, "provider": f"{PROV}::uuid-1", "retainOnDelete": True,
              "inputs": {"repository": "infra", "file": "llm.yml"}},
             {"urn": FILE + "-old", "provider": f"{PROV}::uuid-1", "inputs": {"repository": "infra", "file": "x"}}]
    changes.append({"urn": FILE + "-old", "type": infra.REPO_FILE, "op": "delete"})
    events = []
    done = infra.signed_deletes(None, tmp_path, "gh", program, changes, state, Emitter(events.append))
    assert done == ["o/infra:llm.yml"]
    assert made[0].token == "tok"
    assert [e["commit"] for e in events if e["kind"] == "signed-delete"] == ["c0ffee"]
    # the entry from before retain_on_delete is left to the provider, with a warning
    assert [e["urn"] for e in events if e["kind"] == "diagnostic"] == [FILE + "-old"]


def test_signed_deletes_nothing_dropped_asks_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(github, "GitHub", lambda token: pytest.fail("no GitHub call without a dropped file"))
    assert infra.signed_deletes(None, tmp_path, "gh", {}, [{"urn": FILE, "type": infra.REPO_FILE, "op": "update"}],
                                [], Emitter(lambda e: None)) == []
