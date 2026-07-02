"""Opportunity Agent — turns the accumulated interest/knowledge graph into a
short, ranked list of *proactive* recommendations ("opportunities").

It is the synthesis end of the pipeline:

    interests + concepts + recent research  ──LLM──▶  ranked opportunities

The agent is deliberately store-driven (no live web calls): it reasons over
what the rest of the engine has already discovered, so it stays cheap and runs
well from the Meta Agent's review loop. Generated opportunities are persisted
(content-addressed, idempotent) and linked back to the interests that motivated
them, so the desktop can show "why am I seeing this".

Engine contract (see core/engine.py::_handle_opportunities / _handle_digest):
    list_opportunities() / save_opportunity(ref) / dismiss_opportunity(ref)
    build_digest(date=None) -> Digest(.to_dict())
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date as date_cls
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _opportunity_id(title: str) -> str:
    """Content-addressed id so re-synthesizing the same idea updates in place."""
    return "opp-" + hashlib.sha256(title.lower().strip().encode()).hexdigest()[:16]


@dataclass
class Digest:
    """A daily insight digest: a few top opportunities + supporting context."""

    date: str
    opportunities: list[dict[str, Any]] = field(default_factory=list)
    top_interests: list[dict[str, Any]] = field(default_factory=list)
    headline: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "headline": self.headline,
            "opportunities": self.opportunities,
            "top_interests": self.top_interests,
        }


class OpportunityAgent:
    """Synthesizes and curates proactive recommendations from stored knowledge."""

    def __init__(self, store: Any, llm: Any, config: Optional[dict[str, Any]] = None):
        self.store = store
        self.llm = llm
        self.config = config or {}
        opp_cfg = self.config.get("agents", {}).get("opportunity", {})
        self.max_opportunities = opp_cfg.get("max_opportunities", 5)
        self.min_interest_strength = opp_cfg.get("min_interest_strength", 0.2)

    # ----- read / curate -------------------------------------------------

    async def list_opportunities(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        """Return current opportunities (defaults to everything not dismissed)."""
        opps = await self.store.list_opportunities(status=status, limit=self.config.get("limit", 50))
        if status is None:
            opps = [o for o in opps if o.get("status") != "dismissed"]
        return opps

    async def save_opportunity(self, ref: str) -> None:
        await self.store.set_opportunity_status(ref, "saved")

    async def dismiss_opportunity(self, ref: str) -> None:
        await self.store.set_opportunity_status(ref, "dismissed")

    # ----- synthesis -----------------------------------------------------

    async def synthesize(self, job_id: Optional[str] = None) -> list[dict[str, Any]]:
        """Generate fresh opportunities from interests + concepts + research.

        Idempotent: persists content-addressed rows, so calling repeatedly
        refreshes scores rather than duplicating. Returns the new/updated set.
        """
        _t0 = time.monotonic()
        interests = await self.store.get_interests(min_strength=self.min_interest_strength)
        interests = sorted(interests, key=lambda i: i.get("strength", 0), reverse=True)[:8]

        if not interests:
            logger.info("OpportunityAgent: no interests above threshold, nothing to synthesize")
            await self._record("synthesize", job_id, "ok", "no interests")
            return []

        concepts = await self.store.get_all_concepts()
        concepts = sorted(concepts, key=lambda c: c.get("mention_count", 0), reverse=True)[:20]
        runs = await self.store.get_research_runs(limit=8)

        ideas = await self._generate_ideas(interests, concepts, runs)

        # Map interest label -> id for back-linking.
        by_label = {i.get("label", "").lower(): i.get("id") for i in interests}
        saved: list[dict[str, Any]] = []
        for idea in ideas[: self.max_opportunities]:
            title = (idea.get("title") or "").strip()
            if not title:
                continue
            opp_id = _opportunity_id(title)
            opp = {
                "id": opp_id,
                "title": title,
                "description": (idea.get("description") or "").strip(),
                "relevance_score": float(idea.get("relevance", 0.5)),
                "source": "opportunity_agent",
                "status": "new",
                "metadata": {"based_on": idea.get("based_on", [])},
            }
            await self.store.upsert_opportunity(opp)
            for label in idea.get("based_on", []):
                iid = by_label.get(str(label).lower())
                if iid:
                    await self.store.link_opportunity_interest(opp_id, iid, opp["relevance_score"])
            saved.append(opp)

        await self._record(
            "synthesize", job_id, "ok",
            f"{len(saved)} opportunities",
            int((time.monotonic() - _t0) * 1000),
        )
        logger.info(f"OpportunityAgent synthesized {len(saved)} opportunities")
        return saved

    async def build_digest(self, date: Optional[str] = None) -> Digest:
        """Build a daily digest; synthesizes first if nothing fresh exists."""
        day = date or date_cls.today().isoformat()
        opps = await self.list_opportunities()
        if not opps:
            opps = await self.synthesize()
        interests = await self.store.get_interests(min_strength=self.min_interest_strength)
        interests = sorted(interests, key=lambda i: i.get("strength", 0), reverse=True)[:5]

        headline = ""
        if opps:
            headline = f"{len(opps)} new opportunities across {len(interests)} active interests."
        elif interests:
            headline = "Tracking your interests — no opportunities surfaced yet."
        else:
            headline = "Quiet day: not enough signal yet to recommend anything."

        return Digest(
            date=day,
            opportunities=opps[: self.max_opportunities],
            top_interests=interests,
            headline=headline,
        )

    # ----- internals -----------------------------------------------------

    async def _generate_ideas(
        self,
        interests: list[dict[str, Any]],
        concepts: list[dict[str, Any]],
        runs: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Ask the LLM for ranked opportunity ideas as structured JSON."""
        interest_lines = "\n".join(
            f"- {i.get('label')} (strength {i.get('strength', 0):.2f})" for i in interests
        )
        concept_lines = ", ".join(c.get("label", "") for c in concepts[:20]) or "(none yet)"
        run_lines = "\n".join(
            f"- {r.get('topic')}: {(r.get('summary') or '')[:160]}" for r in runs
        ) or "(no research runs yet)"

        prompt = (
            "You are an opportunity-spotting assistant. Based on the user's interests, "
            "the concepts in their knowledge graph, and recent research, propose up to "
            f"{self.max_opportunities} concrete, specific opportunities — things worth "
            "reading, building, learning, or connecting. Be concrete and forward-looking.\n\n"
            f"INTERESTS:\n{interest_lines}\n\n"
            f"KNOWN CONCEPTS: {concept_lines}\n\n"
            f"RECENT RESEARCH:\n{run_lines}\n\n"
            "Respond with ONLY a JSON array, each item: "
            '{"title": str, "description": str (1-2 sentences), '
            '"relevance": float 0-1, "based_on": [interest labels]}. '
            "No prose, no markdown fences."
        )

        try:
            resp = await self.llm.chat(
                messages=[{"role": "user", "content": prompt}], model_role="reasoning"
            )
            return _parse_ideas(resp.content)
        except Exception as e:
            logger.warning(f"OpportunityAgent idea generation failed: {e}")
            return []

    async def _record(
        self,
        name: str,
        job_id: Optional[str],
        status: str,
        detail: str,
        duration_ms: Optional[int] = None,
    ) -> None:
        if hasattr(self.store, "record_invocation"):
            await self.store.record_invocation(
                "agent", f"opportunity.{name}",
                job_id=job_id, status=status, detail=detail, duration_ms=duration_ms,
            )


def _parse_ideas(content: str) -> list[dict[str, Any]]:
    """Tolerant JSON-array extraction from an LLM response."""
    if not content:
        return []
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if "\n" in text:
            text = text.split("\n", 1)[1]
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
        return [d for d in data if isinstance(d, dict)]
    except json.JSONDecodeError:
        return []
