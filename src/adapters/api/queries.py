"""Query endpoints: synchronous dashboard reads straight from the store.

These power the desktop app's panels (stats, interests, graph, knowledge,
sessions, activity, daemon status). They read committed state and return JSON
immediately — no jobs, no streaming.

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

from .deps import get_daemon, get_engine, get_store, get_workers, require_auth
from .models import DaemonStatus, HealthResponse

router = APIRouter(prefix="/api", tags=["queries"], dependencies=[Depends(require_auth)])

API_VERSION = "0.1.0"


# --------------------------------------------------------------------------- #
# Serializers — translate raw store rows into the exact shapes the desktop
# `types.ts` expects. Keeping this at the API boundary is what prevents the
# cross-repo contract drift that broke chat history and the graph.
# --------------------------------------------------------------------------- #


def _parse_meta(raw: Any) -> dict[str, Any]:
    """Best-effort parse of a JSON metadata column (TEXT) into a dict."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _serialize_turn(row: dict[str, Any]) -> dict[str, Any]:
    """conversation_turns row → Turn { id, role, text, citations, created_at }."""
    meta = _parse_meta(row.get("metadata"))
    return {
        "id": str(row.get("id")),
        "role": row.get("role"),
        "text": row.get("content") or "",
        "citations": meta.get("citations", []),
        "created_at": row.get("timestamp"),
    }


def _serialize_node(n: dict[str, Any]) -> dict[str, Any]:
    """concept row → GraphNode { id, label, category }."""
    return {
        "id": n.get("id"),
        "label": n.get("label"),
        "category": n.get("category") or "concept",
    }


def _serialize_edge(e: dict[str, Any]) -> dict[str, Any]:
    """concept_relationships row → GraphEdge { source, target, relation_type, weight }."""
    return {
        "source": e.get("source_id"),
        "target": e.get("target_id"),
        "relation_type": e.get("relation_type"),
        "weight": e.get("weight", 1.0),
    }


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


@router.get("/interests")
async def interests(min_strength: float = Query(0.0, ge=0.0, le=1.0)) -> list[dict[str, Any]]:
    return await get_store().get_interests(min_strength=min_strength)


@router.get("/interests/{label}/timeline")
async def interest_timeline(
    label: str, limit: int = Query(50, ge=1, le=500)
) -> list[dict[str, Any]]:
    return await get_store()._db.fetchall(
        "SELECT signal_id, topic, confidence, timestamp FROM interest_signal_evidence "
        "WHERE topic = ? ORDER BY timestamp DESC LIMIT ?",
        (label, limit),
    )


@router.get("/knowledge")
async def knowledge(
    min_quality: float = Query(0.65, ge=0.0, le=1.0),
    limit: int = Query(50, ge=1, le=500),
) -> list[dict[str, Any]]:
    return await get_store().get_knowledge_entries(min_quality=min_quality, limit=limit)


@router.get("/knowledge/search")
async def knowledge_search(
    q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=200)
) -> list[dict[str, Any]]:
    return await get_store().search_knowledge_entries(q, limit=limit)


@router.get("/graph/subgraph")
async def graph_subgraph(
    topic: Optional[str] = Query(None), depth: int = Query(2, ge=1, le=4)
) -> dict[str, Any]:
    nodes, edges = await get_store().relevant_subgraphs(
        interests=[topic] if topic else None, max_depth=depth
    )
    return {
        "nodes": [_serialize_node(n) for n in nodes],
        "edges": [_serialize_edge(e) for e in edges],
    }


@router.get("/citations/{citation_id}")
async def citation(citation_id: str) -> dict[str, Any]:
    store = get_store()
    cit = await store.get_citation(citation_id)
    if cit is None:
        raise HTTPException(status_code=404, detail="Citation not found")
    cit = dict(cit)
    cit["linked_concepts"] = await store.get_linked_concepts_for_citation(citation_id)
    return cit


@router.get("/research/runs")
async def research_runs(
    topic: Optional[str] = Query(None), limit: int = Query(20, ge=1, le=200)
) -> list[dict[str, Any]]:
    return await get_store().get_research_runs(topic=topic, limit=limit)


@router.get("/sessions")
async def sessions(limit: int = Query(50, ge=1, le=500)) -> list[dict[str, Any]]:
    """Session list for the sidebar: derive a title from the first user turn and
    the kind from session metadata (defaults to 'chat')."""
    rows = await get_store()._db.fetchall(
        """
        SELECT s.id, s.updated_at, s.metadata,
               (SELECT t.content FROM conversation_turns t
                WHERE t.session_id = s.id AND t.role = 'user'
                ORDER BY t.turn_number ASC LIMIT 1) AS first_user_msg
        FROM conversation_sessions s
        ORDER BY s.updated_at DESC LIMIT ?
        """,
        (limit,),
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        meta = _parse_meta(r.get("metadata"))
        title = (r.get("first_user_msg") or "").strip().replace("\n", " ")
        if len(title) > 60:
            title = title[:57] + "…"
        out.append(
            {
                "id": r["id"],
                "title": title or "Untitled",
                "kind": meta.get("kind", "ask"),
                "updated_at": r.get("updated_at"),
            }
        )
    return out


@router.get("/sessions/{session_id}/turns")
async def session_turns(
    session_id: str, limit: int = Query(200, ge=1, le=1000)
) -> list[dict[str, Any]]:
    rows = await get_store().get_conversation_history(session_id, limit=limit)
    return [_serialize_turn(r) for r in rows]


@router.get("/sessions/{session_id}/trace")
async def session_trace(
    session_id: str, limit: int = Query(500, ge=1, le=2000)
) -> list[dict[str, Any]]:
    """Persisted agent/tool/skill/llm spans for a session (nest via parent_id)."""
    rows = await get_store().get_session_trace(session_id, limit=limit)
    return [
        {
            "id": r.get("span_id"),
            "parent_id": r.get("parent_span"),
            "session_id": r.get("session_id"),
            "job_id": r.get("job_id"),
            "kind": r.get("kind"),
            "name": r.get("name"),
            "status": r.get("status"),
            "detail": r.get("detail"),
            "duration_ms": r.get("duration_ms"),
            "tokens_in": r.get("tokens_in"),
            "tokens_out": r.get("tokens_out"),
            "created_at": r.get("created_at"),
        }
        for r in rows
    ]


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str) -> dict[str, Any]:
    """Delete a session, its turns (FK cascade), and its derived knowledge entries."""
    store = get_store()
    cnt = await store._db.fetchone(
        "SELECT COUNT(*) AS c FROM knowledge_entries WHERE source_session_id = ?",
        (session_id,),
    )
    deleted = cnt["c"] if cnt else 0
    await store._db.execute(
        "DELETE FROM knowledge_entries WHERE source_session_id = ?", (session_id,)
    )
    await store._db.execute(
        "DELETE FROM conversation_turns WHERE session_id = ?", (session_id,)
    )
    await store._db.execute(
        "DELETE FROM conversation_sessions WHERE id = ?", (session_id,)
    )
    await store._db.commit()
    return {"session_id": session_id, "knowledge_entries_deleted": deleted}


@router.get("/opportunities")
async def opportunities(
    status: Optional[str] = Query(None, description="new | saved | dismissed"),
    limit: int = Query(50, ge=1, le=200),
) -> list[dict[str, Any]]:
    """Proactive recommendations for the dashboard's Opportunities panel."""
    return await get_store().get_opportunities(status=status, limit=limit)


@router.get("/digest")
async def digest(date: Optional[str] = Query(None)) -> dict[str, Any]:
    """Today's briefing: headline + opportunities + top interests."""
    return await get_engine().get_digest(date)


@router.get("/workers")
async def workers() -> list[dict[str, Any]]:
    """Latest run per background worker, for the Workers status panel."""
    return await get_store().get_latest_worker_runs()


@router.get("/memory")
async def memory(
    scope: Optional[str] = Query(None, description="core | semantic | procedural"),
    limit: int = Query(200, ge=1, le=1000),
) -> list[dict[str, Any]]:
    """What the assistant remembers, for the Memory inspector."""
    return await get_store().get_memory(scope=scope, limit=limit)


@router.delete("/memory/{memory_id}")
async def forget_memory(memory_id: int) -> dict[str, Any]:
    """Forget a single memory entry."""
    await get_store().delete_memory(memory_id)
    return {"ok": True, "id": memory_id}


@router.get("/activity")
async def activity(limit: int = Query(50, ge=1, le=500)) -> list[dict[str, Any]]:
    return await get_store()._db.fetchall(
        "SELECT id, timestamp, activity_type, description, raw_data "
        "FROM activity_log ORDER BY id DESC LIMIT ?",
        (limit,),
    )
