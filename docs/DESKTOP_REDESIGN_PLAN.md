# Desktop Redesign & Agent Restructure — Master Plan

> **Status:** design / proposal. Plan-first deliverable; nothing here is implemented yet.
> **Scope:** spans both repos — `personal-assistant` (backend: agents, workers, memory, API, DB)
> and `personal-assistant-desktop` (Tauri/React UI).
> **Last updated:** 2026-07-12
> **Owner:** @diazangga

Single source of truth for the redesign. It diagnoses why the current desktop app is
unusable, defines a new architecture where **every capability is a sub-agent under one
Brainstorming orchestrator**, adds a **background worker** subsystem and a **persistent
memory** layer, corrects the API contract, and specifies the redesigned UI — benchmarked
against comparable AI workflow dashboards (§9).

**Resolved decisions** (from review): **D1** keep the `BrainstormingAgent` class, public
label "Orchestrator". **D2** remove `ask` entirely; all agents become sub-agents under the
orchestrator. **D3** implement Opportunities + Digest comprehensively. **D4** split the UI
sections into the desktop repo's `docs/` after approval. **D5** trace at full granularity,
including LLM sub-calls.

> **Implementation status (2026-07-12):** P0–P5 implemented on branch
> `feat/desktop-redesign` in both repos. Backend: tracing (`src/observability`), memory
> (`src/memory`), workers (`src/workers`), opportunity/digest agents, unified `/chat`,
> and the API/schema changes (Alembic migrations applied). Desktop: single Chat with inline
> trace timeline, Memory panel, dashboard top panel, Observatory design tokens. D4 UI split
> lives in `personal-assistant-desktop/docs/features/redesign.md`.

---

## 1. Executive summary

The desktop app looks scaffolded but is broken end-to-end because of **contract drift**:
the React UI was built against a richer contract than the backend implements. Four
user-visible symptoms, all root-caused in §3:

| # | Symptom | Root cause |
|---|---|---|
| 1 | Design / UX / flow is bad | Two design languages + two redundant chat modes (`ask` = dumb LLM, `brainstorm` = smart agent) |
| 2 | Chat history won't render | Backend returns `content`/`timestamp`; UI reads `text`/`created_at`. Brainstorm turns never persisted |
| 3 | No agent/tool/skill tracking | UI fully built for it; backend has no trace table, no emission, `/trace` 404s |
| 4 | Graph not shown | Concepts weren't persisting (fixed this week) + edges serialized as `source_id`/`target_id` vs contract's `source`/`target` |

The redesign is organized around three ideas:

1. **One orchestrator, many sub-agents.** The Brainstorming agent becomes the single brain.
   Research, Interest, Opportunity, and Digest are sub-agents it invokes as tools. The LLM's
   tool choice *is* the routing decision — and every choice is observable.
2. **Make the engine legible.** Every agent/tool/skill/LLM call emits a streamed + persisted
   **trace**; every background **worker** reports status; the assistant's **memory** is
   inspectable. Nothing runs "dark".
3. **Proactive, not just reactive.** Background workers keep interests fresh, run research
   when interest crosses threshold, and synthesize **opportunities** + a daily **digest** —
   surfaced on a redesigned dashboard whose top row is **Opportunities · Research · Interests**.

---

## 2. System as-is

```
personal-assistant-desktop (Tauri 2 + React 18 + TS + Vite + Tailwind + TanStack Query + React Flow)
  Sidebar | MainCanvas (dashboard/graph/ask/brainstorm) | ContextPanel
  api/client.ts ──HTTP/WS──▶ 127.0.0.1:8787
                                   │
personal-assistant (FastAPI + engine + daemon, one process)
  adapters/api/{commands,queries,streams}.py → EventHub → engine coroutines
  main_engine.py → { InterestAgent, BrainstormingAgent, ResearchAgent }
  store/knowledge.py → UnifiedKnowledgeStore (PostgreSQL) + store/vector.py (Qdrant)
```

**Agent topology today:** `ask` → raw `llm.chat()` (no tools/memory); `brainstorm` →
`BrainstormingAgent` (LangGraph, 9 tools, already reaches research/graph/KB); `research` →
`ResearchAgent` (8-step pipeline, runs dark). The Brainstorming agent is already 90% an
orchestrator — this plan finishes the job.

**Streaming:** `EventHub` buffers per-job `started→progress→message→result`; late
subscribers replay. Solid — but agents emit almost nothing, and there is no `trace` event.

---

## 3. Diagnosis (root-caused, file-referenced)

**#2 history blank** — [knowledge.py:1236](src/store/knowledge.py#L1236) returns rows with
`content`/`timestamp`; UI reads `text`/`created_at`. `engine.brainstorm()` never persists
turns; `/sessions` returns no `title`/`kind`.

**#3 no tracking** — UI has `TraceEntry`, `SessionTrace.tsx`, `useSessionTrace` polling
`GET /sessions/{id}/trace`. Backend implements none → the **404** in your logs. Tools only
`logger.info`.

**#4 graph** — concepts/edges weren't persisting (NULL `id`, missing `evidence` column —
both fixed + migrated this week). Remaining: `relevant_subgraphs`
([knowledge.py:678](src/store/knowledge.py#L678)) emits `source_id`/`target_id`; contract
([WEB_API.md §4.4](WEB_API.md)) + UI need `source`/`target` → edges never render.

**#1 UX** — two palettes (`#0d0d0f` shell vs `neutral-950` foundations); `Ask` and
`Brainstorm` are separate tabs with different UIs, one of them dumb.

**Contract mismatches** (frontend calls → backend reality): `/sessions/{id}/trace`
(missing), `/turns` (wrong fields), `/sessions` (no title/kind), `DELETE /sessions/{id}`
(missing), graph edges (wrong names), `/opportunities` + `/opportunities/synthesize` +
`/opportunities/{id}/{action}` (missing), `/digest` (missing).

---

## 4. Target architecture — orchestrator + sub-agents

### 4.1 The topology

`BrainstormingAgent` (kept per D1, labeled **Orchestrator**) is the only conversational
entrypoint. `ask` is removed (D2). Every other capability is a **sub-agent exposed as a
tool** on the orchestrator's LangGraph `assistant` node — the model's tool selection is the
routing.

```
                         POST /api/chat   (ask/brainstorm gone; one entrypoint)
                                 │
                  ┌──────────────▼───────────────────────────────────────────┐
                  │  ORCHESTRATOR  (BrainstormingAgent)                        │
                  │  intake → memory_recall → safety → assistant ↔ tools       │
                  │        → critique → memory_write → register_interest       │
                  └───┬───────────────┬───────────────┬───────────┬───────────┘
        native tools  │               │ sub-agent tools│           │
   web_search,        │               │                │           │
   search_kb,         ▼               ▼                ▼           ▼
   show_graph,   ResearchAgent   InterestAgent   OpportunityAgent  DigestAgent
   register_*    launch_research  update_interest synthesize_opps  make_digest
                 (8-step deep     (signal→strength (interests+      (daily rollup
                  citation graph)  decay model)     graph→ranked     of opps +
                                                    recommendations) interests)
```

- **ResearchAgent** → tool `launch_research(topic, depth)`; streams its 8 steps as
  `progress` + `trace`. Also runnable directly from the UI's Manual Research launcher and by
  a background worker when interest crosses threshold.
- **InterestAgent** → tool `update_interests(signals)`; also the primary background worker
  (decay + signal classification).
- **OpportunityAgent** (new) → tool `synthesize_opportunities()`; ranks interests × graph ×
  recent research into proactive recommendations. Scheduled worker + on-demand.
- **DigestAgent** (new) → tool `make_digest(date)`; rolls opportunities + interest movement
  + new knowledge into a daily briefing. Scheduled worker + on-demand.
- The existing 9 brainstorming tools stay.

**Why tools, not a separate router:** LangGraph's supervisor/sub-agent pattern is the
production-standard topology (§9); modeling sub-agents as tools keeps one reasoning loop,
one trace, and one place to add memory — instead of a brittle hand-written router.

### 4.2 Persistent memory (new subsystem)

Adopt the now-standard three-scope memory model (episodic / semantic / procedural) plus a
small always-in-context **core** block, mapped onto storage we already run:

| Scope | What | Store (existing/new) | Read | Write |
|---|---|---|---|---|
| **Core** | User profile block always in context (name, goals, standing preferences) | `user_profile` (PG) | injected every turn | `memory_write` extracts durable prefs |
| **Episodic** | Past conversation turns | `conversation_turns` (PG) + Qdrant embeddings | `memory_recall` semantic-searches relevant past turns | every turn persisted (both chat modes) |
| **Semantic** | Facts, concepts, interests, citations | `concepts`/`interests`/`citations` + graph (PG) + Qdrant | `search_knowledge_base`, graph | research + `register_knowledge` + extraction |
| **Procedural** | Learned rules/behaviors ("always cite sources", "prefer Rust examples") | **new** `procedural_memory` table | injected as system-prompt rules | `memory_write` distills repeated feedback |

Two new graph nodes wrap the assistant:
- **`memory_recall`** (before `assistant`): embed the query, pull top-k relevant episodic
  turns + semantic facts + core/procedural blocks, inject as context. This is the automatic
  RAG the dumb `ask` never had.
- **`memory_write`** (after `critique`): LLM extracts durable facts/preferences from the
  turn, **dedupes** against existing memory (Mem0/LangMem-style), writes to semantic +
  procedural + core. Emits `trace` steps so the user *sees what was remembered*.

New endpoints: `GET /api/memory?scope=` (inspect), `DELETE /api/memory/{id}` (forget) — the
dashboard exposes "what the assistant remembers" and lets the user curate it.

### 4.3 Background workers (new subsystem)

Generalize today's single-purpose `daemon` into a **worker pool + scheduler** running
in-process (asyncio) — the right weight for a local single-user Tauri backend; Celery/Redis
is the scale-out path but overkill here (§9).

```
WorkerManager (in-process)
├── scheduler (interval/cron)         emits the same started→progress→trace→result events
├── worker: ingest        (GitHub/arXiv signals → interest signals)      every 30m
├── worker: interest_decay (apply 720h half-life; recompute strengths)   hourly
├── worker: auto_research  (interest strength crosses 0.3 → launch_research) on-trigger
├── worker: opportunities  (synthesize_opportunities)                    every 6h
└── worker: digest         (make_digest for today)                       daily 08:00
```

- Every worker run is a first-class **job** in the EventHub → visible in the dashboard's
  live activity, with the same trace timeline as interactive jobs. No more dark daemon.
- New `worker_runs` table (id, worker, status, started_at, finished_at, detail, job_id) +
  `GET /api/workers` (status + last run) and `POST /api/workers/{name}/run` (trigger now).
- Concurrency: a small bounded semaphore per worker type; interactive jobs always preempt
  in priority (they're user-facing).

### 4.4 Tracing subsystem (fixes #3, D5 = full granularity)

**(a) `agent_traces` table** (Alembic migration):

```sql
CREATE TABLE agent_traces (
  id SERIAL PRIMARY KEY,
  session_id TEXT, job_id TEXT,
  parent_id INTEGER,                    -- nests LLM calls under the tool/agent that made them
  kind TEXT NOT NULL,                   -- 'agent' | 'tool' | 'skill' | 'llm' | 'worker'
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ok',    -- 'ok' | 'error'
  detail TEXT, duration_ms INTEGER,
  tokens_in INTEGER, tokens_out INTEGER,  -- for 'llm' spans
  created_at TEXT NOT NULL
);
CREATE INDEX idx_agent_traces_session ON agent_traces(session_id);
CREATE INDEX idx_agent_traces_job ON agent_traces(job_id);
```

`parent_id` + `kind='llm'` gives a nested span tree (agent → tool → llm) — the granularity
D5 asks for, and what Langfuse/AgentOps render as a trace tree (§9).

**(b) `TraceEmitter`** injected into agent/worker deps; `async with tracer.step(...)` writes
a row, computes `duration_ms`/tokens, and emits a live `trace` event. Instrument: every
orchestrator node, every tool closure (replace the `logger.info` lines), each ResearchAgent
step, each worker, and the LLM runtime wrapper (for `kind='llm'` spans).

**(c) `trace` wire event** + `GET /api/sessions/{id}/trace` (returns the nested tree).

### 4.5 API contract — corrections + additions

| Endpoint | Change |
|---|---|
| `POST /api/chat` | **new** unified entrypoint; `ask`/`brainstorm` removed |
| `GET /sessions/{id}/turns` | serialize `{id, role, text, citations, created_at}` |
| `GET /sessions` | return `{id, title, kind, updated_at}` (title from 1st user turn) |
| `DELETE /sessions/{id}` | implement (cascade turns + knowledge) |
| `GET /graph/subgraph` | edges `source`/`target`; node `category` normalized |
| `GET /sessions/{id}/trace` | **new** nested trace tree |
| `GET /api/memory` · `DELETE /api/memory/{id}` | **new** memory inspect/forget |
| `GET /api/workers` · `POST /api/workers/{name}/run` | **new** worker status/trigger |
| `GET /api/opportunities` · `POST /opportunities/synthesize` · `POST /opportunities/{id}/{save\|dismiss}` | **new** (D3) |
| `GET /api/digest?date=` | **new** (D3) |

---

## 5. Desktop redesign — UX & flow

### 5.1 Design direction — "Observatory"

The subject is a **local-first cognitive engine for one researcher**: an autonomous mind
that reads, researches, and remembers while you're away. The UI's single job is to make
that mind **legible and steerable**. So the design language is not a "chat app" and not a
generic dark dashboard — it's an **observatory instrument panel**: a calm reading surface
embedded in a quiet telemetry console, where the machine's thinking renders as signal.

> **Self-critique (why this isn't the default):** the current app is "emerald-600 on
> `#0d0d0f`" — which is precisely AI-generated dark-theme default #2 (near-black + one
> bright accent). We keep a dark ground because `foundations.md` already commits to a
> "terminal-adjacent" identity, but we spend the freedom on three deliberate, subject-true
> choices instead of a single accent: a **functional color spectrum that *is* the
> observability model**, a **serif reading column for answers**, and a **live trace
> "thought stream"** as the signature. Each is defensible from the brief, not decoration.

**Color — a cool "ink" ground + a functional signal spectrum.** The accent isn't one
color; the trace kinds form a deliberate spectrum, because color here *encodes the agent's
behavior* (which is the whole product). Ground is a slightly-cool blue-black (an
observatory at night), not pure black.

| Token | Hex | Role |
|---|---|---|
| `ink` (canvas) | `#0B0E14` | main canvas — cool blue-black, not `#000` |
| `slate` (surface) | `#12161F` | sidebar, panels, cards |
| `hairline` | `rgba(255,255,255,.06)` | all separators |
| `text-hi / text / text-lo` | `#E6EAF2` / `#9AA4B4` / `#5A6473` | reading / body / metadata |
| **signal.agent** | `#B79CFF` violet | orchestrator / sub-agent spans |
| **signal.tool** | `#5CC8FF` cyan | tool calls |
| **signal.skill** | `#FFC55C` amber | skills |
| **signal.llm** | `#8A94A6` slate | LLM sub-calls |
| **signal.worker** | `#4ADE9E` mint | background worker runs |
| `action` | `#2FD98A` | primary action — reserved, one job |
| `alert` | `#FF6B6B` | failures / offline |

The five `signal.*` hues are the brand: the trace timeline, the graph node categories, and
the worker badges all draw from this one spectrum, so the app reads as a single instrument.

**Type — three roles encoding "instrument vs. reading room".** The tension is the point:
the console chrome is engineered and dense; the *answer the machine gives you* reads like a
research briefing.

| Role | Face | Use |
|---|---|---|
| Display / UI | **Geist** (or Inter Tight) — precise technical grotesk | nav, labels, headings; used with restraint |
| Data / trace | **JetBrains Mono** | job ids, spans, latencies, stats, the trace timeline |
| **Reading** | **Newsreader** (serif) | the assistant's prose answers **and** the daily digest |

Rendering answers in a serif reading column is the deliberate departure — most AI chat UIs
set answers in the same sans as the chrome; here the machine's *readout* (mono/grotesk) and
its *thinking delivered to you* (serif) are visually distinct surfaces.

**Layout — instrument panel wrapping a reading column.** The three-pane shell is dense
telemetry (mono/grotesk). The Chat answer breaks out as a centered **serif reading column**
(max ~68ch) — a calm surface inside the busy console — with the trace timeline running
alongside it as a signal trace.

**Signature — the trace "thought stream".** Each turn, the orchestrator's nested spans
light up **in their signal color as they fire** (agent → tool → llm), with latency ticks,
then collapse to a single sparkline-like summary line when the turn settles. Paired with the
existing **interest-decay idiom** (interests literally dim in luminance as strength decays
toward the 0.3 trigger), these are the two memorable, subject-true elements. Everything else
stays quiet — spend the boldness here only.

Retire the legacy `neutral-950` palette and the old `#0d0d0f`/emerald tokens; reconcile
`foundations.md` to this system. Quality floor (not announced): responsive to a narrow
window, visible keyboard focus, `prefers-reduced-motion` respected (the thought stream
fades in rather than shimmering).

### 5.2 Information architecture — three surfaces

Collapse four tabs → **Chat · Graph · Dashboard**. Sidebar = sessions + nav. Context panel =
live trace + memory + stats.

```
┌ Sidebar ─────────┬ Main Canvas ──────────────────────────────┬ Context Panel ────┐
│ + New Chat       │  [ Chat ]  [ Graph ]  [ Dashboard ]        │ ▸ Live Trace      │
│ Manual Research  │                                            │   (current job's  │
│ Knowledge Graph  │  CHAT  history · streaming answer ·        │    nested steps)  │
│ ───────────────  │        inline agent/tool/skill timeline ·  │ ▸ Memory          │
│ Sessions         │        citations                           │   (what I recall) │
│  💬 …            │  GRAPH  React-Flow explorer + inspector     │ ▸ Stats           │
│  💬 …            │  DASHBOARD  (see 5.4)                       │ ▸ Workers         │
└──────────────────┴────────────────────────────────────────────┴───────────────────┘
```

### 5.3 The Conversation view (fixes #1, #2, #3 together)

One `ChatThread` (drop the separate `IdeationBoard` mode). Top→bottom per exchange:

1. **User message.**
2. **Inline activity timeline** — the orchestrator's live trace as a compact nested stepper
   between question and answer:
   `🧠 orchestrator → 🧠 memory_recall ✓ → 🔧 search_kb ✓ 120ms → 🔧 web_search ✓ 812ms → 🛠 launch_research (▸ 8 steps) → 🧠 memory_write “remembered: prefers Rust” ✓`.
   Fed live by `useJobStream().trace`; rehydrated from `/sessions/{id}/trace` on reload.
   Collapsible; defaults expanded while running, collapses to a one-line summary when done.
3. **Streaming answer** with **citation chips**.

This single view makes the assistant's reasoning, tool use, sub-agent delegation, and what
it chose to remember all legible — the core of the "tracking" ask.

### 5.4 Dashboard — top panel Opportunities · Research · Interests

```
┌ DASHBOARD ────────────────────────────────────────────────────────────────┐
│ ┌ Opportunities ─────┐ ┌ Research ──────────┐ ┌ Interests ───────────────┐ │
│ │ ranked proactive   │ │ recent/active runs │ │ decay matrix (strength = │ │
│ │ recs · save/dismiss│ │ + Launch button    │ │ weight); “about to fire” │ │
│ │ (OpportunityAgent) │ │ (ResearchAgent)    │ │ band near 0.3 highlighted│ │
│ └────────────────────┘ └────────────────────┘ └──────────────────────────┘ │
│ ┌ Live Activity (EventBus + workers) ─────────┐ ┌ Daily Digest ───────────┐ │
│ │ interactive jobs + worker runs, same stream │ │ DigestAgent briefing     │ │
│ └─────────────────────────────────────────────┘ └──────────────────────────┘ │
│ ┌ Memory ─────────────────────────────────────────────────────────────────┐ │
│ │ what the assistant remembers (core/semantic/procedural) · curate/forget  │ │
│ └──────────────────────────────────────────────────────────────────────────┘ │
└────────────────────────────────────────────────────────────────────────────┘
```

The three hero panels are the user's requested top row; below sits unified live activity
(interactive + worker jobs), the digest, and the memory inspector.

### 5.5 End-to-end UX flow (the good loop)

```
1. User asks in Chat.
2. memory_recall injects core profile + relevant past turns + semantic facts (visible in trace).
3. Orchestrator routes: search_kb → (gap?) web_search / launch_research sub-agent (visible, streamed).
4. Answer streams with citations. memory_write shows “remembered: …”.
5. InterestAgent worker nudges interest strengths from the exchange.
6. When an interest crosses 0.3, auto_research worker runs launch_research in the background
   (appears in Live Activity with full trace) → new papers/concepts land in the graph.
7. opportunities worker ranks the fresh graph → new cards appear in the Dashboard top panel.
8. digest worker rolls it into the morning briefing.
9. User reviews Opportunities, saves some, opens the Graph to explore, starts a new Chat — loop.
```

First-run and empty states guide each surface ("Ask anything to begin", "Run research to
populate the graph", "Opportunities appear as your interests grow").

---

## 6. Data model summary (new/changed tables)

| Table | Status | Purpose |
|---|---|---|
| `agent_traces` | new | nested agent/tool/skill/llm/worker spans (§4.4) |
| `procedural_memory` | new | learned rules/preferences (§4.2) |
| `worker_runs` | new | background worker run history (§4.3) |
| `opportunities` | exists | reused by OpportunityAgent (add `status`) |
| `conversation_turns` | exists | now written by both chat paths; serialized to `text` |
| `conversation_sessions` | exists | `metadata.kind`/derived `title` surfaced |
| `concept_relationships` | fixed this week | `evidence` column added + migrated |

All new tables ship as Alembic migrations (now wired via `make migration`).

---

## 7. Phased roadmap

Each phase below is a **self-contained, shippable increment** with a testable deliverable
and a verification command. At execution time each phase gets its own bite-sized TDD plan
(`docs/superpowers/plans/YYYY-MM-DD-<phase>.md`, one task per file/endpoint, failing-test-
first) generated via the `superpowers:writing-plans` skill — this section is the spec those
sub-plans decompose, not the step list itself.

### 7.0 Global constraints (apply to every task)

- **DB:** PostgreSQL only (`DB_TYPE=postgresql`); every schema change is an Alembic
  migration applied with `make migration` — never edit `init_postgres_schema.py` by hand.
  SQLite parity kept in `knowledge.py` DDL for tests but Postgres is the runtime.
- **API envelope:** all streamed events keep the `{event_type, job_id, payload}` shape
  ([events.py](src/adapters/api/events.py)); new event types extend, never break it.
- **Wire naming:** API responses are camel/snake exactly as the desktop `types.ts` expects;
  a serialization change in the store must land with its `types.ts` counterpart in the same
  phase (no cross-repo drift — that is the root cause we are removing).
- **Auth/bind:** loopback only; optional `LOCAL_API_TOKEN` bearer preserved.
- **Tracing:** any new agent/tool/worker/LLM call path emits a trace span (§4.4) — "no dark
  code" is a merge gate from P1 onward.
- **Tests:** `poetry run pytest` (backend), `pnpm tsc -b` + `pnpm build` (desktop) green
  before a phase is done. Frequent commits, one deliverable each.

### P0 — Unbreak (contract fixes, ~½ day)

*Make the existing UI work; no new features.*
- **Files:** `src/adapters/api/queries.py` (serialize `/turns`→`{id,role,text,citations,
  created_at}`; `/sessions`→`{id,title,kind,updated_at}`; add `DELETE /sessions/{id}`);
  `src/store/knowledge.py` (`relevant_subgraphs` edges → `source`/`target`, or map in the
  query handler); desktop `KnowledgeGraph.tsx` (default node color for unknown category).
- **Deliverable:** chat history renders; graph shows nodes **and** edges; sidebar shows real
  titles; deleting a session works.
- **Verify:** `curl …/api/sessions/<id>/turns` returns `text`; `…/graph/subgraph` returns
  edges with `source`/`target`; open the app → history + graph visible.

### P1 — Tracing subsystem (fixes #3, ~1–2 days)

- **Files:** `migrations/versions/*_agent_traces.py`; new `src/observability/tracer.py`
  (`TraceEmitter`, `tracer.step(...)`); `src/adapters/api/events.py` (`trace()`);
  `src/adapters/api/queries.py` (`GET /sessions/{id}/trace`, nested tree);
  `src/adapters/api/hub.py` (let agents emit mid-job); instrument
  `src/agents/brainstorming/**` + `src/agents/research/agent.py` + the LLM runtime wrapper;
  desktop `types.ts` (`'trace'`, `TraceStep`), `useJobStream.ts` (collect nested trace),
  `ChatThread.tsx` + `ContextPanel.tsx` (timeline + Live Trace).
- **Deliverable:** every tool/skill/sub-agent/LLM call shows live in Chat and persists to
  `/trace` on reload, as a nested span tree with latency + tokens.
- **Verify:** run a chat → inline timeline lights up per span; reload → `/sessions/{id}/trace`
  replays the same tree; `pytest tests/…/test_tracer.py`.

### P2 — Orchestrator + sub-agents (D1/D2, ~2–3 days)

- **Files:** `src/agents/brainstorming/agent.py` + `tools.py` (add `launch_research`,
  `update_interests` sub-agent tools; persist user+assistant turns tagged `kind`);
  `src/agents/research/agent.py` (accept job context, stream 8 steps as progress+trace);
  `src/adapters/api/commands.py` (`POST /chat`; **remove** `ask`/`brainstorm`);
  `src/main_engine.py` (register orchestrator as `chat`, delete raw-LLM `ask` body); desktop
  `client.ts` (`chat()`), `MainCanvas.tsx`/`App.tsx` (merge Ask+Brainstorm → single Chat,
  drop `IdeationBoard` mode).
- **Deliverable:** one conversational entrypoint; the orchestrator visibly delegates to
  Research/Interest sub-agents; `ask` is gone.
- **Verify:** `POST /api/chat` streams a delegated `launch_research` span; `POST /api/ask`
  → 404; `pytest tests/agents/test_orchestrator.py`.

### P3 — Persistent memory (~2 days)

- **Files:** `migrations/versions/*_procedural_memory.py`; new `src/memory/` (recall,
  write, dedup over PG + Qdrant); `src/agents/brainstorming/graph.py` (+`memory_recall`
  before `assistant`, +`memory_write` after `critique`); `src/adapters/api/queries.py`
  (`GET /api/memory`, `DELETE /api/memory/{id}`); desktop `useMemory.ts` + Memory panels.
- **Deliverable:** the assistant recalls relevant past turns/facts automatically and shows
  what it chose to remember; user can inspect and forget.
- **Verify:** ask a fact, then in a new session ask about it → recalled (visible in trace);
  `GET /api/memory` lists it; `DELETE` removes it; `pytest tests/memory/`.

### P4 — Workers + Opportunities + Digest (D3, ~2–3 days)

- **Files:** new `src/workers/manager.py` + `scheduler.py` (generalize `src/daemon/`);
  `migrations/versions/*_worker_runs.py`; new `src/agents/opportunity/` +
  `src/agents/digest/`; `src/adapters/api/{queries,commands}.py` (`/api/workers`,
  `/api/workers/{name}/run`, `/api/opportunities*`, `/api/digest`); desktop
  `useWorkers.ts`/`useDigest.ts`/`useOpportunities.ts` + `components/dashboard/*`
  (Opportunities · Research · Interests top panel, Digest, worker activity).
- **Deliverable:** background workers run on schedule and appear as tracked jobs; proactive
  opportunities + a daily digest populate the redesigned dashboard.
- **Verify:** `POST /api/workers/opportunities/run` → new opportunity cards; `/api/digest`
  returns today's briefing; worker run shows in Live Activity with a trace; `pytest
  tests/workers/`.

### P5 — Design system & polish (~1 day)

- **Files:** desktop `tailwind.config.js` + `index.css` (the §5.1 "Observatory" tokens),
  refactor stragglers off legacy palettes, three-tab IA, empty/error states, graph
  inspector; `docs/design-system/foundations.md` reconciled; split §5 UI sections into the
  desktop repo `docs/` (D4).
- **Deliverable:** one cohesive visual system; serif reading column; signal-spectrum trace.
- **Verify:** `pnpm build`; visual pass against §5.1; keyboard focus + reduced-motion hold.

**Ordering rationale:** P0 makes it usable *today*; P1 delivers the headline tracking on the
now-working chat; P2–P4 build orchestrator/memory/worker depth; P5 unifies the look last so
it isn't reworked mid-flight.

---

## 8. Appendix — file-by-file changes

**Backend** — `migrations/versions/*` (agent_traces, procedural_memory, worker_runs,
opportunities.status); `src/agents/brainstorming/**` (memory nodes, sub-agent tools, trace,
persist turns); `src/agents/research/agent.py` (job context + progress/trace); new
`src/agents/opportunity/` + `src/agents/digest/`; `src/agents/interest.py` (worker mode);
new `src/workers/` (manager + scheduler, generalizing `src/daemon/`); new
`src/memory/` (recall/write/dedup over PG+Qdrant); `src/adapters/api/{commands,queries,
events,streams,hub}.py` (chat, trace, memory, workers, opportunities, digest, fixes);
`src/main_engine.py` (register orchestrator as `chat`, drop raw `ask`); `docs/WEB_API.md`.

**Desktop** — `src/api/{types,client}.ts` (`chat()`, `trace` event, memory/workers/
opportunities/digest, Turn/Session fixes); `src/hooks/useJobStream.ts` (collect nested
trace); new hooks `useMemory`/`useWorkers`/`useDigest`; `src/components/sessions/ChatThread.tsx`
(single chat + inline timeline); `src/components/layout/{App,MainCanvas,ContextPanel}.tsx`
(three tabs, Live Trace + Memory + Workers panels); new `components/dashboard/*`
(Opportunities/Research/Interests top panel, Digest, Memory); `KnowledgeGraph.tsx` (colors +
inspector); palette refactor; `docs/design-system/foundations.md`.

---

## 9. Competitive research — how comparable tools solve this

Benchmarking the design against 2026's AI-workflow/agent tooling. Takeaway: our niche is a
**local-first, single-user, proactive research assistant** — so we borrow the *orchestration
topology* from LangGraph, the *trace UX* from Langfuse/AgentOps, the *memory model* from
Mem0/Letta, and the *proactive feed/memory UX* from Perplexity, while staying in-process
(no Celery/Redis/K8s) because we're one desktop user, not a fleet.

### 9.1 Orchestration — sub-agents under a supervisor

| Framework | Model | What we borrow |
|---|---|---|
| **LangGraph** | Directed graph + supervisor/sub-agent; largest 2026 production footprint; built-in checkpointing/time-travel | Our topology: one graph, sub-agents as tools, checkpointed state. We already use LangGraph — lean in. |
| **CrewAI** | Role-based "crews", low-code, fast to prototype; weaker production observability | The *mental model* of named roles (Research/Interest/Opportunity/Digest) as distinct agents |
| **AutoGen / AG2** | Conversational GroupChat, event-driven async core | Async-first execution; not the free-form group chat (too nondeterministic for our loop) |

Decision: **supervisor-with-sub-agents-as-tools on LangGraph** — the battle-tested pattern,
and it keeps a single trace + single memory injection point. (Sources below.)

### 9.2 Observability — the trace tree

Langfuse (open-source, self-hostable), LangSmith (LangGraph-native, ~zero overhead),
AgentOps (multi-framework debugging), Laminar all render **nested span trees** (agent →
tool → LLM) with status, latency, and token counts. Our `agent_traces.parent_id` + `kind`
mirrors this so the Chat's inline timeline and the Context panel read like a local Langfuse
trace — no external SaaS, data stays on-device.

### 9.3 Memory — three scopes + core block

| System | Approach | What we borrow |
|---|---|---|
| **Mem0** | LLM extracts entities/relations → graph memory; framework-agnostic; auto-dedup | `memory_write` extraction + dedup into our concept graph |
| **Letta / MemGPT** | 3-tier virtual memory: core (RAM/in-context), recall, archival; agent runs inside the framework | Core profile block always in context; tiered recall |
| **LangMem** | Semantic store for LangGraph; JSON facts namespaced to user/session/agent; auto-dedup | Namespaced semantic facts; LangGraph-native fit |
| **Zep** | Temporal knowledge graph memory | Time-aware interest decay (we already have a 720h half-life) |

Standard scopes (episodic/semantic/procedural) are now industry consensus — we adopt them
explicitly and map to PG + Qdrant we already run.

### 9.4 Workflow dashboards — accessibility & feed

Dify (accessible workflow UI for non-technical users), Flowise (visual LangChain builder),
n8n (automation where the LLM is one step). We are **not** a visual node-graph builder — our
users don't wire flows; the orchestrator decides. We borrow Dify's *legibility* (show what
ran) and Perplexity's *proactive UX*: **Memory** (remembers threads/preferences) and
**Spaces** (persistent per-topic knowledge that grows) directly inspire our Memory panel and
interest-scoped knowledge graph; Elicit's structured literature review maps to our
ResearchAgent citation pipeline.

### 9.5 Workers — in-process vs Celery

Celery (worker pools, Beat cron, retries, horizontal scale) is the standard for
multi-tenant agent backends. For a **single-user local desktop backend**, an in-process
asyncio `WorkerManager` + interval/cron scheduler gives us background execution, scheduling,
and preemption **without** a broker/Redis dependency or a second process to supervise from
Tauri. Celery/Redis remains the documented scale-out path if this ever becomes multi-user.

**Sources:**
- [Best Multi-Agent Frameworks 2026 (LangGraph/CrewAI/AutoGen)](https://gurusup.com/blog/best-multi-agent-frameworks-2026) · [DataCamp comparison](https://www.datacamp.com/tutorial/crewai-vs-langgraph-vs-autogen) · [Multi-agent orchestration 2026](https://presenc.ai/research/multi-agent-orchestration-frameworks-2026)
- [15 AI Agent Observability Tools 2026](https://aimultiple.com/agentic-monitoring) · [LangSmith Observability](https://www.langchain.com/langsmith/observability) · [Langfuse agent observability](https://langfuse.com/blog/2024-07-ai-agent-observability-with-langfuse) · [Laminar top-6 2026](https://laminar.sh/article/2026-04-23-top-6-agent-observability-platforms)
- [Mem0 vs Letta](https://vectorize.io/articles/mem0-vs-letta) · [AI Agent Memory Systems Guide 2026 (Letta/LangMem/Mem0/Zep)](https://jobsbyculture.com/blog/ai-agent-memory-systems-guide-2026) · [AI Agent Memory Architectures](https://zylos.ai/research/2026-04-05-ai-agent-memory-architectures-persistent-knowledge/) · [Top 10 AI Memory Products 2026](https://medium.com/@bumurzaqov2/top-10-ai-memory-products-2026-09d7900b5ab1)
- [Flowise vs Dify vs n8n](https://www.jahanzaib.ai/blog/flowise-vs-dify-vs-n8n-ai-agents) · [Low-code AI agent platforms 2026](https://rapidclaw.dev/blog/low-code-ai-agent-platforms-compared-2026)
- [Celery for agentic AI queues](https://ranjankumar.in/why-asynchronous-processing-queues-are-the-backbone-of-agentic-ai) · [Orchestrating Celery background jobs](https://www.toptal.com/python/orchestrating-celery-python-background-jobs)
- [Perplexity personalization & memory UX](https://aiuxplayground.com/gallery/perplexity-personalization/) · [Perplexity Labs](https://www.datacamp.com/tutorial/perplexity-labs) · [Best AI research tools 2026 (Elicit et al.)](https://www.iatrox.com/blog/best-ai-tools-medical-research-2026-elicit-consensus-semantic-scholar-perplexity)

---

## 10. Traceability & self-review

Every symptom and every requested capability maps to a phase and a concrete verification —
so nothing in the brief is unaddressed and nothing in the plan is speculative.

| Requirement (from the brief) | Phase | Closes when |
|---|---|---|
| #1 Bad design / UX / flow | P2 + P5 | single Chat replaces Ask/Brainstorm; §5.1 "Observatory" system applied; `pnpm build` + visual pass |
| #2 Chat history won't render | **P0** | `/turns` returns `text`; history visible in Chat |
| #3 No agent/tool/skill tracking | **P1** | live inline timeline + persisted `/sessions/{id}/trace` nested tree |
| #4 Graph not shown | **P0** | `/graph/subgraph` edges `source/target`; nodes+edges render |
| D2 All agents as sub-agents under orchestrator | P2 | `POST /chat` delegates to Research/Interest tools; `ask` 404s |
| Workers (background) | P4 | scheduled worker runs appear as tracked jobs; `/api/workers` |
| Persistent memory | P3 | cross-session recall visible in trace; `/api/memory` inspect/forget |
| D3 Opportunities + Digest | P4 | `/api/opportunities*` + `/api/digest`; dashboard top panel populated |
| Dashboard top panel Opportunities · Research · Interests | P4 | `components/dashboard/*` hero row live |
| D5 Full-granularity trace incl. LLM | P1 | `agent_traces.kind='llm'` spans nested under their caller |
| D4 Split UI docs to desktop repo | P5 | §5 moved to `personal-assistant-desktop/docs/` |

**Open follow-ups (not blockers):** (a) trace retention/eviction policy for `agent_traces`
(mirror the hub's 256-job cap?); (b) memory dedup conflict resolution when a new fact
contradicts an old one (Mem0 resolves by recency — confirm we want that); (c) whether
`auto_research` should require user confirmation before spending tokens, or run freely.

---

> **Next step:** on approval I start **P0** (contract fixes — chat history + graph work
> immediately). At execution I'll generate the per-phase TDD plan under
> `docs/superpowers/plans/` and implement task-by-task.
