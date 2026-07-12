"""Trace subsystem — makes every agent/tool/skill/LLM call legible.

A single `trace_step(...)` async context manager records a span: it emits a live
`trace` event onto the API EventHub (so the desktop shows steps as they fire) and
persists a row to `agent_traces` (so a session's trace replays on reload). Spans
nest via a contextvar stack, giving the agent→tool→llm span tree the UI renders.

The running job's context (job_id, session_id, hub, store) is injected by the hub's
job runner via `set_trace_context`; because contextvars propagate into the awaited
coroutine, deep tool/LLM code emits spans without threading job_id through every
signature.
"""

from __future__ import annotations

import contextvars
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger(__name__)


@dataclass
class TraceContext:
    """Per-job trace wiring, set by the hub runner before the agent runs."""

    job_id: Optional[str] = None
    session_id: Optional[str] = None
    hub: Any = None    # EventHub — live emission
    store: Any = None  # UnifiedKnowledgeStore — persistence


_ctx: contextvars.ContextVar[Optional[TraceContext]] = contextvars.ContextVar(
    "pa_trace_ctx", default=None
)
_parent: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "pa_trace_parent", default=None
)


def set_trace_context(ctx: Optional[TraceContext]):
    """Bind the current job's trace context. Returns a token for reset()."""
    return _ctx.set(ctx)


def get_trace_context() -> Optional[TraceContext]:
    return _ctx.get()


@dataclass
class Span:
    """Mutable handle yielded by `trace_step`; set `.detail`/token counts inside."""

    detail: Optional[str] = None
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None


def _event(
    job_id: Optional[str],
    span_id: str,
    parent: Optional[str],
    kind: str,
    name: str,
    status: str,
    detail: Optional[str],
    duration_ms: Optional[int],
    tokens_in: Optional[int],
    tokens_out: Optional[int],
) -> dict[str, Any]:
    return {
        "event_type": "trace",
        "job_id": job_id,
        "payload": {
            "id": span_id,
            "parent_id": parent,
            "kind": kind,
            "name": name,
            "status": status,
            "detail": detail,
            "duration_ms": duration_ms,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
        },
    }


async def _emit(ctx: Optional[TraceContext], event: dict[str, Any]) -> None:
    if ctx is None or ctx.hub is None or not ctx.job_id:
        return
    try:
        await ctx.hub.emit(ctx.job_id, event)
    except Exception:  # emission is best-effort; never break the agent
        logger.debug("trace emit failed", exc_info=True)


async def _persist(
    ctx: Optional[TraceContext],
    span_id: str,
    parent: Optional[str],
    kind: str,
    name: str,
    status: str,
    detail: Optional[str],
    duration_ms: Optional[int],
    tokens_in: Optional[int],
    tokens_out: Optional[int],
) -> None:
    if ctx is None or ctx.store is None:
        return
    try:
        await ctx.store.add_agent_trace(
            span_id=span_id,
            parent_span=parent,
            session_id=ctx.session_id,
            job_id=ctx.job_id,
            kind=kind,
            name=name,
            status=status,
            detail=detail,
            duration_ms=duration_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
    except Exception:  # persistence is best-effort
        logger.debug("trace persist failed", exc_info=True)


@asynccontextmanager
async def trace_step(kind: str, name: str, *, detail: Optional[str] = None) -> AsyncIterator[Span]:
    """Record one span. Emits a 'running' event on entry and 'ok'/'error' on exit.

    kind: 'agent' | 'tool' | 'skill' | 'llm' | 'worker'.
    Usage:
        async with trace_step("tool", "web_search", detail="query=…") as span:
            result = await do_work()
            span.detail = f"{len(result)} results"
    """
    ctx = get_trace_context()
    span_id = uuid.uuid4().hex[:12]
    parent = _parent.get()
    span = Span(detail=detail)

    await _emit(ctx, _event(
        ctx.job_id if ctx else None, span_id, parent, kind, name, "running", detail, None, None, None
    ))

    token = _parent.set(span_id)
    start = time.perf_counter()
    status = "ok"
    try:
        yield span
    except Exception as exc:
        status = "error"
        if not span.detail:
            span.detail = str(exc)
        raise
    finally:
        _parent.reset(token)
        duration_ms = int((time.perf_counter() - start) * 1000)
        await _emit(ctx, _event(
            ctx.job_id if ctx else None, span_id, parent, kind, name, status,
            span.detail, duration_ms, span.tokens_in, span.tokens_out,
        ))
        await _persist(
            ctx, span_id, parent, kind, name, status, span.detail, duration_ms,
            span.tokens_in, span.tokens_out,
        )


async def emit_progress(phase: str, message: str, pct: Optional[float] = None) -> None:
    """Emit a `progress` event on the current job (no-op outside a job context)."""
    ctx = get_trace_context()
    if ctx is None or ctx.hub is None or not ctx.job_id:
        return
    event = {
        "event_type": "progress",
        "job_id": ctx.job_id,
        "payload": {"phase": phase, "message": message, "pct": pct},
    }
    try:
        await ctx.hub.emit(ctx.job_id, event)
    except Exception:
        logger.debug("progress emit failed", exc_info=True)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
