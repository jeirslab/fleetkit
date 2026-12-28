"""Reporting deploys back to GitHub: a commit status per estate
(context fleetkit/<estate>) and one comment per estate on the pull request,
edited in place as the PR moves. Needs a token that may write statuses and
issue comments on the repo. stdlib only.
"""
from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, token: str, api: str = "https://api.github.com", token_file: str | None = None):
        self.token, self.api, self.token_file = token, api.rstrip("/"), token_file

    def _token(self) -> str:
        if self.token_file:
            try:
                return open(self.token_file).read().strip() or self.token
            except OSError:
                return self.token  # the value read at start; GitHub says if it has expired
        return self.token

    def _req(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(f"{self.api}{path}", data=data, method=method, headers={
            "Authorization": f"Bearer {self._token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "fleetkit",
        })
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise GitHubError(f"{method} {path}: {e.code} {e.read()[:300]!r}")
        return json.loads(raw) if raw else None

    def status(self, repo: str, sha: str, state: str, context: str, description: str,
               url: str | None = None) -> None:
        """state: pending | success | failure | error."""
        body = {"state": state, "context": context, "description": description[:139]}
        if url:
            body["target_url"] = url
        self._req("POST", f"/repos/{repo}/statuses/{sha}", body)

    def comment(self, repo: str, pr: int, marker: str, body: str) -> None:
        """Create the PR's comment carrying `marker`, or edit it in place."""
        tag = f"<!-- {marker} -->"
        text = f"{tag}\n{body}"
        page = 1
        while True:
            comments = self._req("GET", f"/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}") or []
            for c in comments:
                if tag in (c.get("body") or ""):
                    self._req("PATCH", f"/repos/{repo}/issues/comments/{c['id']}", {"body": text})
                    return
            if len(comments) < 100:
                break
            page += 1
        self._req("POST", f"/repos/{repo}/issues/{pr}/comments", {"body": text})

    # ── verified runs (runs.py: the Forge adapter) ───────────────────────
    def merged_pr(self, repo: str, sha: str) -> dict[str, Any] | None:
        """The merged pull request whose merge commit is `sha`, else None.
        GitHub lists merged pull requests for a commit only once it is on the
        default branch: the deploy branch must be the repository's default.
        Right after a merge the link can lag: asked again a few times."""
        for wait in (2, 5, 10, None):
            for pr in self._req("GET", f"/repos/{repo}/commits/{sha}/pulls") or []:
                if pr.get("merged_at") and pr.get("merge_commit_sha") == sha:
                    return pr
            if wait:
                time.sleep(wait)
        return None

    def commit(self, repo: str, sha: str) -> dict[str, Any]:
        """Who wrote `sha` as GitHub knows it: author login, whether GitHub
        verified its signature, and the files it changes (None past GitHub's
        300-file page: too many to vouch for)."""
        c = self._req("GET", f"/repos/{repo}/commits/{sha}") or {}
        files = [f["filename"] for f in c.get("files") or []]
        return {"login": (c.get("author") or {}).get("login"),
                "verified": bool(((c.get("commit") or {}).get("verification") or {}).get("verified")),
                "files": files if len(files) < 300 else None}

    def checks(self, repo: str, sha: str) -> dict[str, str]:
        """Check-run name ("workflow / job" for a GitHub Actions job, so two
        workflows may share a job name; a bare job name also resolves while only one
        workflow has it; any other app's run keeps its own name) or status
        context -> its outcome on `sha`. Per app the newest run of a name
        counts; when apps disagree the worst wins, so a later green run
        elsewhere does not hide a red one."""
        out: dict[str, str] = {}
        # The combined status holds the newest status of each context.
        st = self._req("GET", f"/repos/{repo}/commits/{sha}/status?per_page=100") or {}
        for s in st.get("statuses") or []:
            out[s["context"]] = s["state"]
        # check suite -> workflow name and file: a check run does not carry its workflow.
        # Needs actions:read; without it names stay bare, as before this lookup.
        wf: dict[int, str] = {}
        wpath: dict[int, tuple[str, str]] = {}
        heads: set[tuple[str, str]] = set()  # (head repository, branch) of the pull_request runs
        try:
            wpage = 1
            while True:
                got = (self._req("GET", f"/repos/{repo}/actions/runs?head_sha={sha}&per_page=100&page={wpage}") or {}).get("workflow_runs") or []
                wf.update({r["check_suite_id"]: r["name"] for r in got})
                wpath.update({r["check_suite_id"]: (r["path"], r.get("event", "")) for r in got if r.get("path")})
                heads |= {((r.get("head_repository") or {}).get("full_name", ""), r.get("head_branch") or "")
                          for r in got if str(r.get("event", "")).startswith("pull_request")}
                if len(got) < 100:
                    break
                wpage += 1
        except GitHubError:
            wf, wpath = {}, {}
        # Newest per (app, workflow file and event, name): every event starts a new check
        # suite (a title edit re-runs ticket-key), so the newest run of one file counts.
        # The event is in the key: a workflow_dispatch run skips pull_request-only jobs and
        # must not replace the pull request's red one (the price: a red or pending run of
        # another event on the commit also holds it). A run does not name the pull request
        # that started it, so this holds only while one can have: every pull_request run
        # comes from one head branch (a fork's run names the fork) and exactly one pull
        # request of that branch, open or closed, has the commit as its head. Otherwise
        # the suite stays the key and the worst wins, as before.
        single = False
        if len(heads) == 1:
            (head_repo, branch), = heads
            try:
                prs = self._req("GET", f"/repos/{repo}/pulls?state=all&per_page=100"
                                       f"&head={quote(head_repo.split('/')[0] + ':' + branch, safe='')}")
                single = isinstance(prs, list) and len(prs) < 100 and \
                    sum(1 for pr in prs if (pr.get("head") or {}).get("sha") == sha
                        and ((pr.get("head") or {}).get("repo") or {}).get("full_name") == head_repo) == 1
            except GitHubError:
                single = False
        if not single:
            wpath = {}
        # Across files the worst wins below, so a second workflow that takes the same
        # `name:` (a PR author picks it) cannot hide a red run with a later green one.
        # Without the file (no actions:read) the suite stands in: stricter, never looser.
        newest: dict[tuple[str, Any, str], tuple[dict[str, Any], str | None, str | None]] = {}
        page = 1
        while True:
            got = (self._req("GET", f"/repos/{repo}/commits/{sha}/check-runs?per_page=100&page={page}") or {})
            runs = got.get("check_runs") or []
            for c in runs:
                suite = (c.get("check_suite") or {}).get("id")
                w = wf.get(suite)
                k = ((c.get("app") or {}).get("slug", ""), wpath.get(suite, suite), f"{w} / {c['name']}" if w else c["name"])
                if k not in newest or c["id"] > newest[k][0]["id"]:
                    newest[k] = (c, c["name"] if w else None, w)
            if len(runs) < 100:
                break
            page += 1
        # A workflow job is also reported by its bare name while only one workflow
        # has that name (cutover for configs that still list bare names).
        workflows: dict[str, set[str]] = {}
        for _, bare, w in newest.values():
            if bare:
                workflows.setdefault(bare, set()).add(w or "")
        count = {b: len(ws) for b, ws in workflows.items()}
        ok = ("success", "neutral", "skipped")
        for (_, _, name), (c, bare, _) in sorted(newest.items(), key=lambda kv: (kv[0][0], str(kv[0][1]), kv[0][2])):
            v = c.get("conclusion") or c.get("status") or "pending"
            for n in (name, bare if bare and count[bare] == 1 else None):
                if n and (out.get(n) in ok or n not in out):
                    out[n] = v
        return out

    def fast_forward(self, repo: str, branch: str, sha: str) -> None:
        """Move `branch` to `sha`; GitHub refuses (422) unless it is a fast-forward."""
        self._req("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", {"sha": sha, "force": False})

    def open_pr(self, repo: str, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        return self._req("POST", f"/repos/{repo}/pulls", {"head": head, "base": base, "title": title, "body": body})

    def pull(self, repo: str, number: int) -> dict[str, Any]:
        return self._req("GET", f"/repos/{repo}/pulls/{number}") or {}

    def merge_pull(self, repo: str, number: int, sha: str) -> None:
        """A merge commit, and only of `sha` (GitHub refuses, 409, when the head moved)."""
        self._req("PUT", f"/repos/{repo}/pulls/{number}/merge", {"merge_method": "merge", "sha": sha})

    # ── signed file deletes (infra.py: an estate's dropped repository files) ──
    def delete_files(self, repo: str, branch: str | None, paths: list[str], message: str) -> str | None:
        """Delete `paths` from `branch` (None: the default branch) in ONE commit
        through createCommitOnBranch, which GitHub signs for an App token (the
        REST contents DELETE does not: INFRA-1476). Paths already gone are
        left out; -> the commit's oid, or None when nothing was left."""
        branch = branch or self._req("GET", f"/repos/{repo}")["default_branch"]
        there = []
        for f in paths:
            try:
                self._req("GET", f"/repos/{repo}/contents/{quote(f)}?ref={quote(branch, safe='')}")
                there.append(f)
            except GitHubError as e:
                if ": 404 " not in str(e):
                    raise
        if not there:
            return None
        head = self._req("GET", f"/repos/{repo}/git/ref/heads/{branch}")["object"]["sha"]
        got = self._req("POST", "/graphql", {
            "query": "mutation($i: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $i) { commit { oid } } }",
            "variables": {"i": {"branch": {"repositoryNameWithOwner": repo, "branchName": branch},
                                "message": {"headline": message}, "expectedHeadOid": head,
                                "fileChanges": {"deletions": [{"path": f} for f in there]}}}}) or {}
        if got.get("errors"):
            raise GitHubError(f"createCommitOnBranch {repo}@{branch}: {str(got['errors'])[:300]}")
        return got["data"]["createCommitOnBranch"]["commit"]["oid"]


def app_token(app_id: str, installation_id: str, pem: str, api: str = "https://api.github.com") -> str:
    """An installation token of a GitHub App: a JWT signed with openssl (the key
    on stdin, never on disk or argv), exchanged at the installation."""
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    now = int(time.time())
    signing = (b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "."
               + b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id).strip()}).encode()))
    with tempfile.NamedTemporaryFile() as data:
        data.write(signing.encode())
        data.flush()
        p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", "/dev/stdin", "-binary", data.name],
                           input=pem.encode(), capture_output=True)
    if p.returncode != 0:
        raise GitHubError(f"cannot sign the App JWT: {p.stderr.decode(errors='replace')[-300:]}")
    jwt = f"{signing}.{b64(p.stdout)}"
    return GitHub(jwt, api)._req("POST", f"/app/installations/{str(installation_id).strip()}/access_tokens")["token"]
