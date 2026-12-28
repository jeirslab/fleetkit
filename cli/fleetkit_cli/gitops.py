"""GitOps for the deploy server: the estate repo's branch is the desired state.

The server keeps a bare mirror of the repo (<state>/repo.git). A deploy names a
commit (or takes the branch head), and runs from a checkout of exactly that
commit (<state>/checkouts/<sha>, a shared clone, detached): Nix evaluates a
clean tree at a known revision, and the job records the sha.

Pull requests (POST /v1/hooks/github, event pull_request): opening or pushing
to a PR into the branch previews each estate at the PR's head commit and
reports back on the PR (a commit status per estate, one comment per estate
edited in place; FLEETKIT_GITHUB_TOKEN). Only a PR from a branch of the same
repo, by an owner, member or collaborator, is previewed: a preview runs the
PR's program with the estate's decrypted credentials, and a PR can point a
provider at any endpoint. With FLEETKIT_TRIGGER=pr, merging is what deploys
(the merge commit, reported on the PR) and pushes and polls deploy nothing.

A push reaches the server either way (FLEETKIT_TRIGGER=push, the default):
  pull   FLEETKIT_POLL=<seconds>: fetch, and deploy each FLEETKIT_DEPLOY_ON_PUSH
         estate whose last submitted commit is not the head;
  push   POST /v1/hooks/github (a push to the branch, HMAC-signed with
         FLEETKIT_WEBHOOK_SECRET): the same, at once.
FLEETKIT_PUSH_MODE=preview plans every push instead (pulumi preview, colmena
build) and leaves applying to a POST /v1/deploys with the rev. An estate that
is still deploying is skipped and picked up by the next poll or
push. A commit is submitted once per estate: a failed deploy is not retried on
its own (fix forward with a commit, or POST /v1/deploys with the rev).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import guard
from .github import GitHub, GitHubError
from .jobs import BusyError, Job, JobManager
from .pipeline import DeployRequest
from .settings import GitSettings, Settings
from .tokens import GITOPS

TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
PREVIEW_ACTIONS = ("opened", "synchronize", "reopened", "ready_for_review")


class GitError(Exception):
    pass


def _git(*args: str, cwd: Path | None = None) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {p.stderr.strip()[-1000:]}")
    return p.stdout.strip()


class Repo:
    def __init__(self, s: Settings):
        assert s.git is not None
        self.g: GitSettings = s.git
        self.mirror = s.state_dir / "repo.git"
        self.checkouts = s.state_dir / "checkouts"
        self.lock = threading.Lock()
        # sha -> how many are using its checkout now (use): never pruned.
        self.held: dict[str, int] = {}

    def fetch(self) -> str:
        """Update the mirror; -> the branch head."""
        with self.lock:
            if not (self.mirror / "HEAD").exists():
                self.mirror.parent.mkdir(parents=True, exist_ok=True)
                _git("clone", "--mirror", self.g.url, str(self.mirror))
            else:
                _git("--git-dir", str(self.mirror), "fetch", "--prune", "origin")
            return _git("--git-dir", str(self.mirror), "rev-parse", f"refs/heads/{self.g.branch}")

    def resolve(self, rev: str | None) -> str:
        head = self.fetch()
        if rev is None:
            return head
        try:
            return _git("--git-dir", str(self.mirror), "rev-parse", "--verify", f"{rev}^{{commit}}")
        except GitError:
            raise GitError(f"no commit {rev!r} in {self.g.url}")

    def on_branch(self, sha: str) -> bool:
        """Whether `sha` is on the deploy branch (an ancestor of its head)."""
        p = subprocess.run(["git", "--git-dir", str(self.mirror), "merge-base", "--is-ancestor", sha,
                            f"refs/heads/{self.g.branch}"], capture_output=True)
        return p.returncode == 0

    def commit_on(self, rev: str | None, branches: list[str], heads: bool = False) -> str | None:
        """Fetch; -> the commit `rev` names (None: the deploy branch head) when
        it is on one of `branches` (an ancestor of its head; with `heads`, the
        head itself), else None. A rev that names no commit is None too: the
        answer does not say which."""
        head = self.fetch()
        if rev is None:
            return head
        if not rev or rev.startswith("-"):
            return None
        git = ["git", "--git-dir", str(self.mirror)]
        p = subprocess.run([*git, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
                           capture_output=True, text=True)
        sha = p.stdout.strip()
        if p.returncode != 0 or not sha:
            return None
        for b in branches:
            if heads:
                tip = subprocess.run([*git, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}^{{commit}}"],
                                     capture_output=True, text=True)
                on = tip.returncode == 0 and tip.stdout.strip() == sha
            else:
                on = subprocess.run([*git, "merge-base", "--is-ancestor", sha, f"refs/heads/{b}"],
                                    capture_output=True).returncode == 0
            if on:
                return sha
        return None

    # ── verified runs (runs.py: the Git adapter) ─────────────────────────
    def head(self, branch: str) -> str:
        self.fetch()
        return _git("--git-dir", str(self.mirror), "rev-parse", f"refs/heads/{branch}")

    def is_ancestor(self, a: str, b: str) -> bool:
        return subprocess.run(["git", "--git-dir", str(self.mirror), "merge-base", "--is-ancestor", a, b],
                              capture_output=True).returncode == 0

    def first_parents(self, base: str, sha: str) -> list[str]:
        """The commits the branch itself moved through in base..sha (merges and pushes, not a PR's own)."""
        return _git("--git-dir", str(self.mirror), "rev-list", "--first-parent", f"{base}..{sha}").split()

    def log(self, base: str, sha: str) -> list[tuple[str, str]]:
        """(sha, subject) of every commit of base..sha (where ticket keys are found)."""
        out = _git("--git-dir", str(self.mirror), "log", "--format=%H %s", f"{base}..{sha}")
        return [(line[:40], line[41:]) for line in out.splitlines()]

    def same_tree(self, a: str, b: str) -> bool:
        tree = lambda c: _git("--git-dir", str(self.mirror), "rev-parse", f"{c}^{{tree}}")  # noqa: E731
        return tree(a) == tree(b)

    def diff(self, base: str, sha: str, limit: int) -> tuple[str, bool]:
        """The range's change as a reviewer reads it: the stat, then the patch;
        at most `limit` bytes are read. -> (text, truncated)."""
        p = subprocess.Popen(["git", "--git-dir", str(self.mirror), "diff", "--stat", "--patch", "--no-ext-diff",
                              "--no-textconv", base, sha], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert p.stdout is not None and p.stderr is not None
        out = p.stdout.read(limit + 1)
        if len(out) > limit:
            p.kill()
            p.wait()
            return out[:limit].decode(errors="replace"), True
        err = p.stderr.read()
        if p.wait() != 0:
            raise GitError(f"git diff {base[:12]} {sha[:12]}: {err.decode(errors='replace').strip()[-1000:]}")
        return out.decode(errors="replace"), False

    def revert(self, base: str, sha: str, branch: str, message: str) -> str:
        """Push `branch`: one commit on the deploy branch's head that undoes
        base..sha (merges included, so not `git revert`). -> its sha. GitError
        when it does not apply cleanly."""
        head = self.fetch()
        with tempfile.TemporaryDirectory() as t:
            _git("clone", "--quiet", "--shared", "--no-checkout", str(self.mirror), t)
            _git("checkout", "--quiet", "--detach", head, cwd=Path(t))
            diff = subprocess.run(["git", "diff", "--binary", "--no-ext-diff", "--no-textconv", sha, base], cwd=t,
                                  capture_output=True)
            if diff.returncode != 0:
                raise GitError(f"git diff {sha[:12]} {base[:12]}: {diff.stderr.decode()[-1000:]}")
            if not diff.stdout:
                raise GitError(f"{base[:12]}..{sha[:12]} changes nothing: there is nothing to revert")
            p = subprocess.run(["git", "apply", "--3way", "--index"], cwd=t, input=diff.stdout, capture_output=True)
            if p.returncode != 0:
                raise GitError(f"the revert does not apply on {self.g.branch}: {p.stderr.decode()[-1000:]}")
            _git("-c", "user.name=fleetkit", "-c", "user.email=fleetkit@localhost", "commit", "--quiet",
                 "-m", message, cwd=Path(t))
            _git("push", "--quiet", self.g.url, f"HEAD:refs/heads/{branch}", cwd=Path(t))
            return _git("rev-parse", "HEAD", cwd=Path(t))

    def checkout(self, sha: str) -> Path:
        """The checkout of `sha`, made if need be. Only the newest few are
        kept: whoever works in one for longer than this call holds it (use)."""
        with self.lock:
            return self._checkout(sha)

    @contextmanager
    def use(self, sha: str) -> Iterator[Path]:
        """The checkout of `sha`, not pruned while the block runs. The
        checkouts are shared by every estate: without this, deploys of one
        estate at a few other commits remove the checkout another estate's
        running deploy is in (colmena's cwd, the stack's sops files)."""
        with self.lock:
            self.held[sha] = self.held.get(sha, 0) + 1
            try:
                d = self._checkout(sha, users=1)
            except BaseException:
                self._release(sha)
                raise
        try:
            yield d
        finally:
            with self.lock:
                self._release(sha)

    def _release(self, sha: str) -> None:
        self.held[sha] -= 1
        if not self.held[sha]:
            del self.held[sha]

    def _checkout(self, sha: str, users: int = 0) -> Path:
        """With the lock held. `users`: how many of held[sha] are the caller."""
        d = self.checkouts / sha
        # (A tree someone else is working in is left as it is, whatever it holds.)
        if not (d / "flake.nix").exists() and not (d.exists() and self.held.get(sha, 0) > users):
            if d.exists():
                shutil.rmtree(d)
            self.checkouts.mkdir(parents=True, exist_ok=True)
            _git("clone", "--quiet", "--shared", "--no-checkout", str(self.mirror), str(d))
            _git("checkout", "--quiet", "--detach", sha, cwd=d)
        d.touch()
        self._prune(keep={sha})
        return d

    def _prune(self, keep: set[str]) -> None:
        # A checkout in use is neither removed nor counted.
        olds = sorted((p for p in self.checkouts.iterdir()
                       if p.is_dir() and p.name not in keep and p.name not in self.held),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        for p in olds[self.g.keep - 1:]:
            shutil.rmtree(p, ignore_errors=True)


def make_runner(s: Settings, repo: Repo, run: Any = None) -> Any:
    """The job runner of a server with a repo: each job at its commit.

    The deploy branch is the gate (it stands in for branch protection, which
    GitHub's free plan does not have on private repos): only a commit on it
    deploys; a preview may be of any commit (a PR's head). A scoped API token
    is held to the deploy and preview branches for previews too, before the
    job exists (tokens.check, Repo.commit_on)."""
    from . import pipeline

    run = run or pipeline.run

    def runner(req: DeployRequest, ev: Any) -> dict[str, Any]:
        sha = repo.resolve(req.rev)
        if not req.preview and not repo.on_branch(sha):
            raise PermissionError(f"{sha[:12]} is not on {repo.g.branch}: only commits on the deploy "
                                  f"branch deploy (previews may be of any commit)")
        ev.emit("git", "checkout", rev=sha, branch=repo.g.branch)
        try:
            # Held to the end of the run: another job's checkout does not prune it.
            with repo.use(sha) as d:
                return {"rev": sha, **run(s.at(d), req, ev)}
        except guard.GuardError as e:
            # A refused deploy: the failed job still carries its plan.
            e.result = {"rev": sha, **(e.result or {})}
            raise

    return runner


class GitOps:
    """Push and poll triggers, and what each estate last had submitted."""

    def __init__(self, s: Settings, repo: Repo, manager: JobManager):
        assert s.git is not None
        self.s, self.g, self.repo, self.manager = s, s.git, repo, manager
        self.file = s.state_dir / "gitops.json"
        self.state: dict[str, Any] = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self.gh = GitHub(self.g.github_token, self.g.github_api, self.g.github_token_file) if self.g.github_token is not None else None
        self.runs: Any = None  # runs.Pipeline, with FLEETKIT_TRIGGER=verified
        manager.on_finish.append(self._finished)

    def _save(self) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.file)

    def sync(self, reason: str, head: str | None = None) -> dict[str, Any]:
        """Deploy every push-deployed estate whose last submitted commit is not
        the branch head."""
        if self.g.trigger != "push":
            return {"ignored": f"FLEETKIT_TRIGGER={self.g.trigger}: merged pull requests deploy, not pushes"}
        head = self.repo.resolve(head)
        out: dict[str, Any] = {"head": head, "reason": reason, "submitted": {}, "skipped": {}}
        with self.lock:
            last = self.state.setdefault("submitted", {})
            for estate in self.g.deploy_on_push:
                if last.get(estate, {}).get("rev") == head:
                    out["skipped"][estate] = "already submitted"
                    continue
                try:
                    j = self.manager.submit(DeployRequest(
                        estate=estate, rev=head, preview=self.g.push_mode == "preview"), by=GITOPS)
                except BusyError as e:
                    out["skipped"][estate] = f"deploying (job {e}); next poll or push"
                    continue
                last[estate] = {"rev": head, "job": j.id, "at": time.time(), "reason": reason}
                out["submitted"][estate] = j.id
            self.state["head"] = head
            self._save()
        return out

    # ── pull requests ────────────────────────────────────────────────────
    def _submit(self, req: DeployRequest, link: dict[str, Any]) -> str:
        """Submit, or queue behind the estate's running job: a PR must not lose
        its preview because the estate was busy. -> job id or "queued"."""
        try:
            j = self.manager.submit(req, by=GITOPS)
        except BusyError:
            with self.lock:
                self.state.setdefault("pending", []).append({"request": req.model_dump(), "link": link})
                self._save()
            return "queued"
        with self.lock:
            self.state.setdefault("links", {})[j.id] = link
            self._save()
        self._report_start(j.id, link)
        return j.id

    def on_pull_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action")
        pr = payload.get("pull_request") or {}
        repo = (payload.get("repository") or {}).get("full_name", "")
        number = pr.get("number")
        base = (pr.get("base") or {}).get("ref")
        if base != self.g.branch and base not in self.g.preview_branches:
            return {"ignored": f"base {base}"}
        merged = action == "closed" and pr.get("merged")
        if action not in PREVIEW_ACTIONS and not merged:
            return {"ignored": f"action {action}"}
        if merged and base != self.g.branch:
            return {"ignored": f"merged into {base}, not the deploy branch"}
        if merged and self.g.trigger == "push":
            return {"ignored": "merged: FLEETKIT_TRIGGER=push deploys the push"}
        if merged and self.g.trigger == "verified":
            # runs.py: the merge guard, the queue, preview, deploy, review.
            if self.runs is None:
                raise RuntimeError("FLEETKIT_TRIGGER=verified but no run pipeline is configured")
            return self.runs.trigger(repo, pr.get("merge_commit_sha") or "", f"merge of #{number}")
        if not merged and pr.get("draft"):
            return {"ignored": "draft"}
        head = pr.get("head") or {}
        same_repo = (head.get("repo") or {}).get("full_name") == repo
        trusted = pr.get("author_association") in TRUSTED
        sha = pr.get("merge_commit_sha") if merged else head.get("sha")
        if not merged and not (same_repo and trusted):
            why = "from a fork" if not same_repo else f"author is {pr.get('author_association')}"
            self._status(repo, sha, "error", None, f"not previewed: {why}", None)
            return {"ignored": f"untrusted pull request ({why})"}
        sha = self.repo.resolve(sha)
        kind = "deploy" if merged else "preview"
        out: dict[str, Any] = {"pr": number, "sha": sha, "kind": kind, "submitted": {}}
        for estate in self.g.deploy_on_push:
            req = DeployRequest(estate=estate, rev=sha, pr=number,
                                preview=(not merged) or self.g.push_mode == "preview")
            link = {"repo": repo, "pr": number, "sha": sha, "estate": estate, "kind": kind}
            out["submitted"][estate] = self._submit(req, link)
        return out

    def _url(self, jid: str) -> str | None:
        return f"{self.g.public_url.rstrip('/')}/v1/deploys/{jid}" if self.g.public_url else None

    def _status(self, repo: str, sha: str | None, state: str, estate: str | None, desc: str,
                url: str | None) -> None:
        if not self.gh or not sha:
            return
        ctx = f"fleetkit/{estate}" if estate else "fleetkit"
        try:
            self.gh.status(repo, sha, state, ctx, desc, url)
        except GitHubError as e:
            self._error(e)

    def _error(self, e: Exception) -> None:
        with self.lock:
            self.state["last_error"] = {"at": time.time(), "error": str(e)}
            self._save()

    def _report_start(self, jid: str, link: dict[str, Any]) -> None:
        verb = "previewing" if link["kind"] == "preview" else "deploying"
        self._status(link["repo"], link["sha"], "pending", link["estate"], f"{verb} (job {jid})", self._url(jid))

    def _finished(self, j: Job) -> None:
        with self.lock:
            link = self.state.get("links", {}).pop(j.id, None)
            if link is not None:
                self._save()
        if link is not None:
            self._report_end(j, link)
        self._drain(j.request.estate)

    def _drain(self, estate: str) -> None:
        with self.lock:
            pending = self.state.get("pending", [])
            nxt = next((p for p in pending if p["request"]["estate"] == estate), None)
            if nxt is None:
                return
            pending.remove(nxt)
            self._save()
        self._submit(DeployRequest(**nxt["request"]), nxt["link"])

    def _report_end(self, j: Job, link: dict[str, Any]) -> None:
        ok = j.state == "succeeded"
        verb = "preview" if link["kind"] == "preview" else "deploy"
        changes = ((j.result or {}).get("infra") or {}) if ok else {}
        summary = ", ".join(f"{st}: {_ops(c)}" for st, c in changes.items()) or j.state
        refused = [r for rs in ((j.result or {}).get("refused") or {}).values() for r in rs]
        if refused:
            names = ", ".join(f"{r['op']} {r['key']}" for r in refused)
            summary = f"refused: {names}" if not ok else f"{summary}; a deploy would refuse: {names}"
        waits = j.record()["status"] == "waiting"  # nothing failed: a person has to approve
        self._status(link["repo"], link["sha"], "success" if ok else "pending" if waits else "failure", link["estate"],
                     f"{verb} waits for approval" if waits else f"{verb} {j.state}: {summary}", self._url(j.id))
        if not self.gh:
            return
        try:
            self.gh.comment(link["repo"], link["pr"], f"fleetkit:{link['estate']}",
                            _comment(j, link, self._url(j.id), merge_deploys=self.g.trigger != "push"))
        except GitHubError as e:
            self._error(e)

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {"repo": self.g.url, "branch": self.g.branch, "poll": self.g.poll, "push_mode": self.g.push_mode,
                    "trigger": self.g.trigger,
                    "deploy_on_push": self.g.deploy_on_push, **self.state}

    def start_polling(self) -> None:
        if self.g.poll <= 0 or self.g.trigger != "push":
            return

        def loop() -> None:
            while not self._stop.wait(self.g.poll):
                try:
                    self.sync("poll")
                except Exception as e:  # noqa: BLE001 - the loop outlives one bad fetch
                    with self.lock:
                        self.state["last_error"] = {"at": time.time(), "error": str(e)}
                        self._save()

        threading.Thread(target=loop, name="gitops-poll", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()


OPS = ("create", "update", "replace", "delete", "same")


def _ops(c: dict[str, int]) -> str:
    changed = " ".join(f"{op} {n}" for op, n in sorted(c.items()) if op != "same" and n)
    return changed or "no changes"


def _comment(j: Job, link: dict[str, Any], url: str | None, merge_deploys: bool) -> str:
    """The PR comment for one estate's job."""
    ok = j.state == "succeeded"
    verb = "Preview" if link["kind"] == "preview" else "Deploy"
    head = f"### {'✅' if ok else '❌'} fleetkit {verb.lower()}: `{link['estate']}` at `{link['sha'][:10]}` ({j.state})"
    lines = [head, ""]
    result = j.result or {}
    infra = result.get("infra") or {}
    if infra:
        lines += ["| stack | " + " | ".join(OPS) + " | program |", "|---" * (len(OPS) + 2) + "|"]
        for st, c in sorted(infra.items()):
            prog = (result.get("programs") or {}).get(st, "")
            lines.append(f"| `{st}` | " + " | ".join(str(c.get(op, 0)) for op in OPS)
                         + f" | `{prog.rsplit('/', 1)[-1]}` |")
        lines.append("")
    # What changes, resource by resource, and what the guard refuses: the
    # counts above do not say which resource a replace or a delete is.
    lines += guard.markdown(result.get("plan") or {}, result.get("refused") or {},
                            preview=j.request.preview)
    if result.get("nixos"):
        lines.append(f"NixOS: {'built' if result['nixos'] == 'built' else 'colmena apply ' + result['nixos']}"
                     f" (`hives.{j.request.hive or j.request.estate}`)")
    if j.error:
        lines += ["", "```", j.error[-1500:], "```"]
    if url:
        lines += ["", f"[job {j.id}]({url}) · events: `{url}/events`"]
    else:
        lines += ["", f"job `{j.id}`"]
    if link["kind"] == "preview" and ok and merge_deploys:
        lines += ["", "_Merging deploys this._"]
    return "\n".join(lines)
