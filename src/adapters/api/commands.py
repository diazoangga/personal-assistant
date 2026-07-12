"""Command endpoints: POST a command, get a job_id, stream the result.

ask / brainstorm / research drive the engine's public coroutines (which carry
the conversation-tracking and knowledge-storage side effects). feedback is
persisted to the activity_log. Each endpoint registers a job in the hub *before*
starting work, then returns immediately.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from . import hub as hub_mod
from .deps import get_engine, get_hub, get_store, get_user, get_workers, require_auth
from .models import (
    ChatRequest,
    FeedbackRequest,
    JobStarted,
    ResearchRequest,
)

router = APIRouter(prefix="/api", tags=["commands"], dependencies=[Depends(require_auth)])


def _normalize_depth(depth) -> int:
    """Map the API depth (str enum or int 1-5) to the engine's int depth (1-3)."""
    if isinstance(depth, str):
        return {"shallow": 1, "normal": 2, "deep": 3}.get(depth.lower().strip(), 2)
    try:
        d = int(depth)
    except (TypeError, ValueError):
        return 2
    if d <= 2:
        return 1
    if d == 3:
        return 2
    return 3


@router.post("/chat", response_model=JobStarted)
async def chat(req: ChatRequest) -> JobStarted:
    """Unified conversational entrypoint. Routes every turn through the
    orchestrator (Brainstorming agent), which decides whether to search the KB,
    hit the web, or delegate to the Research sub-agent — all visible in the trace.
    Supersedes the removed /ask and /brainstorm endpoints.
    """
    engine = get_engine()
    hub = get_hub()
    user = get_user()
    # Ensure a stable session id so the desktop "Sessions" view can group turns.
    session_id = req.session_id or f"{user}-{uuid.uuid4().hex[:8]}"

    rec = hub.create("chat")
    coro = engine.chat(req.text, user=user, session_id=session_id)

    async def _extra() -> dict:
        return {"session_id": session_id}

    asyncio.create_task(
        hub_mod.run_text_job(
            hub, rec.job_id, "chat", coro,
            session_id=session_id, store=get_store(), result_extra=_extra,
        )
    )
    return JobStarted(job_id=rec.job_id, kind="chat")


@router.post("/research", response_model=JobStarted)
async def research(req: ResearchRequest) -> JobStarted:
    engine = get_engine()
    hub = get_hub()
    store = get_store()
    user = get_user()
    topic = req.topic
    depth = _normalize_depth(req.depth)

    rec = hub.create("research")
    coro = engine.research(topic, depth=depth, user=user)

    async def _extra() -> dict:
        runs = await store.get_research_runs(topic=topic, limit=1)
        if not runs:
            return {}
        r = runs[0]
        return {
            k: r.get(k)
            for k in (
                "papers_found",
                "papers_new",
                "concepts_extracted",
                "concepts_new",
                "relationships_found",
                "run_id",
            )
            if k in r
        }

    asyncio.create_task(
        hub_mod.run_text_job(
            hub, rec.job_id, "research", coro, store=store, result_extra=_extra
        )
    )
    return JobStarted(job_id=rec.job_id, kind="research")


@router.post("/feedback", response_model=JobStarted)
async def feedback(req: FeedbackRequest) -> JobStarted:
    """Record feedback. Persisted to activity_log (no dedicated feedback table)."""
    hub = get_hub()
    store = get_store()
    rec = hub.create("feedback")

    async def _do() -> str:
        # execute_query does not commit; use the connection directly for the write.
        await store._db.execute(
            "INSERT INTO activity_log (timestamp, activity_type, description, raw_data) "
            "VALUES (?, ?, ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(),
                "feedback",
                f"{req.verdict} on {req.ref}",
                json.dumps({"ref": req.ref, "verdict": req.verdict, "note": req.note}),
            ),
        )
        await store._db.commit()
        return f"Recorded '{req.verdict}' feedback on {req.ref}."

    asyncio.create_task(hub_mod.run_text_job(hub, rec.job_id, "feedback", _do()))
    return JobStarted(job_id=rec.job_id, kind="feedback")


@router.post("/opportunities/synthesize", response_model=JobStarted)
async def synthesize_opportunities() -> JobStarted:
    """Run the Opportunity Agent now as a tracked job."""
    engine = get_engine()
    hub = get_hub()
    rec = hub.create("opportunities")

    async def _do() -> str:
        created = await engine.synthesize_opportunities()
        return f"Synthesized {len(created)} opportunity(ies)."

    asyncio.create_task(
        hub_mod.run_text_job(hub, rec.job_id, "opportunities", _do(), store=get_store())
    )
    return JobStarted(job_id=rec.job_id, kind="opportunities")


@router.post("/opportunities/{opportunity_id}/{action}")
async def update_opportunity(opportunity_id: str, action: str) -> dict[str, Any]:
    """Save or dismiss an opportunity."""
    status_map = {"save": "saved", "dismiss": "dismissed"}
    if action not in status_map:
        raise HTTPException(status_code=400, detail="action must be 'save' or 'dismiss'")
    await get_store().set_opportunity_status(opportunity_id, status_map[action])
    return {"ok": True, "id": opportunity_id, "status": status_map[action]}


@router.post("/workers/{name}/run")
async def run_worker(name: str) -> dict[str, Any]:
    """Trigger a background worker immediately; returns its job_id to stream."""
    workers = get_workers()
    if workers is None:
        raise HTTPException(status_code=503, detail="worker manager not available")
    try:
        job_id = await workers.run_worker(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown worker: {name}")
    return {"job_id": job_id, "worker": name}
