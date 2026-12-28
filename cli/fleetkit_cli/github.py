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
        """Check-run name (a job's own name, not "workflow / job") or status
        context -> its outcome on `sha`. Per app the newest run of a name
        counts; when apps disagree the worst wins, so a later green run
        elsewhere does not hide a red one."""
        out: dict[str, str] = {}
        # The combined status holds the newest status of each context.
        st = self._req("GET", f"/repos/{repo}/commits/{sha}/status?per_page=100") or {}
        for s in st.get("statuses") or []:
            out[s["context"]] = s["state"]
        newest: dict[tuple[str, str], dict[str, Any]] = {}
        page = 1
        while True:
            got = (self._req("GET", f"/repos/{repo}/commits/{sha}/check-runs?per_page=100&page={page}") or {})
            runs = got.get("check_runs") or []
            for c in runs:
                k = ((c.get("app") or {}).get("slug", ""), c["name"])
                if k not in newest or c["id"] > newest[k]["id"]:
                    newest[k] = c
            if len(runs) < 100:
                break
            page += 1
        ok = ("success", "neutral", "skipped")
        for (_, name), c in sorted(newest.items()):
            v = c.get("conclusion") or c.get("status") or "pending"
            if out.get(name) in ok or name not in out:
                out[name] = v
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
