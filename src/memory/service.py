"""Persistent memory service — recall + write over the three memory scopes.

Scopes (industry-standard model, see the redesign plan §4.2):
- core:       durable facts about the user (name, role, goals) — always injected
- procedural: standing preferences / rules ("prefer Rust examples") — injected as rules
- semantic:   facts learned from conversation — retrieved by relevance
- episodic:   past conversation turns (stored in conversation_turns) — retrieved by relevance

`recall` builds the context block injected into the orchestrator's system prompt each
turn; `write` distills durable facts/preferences from a finished exchange, dedupes them,
and persists them. Both emit trace spans so the user can see what was recalled/remembered.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..observability.tracer import trace_step

logger = logging.getLogger(__name__)


def _key(text: str) -> str:
    return hashlib.sha256(text.lower().strip().encode()).hexdigest()[:16]


@dataclass
class RecallResult:
    context: str  # formatted block to inject into the system prompt
    items: list[dict[str, Any]] = field(default_factory=list)  # for logging/inspection


class MemoryService:
    """Recall/write over agent_memory (core/semantic/procedural) + episodic turns."""

    def __init__(self, store: Any, llm: Any):
        self.store = store
        self.llm = llm

    async def recall(self, query: str, user_id: str = "local") -> RecallResult:
        """Assemble the memory context for a turn: core + procedural (always) plus
        the most relevant semantic facts and episodic snippets for this query."""
        async with trace_step("skill", "memory_recall", detail=query[:60]) as span:
            core = await self.store.get_memory(scope="core", limit=20)
            procedural = await self.store.get_memory(scope="procedural", limit=20)
            semantic = await self.store.search_memory(query, limit=5)

            parts: list[str] = []
            items: list[dict[str, Any]] = []

            if core:
                parts.append("What you know about the user:")
                for m in core:
                    parts.append(f"- {m['content']}")
                    items.append(m)
            if procedural:
                parts.append("\nStanding preferences / rules to follow:")
                for m in procedural:
                    parts.append(f"- {m['content']}")
                    items.append(m)
            if semantic:
                parts.append("\nRelevant facts from earlier conversations:")
                for m in semantic:
                    parts.append(f"- {m['content']}")
                    items.append(m)

            context = ("\n".join(parts)).strip()
            span.detail = f"recalled {len(items)} item(s)"
            return RecallResult(context=context, items=items)

    async def write(
        self, query: str, answer: str, user_id: str = "local", session_id: str | None = None
    ) -> list[str]:
        """Extract durable facts/preferences from an exchange, dedupe, and persist.

        Returns short human-readable strings describing what was remembered (for the
        trace detail line)."""
        async with trace_step("skill", "memory_write") as span:
            prompt = f"""From this exchange, extract only DURABLE information worth remembering \
long-term about the user. Ignore transient/one-off details.

User: {query}
Assistant: {answer[:1500]}

Return STRICT JSON with three arrays (each may be empty):
{{
  "core": ["stable facts about who the user is: role, goals, ongoing projects"],
  "preferences": ["standing preferences or rules for how to help them"],
  "facts": ["other durable facts worth recalling later"]
}}
Return ONLY the JSON, no prose."""

            try:
                resp = await self.llm.chat(
                    messages=[{"role": "user", "content": prompt}], model_role="meta"
                )
                data = _parse_json(resp.content)
            except Exception:
                logger.warning("memory_write extraction failed", exc_info=True)
                span.detail = "extraction failed"
                return []

            remembered: list[str] = []
            for scope, items in (
                ("core", data.get("core", [])),
                ("procedural", data.get("preferences", [])),
                ("semantic", data.get("facts", [])),
            ):
                for content in items:
                    content = (content or "").strip()
                    if not content or len(content) < 4:
                        continue
                    await self.store.upsert_memory(
                        scope=scope,
                        content=content,
                        dedup_key=_key(content),
                        source_session=session_id,
                    )
                    remembered.append(content)

            span.detail = (
                "remembered: " + "; ".join(r[:50] for r in remembered[:3])
                if remembered
                else "nothing new"
            )
            return remembered


def _parse_json(text: str) -> dict[str, Any]:
    """Extract the first JSON object from an LLM response."""
    text = text.strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {}
    try:
        return json.loads(match.group(0))
    except (ValueError, TypeError):
        return {}
