from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware

from polyglot.config import Settings, get_settings
from polyglot.context import RunContext
from polyglot.events import EventBus
from polyglot.llm.client import TokenFactoryLLM
from polyglot.models import MigrationRequest, RunReport
from polyglot.orchestrator import run_migration
from polyglot.paths import read_inside
from polyglot.store import list_runs, load_code, load_events, load_report, save_code
from polyglot.vcs import repo as git

app = FastAPI(
    title="PolyGlot Refactor AI",
    description="Autonomous C/C++ → Rust migration agent on Nebius Token Factory + NVIDIA Nemotron",
    version="0.1.0",
)


def _cors():
    origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )


_cors()


@dataclass
class Run:
    bus: EventBus = field(default_factory=EventBus)
    report: RunReport | None = None
    task: asyncio.Task | None = None
    request: MigrationRequest | None = None


RUNS: dict[str, Run] = {}
RunId = Annotated[str, PathParam(pattern=r"^[0-9a-f]{8}$")]
EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


async def require_token(authorization: Annotated[str, Header()] = "") -> None:
    """A run executes repo code and spends API credit, so only holders of API_TOKEN may use the API."""
    s = get_settings()
    if s.allow_unauthenticated:
        return
    if not s.api_token:
        raise HTTPException(503, "API_TOKEN is not set on the server")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {s.api_token}".encode()):
        raise HTTPException(401, "missing or wrong API token", headers={"WWW-Authenticate": "Bearer"})


AUTH = [Depends(require_token)]


def check_repo_url(repo_url: str, settings: Settings) -> None:
    if re.fullmatch(r"https://[\w.-]+(:\d+)?/[^\s@]+", repo_url):
        return
    path = Path(repo_url)
    if path.is_absolute() and path.is_dir():
        if settings.allow_local_repos or path.resolve().is_relative_to(EXAMPLES):
            return
    raise HTTPException(422, "repo_url must be an https:// URL without credentials, or a bundled example")


@app.get("/demo", dependencies=AUTH)
async def demo():
    example = EXAMPLES / "c-satadd"
    return {
        "repo_url": str(example),
        "ref": "",
        "instruction": (
            "Migrate this C saturating-arithmetic library to safe idiomatic Rust. "
            "Keep INT_MAX/INT_MIN clamp behavior. Generate cargo tests equivalent to the C harness."
        ),
    }


@app.get("/health")
async def health():
    s = get_settings()
    return {
        "ok": True,
        "auth_required": not s.allow_unauthenticated,
        "token_factory": bool(s.nebius_api_key),
        "tavily": bool(s.tavily_api_key),
        "github": bool(s.github_token),
        "models": {"fast": s.model_fast, "balanced": s.model_balanced, "deep": s.model_deep},
    }


@app.post("/runs", dependencies=AUTH)
async def create_run(req: MigrationRequest):
    settings = get_settings()
    if not settings.nebius_api_key:
        raise HTTPException(500, "NEBIUS_API_KEY is missing. Put it in .env at the repo root.")
    check_repo_url(req.repo_url, settings)
    run_id = uuid.uuid4().hex[:8]
    run = Run(request=req)
    RUNS[run_id] = run

    async def go():
        code = {"diff": "", "pairs": []}
        try:
            run.report, ctx = await run_migration(
                req, settings, TokenFactoryLLM(settings), run.bus, run_id=run_id
            )
            if ctx and ctx.base_sha:
                code = await _collect_code(ctx)
        except Exception:
            logging.getLogger(__name__).exception("run %s: could not collect results", run_id)
        finally:
            save_code(settings, run_id, code)
            await asyncio.to_thread(shutil.rmtree, Path(settings.workdir) / run_id, ignore_errors=True)

    run.task = asyncio.create_task(go())
    return {"run_id": run_id}


@app.get("/runs", dependencies=AUTH)
async def list_runs_endpoint():
    """List past migrations (newest-first) persisted to disk."""
    return {"runs": list_runs(get_settings())}


def _get(run_id: str) -> Run:
    if run_id not in RUNS:
        raise HTTPException(404, "unknown run")
    return RUNS[run_id]


@app.get("/runs/{run_id}/events", dependencies=AUTH)
async def events(run_id: RunId):
    from sse_starlette.sse import EventSourceResponse

    run = RUNS.get(run_id)
    saved = [] if run else load_events(get_settings(), run_id)
    if not run and not saved:
        raise HTTPException(404, "unknown run")

    async def gen():
        for ev in saved:
            yield {"event": ev["type"], "data": json.dumps(ev)}
        if run:
            async for ev in run.bus.stream():
                yield {"event": ev.type, "data": ev.model_dump_json()}

    return EventSourceResponse(gen())


async def _collect_code(ctx: RunContext) -> dict:
    """The diff and the original C/C++ next to the generated Rust, for the UI."""
    pairs: dict[str, dict] = {}
    for rel, src in ctx.originals.items():
        target = ctx.target_path(rel)
        if target in pairs:
            pairs[target]["source"] += f"\n\n/* ---- {rel} ---- */\n" + src
            pairs[target]["source_files"].append(rel)
        else:
            pairs[target] = {"source_files": [rel], "source": src, "target": target,
                             "rust": read_inside(ctx.root, target), "rejected": ctx.rejected.get(target, "")}
    return {"diff": await git.diff(ctx.root, ctx.base_sha), "pairs": list(pairs.values())}


async def _code(run_id: str) -> dict:
    run = RUNS.get(run_id)
    if run and run.task:
        if not run.bus.finished:
            raise HTTPException(409, "run not ready")
        await asyncio.shield(run.task)  # the code is saved just after run.finished
    code = load_code(get_settings(), run_id)
    if code is None:
        raise HTTPException(404, "no code saved for this run")
    return code


@app.get("/runs/{run_id}/diff", dependencies=AUTH)
async def get_diff(run_id: RunId):
    return {"diff": (await _code(run_id))["diff"]}


@app.get("/runs/{run_id}/pairs", dependencies=AUTH)
async def get_pairs(run_id: RunId):
    return {"pairs": (await _code(run_id))["pairs"]}


@app.get("/runs/{run_id}/report", dependencies=AUTH)
async def get_report(run_id: RunId):
    run = RUNS.get(run_id)
    if run and run.report:
        return run.report
    disk = load_report(get_settings(), run_id)
    if disk is None:
        raise HTTPException(404, "unknown run or report not available")
    return disk


@app.get("/runs/{run_id}", dependencies=AUTH)
async def get_run(run_id: RunId):
    run = _get(run_id)
    return {
        "run_id": run_id,
        "finished": run.bus.finished,
        "request": run.request.model_dump() if run.request else None,
        "report": run.report.model_dump() if run.report else None,
    }
