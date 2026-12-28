"""HTTP API over the same pipeline as the CLI.

  POST /v1/deploys                 start a deploy (DeployRequest) -> 202 job
  GET  /v1/deploys                 recent jobs
  GET  /v1/deploys/{id}            one job
  GET  /v1/deploys/{id}/events     events with seq >= ?after (long-polls ?wait s)
  GET  /v1/deploys/{id}/stream     the same as server-sent events, to the end
  POST /v1/deploys/{id}/cancel     ask a running job to stop (again: at once)
  GET  /v1/estates                 estates and their stacks (evaluates the repo)
  GET  /healthz                    liveness, no auth

With a repo (gitops.py):
  GET  /v1/gitops                  repo, branch, head, what each estate last had submitted
  POST /v1/gitops/sync             fetch now and deploy what changed
  POST /v1/hooks/github            GitHub webhook, push and pull_request (HMAC-signed, no bearer)

With FLEETKIT_TRIGGER=verified (runs.py); "review" routes also take a scoped
token with `runs: review` (a reviewer's, which cannot deploy), the others the
unscoped token only:
  POST /v1/runs                    {repo, sha}: a merge to run (the same guard as the webhook)
  GET  /v1/runs?state=             runs, newest first (review)
  GET  /v1/runs/{id}               one run (review)
  GET  /v1/runs/{id}/diff          its range: commits, the diff (the whole repository's), the tickets (review)
  POST /v1/runs/{id}/review        ask for a verdict (again; a timed-out run too) (review)
  POST /v1/runs/{id}/verdict       {verdict: pass|fail, evidence} (review)
  POST /v1/runs/{id}/resolve       {note, accept, stable, allow}: a person decided; a stopped queue moves on

Every other /v1 route needs `Authorization: Bearer <token>`. A deploy of an
estate that is already deploying is 409, with the running job's id.

A token is the one unscoped token (everything) or a named, scoped one
(tokens.py). A scoped token's request is checked here, before a job exists:
outside its scope is 403 with the field that was refused, and nothing is
created. It sees the jobs and estates of its estates only (another estate's
job is 404, as if it did not exist), and the GitOps routes are closed to it.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import render
from . import tokens as tk
from .gitops import GitError
from .jobs import TERMINAL, BusyError, Job, JobManager, JobStoreError
from .pipeline import DeployRequest
from .settings import Settings
from .tokens import Authenticator, Principal, Token


class RefusalDetail(BaseModel):
    error: str = Field(description="Why the request was refused.")
    field: Optional[str] = Field(
        default=None, description="The request field the token's scope refused (none: the route itself).")


class RunRequest(BaseModel):
    repo: str = Field(description="owner/name of the repository.")
    sha: str = Field(description="The merge commit on the deploy branch.")


class Verdict(BaseModel):
    verdict: Literal["pass", "fail"]
    evidence: str = Field(description="What the reviewer checked on the live estates, and what it found.")
    keep_open: list[str] = Field(default=[], description="With pass: ticket keys of the run that stay open, "
                                                         "their change not live yet (a host deployed by hand) "
                                                         "or not measurable yet.")


class Resolution(BaseModel):
    note: str = Field(description="What the person decided.")
    accept: bool = Field(default=False, description="Vouch for the run's range (commits the merge guard "
                                                    "refused) and queue its commit again.")
    stable: bool = Field(default=False, description="Fast-forward stable to the run's commit (the person "
                                                    "verified it).")
    allow: dict[Literal["replace", "delete", "update", "create"], list[str]] = Field(
        default_factory=dict, description="With accept: the changes approved for the run it queues, by op "
                                          "(names as POST /v1/deploys allow_<op> takes them); not a rollback. "
                                          "Every estate of the run gets every name: a bare name approves "
                                          "that key in each of them. Refused while a newer merge is queued.")


class Refusal(BaseModel):
    detail: RefusalDetail


_REFUSED: dict[int | str, dict[str, Any]] = {403: {
    "model": Refusal,
    "description": "The token is scoped and its scope does not allow this request. `detail.field` names the "
                   "field that was refused. Nothing was done: no job was created.",
}}


def create_app(manager: JobManager, settings: Optional[Settings], token: Optional[str],
               gitops: Any = None, scoped: Optional[list[Token]] = None) -> FastAPI:
    """`token`: the unscoped token (None: none). `scoped`: the named tokens of
    FLEETKIT_API_TOKENS_FILE (tokens.load). Neither: no auth."""
    authn = Authenticator(token, scoped)
    app = FastAPI(title="fleetkit", version="0.1.0",
                  description="Deploy an estate: Pulumi for what exists, Colmena for what runs on it.")

    def auth(request: Request) -> Principal:
        p = authn.authenticate(request.headers.get("authorization", ""))
        if p is None:
            raise HTTPException(401, "bad or missing bearer token")
        return p

    def refuse(p: Principal, field: Optional[str], why: str) -> HTTPException:
        return HTTPException(403, {"error": f"token {p.name}: {why}", "field": field})

    def unscoped(p: Principal = Depends(auth)) -> Principal:
        if p.scope is not None:
            raise refuse(p, None, "a scoped token may not use the GitOps routes")
        return p

    def get(jid: str, p: Principal) -> Job:
        j = manager.jobs.get(jid)
        # Another estate's job does not exist for a scoped token: the same
        # answer as for an id that was never a job.
        if j is None or not p.sees(j.request.estate):
            raise HTTPException(404, f"no job {jid}")
        return j

    def pin(rev: Optional[str], heads: bool = False, preview: bool = False) -> Optional[str]:
        # revs = head: what deploys is the deploy branch's head; a preview may
        # be of a preview branch's head too. revs = deploy-branch: a commit on
        # any of them (tokens.check).
        branches = [gitops.g.branch] if heads and not preview else [gitops.g.branch, *gitops.g.preview_branches]
        return gitops.repo.commit_on(rev, branches, heads=heads)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "running": len(manager.active)}

    @app.post("/v1/deploys", status_code=202, responses=_REFUSED)
    def deploy(req: DeployRequest, p: Principal = Depends(auth)) -> dict[str, Any]:
        try:
            req = tk.check(p, req, pin if gitops is not None else None)
        except tk.Refused as e:
            raise refuse(p, e.field, e.why)
        except (GitError, OSError):  # only a scoped token gets here: git's own words stay with the server
            raise HTTPException(502, "the repo could not be fetched, so the rev was not checked; no job was created")
        # Anything else out of the check is a fault of the server's own: it is
        # not called a failed fetch. It propagates (500, no job), and the
        # traceback goes to the server's log.
        try:
            return manager.submit(req, by=p.name).record()
        except BusyError as e:
            raise HTTPException(409, {"error": f"estate {req.estate} is deploying", "job": str(e)})
        except JobStoreError as e:
            raise HTTPException(500, {"error": f"no job was created: {e}"})

    @app.get("/v1/deploys")
    def deploys(limit: int = 50, p: Principal = Depends(auth)) -> list[dict[str, Any]]:
        return [j.record() for j in [j for j in manager.list() if p.sees(j.request.estate)][:limit]]

    @app.get("/v1/deploys/{jid}")
    def one(jid: str, p: Principal = Depends(auth)) -> dict[str, Any]:
        return get(jid, p).record()

    @app.get("/v1/deploys/{jid}/events")
    async def events(jid: str, after: int = 0, wait: float = 0, p: Principal = Depends(auth)) -> dict[str, Any]:
        j = get(jid, p)
        evs = await asyncio.to_thread(j.wait_events, after, min(max(wait, 0), 30))
        return {"state": j.state, "events": evs, "next": after + len(evs)}

    @app.get("/v1/deploys/{jid}/stream")
    async def stream(jid: str, after: int = 0, p: Principal = Depends(auth)) -> StreamingResponse:
        j = get(jid, p)

        async def gen():
            seq = after
            while True:
                evs = await asyncio.to_thread(j.wait_events, seq, 15)
                for e in evs:
                    yield f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n"
                seq += len(evs)
                if not evs:
                    yield ": keepalive\n\n"
                if j.state in TERMINAL and seq >= len(j.events):
                    yield f"event: end\ndata: {json.dumps(j.record())}\n\n"
                    return

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/v1/deploys/{jid}/cancel")
    def cancel(jid: str, p: Principal = Depends(auth)) -> dict[str, Any]:
        get(jid, p)
        j = manager.cancel(jid)
        assert j is not None
        return j.record()

    @app.get("/v1/estates")
    def estates(p: Principal = Depends(auth)) -> dict[str, list[str]]:
        if settings is None:
            raise HTTPException(503, "no estate repo configured")
        try:
            if gitops is None:
                return {e: st for e, st in render.estates(settings).items() if p.sees(e)}
            # Held while it is evaluated: a deploy elsewhere must not prune it.
            with gitops.repo.use(gitops.repo.resolve(None)) as d:
                return {e: st for e, st in render.estates(settings.at(d)).items() if p.sees(e)}
        except Exception as e:  # noqa: BLE001 - reported to the caller
            # An evaluation error can quote any part of the repo: not to a scoped token.
            raise HTTPException(500, str(e) if p.scope is None else "the estates could not be evaluated")

    if gitops is not None:
        g = gitops

        @app.get("/v1/gitops", dependencies=[Depends(unscoped)], responses=_REFUSED)
        def gitops_status() -> dict[str, Any]:
            return g.status()

        @app.post("/v1/gitops/sync", dependencies=[Depends(unscoped)], responses=_REFUSED)
        async def gitops_sync() -> dict[str, Any]:
            try:
                return await asyncio.to_thread(g.sync, "api")
            except Exception as e:  # noqa: BLE001 - reported to the caller
                raise HTTPException(502, str(e))

        @app.post("/v1/hooks/github")
        async def github_hook(request: Request) -> dict[str, Any]:
            secret = g.g.webhook_secret
            if not secret:
                raise HTTPException(404, "no webhook secret configured")
            body = await request.body()
            want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(request.headers.get("x-hub-signature-256", ""), want):
                raise HTTPException(401, "bad signature")
            event = request.headers.get("x-github-event", "")
            if event == "ping":
                return {"ok": True}
            if event == "pull_request":
                try:
                    return await asyncio.to_thread(g.on_pull_request, json.loads(body))
                except Exception as e:  # noqa: BLE001 - reported to the caller
                    raise HTTPException(502, str(e))
            if event != "push":
                return {"ignored": f"event {event}"}
            payload = json.loads(body)
            if payload.get("ref") != f"refs/heads/{g.g.branch}":
                return {"ignored": f"ref {payload.get('ref')}"}
            try:
                return await asyncio.to_thread(g.sync, "github push", payload.get("after"))
            except Exception as e:  # noqa: BLE001 - reported to the caller
                raise HTTPException(502, str(e))

    if gitops is not None and gitops.runs is not None:
        runs = gitops.runs

        def run_of(rid: str) -> dict[str, Any]:
            r = runs.get(rid)
            if r is None:
                raise HTTPException(404, f"no run {rid}")
            return r

        def reviewer(p: Principal = Depends(auth)) -> Principal:
            if p.scope is not None and p.scope.runs != "review":
                raise refuse(p, None, "a scoped token needs runs: review for this route")
            return p

        def step(f: Any, *a: Any) -> dict[str, Any]:
            try:
                return f(*a)
            except ValueError as e:  # the run is not in a state for this
                raise HTTPException(409, str(e))

        @app.post("/v1/runs", responses=_REFUSED)
        async def run_trigger(req: RunRequest, p: Principal = Depends(unscoped)) -> dict[str, Any]:
            try:
                return await asyncio.to_thread(runs.trigger, req.repo, req.sha, f"api ({p.name})")
            except ValueError as e:  # another repository
                raise HTTPException(400, str(e))
            except Exception as e:  # noqa: BLE001 - GitHub could not be asked: nothing was queued
                raise HTTPException(502, str(e))

        @app.get("/v1/runs", dependencies=[Depends(reviewer)], responses=_REFUSED)
        def runs_list(state: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
            return runs.list(state)[:limit]

        @app.get("/v1/runs/{rid}", dependencies=[Depends(reviewer)], responses=_REFUSED)
        def run_one(rid: str) -> dict[str, Any]:
            return run_of(rid)

        @app.get("/v1/runs/{rid}/diff", dependencies=[Depends(reviewer)], responses=_REFUSED)
        def run_diff(rid: str) -> dict[str, Any]:
            run_of(rid)
            return step(runs.changes, rid)

        @app.post("/v1/runs/{rid}/review", dependencies=[Depends(reviewer)], responses=_REFUSED)
        def run_review(rid: str) -> dict[str, Any]:
            run_of(rid)
            return step(runs.review, rid)

        @app.post("/v1/runs/{rid}/verdict", responses=_REFUSED)
        async def run_verdict(rid: str, v: Verdict, p: Principal = Depends(reviewer)) -> dict[str, Any]:
            run_of(rid)
            return await asyncio.to_thread(step, runs.verdict, rid, v.verdict, v.evidence, p.name, v.keep_open)

        @app.post("/v1/runs/{rid}/resolve", responses=_REFUSED)
        def run_resolve(rid: str, r: Resolution, p: Principal = Depends(unscoped)) -> dict[str, Any]:
            run_of(rid)
            try:
                return step(runs.resolve, rid, r.note, p.name, r.accept, r.stable, dict(r.allow))
            except HTTPException:
                raise
            except Exception as e:  # noqa: BLE001 - stable could not be moved: the run is unchanged
                raise HTTPException(502, str(e))

    return app
