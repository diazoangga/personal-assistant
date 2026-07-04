"""Query endpoints: synchronous dashboard reads straight from the store.

These power the desktop app's panels (stats, interests, graph, knowledge,
sessions, activity, opportunities, digest, daemon status). They read committed
state and return JSON immediately — no jobs, no streaming.

Every endpoint serializes raw DB rows into the exact shape the desktop client's
`api/types.ts` expects (the WEB_API.md contract). The DB column names and the
wire field names deliberately differ in places (e.g. a turn's `content` column is
sent as `text`), so the mapping lives here in one spot rather than leaking DB
schema to the frontend.

All access goes through the store's ``_db`` abstraction
(``fetchall``/``fetchone``/``execute``) against the PostgreSQL backend selected by
``DB_TYPE``. The ``?`` placeholders are rewritten to ``$n`` by the PostgreSQL
connection wrapper.
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from .deps import get_daemon, get_store, require_auth
from .models import DaemonStatus, HealthResponse

router = APIRouter(prefix="/api", tags=["queries"], dependencies=[Depends(require_auth)])

API_VERSION = "0.1.0"


# --------------------------------------------------------------------------- #
# Serialization helpers: DB row -> desktop-client contract (api/types.ts)
# --------------------------------------------------------------------------- #
def _loads(value: Any) -> Any:
    """Best-effort JSON decode of a TEXT column that may hold JSON or be null."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value


def _as_list(value: Any) -> list[Any]:
    parsed = _loads(value)
    if isinstance(parsed, list):
        return parsed
    if parsed in (None, ""):
        return []
    return [parsed]


def _citations_from_metadata(metadata: Any) -> list[str]:
    meta = _loads(metadata)
    if isinstance(meta, dict):
        cites = meta.get("citations")
        if isinstance(cites, list):
            return [str(c) for c in cites]
    return []


def _turn_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id")),
        "role": row.get("role"),
        "text": row.get("content"),
        "citations": _citations_from_metadata(row.get("metadata")),
        "created_at": row.get("timestamp"),
    }


def _knowledge_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "question": row.get("question"),
        "answer": row.get("answer"),
        "quality": row.get("quality_score"),
        "citations": _citations_from_metadata(row.get("metadata")),
        "created_at": row.get("created_at"),
    }


def _opportunity_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "title": row.get("title"),
        "description": row.get("description"),
        "relevance_score": row.get("relevance_score"),
        "source": row.get("source"),
        "url": row.get("url"),
        "status": row.get("status") or "new",
        "created_at": row.get("created_at"),
    }


def _interest_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "label": row.get("label"),
        "strength": row.get("strength"),
        "last_active": row.get("last_active") or row.get("updated_at"),
    }


def _node_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "label": row.get("label"),
        "category": row.get("category") or "concept",
    }


def _edge_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": row.get("source_id"),
        "target": row.get("target_id"),
        "relation_type": row.get("relation_type"),
        "weight": row.get("weight") if row.get("weight") is not None else 1.0,
    }


def _elapsed_seconds(started: Optional[str], completed: Optional[str]) -> float:
    if not started or not completed:
        return 0.0
    from datetime import datetime

    try:
        return max(
            0.0,
            (datetime.fromisoformat(completed) - datetime.fromisoformat(started)).total_seconds(),
        )
    except ValueError:
        return 0.0


def _research_run_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "topic": row.get("topic"),
        "papers_found": row.get("papers_found") or 0,
        "concepts_extracted": row.get("concepts_extracted") or 0,
        "relationships_found": row.get("relationships_found") or 0,
        "summary": row.get("summary") or "",
        "elapsed_seconds": _elapsed_seconds(row.get("started_at"), row.get("completed_at")),
        "created_at": row.get("started_at"),
    }


# --------------------------------------------------------------------------- #
# Health / daemon
# --------------------------------------------------------------------------- #
@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version=API_VERSION)


@router.get("/daemon/status", response_model=DaemonStatus)
async def daemon_status() -> DaemonStatus:
    daemon = get_daemon()
    running = bool(daemon is not None and getattr(daemon, "running", False))
    last = getattr(daemon, "_last_ingest", None)
    last_ingest = last.isoformat() if last is not None else None
    return DaemonStatus(running=running, pid=os.getpid() if running else None, last_ingest=last_ingest)


@router.get("/stats")
async def stats() -> dict[str, Any]:
    store = get_store()
    data: dict[str, Any] = dict(await store.get_stats())
    ke = await store._db.fetchone("SELECT COUNT(*) AS c FROM knowledge_entries")
    data["knowledge_entries"] = ke["c"] if ke else 0
    questions = await store._db.fetchone(
        "SELECT COALESCE(SUM(total_questions), 0) AS q FROM user_stats"
    )
    data["total_questions"] = questions["q"] if questions else 0
    return data


# --------------------------------------------------------------------------- #
# Interests
# --------------------------------------------------------------------------- #
@router.get("/interests")
async def interests(min_strength: float = Query(0.0, ge=0.0, le=1.0)) -> list[dict[str, Any]]:
    rows = await get_store().get_interests(min_strength=min_strength)
    return [_interest_out(r) for r in rows]


@router.get("/interests/{label}/timeline")
async def interest_timeline(
    label: str, limit: int = Query(50, ge=1, le=500)
) -> list[dict[str, Any]]:
    rows = await get_store()._db.fetchall(
        "SELECT id, signal_id, topic, confidence, timestamp FROM interest_signal_evidence "
        "WHERE topic = ? ORDER BY timestamp DESC LIMIT ?",
        (label, limit),
    )
    return [
        {
            "id": str(r.get("id") or r.get("signal_id")),
            "signal_type": r.get("topic"),
            "confidence": r.get("confidence"),
            "created_at": r.get("timestamp"),
            "source": r.get("signal_id"),
        }
        for r in rows
    ]


# --------------------------------------------------------------------------- #
# Knowledge
# --------------------------------------------------------------------------- #
@router.get("/knowledge")
async def knowledge(
    min_quality: float = Query(0.65, ge=0.0, le=1.0),
    limit: int = Query(50, ge=1, le=500),
) -> list[dict[str, Any]]:
    rows = await get_store().get_knowledge_entries(min_quality=min_quality, limit=limit)
    return [_knowledge_out(r) for r in rows]


@router.get("/knowledge/search")
async def knowledge_search(
    q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=200)
) -> list[dict[str, Any]]:
    rows = await get_store().search_knowledge_entries(q, limit=limit)
    return [_knowledge_out(r) for r in rows]


# --------------------------------------------------------------------------- #
# Knowledge graph
# --------------------------------------------------------------------------- #
@router.get("/graph/subgraph")
async def graph_subgraph(
    topic: Optional[str] = Query(None), depth: int = Query(2, ge=1, le=4)
) -> dict[str, Any]:
    store = get_store()
    if topic:
        nodes, edges = await store.relevant_subgraphs(interests=[topic], max_depth=depth)
    else:
        # No topic: seed the BFS from the most-mentioned concepts so the desktop
        # graph view has an "overall" mode instead of coming back empty.
        seeds = [c["id"] for c in await store.get_top_concepts(limit=40)]
        nodes, edges = await store.relevant_subgraphs(seed_ids=seeds, max_depth=depth)
        if not nodes:
            # Graph has concepts but no relationships yet — still show the nodes.
            nodes = await store.get_top_concepts(limit=40)
    return {
        "nodes": [_node_out(n) for n in nodes],
        "edges": [_edge_out(e) for e in edges],
    }


@router.get("/citations/{citation_id}")
async def citation(citation_id: str) -> dict[str, Any]:
    store = get_store()
    cit = await store.get_citation(citation_id)
    if cit is None:
        raise HTTPException(status_code=404, detail="Citation not found")
    cit = dict(cit)
    arxiv_id = cit.get("arxiv_id")
    return {
        "id": cit.get("id"),
        "title": cit.get("title"),
        "authors": _as_list(cit.get("authors")),
        "abstract": cit.get("abstract"),
        "arxiv_url": f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else cit.get("url"),
        "linked_concepts": [
            _node_out(c) for c in await store.get_linked_concepts_for_citation(citation_id)
        ],
    }


# --------------------------------------------------------------------------- #
# Research runs
# --------------------------------------------------------------------------- #
@router.get("/research/runs")
async def research_runs(
    topic: Optional[str] = Query(None), limit: int = Query(20, ge=1, le=200)
) -> list[dict[str, Any]]:
    rows = await get_store().get_research_runs(topic=topic, limit=limit)
    return [_research_run_out(r) for r in rows]


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
@router.get("/sessions")
async def sessions(limit: int = Query(50, ge=1, le=500)) -> list[dict[str, Any]]:
    """List sessions with a derived title (first user turn) and kind (from metadata)."""
    rows = await get_store()._db.fetchall(
        """
        SELECT s.id, s.updated_at, s.metadata,
               (SELECT t.content FROM conversation_turns t
                 WHERE t.session_id = s.id AND t.role = 'user'
                 ORDER BY t.turn_number ASC LIMIT 1) AS first_q
        FROM conversation_sessions s
        ORDER BY s.updated_at DESC
        LIMIT ?
        """,
        (limit,),
    )
    out = []
    for r in rows:
        meta = _loads(r.get("metadata")) or {}
        kind = meta.get("kind") if isinstance(meta, dict) else None
        title = meta.get("title") if isinstance(meta, dict) else None
        if not title:
            fq = r.get("first_q")
            title = (fq[:60] + "…") if fq and len(fq) > 60 else (fq or "Untitled")
        out.append(
            {
                "id": r.get("id"),
                "title": title,
                "kind": kind or "ask",
                "updated_at": r.get("updated_at"),
            }
        )
    return out


@router.get("/sessions/{session_id}/turns")
async def session_turns(
    session_id: str, limit: int = Query(200, ge=1, le=1000)
) -> list[dict[str, Any]]:
    rows = await get_store().get_conversation_history(session_id, limit=limit)
    return [_turn_out(r) for r in rows]


@router.get("/sessions/{session_id}/trace")
async def session_trace(session_id: str) -> list[dict[str, Any]]:
    """Per-session agent/tool/skill audit trail.

    No trace table exists yet, so this returns an empty list — the desktop app
    renders nothing when the trace is empty. The endpoint exists so the client's
    polling request succeeds (200) instead of 404-ing every few seconds.
    """
    return []


# --------------------------------------------------------------------------- #
# Opportunities
# --------------------------------------------------------------------------- #
@router.get("/opportunities")
async def opportunities(status: Optional[str] = Query(None)) -> list[dict[str, Any]]:
    rows = await get_store().get_opportunities(status=status, limit=100)
    return [_opportunity_out(r) for r in rows]


@router.get("/digest")
async def digest(date: Optional[str] = Query(None)) -> dict[str, Any]:
    """Daily digest: top proactive opportunities + strongest interests."""
    from datetime import datetime, timezone

    store = get_store()
    opps = await store.get_opportunities(status="new", limit=5)
    top_interests = await store.get_interests(min_strength=0.3)
    top_interests = sorted(top_interests, key=lambda i: i.get("strength", 0), reverse=True)[:5]
    day = date or datetime.now(timezone.utc).date().isoformat()
    if opps:
        headline = f"{len(opps)} new opportunit{'y' if len(opps) == 1 else 'ies'} to explore"
    elif top_interests:
        headline = f"Tracking {len(top_interests)} active interest areas"
    else:
        headline = "Nothing new yet — ask a question or run research to get started"
    return {
        "date": day,
        "headline": headline,
        "opportunities": [_opportunity_out(o) for o in opps],
        "top_interests": [_interest_out(i) for i in top_interests],
    }


# --------------------------------------------------------------------------- #
# Activity
# --------------------------------------------------------------------------- #
@router.get("/activity")
async def activity(limit: int = Query(50, ge=1, le=500)) -> list[dict[str, Any]]:
    rows = await get_store()._db.fetchall(
        "SELECT id, timestamp, activity_type, description, raw_data "
        "FROM activity_log ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return [
        {
            "id": str(r.get("id")),
            "source": r.get("activity_type"),
            "message": r.get("description"),
            "created_at": r.get("timestamp"),
        }
        for r in rows
    ]
