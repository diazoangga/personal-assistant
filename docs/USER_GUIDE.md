# Personal Assistant — User Guide

A local‑first AI personal assistant: it senses your activity, models your
interests, researches topics for you, and answers questions with a persistent
knowledge base. This guide covers everything needed to install, run, use, and
troubleshoot the system end‑to‑end.

The project is two repositories:

| Repo | Role | Stack |
|------|------|-------|
| `personal-assistant` | **Backend (BE)** — engine, agents, daemon, local web API | Python 3.10, FastAPI, asyncpg, Qdrant |
| `personal-assistant-desktop` | **Frontend (FE)** — desktop dashboard | Tauri + React + Vite + TypeScript |

The desktop app talks to the backend over a loopback HTTP/WebSocket API on
`127.0.0.1:8787`.

---

## 1. Architecture at a glance

```
┌───────────────────────────┐         HTTP + WS (127.0.0.1:8787)        ┌──────────────────────────┐
│   Desktop app (Tauri/React)│  ◀──────────────────────────────────────▶ │  Local Web API (FastAPI) │
│   dashboards, chat, graph  │   POST /ask,/brainstorm,/research → job    │  src/adapters/api        │
└───────────────────────────┘   stream job via /ws/events/{job_id}       └────────────┬─────────────┘
                                                                                        │
                                          ┌─────────────────────────────────────────────┼───────────────┐
                                          │                                             │               │
                                   ┌──────▼──────┐   ┌────────────────┐        ┌─────────▼───────┐  ┌────▼─────┐
                                   │   Engine     │   │  Daemon (loop) │        │ Knowledge store │  │  Qdrant  │
                                   │  + 4 agents  │   │ ingest signals │        │  PostgreSQL     │  │ vectors  │
                                   └──────────────┘   └────────────────┘        └─────────────────┘  └──────────┘
```

The API process runs the **engine**, the **background daemon**, and the
**web server** together in one process, sharing one knowledge store.

**Agents** (registered in `src/main_engine.py`):
- **Interest Agent** — turns your questions/activity into weighted interests.
- **Research Agent** — deep research building a citation + concept graph.
- **Brainstorming Agent** — ideation over your KB + web search.
- (Opportunity synthesis is currently handled directly by the API, see §5.6.)

---

## 2. Prerequisites

- **Python 3.10+** and a virtualenv (`.venv` is used throughout).
- **PostgreSQL 14+** running locally (the default backend).
- **Qdrant** for vectors (via Docker: `docker compose up -d qdrant`).
- **An LLM endpoint**. Either an OpenRouter API key, or a local
  OpenAI‑compatible server (e.g. a `litellm` proxy in front of Ollama). The
  backend speaks the OpenAI chat/embeddings protocol via `OPENROUTER_BASE_URL`.
- **Node.js 18+ and pnpm** for the desktop app.

---

## 3. Backend setup

### 3.1 Install

```bash
cd personal-assistant
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 3.2 Configure `.env`

Copy the example and edit. The keys that matter most:

```ini
# ── Database (PostgreSQL is the default) ──
DB_TYPE=postgresql
DB_POSTGRESQL_HOST=localhost
DB_POSTGRESQL_PORT=5432
DB_POSTGRESQL_USER=pa_user
DB_POSTGRESQL_PASSWORD=<your-password>
DB_POSTGRESQL_DATABASE=personal_assistant
DB_POSTGRESQL_SSL=disable

# ── LLM (OpenAI-compatible) ──
OPENROUTER_API_KEY=<key-or-local-proxy-key>
OPENROUTER_BASE_URL=http://localhost:4000/v1   # e.g. a local litellm proxy
OPENROUTER_META_MODEL=<model-id>
OPENROUTER_REASONING_MODEL=<model-id>
OPENROUTER_EMBEDDING_MODEL=<embedding-model-id>
REQUEST_TIMEOUT=180                            # seconds; raise for slow local models

# ── Vectors ──
QDRANT_HOST=localhost
QDRANT_PORT=6333

# ── Web API (loopback) ──
LOCAL_API_HOST=127.0.0.1
LOCAL_API_PORT=8787
# LOCAL_API_TOKEN=            # set to require a bearer token
```

> **`REQUEST_TIMEOUT`** is the per‑request LLM timeout. Local 30B+ models often
> take longer than 60s for synthesis; the default is 180. If research/brainstorm
> jobs fail with `ReadTimeout`, raise this.

### 3.3 Create the database schema (one‑time)

The backend does **not** auto‑create tables on the PostgreSQL backend — you run
the init script once against your database:

```bash
.venv/bin/python scripts/init_postgres_schema.py \
  --host localhost --port 5432 \
  --user pa_user --password <your-password> \
  --database personal_assistant
```

This is idempotent (`CREATE TABLE IF NOT EXISTS` + additive `ALTER`s). Re‑run it
after pulling changes that add tables or columns.

### 3.4 Start Qdrant

```bash
docker compose up -d qdrant
```

### 3.5 Run the backend

```bash
.venv/bin/python -m src.adapters.api
```

You should see `API ready at http://127.0.0.1:8787 (docs at /docs)`. Interactive
API docs live at <http://127.0.0.1:8787/docs>.

**Stopping the server:** press `Ctrl‑C` (or `kill <pid>`). The server shuts down
gracefully and releases port 8787 within ~10 seconds even if the desktop app is
holding a live WebSocket/SSE stream open.

---

## 4. Frontend (desktop) setup

```bash
cd personal-assistant-desktop
cp .env.example .env         # VITE_API_URL defaults to http://127.0.0.1:8787
pnpm install
pnpm tauri dev               # or `pnpm dev` for the browser-only Vite view
```

The app connects to the backend automatically. If the backend is down you'll see
an offline screen; it reconnects when the backend returns.

---

## 5. Feature walkthrough

Everything below assumes the backend is running and the desktop app is open.

### 5.1 Ask (chat)
Open a chat, type a question, hit **Send**. The request becomes a streamed job:
you see a live “thinking” bubble, then the answer. The exchange is persisted as a
**session** with turns, so it survives restarts and appears in the **Sessions**
list on the left. High‑quality answers are auto‑saved to the knowledge base
(see §5.4).

### 5.2 Brainstorm
Switch a session to brainstorm mode and describe a problem. Each streamed idea
renders as its own card. Brainstorming uses your knowledge base plus web search.

### 5.3 Research
Use the **Research Launcher** (or the daemon triggers it automatically when an
interest crosses the strength threshold). Pick a depth — *shallow / normal /
deep*. The Research Agent pulls papers, extracts concepts, and builds the
citation + concept graph. Results show up in **Research runs** and the
**Knowledge graph**.

### 5.4 Knowledge & digests
The **High‑Quality Digests** panel shows Q&A pairs the engine judged worth
keeping (quality ≥ 0.65). Full‑text search is available via the search box.

### 5.5 Interests
The **Interest Decay Matrix** shows what the system thinks you care about,
bucketed by strength. Strength decays over time and grows as you ask about or
research a topic. The ≥ 0.30 band is the research‑trigger threshold.

### 5.6 Opportunities & digest
The **Opportunities** panel lists proactive recommendations. Press **synthesize**
to generate fresh ones from your strongest interests and recent research; then
**save** or **dismiss** each. The daily **digest** summarizes new opportunities
and your top interests.

### 5.7 Knowledge graph
An interactive concept graph. Filter by topic or leave blank for the overall
top‑concepts view. Node color encodes entity category; click a node to inspect
it.

### 5.8 Activity & daemon
The **Activity** stream shows what the background daemon ingested (GitHub, etc.).
The **Daemon** badge shows whether the background loop is running and when it
last ingested.

---

## 6. Web API reference

Base URL `http://127.0.0.1:8787`. All routes are under `/api`. If
`LOCAL_API_TOKEN` is set, send `Authorization: Bearer <token>`.

### Commands (return a `job_id`, then stream)
| Method & path | Purpose |
|---|---|
| `POST /api/ask` | Ask a question (`{query, session_id?}`) |
| `POST /api/brainstorm` | Brainstorm (`{text, session_id?}`) |
| `POST /api/research` | Research a topic (`{topic, depth}`) |
| `POST /api/feedback` | Record feedback (`{ref, verdict, note?}`) |
| `POST /api/opportunities/synthesize` | Generate opportunities from interests |

Stream a job with `GET /api/ws/events/{job_id}` (WebSocket, preferred) or
`GET /api/events/{job_id}` (SSE fallback). Events share one envelope:
`{event_type, job_id, payload}` where `event_type ∈ started|progress|message|result|error`.

### Mutations
| Method & path | Purpose |
|---|---|
| `DELETE /api/sessions/{id}` | Delete a session, its turns, and sourced knowledge |
| `POST /api/opportunities/{id}/save` | Mark opportunity saved |
| `POST /api/opportunities/{id}/dismiss` | Mark opportunity dismissed |

### Reads (synchronous JSON)
| Method & path | Returns |
|---|---|
| `GET /api/health` | `{status, version}` |
| `GET /api/daemon/status` | `{running, pid, last_ingest}` |
| `GET /api/stats` | entity counts + `total_questions` |
| `GET /api/interests?min_strength=` | interests |
| `GET /api/interests/{label}/timeline` | interest evidence over time |
| `GET /api/knowledge?min_quality=&limit=` | curated Q&A |
| `GET /api/knowledge/search?q=` | full‑text search of knowledge |
| `GET /api/graph/subgraph?topic=&depth=` | `{nodes, edges}` |
| `GET /api/citations/{id}` | citation + linked concepts |
| `GET /api/research/runs?topic=&limit=` | research run history |
| `GET /api/sessions?limit=` | sessions (with derived title/kind) |
| `GET /api/sessions/{id}/turns` | conversation turns |
| `GET /api/sessions/{id}/trace` | per‑session agent/tool trace (currently empty) |
| `GET /api/opportunities?status=` | opportunities |
| `GET /api/digest?date=` | daily digest |
| `GET /api/activity?limit=` | daemon activity feed |

> **Contract note:** the API deliberately maps DB columns to the names the
> desktop client expects (e.g. a turn's `content` column is returned as `text`,
> `quality_score` as `quality`, concept edge `source_id`/`target_id` as
> `source`/`target`). This mapping lives in `src/adapters/api/queries.py`; keep
> it in sync with `personal-assistant-desktop/src/api/types.ts`.

---

## 7. Configuration reference (`.env`)

| Group | Keys |
|---|---|
| **Database** | `DB_TYPE`, `DB_POSTGRESQL_HOST/PORT/USER/PASSWORD/DATABASE/SSL`, `DB_POSTGRESQL_POOL_SIZE`, `DB_POSTGRESQL_MAX_OVERFLOW`, `DB_DUAL_WRITE` |
| **LLM** | `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL`, `OPENROUTER_META_MODEL`, `OPENROUTER_REASONING_MODEL`, `OPENROUTER_EMBEDDING_MODEL`, `REQUEST_TIMEOUT`, `OPENROUTER_RATE_LIMIT_PER_MINUTE/DAY`, `OPENROUTER_MAX_RETRIES`, `OPENROUTER_RETRY_BASE_DELAY` |
| **Vectors** | `QDRANT_HOST`, `QDRANT_PORT`, `QDRANT_COLLECTION` |
| **Web API** | `LOCAL_API_HOST`, `LOCAL_API_PORT`, `LOCAL_API_TOKEN`, `LOCAL_API_USER` |
| **Daemon** | `DAEMON_CHECK_INTERVAL_SECONDS`, `DAEMON_INGEST_INTERVAL_MINUTES`, `DAEMON_LOG_LEVEL/FILE`, `DAEMON_PID_FILE`, `DAEMON_STATE_FILE` |
| **Connectors** | `GITHUB_ENABLED`, `GITHUB_TOKEN`, `GITHUB_POLL_INTERVAL_MINUTES`, `ARXIV_*`, `CONNECTOR_SLACK_*`, `CONNECTOR_BROWSER_*` |
| **Agents/knowledge** | `INTEREST_BATCH_SIZE`, `INTEREST_MIN_CONFIDENCE`, `KNOWLEDGE_QUALITY_THRESHOLD`, `BRAINSTORMING_MODEL/TEMPERATURE/MAX_ITERATIONS`, `SEED_TOPICS` |

Frontend `.env`: `VITE_API_URL` (default `http://127.0.0.1:8787`) and optional
`VITE_API_TOKEN` (must match backend `LOCAL_API_TOKEN`).

---

## 8. Troubleshooting

**Port 8787 stays bound / server won't restart.**
Fixed: the embedded daemon no longer steals uvicorn's signal handlers, and the
server force‑closes lingering streams after 10s. If a *previous* build's process
is still holding the port: `lsof -ti:8787 | xargs -r kill`, then start again.

**`relation "…" does not exist` (500 on stats/activity/etc.).**
The PostgreSQL schema wasn't initialized. Run the init script in §3.3.

**`password authentication failed for user "pa_user"`.**
The password in `.env` doesn't match your PostgreSQL role. Fix `.env`, or reset
the role: `ALTER USER pa_user WITH PASSWORD '<pw>';` (as a DB superuser).

**Chat answer appears then disappears / dashboards show blank rows.**
Both the FE session‑adoption bug and the BE field‑name mapping are fixed. If you
still see it, confirm the backend was restarted after updating, and that
`queries.py` field names match `types.ts` (§6 contract note).

**`APIError: Request failed:` / `httpx.ReadTimeout` on research/brainstorm.**
The LLM call exceeded `REQUEST_TIMEOUT`. Raise it (e.g. `REQUEST_TIMEOUT=300`)
for slow local models, and confirm your `OPENROUTER_BASE_URL` server is up.

**`column reference "…" is ambiguous` on ask.**
Fixed in the `user_stats` upsert. Ensure you're on current `main`.

**Empty knowledge graph.**
Expected until you run research — the graph is built from research runs. Leave
the topic filter blank to see the overall top‑concepts view.

---

## 9. Operational notes

- The API process starts **two** engine instances today (one for the API, one
  inside the embedded daemon). They share the same database. This is functional
  but redundant; consolidating them is a known cleanup.
- Sessions created from **brainstorm** are not persisted server‑side; their
  results live in the stream while the view is open.
- `/sessions/{id}/trace` returns an empty list until a trace table is added; the
  endpoint exists so the desktop app's polling succeeds instead of 404‑ing.
