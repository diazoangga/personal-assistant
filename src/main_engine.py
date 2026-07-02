"""Engine wrapper - integrates all components for CLI usage."""

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from .agents.brainstorming import BrainstormingAgent
from .agents.interest import InterestAgent
from .config.database import DatabaseConfig
from .core.bus import EventBus
from .core.commands import Command
from .core.engine import Engine
from .ingest.pipeline import IngestPipeline
from .llm.openrouter import OpenRouterRuntime
from .store.knowledge import UnifiedKnowledgeStore
from .store.vector import KnowledgeBase


def utcnow() -> datetime:
    """Get current UTC time (timezone-aware)."""
    return datetime.now(timezone.utc)


logger = logging.getLogger(__name__)


def _format_rag_context(retrieved: dict[str, list[dict[str, Any]]]) -> str:
    """Render retrieved knowledge into a compact CONTEXT block for the prompt."""
    lines: list[str] = []
    entries = retrieved.get("entries") or []
    concepts = retrieved.get("concepts") or []
    citations = retrieved.get("citations") or []

    if entries:
        lines.append("Prior answers:")
        for e in entries[:5]:
            q = (e.get("question") or "").strip()
            a = (e.get("answer") or "").strip().replace("\n", " ")
            lines.append(f"- Q: {q}\n  A: {a[:400]}")
    if concepts:
        labels = ", ".join(
            f"{c.get('label')} ({c.get('category')})" if c.get("category") else str(c.get("label"))
            for c in concepts[:8]
        )
        lines.append(f"Known concepts: {labels}")
    if citations:
        lines.append("Relevant papers:")
        for c in citations[:5]:
            tldr = (c.get("tldr") or c.get("abstract") or "").strip().replace("\n", " ")
            year = f" ({c.get('year')})" if c.get("year") else ""
            lines.append(f"- {c.get('title')}{year}: {tldr[:200]}")

    if not lines:
        return ""
    return "CONTEXT (retrieved from your knowledge base):\n" + "\n".join(lines)


class PersonalAssistantEngine:
    """
    High-level engine wrapper that integrates all components.

    Usage:
        engine = PersonalAssistantEngine(config)
        await engine.initialize()
        job_id = await engine.ask("What is ML?")
    """

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self._engine: Optional[Engine] = None
        self._llm: Optional[OpenRouterRuntime] = None
        self._kb: Optional[KnowledgeBase] = None
        self._knowledge_store: Optional[UnifiedKnowledgeStore] = None
        self._ingest: Optional[IngestPipeline] = None
        self._interest_agent: Optional[InterestAgent] = None
        self._brainstorming_agent: Optional[BrainstormingAgent] = None
        self._research_agent: Optional[Any] = None
        self._opportunity_agent: Optional[Any] = None
        self._meta_agent: Optional[Any] = None
        self._question_counter: dict[str, int] = {}
        self._question_batch_buffer: dict[str, list[str]] = {}

    async def initialize(self) -> None:
        """Initialize all components."""
        logger.info("=" * 60)
        logger.info("Initializing PersonalAssistantEngine...")
        logger.info("=" * 60)

        # Initialize LLM
        logger.info("[1/6] Initializing LLM runtime (OpenRouter)...")
        self._llm = OpenRouterRuntime(config=self.config)
        logger.info("      ✓ LLM runtime ready")

        # Initialize storage
        logger.info("[2/6] Initializing vector knowledge base (Qdrant)...")
        self._kb = KnowledgeBase(config=self.config, llm=self._llm)
        await self._kb.initialize()
        logger.info("      ✓ Vector DB ready")

        # Initialize unified knowledge store
        logger.info("[3/6] Initializing unified knowledge store...")
        db_config = DatabaseConfig.from_env()
        logger.info(f"      Using {db_config.db_type.upper()} backend")
        if db_config.db_type == "postgresql":
            logger.info(f"      Host: {db_config.postgresql_host}:{db_config.postgresql_port}")
        else:
            logger.info(f"      Path: {db_config.sqlite_path}")

        self._knowledge_store = UnifiedKnowledgeStore(
            db_type=db_config.db_type,
            **db_config.to_connection_kwargs()
        )
        await self._knowledge_store.initialize()
        logger.info("      ✓ Knowledge store ready")

        # Initialize ingest pipeline
        logger.info("[4/6] Initializing ingest pipeline...")
        self._ingest = IngestPipeline(self.config)
        logger.info("      ✓ Ingest pipeline ready")

        # Create core engine
        logger.info("[5/6] Creating core engine and registering agents...")
        self._engine = Engine(
            llm=self._llm,
            store=self._kb,
            memory=self._knowledge_store,
            graph=self._knowledge_store,
            ingest=self._ingest,
        )

        # Initialize Interest Agent
        logger.info("      • Initializing Interest Agent...")
        self._interest_agent = InterestAgent(
            engine=self._engine, llm=self._llm, memory=self._knowledge_store
        )
        self._engine.register_agent("interest", self._interest_agent)
        logger.info("        ✓ Interest Agent ready")

        # Initialize Brainstorming Agent
        logger.info("      • Initializing Brainstorming Agent...")
        self._brainstorming_agent = BrainstormingAgent(
            store=self._knowledge_store, llm=self._llm, config=self.config
        )
        self._engine.register_agent("brainstorm", self._brainstorming_agent)
        logger.info("        ✓ Brainstorming Agent ready")

        # Initialize Research Agent
        logger.info("      • Initializing Research Agent...")
        from .agents.research.agent import ResearchAgent

        self._research_agent = ResearchAgent(
            llm=self._llm, store=self._knowledge_store, config=self.config
        )
        self._engine.register_agent("research", self._research_agent)
        logger.info("        ✓ Research Agent ready")

        # Initialize Opportunity Agent (synthesizes proactive recommendations)
        logger.info("      • Initializing Opportunity Agent...")
        from .agents.opportunity import OpportunityAgent

        self._opportunity_agent = OpportunityAgent(
            store=self._knowledge_store, llm=self._llm, config=self.config
        )
        self._engine.register_agent("opportunity", self._opportunity_agent)
        logger.info("        ✓ Opportunity Agent ready")

        # Initialize Meta Agent (orchestrator + performance reviewer)
        logger.info("      • Initializing Meta Agent...")
        from .agents.supervisor import MetaAgent

        self._meta_agent = MetaAgent(
            store=self._knowledge_store,
            llm=self._llm,
            config=self.config,
            opportunity_agent=self._opportunity_agent,
        )
        self._engine.register_agent("meta", self._meta_agent)
        logger.info("        ✓ Meta Agent ready")

        logger.info("[6/6] Engine startup complete")
        logger.info("=" * 60)
        logger.info("PersonalAssistantEngine ready. Type 'help' for commands.")
        logger.info("=" * 60)

    async def shutdown(self) -> None:
        """Clean shutdown of all components."""
        logger.info("Shutting down PersonalAssistantEngine...")

        if self._knowledge_store:
            logger.debug("Closing unified knowledge store...")
            await self._knowledge_store.close()

        logger.info("PersonalAssistantEngine shutdown complete")

    @property
    def bus(self) -> EventBus:
        """Get the event bus for streaming."""
        assert self._engine is not None
        return self._engine._bus

    @property
    def store(self) -> UnifiedKnowledgeStore:
        """Get the unified knowledge store (for read-only adapters/dashboards)."""
        assert self._knowledge_store is not None
        return self._knowledge_store

    async def submit(self, cmd: Command) -> str:
        """Submit a command to the core engine for async execution."""
        assert self._engine is not None
        return await self._engine.submit(cmd)

    async def process_activity_signals(self, signals: list, user_id: str = "local") -> list:
        """
        Run activity signals through the Interest Agent.

        Returns ResearchTopic commands for topics whose interest strength
        crossed the research trigger threshold. Caller is responsible for
        submitting them via `submit()`.
        """
        assert self._interest_agent is not None
        return await self._interest_agent.process_signals(signals, user_id=user_id)

    async def ask(self, query: str, user: str = "cli", session_id: Optional[str] = None) -> str:
        """Ask a question and return the answer."""
        import uuid
        from datetime import datetime

        assert self._engine is not None
        logger.info(f"Processing query: {query[:50]}...")

        if user not in self._question_counter:
            self._question_counter[user] = 0
            self._question_batch_buffer[user] = []

        if not session_id:
            session_id = f"{user}-{datetime.utcnow().strftime('%Y%m%d')}"

        if self._knowledge_store:
            await self._knowledge_store.get_or_create_session(session_id, user)
            await self._knowledge_store.add_conversation_turn(
                session_id=session_id, role="user", content=query, metadata={"type": "question"}
            )
            await self._knowledge_store.increment_user_question_count(user)

        self._question_batch_buffer[user].append(query)
        self._question_counter[user] += 1

        batch_size = self.config.get("agents", {}).get("interest", {}).get("batch_size", 5)
        extracted_interests = []

        if self._question_counter[user] >= batch_size:
            questions_batch = self._question_batch_buffer[user].copy()
            extracted_interests = await self._extract_interests_from_batch(questions_batch, user)
            self._question_counter[user] = 0
            self._question_batch_buffer[user] = []

        if not self._llm:
            raise RuntimeError("LLM not initialized")

        # --- Retrieval-augmented generation -------------------------------
        # Ground the answer in stored knowledge (prior answers, concepts,
        # researched papers) instead of answering cold. Keyword RAG over the
        # relational store works without Qdrant/embeddings.
        context_block = ""
        retrieved = {"entries": [], "concepts": [], "citations": []}
        if self._knowledge_store:
            try:
                retrieved = await self._knowledge_store.retrieve_context(query, limit=5)
            except Exception as e:
                logger.warning(f"RAG retrieval failed, answering without context: {e}")
            context_block = _format_rag_context(retrieved)

        system_prompt = (
            "You are a personal research assistant. Answer the user's question "
            "clearly and concisely. When the CONTEXT below is relevant, ground your "
            "answer in it and prefer it over guessing; if the context is empty or "
            "irrelevant, answer from your own knowledge and say so briefly."
        )
        user_content = (
            f"{context_block}\n\nQUESTION: {query}" if context_block else query
        )

        _t0 = time.monotonic()
        try:
            response = await self._llm.chat(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                model_role="meta",
            )
            answer = response.content
            _status, _detail = "ok", f"{len(answer)} chars"
        except Exception as e:
            answer = ""
            _status, _detail = "error", str(e)[:200]
            logger.error(f"ask LLM call failed: {e}")
        finally:
            if self._knowledge_store:
                await self._knowledge_store.record_invocation(
                    "agent", "ask",
                    session_id=session_id,
                    status=_status,
                    detail=_detail,
                    duration_ms=int((time.monotonic() - _t0) * 1000),
                    metadata={
                        "context_entries": len(retrieved["entries"]),
                        "context_concepts": len(retrieved["concepts"]),
                        "context_citations": len(retrieved["citations"]),
                    },
                )
        if not answer:
            raise RuntimeError(f"Answer generation failed: {_detail}")
        logger.debug(f"Query answered ({len(answer)} chars)")

        if self._knowledge_store:
            await self._knowledge_store.add_conversation_turn(
                session_id=session_id, role="assistant", content=answer, metadata={"type": "answer"}
            )

        quality_threshold = self.config.get("knowledge", {}).get("quality_threshold", 0.65)
        quality_score = await self._assess_answer_quality(query, answer)

        if quality_score >= quality_threshold and self._knowledge_store:
            entry_id = f"ka-{uuid.uuid4().hex[:12]}"
            await self._knowledge_store.store_knowledge_entry(
                entry_id=entry_id,
                question=query,
                answer=answer,
                quality_score=quality_score,
                user_id=user,
                session_id=session_id,
                metadata={"extracted_interests": extracted_interests, "auto_stored": True},
            )
            logger.info(f"Stored knowledge entry: {entry_id} (quality={quality_score:.2f})")

            # Best-effort semantic ingestion into Qdrant (never breaks the ask flow).
            await self._ingest_to_vector_kb(
                entry_id=entry_id,
                text=f"Q: {query}\nA: {answer}",
                topic=extracted_interests[0] if extracted_interests else "general",
                quality=quality_score,
            )

        return answer

    async def _ingest_to_vector_kb(
        self, entry_id: str, text: str, topic: str, quality: float
    ) -> None:
        """Embed text and upsert it into the Qdrant knowledge base.

        Best-effort: any failure (Qdrant down, embedding error) is logged and
        swallowed so the primary ask/answer path is never affected. This is the
        ingestion hook that keeps the vector KB populated for semantic search.
        """
        if not self._kb or not self._llm:
            return
        try:
            embeddings = await self._llm.embed([text])
            if not embeddings or not embeddings[0]:
                return
            from .store.vector import Chunk

            # Qdrant point IDs must be a uint64 or UUID string; derive a stable
            # UUID from the entry_id so re-ingesting the same entry dedupes.
            point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, entry_id))
            chunk = Chunk(
                id=point_id,
                text=text,
                embedding=embeddings[0],
                source_url=None,
                connector="knowledge_entry",
                topic=topic,
                ingested_at=datetime.utcnow().isoformat(),
                quality=quality,
            )
            await self._kb.upsert([chunk])
            logger.debug(f"Ingested knowledge entry {entry_id} into vector KB")
        except Exception as e:
            logger.warning(f"Vector KB ingestion skipped for {entry_id}: {e}")

    async def brainstorm(self, topic: str, user: str = "cli") -> str:
        """Start a brainstorming session."""
        assert self._brainstorming_agent is not None
        logger.info(f"Brainstorming topic: {topic}")

        _t0 = time.monotonic()
        result = await self._brainstorming_agent.answer(topic, user_id=user)
        if self._knowledge_store:
            await self._knowledge_store.record_invocation(
                "agent", "brainstorm", status="ok",
                detail=f"{len(result.text)} chars",
                duration_ms=int((time.monotonic() - _t0) * 1000),
            )
        logger.debug(f"Brainstorming completed ({len(result.text)} chars)")
        return result.text

    async def research(self, topic: str, depth: int = 2, user: str = "cli") -> str:
        """Research a topic using the Research Agent (citation graph + knowledge graph)."""
        assert self._research_agent is not None

        # Map numeric depth to string depth
        depth_map = {1: "shallow", 2: "normal", 3: "deep"}
        depth_str = depth_map.get(depth, "normal")

        logger.info(f"Researching topic: {topic} (depth={depth_str})")

        _t0 = time.monotonic()
        result = await self._research_agent.research(
            topic,
            depth=depth_str,
            trigger_source="manual",
        )

        summary = (
            f"Research completed: {result.new_papers} new papers, "
            f"{result.new_concepts} concepts discovered.\n\n{result.summary}"
        )
        if self._knowledge_store:
            await self._knowledge_store.record_invocation(
                "agent", "research", status="ok",
                detail=f"topic={topic}; +{result.new_papers} papers, +{result.new_concepts} concepts",
                duration_ms=int((time.monotonic() - _t0) * 1000),
                metadata={"topic": topic, "depth": depth_str},
            )
        logger.debug(f"Research completed ({len(summary)} chars)")
        return summary

    # ----- Opportunity Agent --------------------------------------------

    async def get_opportunities(self, status: str | None = None) -> list[dict[str, Any]]:
        """List proactive recommendations (defaults to everything not dismissed)."""
        assert self._opportunity_agent is not None
        return await self._opportunity_agent.list_opportunities(status=status)

    async def synthesize_opportunities(self) -> list[dict[str, Any]]:
        """Generate a fresh batch of opportunities from the knowledge graph."""
        assert self._opportunity_agent is not None
        return await self._opportunity_agent.synthesize()

    async def set_opportunity_status(self, opportunity_id: str, status: str) -> None:
        assert self._opportunity_agent is not None
        if status == "saved":
            await self._opportunity_agent.save_opportunity(opportunity_id)
        elif status == "dismissed":
            await self._opportunity_agent.dismiss_opportunity(opportunity_id)
        else:
            await self._knowledge_store.set_opportunity_status(opportunity_id, status)

    async def build_digest(self, date: str | None = None) -> dict[str, Any]:
        """Build a daily insight digest."""
        assert self._opportunity_agent is not None
        digest = await self._opportunity_agent.build_digest(date=date)
        return digest.to_dict()

    # ----- Meta Agent ----------------------------------------------------

    async def meta_review(self, hours: int = 24) -> dict[str, Any]:
        """Run the Meta Agent's performance/health review."""
        assert self._meta_agent is not None
        report = await self._meta_agent.review(hours=hours)
        return report.to_dict()

    async def meta_tick(self) -> list[str]:
        """Run one Meta Agent orchestration step. Returns actions taken."""
        assert self._meta_agent is not None
        return await self._meta_agent.tick()

    async def get_session_trace(self, session_id: str) -> list[dict[str, Any]]:
        """Return the agent/tool/skill audit trail for a session."""
        assert self._knowledge_store is not None
        return await self._knowledge_store.get_session_trace(session_id)

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        """Delete a session everywhere: PostgreSQL rows + Qdrant vectors.

        Returns a small summary of what was removed.
        """
        assert self._knowledge_store is not None
        entry_ids = await self._knowledge_store.delete_session(session_id)

        # Purge the corresponding vectors from Qdrant (best-effort). Point IDs are
        # derived from entry_ids the same way as during ingestion.
        purged = 0
        if self._kb and entry_ids:
            point_ids = [str(uuid.uuid5(uuid.NAMESPACE_URL, eid)) for eid in entry_ids]
            await self._kb.delete(point_ids)
            purged = len(point_ids)

        logger.info(
            f"Deleted session {session_id}: {len(entry_ids)} knowledge entries, "
            f"{purged} vectors purged"
        )
        return {"session_id": session_id, "knowledge_entries_deleted": len(entry_ids)}

    async def ingest_github(self, user_github: str | None = None) -> dict[str, Any]:
        """Fetch GitHub activity."""
        assert self._ingest is not None
        logger.info("Starting GitHub ingestion...")

        results = await self._ingest.run("github")
        if not results:
            logger.warning("GitHub ingestion returned no results")
            return {"error": "No results"}

        result = results[0]
        logger.debug(f"Fetched {len(result.signals)} signals from GitHub")

        stats = await self._ingest.process_signals(result.signals)
        logger.info(f"GitHub ingestion complete: {stats}")

        # Store activities in knowledge store
        if self._knowledge_store and result.signals:
            for signal in result.signals[:10]:  # Limit for now
                # Could classify and update interests here
                pass

        return stats

    async def get_interests(self, min_strength: float = 0.0) -> list[dict[str, Any]]:
        """Get user's current interests."""
        assert self._knowledge_store is not None
        logger.debug(f"Fetching interests (min_strength={min_strength})")

        interests = await self._knowledge_store.get_interests(min_strength=min_strength)
        logger.debug(f"Found {len(interests)} interests")
        return interests

    async def add_interest(self, label: str, strength: float = 0.5) -> None:
        """Manually add an interest."""
        from datetime import datetime

        assert self._knowledge_store is not None
        logger.info(f"Adding interest: {label} (strength={strength})")

        now = datetime.utcnow().isoformat()
        interest = {
            "id": label.lower().replace(" ", "-"),
            "label": label,
            "strength": strength,
            "created_at": now,
            "updated_at": now,
            "last_active": now,
        }
        await self._knowledge_store.upsert_interest(interest)
        logger.debug(f"Interest '{label}' added successfully")

    async def _extract_interests_from_batch(
        self, questions: list[str], user_id: str = "cli"
    ) -> list[str]:
        """Extract user interests from a batch of questions."""
        if not questions or not self._interest_agent:
            return []

        logger.info(f"Extracting interests from batch of {len(questions)} questions")

        from .daemon.connector_base import ActivitySignal

        aggregated_text = " | ".join([f"Q{i+1}: {q}" for i, q in enumerate(questions)])

        signal = ActivitySignal(
            source="user_questions",
            event_type="batch_query",
            data={"questions": questions, "aggregated": aggregated_text},
            timestamp=utcnow(),
        )

        try:
            research_commands = await self._interest_agent.process_signals(
                [signal], user_id=user_id
            )

            extracted_interests = [cmd.topic for cmd in research_commands]

            logger.info(f"Extracted {len(extracted_interests)} interests from question batch")
            return extracted_interests

        except Exception as e:
            logger.warning(f"Interest extraction failed: {e}")
            return []

    async def _assess_answer_quality(
        self, question: str, answer: str, min_length: int = 100
    ) -> float:
        """Assess if an answer is high-quality enough to store as knowledge."""
        if len(answer) < min_length:
            return 0.0

        filler_patterns = [
            "i think",
            "i believe",
            "in my opinion",
            "that's a great question",
            "thank you for asking",
            "as an ai",
            "as a language model",
        ]
        answer_lower = answer.lower()
        if any(pattern in answer_lower for pattern in filler_patterns):
            return 0.0

        if not self._llm:
            return 0.0

        quality_prompt = f"""Rate the quality of this Q&A pair for knowledge storage (0.0-1.0):

Question: {question}

Answer: {answer}

Criteria:
- Factual accuracy and specificity (not vague)
- Educational value (teaches something useful)
- Completeness (answers the full question)
- Verifiability (contains concrete information, not opinions)

Respond with ONLY a number between 0.0 and 1.0 (e.g., "0.75")."""

        try:
            response = await self._llm.chat(
                messages=[{"role": "user", "content": quality_prompt}],
                model_role="meta",
            )

            import re

            score_text = response.content.strip()
            match = re.search(r"(\d\.?\d*)", score_text)
            if match:
                score = float(match.group(1))
                return max(0.0, min(1.0, score))
            return 0.0

        except Exception as e:
            logger.warning(f"Quality assessment failed: {e}")
            return 0.0


# Factory function
def create_engine(config: dict[str, Any]) -> PersonalAssistantEngine:
    """Create and initialize a PA engine."""
    return PersonalAssistantEngine(config)
