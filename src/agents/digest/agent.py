"""Digest Agent — rolls the day's opportunities + interest movement into a briefing.

Computed on demand (GET /api/digest) and by the daily digest worker. The digest is
derived from current state, so it needs no table of its own.
"""

from __future__ import annotations

import logging
from datetime import date as date_cls
from typing import Any, Optional

from ...observability.tracer import trace_step

logger = logging.getLogger(__name__)


class DigestAgent:
    """Assembles a daily briefing from opportunities and interests."""

    def __init__(self, store: Any, llm: Any):
        self.store = store
        self.llm = llm

    async def make_digest(self, day: Optional[str] = None) -> dict[str, Any]:
        """Return { date, headline, opportunities, top_interests }."""
        async with trace_step("agent", "digest"):
            day = day or date_cls.today().isoformat()
            opportunities = await self.store.get_opportunities(status="new", limit=5)
            interests = await self.store.get_interests(min_strength=0.3)
            top_interests = interests[:5]

            headline = await self._headline(top_interests, opportunities)
            return {
                "date": day,
                "headline": headline,
                "opportunities": opportunities,
                "top_interests": top_interests,
            }

    async def _headline(
        self, interests: list[dict[str, Any]], opportunities: list[dict[str, Any]]
    ) -> str:
        labels = [i["label"] for i in interests]
        if not labels and not opportunities:
            return "Quiet day — start a chat or run some research to build your feed."
        prompt = f"""Write a single-sentence, energetic morning briefing headline for a \
researcher whose current focus is: {', '.join(labels) or 'nothing yet'}, with \
{len(opportunities)} new opportunities waiting. Return only the sentence."""
        try:
            resp = await self.llm.chat(
                messages=[{"role": "user", "content": prompt}], model_role="meta"
            )
            return resp.content.strip().strip('"')
        except Exception:
            logger.warning("digest headline failed", exc_info=True)
            focus = ", ".join(labels[:3]) or "your interests"
            return f"{len(opportunities)} new opportunities across {focus}."
