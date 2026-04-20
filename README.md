# Adaptive Card Research — Canvas AI

A locally-hosted AI assistant for Canvas LMS that answers natural language questions and renders the answers as interactive **Adaptive Cards** in the browser. Built with Streamlit, a local Ollama LLM, and two MCP servers (Canvas and Adaptive Cards).

---

## Architecture

The pipeline runs in two sequential phases, both triggered by a single user question.

```
User question
     │
     ▼
┌─────────────────────────────────────────────────┐
│  Phase 1 — Canvas data collection               │
│                                                 │
│  LLM (Ollama) decides which Canvas MCP tools    │
│  to call and in what order. Results are stored  │
│  as raw JSON. Canvas MCP runs as a local        │
│  Node.js subprocess over stdio.                 │
└─────────────────────────────────────────────────┘
     │  raw Canvas JSON (all fields, paginated)
     ▼
┌─────────────────────────────────────────────────┐
│  Phase 2 — Card generation                      │
│                                                 │
│  2a. Python cleans data: removes null/empty     │
│      values, flattens nested objects to         │
│      readable strings. No fields are dropped.   │
│                                                 │
│  2b. LLM analysis: a short prose description    │
│      of which fields matter most for the        │
│      user's question — passed as design         │
│      guidance, never modifies data.             │
│                                                 │
│  2c. Adaptive Card MCP generate_card: receives  │
│      all clean data + analysis. Its internal    │
│      LLM designs the Adaptive Card JSON freely. │
│                                                 │
│  2d. Adaptive Card MCP validate_card: schema    │
│      check against the Adaptive Cards spec.     │
│  2e. Adaptive Card MCP optimize_card: adds      │
│      accessibility (wrap, altText, separators). │
└─────────────────────────────────────────────────┘
     │  Adaptive Card JSON
     ▼
Streamlit renders card in iframe via adaptivecards.js
```

### Key components

| Component | Technology | Role |
|---|---|---|
| UI | Streamlit (Python) | Chat interface, live status, card rendering |
| LLM | Ollama (local) | Canvas tool selection, data analysis |
| Canvas MCP | Node.js (stdio) | Canvas REST API wrapper, 20+ tools |
| Adaptive Cards MCP | Node.js (stdio, local build) | Card generation, validation, optimization |
| Card renderer | `adaptivecards.min.js` in iframe | Browser-side card rendering |

---

## MCP Servers & Credits

This project depends on two Model Context Protocol servers. All credit for their development goes to their respective authors.

### Canvas MCP Server
**Repository:** [Canvas MCP Server](https://github.com/anoopmsivadas/canvas-mcp-server) (bundled locally in `canvas-mcp-server/`)

Provides 20+ tools for interacting with the Canvas LMS REST API. The tools used by this application include:

| Tool | Description |
|---|---|
| `canvas_list_courses` | List all courses the user is enrolled in |
| `canvas_get_course` | Get detailed information for a single course |
| `canvas_list_assignments` | List assignments for a course |
| `canvas_get_upcoming_assignments` | Get assignments due soon across all courses |
| `canvas_get_submissions` | Get submission status and grades for assignments |
| `canvas_list_announcements` | List course announcements |
| `canvas_list_modules` | List course modules and their items |
| `canvas_get_grades` | Get current grades across enrolled courses |
| `canvas_get_user_profile` | Get the current user's Canvas profile |

The LLM dynamically selects which tools to call based on the user's question — no tool is hardcoded.

### Adaptive Cards MCP
**Package:** [`adaptive-cards-mcp`](https://www.npmjs.com/package/adaptive-cards-mcp) by [Vikrant Singh](https://github.com/VikrantSingh01/adaptive-cards-mcp)

An AI-powered Adaptive Card generator exposed as an MCP server. The tools used by this application:

| Tool | Description |
|---|---|
| `generate_card` | Generates an Adaptive Card JSON from a content description and data payload using an internal LLM |
| `validate_card` | Validates a card against the Adaptive Cards v1.6 schema and returns accessibility scores |
| `optimize_card` | Adds accessibility properties (`wrap: true`, `altText`, separators) without removing any data |

This server is run from a **local build** (`adaptive-cards-mcp/packages/core/dist/server.js`) with a patched data window to support larger Canvas datasets.

---

## Limitations of AI-controlled Adaptive Card generation

These are inherent constraints of using an LLM to design cards dynamically.

### 1. Non-deterministic layout
The same input data and question can produce a different card on each run. The internal LLM makes its own layout decisions (FactSet, Table, list of Containers, etc.) and there is no guarantee of a consistent visual structure.

### 2. Item count is not enforced
Even with explicit instructions like "show all 9 items", the LLM may render only a subset. This is an editorial decision made inside the Adaptive Cards MCP generation step, not a data loss issue. All data reaches the LLM — it chooses what to render.

### 3. Data window hard cap
The Adaptive Cards MCP prompt builder caps the data passed to its internal LLM at **12000 characters**. Large datasets — many items with many fields — will still be truncated beyond that point. Items beyond the cap are silently excluded from the card.

### 4. Model quality is the bottleneck
Card quality is directly proportional to the LLM's capability. A weak model will produce plain or broken cards. `gemma4:31b` works well; smaller models may revert to table layouts or omit structure entirely.

### 5. Table layout regression
When presented with uniform multi-field objects (e.g. a list of courses each with 10+ fields), the LLM often defaults to a table layout despite the `intent: "list"` hint. The data cleaning step reduces this but cannot fully prevent it without restricting the LLM's creative freedom.

### 6. Latency
Each user question makes at minimum **3 LLM calls** (Canvas tool selection, data analysis, card generation) plus 2 MCP subprocess round-trips. On a remote Ollama endpoint with a 31B model, total latency is typically 30–90 seconds.

### 7. Canvas MCP pagination
The `canvas_list_courses` tool does not expose `per_page` or `page` parameters in its schema. The LLM is instructed to paginate via prompt, but if the MCP handler ignores unknown arguments, only the first page (Canvas default: 10 items) is returned. Large course lists may be incomplete.

---

## Quick Start (Docker)

Docker is the recommended way to run the application. It handles all Node.js and Python dependencies automatically.

### Prerequisites

Before starting, make sure you have:

1. **Docker Desktop** installed and running — [Download here](https://www.docker.com/products/docker-desktop/)
2. **Ollama** installed and running on your host machine — [Download here](https://ollama.com/)
3. A capable model pulled in Ollama. `gemma4:27b` or larger is recommended for good card quality:
   ```bash
   ollama pull gemma4:27b
   ```

### Step 1 — Clone the repository

```bash
git clone <repository-url>
cd adaptive-cards-research
```

### Step 2 — Create your `.env` file

Copy the example and fill in your details:

```bash
cp .env.example .env
```

Open `.env` and set the following values:

```env
# Your Canvas personal access token
# Canvas → Account → Settings → New Access Token
CANVAS_API_TOKEN=your_token_here

# Your institution's Canvas domain (without https://)
CANVAS_DOMAIN=your-institution.instructure.com

# The Ollama model to use for card generation
OLLAMA_MODEL=gemma4:27b

# URL to your Ollama instance
# Mac / Windows (Docker Desktop): use host.docker.internal
OLLAMA_BASE_URL=http://host.docker.internal:11434/api/chat

# Linux: use your host machine's IP instead
# OLLAMA_BASE_URL=http://172.17.0.1:11434/api/chat
```

> **Finding your Canvas API token:** Log in to Canvas → click your profile picture → Settings → scroll to "Approved Integrations" → click "New Access Token".

### Step 3 — Start the application

**Mac / Windows:**
```bash
docker compose up --build -d
```

**Linux (older Docker):**
```bash
docker-compose up --build -d
```

The first build takes a few minutes as it installs Node.js packages and builds both MCP servers. Subsequent starts are fast.

### Step 4 — Open the app

Navigate to [http://localhost:8501](http://localhost:8501) in your browser.

Enter your Canvas API token and domain in the sidebar (pre-filled from `.env`), then type a question in the chat box:

- *"What courses am I enrolled in?"*
- *"Do I have upcoming assignments this week?"*
- *"What are my current grades?"*
- *"Show me the latest announcements"*

### Step 5 — Stop the application

```bash
docker compose down
```

---

## Manual Setup (without Docker)

### Prerequisites
- Python 3.11+
- Node.js 20+
- npm 9+
- Ollama running locally

### Installation

```bash
# 1. Install Python dependencies
pip install -r requirements.txt

# 2. Build the Canvas MCP Server
cd canvas-mcp-server
npm ci
npm run build
cd ..

# 3. Build the Adaptive Cards MCP (local patched build)
cd adaptive-cards-mcp/packages/core
npm install
npm run build
cd ../../..

# 4. Create and fill in .env (see Step 2 above)
cp .env.example .env
```

### Run

```bash
streamlit run app.py
```

---

## Troubleshooting

| Problem | Likely cause | Fix |
|---|---|---|
| Card shows a table instead of a list | Adaptive Cards MCP LLM chose table layout for tabular data | Re-run — the layout is non-deterministic |
| Only 1 item shown despite many records | Adaptive Cards MCP LLM editorial choice, or data window cap | Known limitation — see §2 and §3 above |
| "Card generation failed" error shown | Adaptive Cards MCP LLM returned non-JSON output | Check raw output in the error box; try a larger model |
| Canvas returns fewer courses than expected | MCP tool paginates by default (10 items/page) | Known limitation — see §7 above |
| Very slow response | 3+ LLM calls on a large model | Use a faster model or reduce `OLLAMA_MODEL` size |
| Ollama connection refused (Docker) | Wrong `OLLAMA_BASE_URL` for your OS | Use `host.docker.internal` on Mac/Windows, host IP on Linux |

---

## License
MIT
