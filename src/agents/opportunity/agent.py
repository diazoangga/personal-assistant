"""Opportunity Agent — proactive recommendations from interests × knowledge graph.

Reads the user's strongest interests and recently-learned concepts, asks the LLM to
propose a handful of concrete, actionable opportunities (papers to read, angles to
explore, things to build), and persists them ranked by relevance. Runs on demand
(POST /api/opportunities/synthesize) and on a schedule (the opportunities worker).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

from ...observability.tracer import trace_step

logger = logging.getLogger(__name__)


def _opp_id(title: str) -> str:
    return "opp-" + hashlib.sha256(title.lower().strip().encode()).hexdigest()[:12]


class OpportunityAgent:
    """Synthesizes and persists proactive opportunities."""

    def __init__(self, store: Any, llm: Any):
        self.store = store
        self.llm = llm

    async def synthesize(self, limit: int = 5) -> list[dict[str, Any]]:
        """Generate up to `limit` opportunities from current interests + concepts."""
        async with trace_step("agent", "opportunity", detail="synthesize") as span:
            interests = await self.store.get_interests(min_strength=0.3)
            interest_labels = [i["label"] for i in interests[:8]]
            concepts = await self.store.get_all_concepts()
            concept_labels = [c["label"] for c in concepts[:20]]

            if not interest_labels and not concept_labels:
                span.detail = "no interests/concepts yet"
                return []

            prompt = f"""You are a proactive research assistant. Based on the user's interests \
and the concepts in their knowledge graph, propose {limit} concrete, actionable \
opportunities — specific papers/topics to explore, gaps to investigate, or things to build.

Interests: {', '.join(interest_labels) or '(none yet)'}
Known concepts: {', '.join(concept_labels) or '(none yet)'}

Return STRICT JSON: a list of objects, each:
{{"title": "short actionable title", "description": "1-2 sentences why it matters now", "relevance": 0.0-1.0}}
Return ONLY the JSON array."""

            try:
                resp = await self.llm.chat(
                    messages=[{"role": "user", "content": prompt}], model_role="meta"
                )
                items = _parse_json_list(resp.content)
            except Exception:
                logger.warning("opportunity synthesis failed", exc_info=True)
                span.detail = "synthesis failed"
                return []

            created: list[dict[str, Any]] = []
            for it in items[:limit]:
                title = (it.get("title") or "").strip()
                if not title:
                    continue
                opp = {
                    "id": _opp_id(title),
                    "title": title,
                    "description": (it.get("description") or "").strip(),
                    "relevance_score": float(it.get("relevance", 0.5) or 0.5),
                    "source": "opportunity_agent",
                    "status": "new",
                }
                await self.store.upsert_opportunity(opp)
                created.append(opp)

            span.detail = f"created {len(created)} opportunity(ies)"
            return created


def _parse_json_list(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []
