"""Meta Agent — the engine's orchestrator and performance reviewer.

Two responsibilities, both read-mostly and cheap enough to run from the daemon
loop:

1. **Orchestrate** (`tick`): decide when downstream synthesis should run. Today
   that means: once enough research has accumulated relative to the last
   synthesis, ask the Opportunity Agent to refresh recommendations. This keeps
   the proactive loop closed without the daemon hard-coding agent choreography.

2. **Review** (`review`): read the `tool_invocations` audit trail + entity
   counts and produce a health/performance report (per-agent success rates,
   recent errors, a one-line LLM headline). Persisted to `activity_log` so the
   desktop Control Center can surface "how is the engine doing".

The Meta Agent never calls connectors or the web itself — it reasons over what
the rest of the engine already recorded.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass
class ReviewReport:
    generated_at: str
    headline: str
    entity_counts: dict[str, int] = field(default_factory=dict)
    agent_health: dict[str, dict[str, Any]] = field(default_factory=dict)
    recent_errors: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "headline": self.headline,
            "entity_counts": self.entity_counts,
            "agent_health": self.agent_health,
            "recent_errors": self.recent_errors,
            "actions": self.actions,
        }


class MetaAgent:
    """Orchestrator + performance reviewer over the shared knowledge store."""

    def __init__(
        self,
        store: Any,
        llm: Any,
        config: Optional[dict[str, Any]] = None,
        opportunity_agent: Any = None,
    ):
        self.store = store
        self.llm = llm
        self.config = config or {}
        self.opportunity_agent = opportunity_agent
        meta_cfg = self.config.get("agents", {}).get("meta", {})
        # Trigger opportunity synthesis once this many research runs have happened
        # since the last synthesis.
        self.synthesis_research_threshold = meta_cfg.get("synthesis_research_threshold", 1)
        self._last_synth_run_count = 0

    def set_opportunity_agent(self, agent: Any) -> None:
        self.opportunity_agent = agent

    # ----- orchestration -------------------------------------------------

    async def tick(self) -> list[str]:
        """One orchestration step. Returns a list of human-readable actions taken."""
        actions: list[str] = []
        try:
            stats = await self.store.get_stats()
            run_count = stats.get("research_runs", 0)

            if (
                self.opportunity_agent is not None
                and run_count - self._last_synth_run_count >= self.synthesis_research_threshold
            ):
                opps = await self.opportunity_agent.synthesize()
                self._last_synth_run_count = run_count
                actions.append(f"synthesized {len(opps)} opportunities")
                await self._log_activity(
                    "meta_orchestrate", f"Triggered opportunity synthesis → {len(opps)} ideas"
                )
        except Exception as e:  # pragma: no cover - orchestration must not crash the daemon
            logger.warning(f"MetaAgent.tick failed: {e}")
            actions.append(f"error: {e}")

        await self._record("tick", "ok", "; ".join(actions) or "no-op")
        return actions

    # ----- performance review -------------------------------------------

    async def review(self, hours: int = 24) -> ReviewReport:
        """Summarize engine health from the audit trail + entity counts."""
        _t0 = time.monotonic()
        stats = await self.store.get_stats()

        invocations = await self.store.execute_query(
            "SELECT kind, name, status, detail, created_at FROM tool_invocations "
            "ORDER BY id DESC LIMIT 500"
        )

        health: dict[str, dict[str, Any]] = defaultdict(lambda: {"ok": 0, "error": 0})
        errors: list[dict[str, Any]] = []
        for inv in invocations:
            bucket = health[inv["name"]]
            if inv["status"] == "error":
                bucket["error"] += 1
                if len(errors) < 10:
                    errors.append(
                        {"name": inv["name"], "detail": inv.get("detail"), "at": inv.get("created_at")}
                    )
            else:
                bucket["ok"] += 1
        for name, b in health.items():
            total = b["ok"] + b["error"]
            b["success_rate"] = round(b["ok"] / total, 3) if total else None
            b["calls"] = total

        headline = await self._headline(stats, dict(health), errors)

        report = ReviewReport(
            generated_at=_now_iso(),
            headline=headline,
            entity_counts=stats,
            agent_health=dict(health),
            recent_errors=errors,
        )
        await self._log_activity("meta_review", headline, report.to_dict())
        await self._record(
            "review", "ok", headline[:160], int((time.monotonic() - _t0) * 1000)
        )
        return report

    async def _headline(
        self,
        stats: dict[str, int],
        health: dict[str, dict[str, Any]],
        errors: list[dict[str, Any]],
    ) -> str:
        """One-line natural-language status. Falls back to a template on LLM failure."""
        template = (
            f"{stats.get('interests', 0)} interests, "
            f"{stats.get('research_runs', 0)} research runs, "
            f"{stats.get('concepts', 0)} concepts. "
            f"{len(errors)} recent errors."
        )
        if self.llm is None:
            return template
        try:
            prompt = (
                "In one sentence, summarize the health of a personal-research engine. "
                f"Entity counts: {json.dumps(stats)}. "
                f"Per-agent calls: {json.dumps(health)}. "
                f"Recent errors: {len(errors)}. "
                "Be concise and concrete; no markdown."
            )
            resp = await self.llm.chat(
                messages=[{"role": "user", "content": prompt}], model_role="meta"
            )
            text = (resp.content or "").strip()
            return text or template
        except Exception as e:
            logger.debug(f"MetaAgent headline LLM failed, using template: {e}")
            return template

    # ----- internals -----------------------------------------------------

    async def _log_activity(
        self, activity_type: str, description: str, raw: Optional[dict[str, Any]] = None
    ) -> None:
        try:
            await self.store._db.execute(
                "INSERT INTO activity_log (timestamp, activity_type, description, raw_data) "
                "VALUES (?, ?, ?, ?)",
                (_now_iso(), activity_type, description, json.dumps(raw) if raw else None),
            )
            await self.store._db.commit()
        except Exception as e:  # pragma: no cover
            logger.debug(f"MetaAgent activity log failed: {e}")

    async def _record(
        self, name: str, status: str, detail: str, duration_ms: Optional[int] = None
    ) -> None:
        if hasattr(self.store, "record_invocation"):
            await self.store.record_invocation(
                "agent", f"meta.{name}", status=status, detail=detail, duration_ms=duration_ms
            )


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
