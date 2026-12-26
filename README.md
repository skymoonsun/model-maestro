<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/cover.png" />
    <img src="docs/assets/cover-light.png" alt="Model Maestro" width="720" />
  </picture>
</p>

<p align="center">
  <strong>Config-driven Unified LLM Gateway</strong>
</p>

<p align="center">
  Route, load-balance and manage Ollama, OpenAI and other LLM providers through a single authenticated API.
  Model Maestro gives you user-based access control, model mapping, token usage tracking, health-checked node pooling and a modern Next.js admin dashboard — all wired to PostgreSQL + Redis.
</p>

<p align="center">
    <img src="https://img.shields.io/badge/Python-3.11-blue?logo=python&logoColor=white" />
    <img src="https://img.shields.io/badge/FastAPI-0.109.0-009688?logo=fastapi&logoColor=white" />
    <img src="https://img.shields.io/badge/Uvicorn-0.27.0-000000?logo=uvicorn&logoColor=white" />
    <img src="https://img.shields.io/badge/PostgreSQL-15-336791?logo=postgresql&logoColor=white" />
    <img src="https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white" />
    <img src="https://img.shields.io/badge/Next.js-16.1.6-000000?logo=next.js&logoColor=white" />
    <img src="https://img.shields.io/badge/React-19.2.3-61DAFB?logo=react&logoColor=black" />
    <img src="https://img.shields.io/badge/Tailwind_CSS-v4-06B6D4?logo=tailwindcss&logoColor=white" />
    <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white" />
  </a>
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick Start</strong></a> ·
  <a href="#features"><strong>Features</strong></a> ·
  <a href="#architecture"><strong>Architecture</strong></a> ·
  <a href="#api-reference"><strong>API</strong></a> ·
  <a href="#admin-panel"><strong>Admin Panel</strong></a>
</p>

---

<!-- TOC -->

## Table of Contents

- [Quick Start](#quick-start)
- [Features](#features)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Configuration](#configuration)
- [Antigravity (Google v1internal)](#antigravity-google-v1internal)
- [AWS Bedrock](#aws-bedrock)
- [Public Tunnel](#public-tunnel)
- [Admin Panel](#admin-panel)
- [API Reference](#api-reference)
  - [Authentication](#authentication)
  - [LLM Endpoints](#llm-endpoints)
  - [Admin Endpoints](#admin-endpoints)
  - [OpenAI Compatible](#openai-compatible)
- [Model Mapping & Routing](#model-mapping--routing)
- [IDE Integration](#ide-integration)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [License](#license)

<!-- /TOC -->

---

## Quick Start

> Requires Docker & Docker Compose.

```bash
# 1. Clone
git clone https://github.com/skymoonsun/model-maestro.git && cd model-maestro

# 2. Configure
cp .env.example .env

# 3. Launch full stack (PostgreSQL + Redis + FastAPI + Next.js)
docker compose -f docker-compose.dev.yml up --build -d

# 4. Seed the database
docker exec maestro python -m app.seeder

# 5. Open the admin panel at http://localhost:3000
```

| Service | URL | Notes |
|---|---|---|
| **API** | `http://localhost:8000` | FastAPI gateway |
| **Admin Dashboard** | `http://localhost:3000` | Next.js admin panel |
| **API Docs** | `http://localhost:8000/api/docs` | Basic-auth protected |

For a more detailed setup guide, see [`docs/SETUP.md`](docs/SETUP.md).

---

## Features

- **JWT Authentication** — Bearer-token auth on every LLM request.
- **Admin Dashboard** — Next.js 16 panel for visual management of users, nodes, models, groups and audit logs.
- **Model Mapping** — Translate display names (`gpt-oss:120b`) to real names (`gpt-oss:120b-cloud`) via PostgreSQL with JSON-file caching.
- **Node-Scoped Model Mappings** — Bind a mapping to a specific node so the same display name can resolve to different real names on different backends.
- **Several Mappings per Display Name** — One display name can map to a different real name on each node (`gpt-oss` → `gpt-oss:120b-cloud` on an Ollama node, `openai/gpt-oss-120b` on an OpenAI-compatible one). Requests are routed across all of those nodes and each node is sent the name it knows the model by.
- **Model Metadata Without Mappings** — Each model's context length and capabilities are collected when its node is synced (from the provider's model listing, or Ollama's `/api/show`), so a model nobody mapped still reports a real context window instead of a fixed default. Well-known model families fill the gap for providers that publish nothing, and a value can be set by hand with `PATCH /admin/models/{model}/metadata`, which locks it against later syncs.
- **System Prompts with Conditions and History** — Admin-defined system prompts are injected by scope (user, node, group, model, mapping) and can be narrowed further with conditions on the request — a header, the model, the group, the node or the user, combined with all/any. Every change of content is kept as a version that can be read and restored.
- **Node-Scoped Routing via Model Prefix** — Force a request to a specific node by prefixing the model name: `node:gpu-1:kimi-k2.6:latest` routes directly to the node with code `gpu-1`.
- **Multi-Node Load Balancing** — Round-robin, weighted and priority-based strategies across Ollama and vLLM nodes.
- **Antigravity Support** — Google v1internal API proxy via OAuth 2.0. Access Gemini and Claude models through Google's infrastructure as a first-class provider alongside Ollama and vLLM.
- **AWS Bedrock Support** — Native AWS Bedrock Converse API node type with automatic credential forwarding, image input and streaming support.
- **vLLM Support** — Native vLLM (OpenAI-compatible) node type with automatic health checks, model discovery and `Authorization: Bearer` header forwarding.
- **OpenAI-Compatible Providers** — The `openai` node type takes the provider's API root as its base URL (`https://api.openai.com/v1`, `https://api.deepinfra.com/v1/openai`, `https://api.perplexity.ai`), so providers whose API does not live under `<host>/v1` work without a rewrite proxy.
- **Ollama-Native Clients on OpenAI-Compatible Nodes** — A client that speaks Ollama's `/api/chat`, `/api/embed` or `/api/embeddings` can be served by an `openai` or `vllm` node: the request is translated to the OpenAI API (options, JSON / schema output, images, tool calls) and the answer is translated back, as NDJSON frames when the client streams. Failover may cross between Ollama and OpenAI-compatible nodes within one request.
- **Credential Vault** — Store a provider key once, encrypted at rest (Fernet), and attach it to any number of nodes; replace it in one place and every node follows. Secrets are write-only: the admin API never returns a stored value. A built-in catalog of AI services supplies each provider's node type, default API root and credential fields.
- **Cursor AI Support** — Connect Cursor API keys via the `cursor` node type. Automatically routes OpenAI-compatible requests to Cursor's backend (StandardAgents proxy or Cursor directly) with health checks and model discovery.
- **Public Tunnel** — One-click Cloudflare (quick or named tunnel) and ngrok integration to expose your local API publicly without manual setup.
- **Model Groups** — Group models into logical units with fallback chains. Requests dynamically resolve to the best member based on capability tags (vision, tools) and strategy.
- **Flow Routing** — A model group can be routed by a flow: a small graph in which routers send a request to a member by rule (input size, tools, vision, streaming, caller), by score (latency, load, error rate or cost), by weighted or canary split, in turn, or by what the request is about (a classifier model or embeddings sort it into categories you define) — and status edges say where a request goes when a member fails with a given status, including retrying it with a delay and cooling it down.
- **Auto Strategy** — The simple alternative to a flow: a short ordered list of rules (`is_vision`, `input_tokens_gte`) picks the member, with an optional ceiling on a request's input size and a per-user daily request cap for the group.
- **Routing Traces and Simulation** — Every request routed by a flow or auto group leaves a trace of the path it took and every retry or hand-over on the way; a simulate endpoint shows where a request would go without sending it.
- **Cost Tracking** — Every request is priced from the node that served it: prices per provider and model (entered by hand or read from a public catalog on demand), per-node overrides, cached input at its own rate. Reports by model, group, node, user and day show what the traffic cost and which models still have no price.
- **Live View** — The requests in flight and a server-sent feed of every request starting, changing model on failover and ending, for a live dashboard. Events carry who, which model and how it ended — never content.
- **Response Cache** — An opt-in exact cache: a repeated deterministic request is answered from Redis, verbatim (tool calls and streams included), per user or shared per group, with the saving visible in the cost reports.
- **Web Search Pool** — Several search providers (Ollama web search, SearXNG, Brave) behind the Brave-compatible endpoint: priority order, daily and monthly quotas, cooldown after failures, result caching.
- **Tracing (OpenTelemetry)** — Optional OTLP export of every model request as a trace with one span per upstream attempt. Metadata only unless you switch content capture on.
- **Node Health Management** — Automatic health checks, model discovery and availability tracking for Ollama, vLLM, Antigravity, Bedrock **and Cursor** nodes.
- **Per-Node Warmup Toggle** — Enable or disable model warmup per node via admin UI.
- **Drag-and-Drop Node Priority** — Reorder node cards in the admin panel to update fallback priority visually.
- **User-Level Access Control** — Per-user model/node/node-model allowlists and rate limits (requests / tokens per day). Restrict a user to specific nodes or even specific models on specific nodes.
- **Token Usage Tracking** — Background-batched activity logs with prompt / completion / total token breakdowns, plus request source identification (Cursor, Claude, OpenClaw, Grafana, etc.).
- **Tool Set Filtering** — Restrict which tools a model is allowed to invoke via configurable tool sets.
- **Unified Models Page** — Single tabbed view for both Ollama and vLLM models with live metadata (context length, capabilities, max model len) and one-click sync.
- **Sync Caps / Sync Meta** — Pull capabilities from Ollama (`/api/show`) and max_model_len from vLLM (`/v1/models`) directly from the admin UI.
- **Context Length Config** — Per-model context length stored in mappings (used by Cursor/Antigravity for usage bars).
- **Streaming** — SSE-based streaming on `/api/chat`, `/api/generate` and `/v1/chat/completions`.
- **OpenAI Compatible** — Drop-in `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings` and `/v1/models` endpoints.
- **Full Ollama API** — `/api/generate`, `/api/chat`, `/api/embeddings`, `/api/tags`, `/api/show`, `/api/copy`, `/api/delete`, `/api/pull`, `/api/push`, `/api/create`.
- **Grafana Assistant API** — Full Grafana LLM Assistant compatibility endpoints (`/grafana/assistant/*`) for Grafana-native AI features.
- **DeepSeek Tool Call Parsing** — Auto-detects and converts DeepSeek's raw XML tool call output (`<tool_calls><invoke>`, `<CallMcpTool>`, `<tool_call name="...">`) to OpenAI `tool_calls` format in streaming and non-streaming responses. Kimi/Moonshot `<|tool_calls_section_begin|>` format also supported.
- **Streaming-Aware Background Tasks** — Health checks, model discovery and warmup defer when streams are active, preventing interruptions.
- **Node-Aware Model Warmup** — Warmup requests target only models that exist on each node, eliminating 404 errors from stale model names.
- **Background Tasks** — Redis-backed async queue for activity logging, node health checks, model discovery, model warmup and load cleanup.
- **Audit Logs** — Every admin action is timestamped and queryable.
- **PostgreSQL + Alembic** — Schema migrations run automatically on container startup.
- **Redis Cache** — Hot-path caching for mappings, config and user usage data.

---

## Architecture

```
┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│   Cursor     │     │  Antigravity │     │   Claude     │
│   IDE        │     │   IDE        │     │   Code       │
└──────┬───────┘     └──────┬───────┘     └──────┬───────┘
       │                    │                    │
       └────────────────────┼────────────────────┘
                            │
                     ┌──────┴──────┐
                     │  Load       │
                     │  Balancer   │
                     └──────┬──────┘
                            │
       ┌────────────────────┼────────────────────┐
       │                    │                    │
┌──────┴──────┐    ┌────────┴────────┐   ┌──────┴──────┐
│  Ollama     │    │    Ollama       │   │   OpenAI    │
│  Node 1     │    │    Node 2       │   │   / Other   │
└─────────────┘    └─────────────────┘   └─────────────┘
```

**Request Flow**

```
Client Request
      │
      ▼
┌─────────────────┐
│  JWT Middleware │
└────────┬────────┘
         │
         ▼
┌─────────────────┐
│ Model Group?    │──No──▶┌──────────────┐
│ (resolve member)│       │ Model Mapper │
└────────┬────────┘       │ (display→real)│
         │Yes             └──────┬───────┘
         │                        │
         ▼                        ▼
┌─────────────────┐       ┌──────────────┐
│ Load Balancer   │──────▶│ Node Pool    │
│ (pick healthy)  │       │ (health check│
└────────┬────────┘       │  + retry)    │
         │                └──────┬───────┘
         │                       │
         ▼                       ▼
┌─────────────────┐       ┌──────────────┐
│ Ollama Proxy    │◀──────│ Ollama /     │
│ (reverse map)   │       │ Provider API │
└────────┬────────┘       └──────────────┘
         │
         ▼
    Client Response
```

For the full architecture documentation, see [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## Tech Stack

| Layer | Technology |
|---|---|
| **API Gateway** | Python 3.11, FastAPI, Uvicorn |
| **Async HTTP** | httpx (HTTP/2) |
| **Auth** | JWT (PyJWT) |
| **Database** | PostgreSQL 15 + asyncpg + SQLAlchemy async |
| **Migrations** | Alembic |
| **Cache** | Redis 7 |
| **Frontend** | Next.js 16, React 19, Tailwind CSS v4, shadcn/ui |
| **Background Tasks** | Redis-backed async queue |
| **Deployment** | Docker, Docker Compose |

---

## Configuration

Copy `.env.example` to `.env` and set:

```env
# Ollama
OLLAMA_BASE_URL=http://host.docker.internal:11434
JWT_SECRET_KEY=change-this-to-a-strong-secret
LOG_LEVEL=INFO

# Credential vault key (optional; falls back to JWT_SECRET_KEY).
# Must never change once credentials are stored — see "Credentials" below.
# CREDENTIAL_ENCRYPTION_KEY=

# PostgreSQL
DATABASE_URL=postgresql+asyncpg://maestro_user:maestro_password@postgres:5432/maestro

# Redis
REDIS_URL=redis://redis:6379/0

# Admin Token (for /admin/* endpoints)
ADMIN_TOKEN=change-this-for-production

# The first admin account (created at startup when there is no admin yet).
# There is no default password: set one of at least 8 characters.
ADMIN_USERNAME=admin
ADMIN_PASSWORD=
# SESSION_TTL_HOURS=12

# Swagger / ReDoc Basic Auth
DOCS_USERNAME=admin
DOCS_PASSWORD=admin

# Google OAuth (for Antigravity nodes)
GOOGLE_CLIENT_ID=your-google-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-google-client-secret
GOOGLE_REDIRECT_URI=http://localhost:3000/admin/oauth/callback
```

---

## Antigravity (Google v1internal)

Model Maestro supports Google's v1internal API as a first-class provider alongside Ollama and vLLM. This gives you access to Gemini and Claude models through Google's infrastructure via OAuth 2.0.

### Setup

1. Add the official Antigravity OAuth credentials to `.env`:
   ```env
   GOOGLE_CLIENT_ID=your-google-client-id.apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=your-google-client-secret
   GOOGLE_REDIRECT_URI=http://localhost:3000/admin/oauth/callback
   ```
2. Restart the container: `docker compose restart maestro`
3. In the admin panel, create a node with **Node Type** = `antigravity`
4. Click **Google Auth** on the node detail page and sign in
5. Click **Sync Models** to fetch available models

### Usage

Force routing to Antigravity via node prefix:
```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"model": "node:antigravity:gemini-3-flash", "messages": [{"role":"user","content":"Hello"}]}'
```

Or use model mappings to route transparently.

### Supported Features

- Chat completions, streaming, tool calls, image input
- Thinking models (gemini-3-pro, claude-opus-4-6-thinking)
- Automatic OAuth token refresh
- Endpoint fallback (Sandbox → Daily → Prod)

---

## AWS Bedrock

Model Maestro supports **AWS Bedrock** as a first-class node type. Bedrock nodes use the AWS Converse API behind an OpenAI-compatible facade, so existing clients work without changes.

### Setup

1. Create a node with **Node Type** = `bedrock`
2. Set **Base URL** to your AWS region endpoint, e.g. `https://bedrock-runtime.us-east-1.amazonaws.com`
3. Add AWS credentials in the node detail page:
   - `AWS_ACCESS_KEY_ID`
   - `AWS_SECRET_ACCESS_KEY`
4. Click **Sync Models** to fetch available foundation models

### Usage

Force routing to Bedrock via node prefix:
```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"model": "node:bedrock:us.anthropic.claude-3-5-sonnet-20241022-v2:0", "messages": [{"role":"user","content":"Hello"}]}'
```

Or use model mappings to route transparently.

### Supported Features

- Chat completions and streaming via Bedrock Converse API
- Image input (base64)
- Tool calls (via Converse API toolConfig)
- Automatic AWS SigV4 signing

---

## Public Tunnel

Expose your local Model Maestro instance to the internet with one click — useful for testing IDE integrations or sharing temporary access.

### Supported Providers

| Provider | Mode | Requires Account | Notes |
|---|---|---|---|
| **Cloudflare** | Quick Tunnel | No | Random `*.trycloudflare.com` URL, auto-generated |
| **Cloudflare** | Named Tunnel | Yes | Custom domain via Cloudflare API + DNS |
| **ngrok** | — | Yes (recommended) | `pyngrok` Python package required |

### Setup

1. Go to **Settings** in the admin panel
2. Under **Tunnel**, select your provider:
   - **Cloudflare (Quick)**: leave `hostname` empty — a random URL is generated automatically
   - **Cloudflare (Named)**: fill `hostname` (e.g. `api.example.com`), `api_token`, `account_id` and optionally `zone_id`
   - **ngrok**: fill `api_token` with your ngrok auth token
3. Click **Start**
4. The public URL will appear in the **public_url** field once the tunnel is active

### API Endpoints

```bash
# Get tunnel status
curl http://localhost:8000/admin/tunnel/status \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Start tunnel (uses saved config)
curl -X POST http://localhost:8000/admin/tunnel/start \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Stop tunnel
curl -X POST http://localhost:8000/admin/tunnel/stop \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

---

## Admin Panel

The Next.js dashboard (`http://localhost:3000`) provides a visual interface for everything.

| Page | What you can do |
|---|---|
| **Dashboard** | Node health, model counts, user statistics |
| **Users** | Create users, manage tokens, assign models/nodes/node-models, set limits, activate/deactivate, make a user an admin, set a sign-in password |
| **Nodes** | Add/edit Ollama, vLLM, Cursor, Antigravity and Bedrock nodes, set codes, view health, trigger discovery, drag-and-drop priority |
| **AI Models > Models** | Tabbed view for Ollama, vLLM, **Cursor**, Antigravity and Bedrock models with sync buttons, capabilities and context length |
| **AI Models > Mappings** | Display↔Real name mappings with provider badge (Ollama/vLLM/Antigravity), node-scoped overrides, context length, capabilities, sync caps |
| **AI Models > Groups** | Create groups, add members, set strategy, reorder fallbacks |
| **AI Models > Group Routing** | Per group: strategy (incl. `auto` and `flow`), the flow / rules / categories as JSON, the response-cache switches, a "where would this request go?" simulation and the recent routing decisions |
| **AI Models > Config** | Per-model tool restrictions and settings |
| **Nodes > Credentials** | The credential vault: provider secrets stored once (write-only), which nodes use them |
| **Live** | Requests in flight and a feed of them finishing, as they happen |
| **Costs** | Cost, requests and tokens by model / group / node / user, models without a price, the price table (set, delete, read the public catalog, price past requests), response-cache savings and purge |
| **Web Search** | The search provider pool: order, quotas, health, a test search |
| **My Account** | Your own account: API key (show, copy, replace), password, usage, models. The only page a `user` account sees |
| **Tool Sets** | Create tool groups and assign to models |
| **Request Logs** | Filterable request history with source identification (Cursor, Claude, OpenClaw, Grafana, etc.), the group a request was addressed to, the node that served it, its cost, cache hits and a trace link |
| **Settings** | System-wide configuration, tunnel setup |
| **Audit Logs** | Filterable history of all admin actions |

**Signing in:** with the admin account created at first start from `ADMIN_USERNAME` / `ADMIN_PASSWORD`, or — "Use a token instead" — with `ADMIN_TOKEN`. A user signs in the same way with a password or their API key and lands on **My Account**. There is no default password — see [Accounts and sign-in](#accounts-and-sign-in).

Not in the panel yet (API only): a graphical flow editor, system-prompt conditions and version history, attaching a credential to a node, model metadata overrides.

> The panel's backend address (`BACKEND_URL`) is read when the frontend is **built**: `next build` bakes it into the `/api/proxy` rewrite. Build with the address the server will use.

---

## API Reference

For the complete API reference with all request/response examples, see [`docs/API.md`](docs/API.md).

### Authentication

Every LLM request requires:

```
Authorization: Bearer <jwt-token>
```

Admin endpoints require the static admin token **or** the session of a signed-in admin:

```
Authorization: Bearer <ADMIN_TOKEN | session token>
```

#### Accounts and sign-in

A user has two separate credentials. The **API key** is permanent and opens the model endpoints. A **sign-in session** is short-lived (`SESSION_TTL_HOURS`, default 12), opens `/admin/*` for admins and `/me` for everyone, and is rejected by the model endpoints. Neither works in place of the other.

```bash
# Sign in: username + password, or (user accounts only) an API key
curl -X POST http://localhost:8000/auth/login -H "Content-Type: application/json" \
  -d '{"username": "admin", "password": "..."}'
# -> {"token": "<session token>", "username": "admin", "role": "admin", "expires_in": 43200}

curl http://localhost:8000/auth/session -H "Authorization: Bearer $SESSION"   # who am I
curl -X POST http://localhost:8000/auth/logout -H "Authorization: Bearer $SESSION"   # ends every session of the account

# Admin: give a user a password, make a user an admin
curl -X PUT http://localhost:8000/admin/users/alice/password -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"password": "at least 8 characters"}'
curl -X PATCH http://localhost:8000/admin/users/alice -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"role": "admin"}'

# A signed-in user's own pages
curl http://localhost:8000/me -H "Authorization: Bearer $SESSION"              # account, API key, limits
curl "http://localhost:8000/me/usage?days=30" -H "Authorization: Bearer $SESSION"
curl http://localhost:8000/me/models -H "Authorization: Bearer $SESSION"
curl -X POST http://localhost:8000/me/token/refresh -H "Authorization: Bearer $SESSION"   # new API key
curl -X POST http://localhost:8000/me/password -H "Authorization: Bearer $SESSION" \
  -H "Content-Type: application/json" -d '{"current_password": "...", "new_password": "..."}'
```

- **Roles:** `user` and `admin`. An admin is a user whose role is `admin`; there are no finer permissions.
- **First admin:** at startup, when no active admin exists, an account is created from `ADMIN_USERNAME` / `ADMIN_PASSWORD`. Without a usable password (empty, shorter than 8, or a well-known default) none is created and the panel is entered with `ADMIN_TOKEN`. The stored password is never overwritten from the environment afterwards.
- **Forgot the admin password?** Set a new one with `ADMIN_TOKEN`: `PUT /admin/users/<name>/password`.
- **Sessions end** when the account's password, role or active flag changes, and on logout. Five failed sign-ins for a name from one address are refused for 15 minutes. A wrong password and an unknown user get the same answer.
- **API-key sign-in** is for user accounts (so a user created by an admin can reach `/me` and set a password). An admin account must sign in with its password: a leaked key must not open the admin API.
- **Upgrading:** `POST /admin/auth/login` used to compare with the environment and return `ADMIN_TOKEN` itself, and `ADMIN_PASSWORD` defaulted to `admin`. It now signs an admin account in and returns a session token; set `ADMIN_PASSWORD` (or use `ADMIN_TOKEN`) after upgrading.

### LLM Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/chat` | Chat completions (Ollama format) |
| `POST` | `/api/generate` | Text generation |
| `POST` | `/api/embeddings` | Generate embeddings |
| `GET`  | `/api/tags` | List available models |
| `POST` | `/api/show` | Show model info |
| `POST` | `/api/copy` | Copy model |
| `DELETE`| `/api/delete` | Delete model |
| `POST` | `/api/pull` | Pull model |
| `POST` | `/api/push` | Push model |
| `POST` | `/api/create` | Create model from Modelfile |
| `POST` | `/v1/completions` | OpenAI-compatible completions |
| `POST` | `/v1/embeddings` | OpenAI-compatible embeddings |
| `GET`  | `/res/v1/web/search` | Brave Search-compatible web search |

**Example — Chat**

```bash
curl -X POST http://localhost:8000/api/chat \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-oss:120b",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": false
  }'
```

**Example — Streaming Chat**

```bash
curl -X POST http://localhost:8000/api/chat \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-oss:120b",
    "messages": [{"role": "user", "content": "Tell me a story"}],
    "stream": true
  }'
```

### Admin Endpoints

**Users**

```bash
# Create user
curl -X POST http://localhost:8000/admin/users \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"username": "john"}'

# List users
curl http://localhost:8000/admin/users \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Refresh token
curl -X PUT http://localhost:8000/admin/users/john/token \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Model Assignment**

```bash
# Assign specific models
curl -X POST http://localhost:8000/admin/users/john/models \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"models": ["gpt-oss:120b", "deepseek-v3.1:671b"]}'

# Grant access to all models
curl -X POST http://localhost:8000/admin/users/john/models/all \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**User Limits**

```bash
# Set limits (null = unlimited)
curl -X POST http://localhost:8000/admin/users/john/limits \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"request_limit": 1000, "token_limit": 1000000}'
```

**User Node & Node-Model Access**

Restrict which nodes and node-model combinations a user can access. If no restrictions are set, the user has access to everything.

```bash
# Grant access to specific nodes
curl -X POST http://localhost:8000/admin/users/john/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"node_ids": [1, 2]}'

# Grant access to specific models on a specific node
curl -X POST http://localhost:8000/admin/users/john/nodes/1/models \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"models": ["kimi-k2.6:latest"]}'

# Grant access to ALL nodes
curl -X POST http://localhost:8000/admin/users/john/nodes/all \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Grant access to ALL models on a node
curl -X POST http://localhost:8000/admin/users/john/nodes/1/models/all \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Revoke all node access (reset to unrestricted)
curl -X DELETE http://localhost:8000/admin/users/john/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Model Mappings**

```bash
# Create mapping with context length
curl -X POST http://localhost:8000/admin/model-mappings \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "display_name": "gpt-oss:120b",
    "real_name": "gpt-oss:120b-cloud",
    "context_length": 128000,
    "capabilities": ["completion", "tools"]
  }'

# Map the SAME display name to another real name on other nodes
# (a mapping is identified by display_name + real_name, so this adds a second one)
curl -X POST http://localhost:8000/admin/model-mappings \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "display_name": "gpt-oss:120b",
    "real_name": "openai/gpt-oss-120b",
    "node_ids": [4, 5]
  }'

# Change one of them: old_real_name says which mapping is meant
curl -X PUT http://localhost:8000/admin/model-mappings/gpt-oss:120b \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "display_name": "gpt-oss:120b",
    "real_name": "openai/gpt-oss-120b-turbo",
    "old_real_name": "openai/gpt-oss-120b"
  }'

# List
curl http://localhost:8000/admin/model-mappings \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Delete one mapping of a display name ...
curl -X DELETE "http://localhost:8000/admin/model-mappings/gpt-oss:120b?real_name=openai/gpt-oss-120b" \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# ... or every mapping of it
curl -X DELETE http://localhost:8000/admin/model-mappings/gpt-oss:120b \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

How several mappings of one display name are resolved:

- A mapping with `node_ids` applies on those nodes; a mapping without applies on every node. On a node that has its own mapping, that one wins over the all-nodes mapping.
- When every mapping is pinned to nodes, the display name is routed only to those nodes.
- To keep the real name for a node unambiguous, a display name can have **one** all-nodes mapping, and a node can appear in only one of its mappings. Anything else is rejected with `400`.
- The first mapping that has a context length (or capabilities) describes the display name in model lists.

**Nodes**

```bash
# Add node (with optional code for prefix routing)
curl -X POST http://localhost:8000/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "main",
    "base_url": "http://localhost:11434",
    "priority": 100,
    "code": "gpu-1",
    "node_type": "ollama"
  }'

# Add Bedrock node (base_url auto-generated from region if omitted)
curl -X POST http://localhost:8000/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "bedrock-us-east-1",
    "region": "us-east-1",
    "priority": 50,
    "code": "br",
    "node_type": "bedrock"
  }'

# Toggle activation
curl -X PATCH http://localhost:8000/admin/nodes/1/toggle \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Reorder node priorities (drag-and-drop)
curl -X PATCH http://localhost:8000/admin/nodes/batch/priority \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"priorities": [{"id": 1, "priority": 200}, {"id": 2, "priority": 100}]}'
```

**Credentials**

A credential holds a provider secret, encrypted in the database, that nodes point at instead of carrying their own key. The secret is write-only: responses report which fields are set (`has_secret_fields`), never their values.

```bash
# What can a credential belong to, and which fields does its secret have?
curl http://localhost:8000/admin/credentials/services \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Store a key
curl -X POST http://localhost:8000/admin/credentials \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Team OpenAI",
    "slug": "team-openai",
    "service_key": "openai",
    "secret": {"api_key": "sk-..."}
  }'

# Create a node that uses it (node type and base URL come from the service)
curl -X POST http://localhost:8000/admin/nodes \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "openai-main", "service_key": "openai", "credential_id": 1}'

# Attach it to an existing node / detach it again
curl -X PATCH http://localhost:8000/admin/nodes/3 \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"credential_id": 1}'      # {"credential_id": 0} detaches

# Replace the key: every node using the credential is health-checked and
# the result is returned as node_health
curl -X PATCH http://localhost:8000/admin/credentials/1 \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"secret": {"api_key": "sk-new..."}}'

# Switch a key off everywhere at once (nodes using it stop serving)
curl -X PATCH http://localhost:8000/admin/credentials/1 \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"is_active": false}'
```

Notes:

- A node without a credential keeps working from the key stored on the node itself; nothing has to be migrated.
- A node that uses a credential cannot also carry a key of its own — the request is rejected rather than silently ignoring one of them.
- A credential cannot be deleted while a node still uses it.
- The encryption key is derived from `CREDENTIAL_ENCRYPTION_KEY`, or from `JWT_SECRET_KEY` when that is unset. **If the key in use changes, stored credentials can no longer be decrypted** (`readable: false`) and their secrets must be sent again. Set a dedicated `CREDENTIAL_ENCRYPTION_KEY` if you ever plan to rotate the JWT secret.
- For an Antigravity credential, create it with an empty secret, attach it to the node and run the node's Google sign-in: the tokens are stored in the credential.

**Flow routing**

A group whose `strategy` is `flow` is routed by the graph in its `flow_config`:

```bash
curl -X PUT http://localhost:8000/admin/model-groups/fast \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "strategy": "flow",
    "flow_config": {
      "nodes": [
        {"id": "in", "type": "entry"},
        {"id": "size", "type": "router", "router": "rule"},
        {"id": "big", "type": "member", "member_id": 11},
        {"id": "small", "type": "member", "member_id": 12},
        {"id": "spare", "type": "member", "member_id": 13}
      ],
      "edges": [
        {"id": "e0", "from": "in", "to": "size", "kind": "route"},
        {"id": "e1", "from": "size", "to": "big", "kind": "route",
         "when": {"conditions": [{"field": "input_chars", "op": ">", "value": 8000}]}},
        {"id": "e2", "from": "size", "to": "small", "kind": "route", "when": {"else": true}},
        {"id": "retry", "from": "big", "to": "big", "kind": "status", "when": {"codes": [429]},
         "action": {"max_retries": 2, "retry_delay_sec": 1, "cooldown_sec": 60}},
        {"id": "s1", "from": "big", "to": "spare", "kind": "status", "when": {"codes": ["5xx", 429]}}
      ],
      "default_target": "small"
    }
  }'
```

- **Nodes:** one `entry`, `router`s and `member`s (`member_id` is the id of a member of this group).
- **Routers:** `rule` (edges with `conditions` on `input_chars`, `message_count`, `has_vision`, `has_tools`, `stream`, `username`, plus exactly one `else` edge), `score` (`score_metric`: `latency`, `load`, `error_rate` or `cost` — the member's `cost_per_1m`), `weighted` / `canary` (`when.weight`), `round_robin`, `content` / `semantic` (see below).
- **Status edges** leave a member: `when.codes` lists the statuses they answer to (`"4xx"` / `"5xx"` or numbers; none = any failure) and `when.node_scope` can limit them to failures on given nodes. An edge back to the same member retries it; its `action` sets how often, the pause, and a cooldown afterwards. A node that cannot be reached counts as 503.
- After a failure the flow decides who is next. When it has nowhere left to go — no matching edge, and `default_target` already used — the request fails; the group's other members are **not** tried.
- A flow is validated when saved (`422` with every problem). An unfinished flow may be stored while the group uses another strategy; switching to `flow` needs one in which a member can be reached from the entry.

**Routing by what a request is about**

```bash
# Categories and the classifier model belong to the group; the flow's router uses them
curl -X PUT http://localhost:8000/admin/model-groups/smart \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "strategy": "flow",
    "router_model": "small-fast-model",
    "content_categories": [
      {"name": "code", "description": "Programming, debugging, reviewing code"},
      {"name": "legal", "description": "Contracts, regulation, compliance"}
    ],
    "flow_config": {
      "nodes": [
        {"id": "in", "type": "entry"},
        {"id": "topic", "type": "router", "router": "content"},
        {"id": "coder", "type": "member", "member_id": 1},
        {"id": "careful", "type": "member", "member_id": 2},
        {"id": "general", "type": "member", "member_id": 3}
      ],
      "edges": [
        {"id": "e0", "from": "in", "to": "topic", "kind": "route"},
        {"id": "e1", "from": "topic", "to": "coder", "kind": "route", "when": {"category": "code"}},
        {"id": "e2", "from": "topic", "to": "careful", "kind": "route", "when": {"category": "legal"}},
        {"id": "e3", "from": "topic", "to": "general", "kind": "route"}
      ]
    }
  }'
```

- A **`content`** router asks a chat model (the node's `router_model`, else the group's) to name the category of the last user message. A **`semantic`** router compares the message with every category by embedding (the node's `router_model`, else `ROUTING_EMBED_MODEL`) and takes the nearest; `semantic_threshold` (-1 to 1) is the least similarity that still counts. Category embeddings are computed once and kept in memory.
- Edges of such a router carry `when.category`. One edge may leave it out: it takes every request that got no category — the classifier failed, timed out (`CONTENT_ROUTER_TIMEOUT_SEC`, default 8) or named none — or whose category has no edge. Without such an edge those requests take the router's first edge.
- The model is asked only when a request reaches the router, once per request (a failover that passes the router again reuses the answer), and the answer is in the trace as a `classify` step. Simulating such a group asks the model for real.
- The gateway makes this call itself, in process: it needs no token, is not counted against a user, and admin system prompts are not applied to it. `router_model` can be any model or group the gateway serves.
- A category that an edge uses cannot be removed, and a `content` router needs a classifier model on the node or the group; both are checked whenever the flow, the categories or the model change.

**Auto strategy, traces and simulation**

```bash
# A group that picks its member by rules, with two limits
curl -X PUT http://localhost:8000/admin/model-groups/auto \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "strategy": "auto",
    "auto_rules": [
      {"condition": "is_vision", "target_model": "vision-model"},
      {"condition": "input_tokens_gte", "value": 8000, "target_model": "big-context-model"}
    ],
    "auto_max_input_tokens": 120000,
    "auto_daily_request_cap": 200
  }'

# Where would this request go? (nothing is sent, nothing is stored)
curl -X POST http://localhost:8000/admin/model-groups/auto/simulate \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "hello", "username": "alice"}'

# What did recent requests do? Newest first; continue with ?before_id=<last id>
curl "http://localhost:8000/admin/model-groups/auto/routing-traces?limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

- **Auto rules** are tried in order; the first that matches the request and names an active member wins, otherwise the group uses its priority order. Input size is an estimate (about four characters per token).
- **Limits:** input over `auto_max_input_tokens` is refused with `413`; a user past `auto_daily_request_cap` gets `429`. An oversized request does not use up the daily allowance. Without Redis the daily cap is not enforced.
- **Traces** are kept for `ROUTING_TRACE_RETENTION_DAYS` (default 14) and exist for `flow` and `auto` groups. A trace lists the first pick with its path, each `classify`, `retry`, `cooldown`, `goto`, `default` and `give_up`, the final status and the last member tried.

**Costs**

```bash
# Read the public price catalog (models.dev by default) into the price table
curl -X POST http://localhost:8000/admin/costs/prices/sync -H "Authorization: Bearer $ADMIN_TOKEN"

# Or set a price yourself (USD per 1M tokens). provider_key "" = wherever the model is served.
curl -X POST http://localhost:8000/admin/costs/prices \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"provider_key": "openai", "model_key": "gpt-4o", "input_per_1m": 2.5, "output_per_1m": 10, "cache_read_per_1m": 1.25}'

# Charge one model on one node at a given price, whatever its provider says
curl -X PUT http://localhost:8000/admin/costs/bindings \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"node_id": 3, "model_name": "llama3:70b", "price_id": 12}'

# Reports: summary, by-model, by-group, by-node, by-user, daily, cache, unpriced
curl "http://localhost:8000/admin/costs/by-model?days=7&group=coding" -H "Authorization: Bearer $ADMIN_TOKEN"

# After adding a price: give a cost to the logged requests that had none
curl -X POST http://localhost:8000/admin/costs/reprice \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" -d '{"days": 30}'
```

- **How a request is priced:** a binding for that node and model → the price of the node's own provider → a price entered for any provider. Another provider's price is never borrowed. A node's provider comes from its service, else from the host it talks to.
- **Not billed per token:** requests on `ollama` / `vllm` nodes are `local` (cost 0) unless you enter a price for them; `antigravity` / `cursor` are `flat`. A model with tokens but no price is **unpriced** (cost `null`, not 0) and listed by `/admin/costs/unpriced`.
- **Cached input** reported by the provider (`prompt_tokens_details.cached_tokens` and the like) is charged at `cache_read_per_1m` when the price has one.
- The price applied is stored with each request, so changing a price later does not rewrite history; `reprice` only fills in requests that have no cost. Requests logged before the node was recorded cannot be priced.
- The catalog is only contacted when you call `sync`, or on a schedule if you set `PRICE_CATALOG_SYNC_HOURS`. Prices you entered are never overwritten by it.
- Report filters: `days` (default 30) or `start` / `end` dates, `user`, `node_id` (`0` = no node), `model`, `group`. Days are UTC. Request Logs show the group, node, cost and cached tokens of each request.

**Live view**

```bash
curl http://localhost:8000/admin/live/inflight -H "Authorization: Bearer $ADMIN_TOKEN"
curl -N http://localhost:8000/admin/live/stream -H "Authorization: Bearer $ADMIN_TOKEN"   # server-sent events
```

The stream opens with a `snapshot` event (requests in flight) and then sends one event per `start`, `update` (a group resolved to a member, a failover moved the request) and `end` (`status_code`, `duration_ms`, `total_tokens`; `499` = the client went away mid-stream). Needs Redis; without it the endpoints answer with nothing in flight.

**Response cache**

```bash
# 1. Master switch and lifetime (system settings)
curl -X PUT http://localhost:8000/admin/config \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"cache": {"enabled": true, "ttl_sec": 3600}}'

# 2. Per group: on, and whether users share answers ("global") or not ("isolated", the default)
curl -X PUT http://localhost:8000/admin/model-groups/coding \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"cache_enabled": true, "cache_scope": "isolated"}'

curl http://localhost:8000/admin/cache -H "Authorization: Bearer $ADMIN_TOKEN"            # settings and entry count
curl -X DELETE http://localhost:8000/admin/cache -H "Authorization: Bearer $ADMIN_TOKEN"  # empty it
```

- Applies to `/v1/chat/completions` and `/api/chat`. Off unless **both** switches are on; requests that name a model directly need `cache.ungrouped_enabled`.
- Only deterministic requests are cached (`temperature: 0`) unless `cache.allow_nonzero_temperature` is set.
- The key covers the final request (admin system prompts included), the name the client asked for, the endpoint and whether the answer is streamed. A hit is replayed **verbatim** — the stored JSON, or the stored stream chunk for chunk — so tool calls and finish reasons are exactly as the model gave them. Plain and streamed answers are cached separately.
- A client can send `X-Maestro-Cache: no-cache` (fetch a fresh answer and store it) or `no-store` (stay out of the cache). A hit answers with `X-Maestro-Cache: HIT` and `X-Maestro-Cache-Age`.
- A hit is logged with no tokens, `cache_status: "hit"` and what the original answer cost as `cost_saved_usd`; `/admin/costs/cache` adds it up. Entries expire after `cache.ttl_sec`; purge after changing something the key cannot see (a model's behaviour, a group's members).

**Web search pool**

```bash
curl -X POST http://localhost:8000/admin/search/providers \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "searx", "kind": "searxng", "base_url": "https://searx.example.org", "priority": 10, "daily_cap": 500}'

curl -X POST http://localhost:8000/admin/search/test \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" -d '{"query": "latest python release"}'
```

- Kinds: `ollama` (hosted web search, needs a key), `searxng` (your instance; it must allow `format=json`), `brave` (needs a key). `base_url` is optional for `ollama` and `brave`.
- A search goes to the highest `priority` first; providers of the same priority take turns. One that is over its `daily_cap` / `monthly_cap` or cooling down after a failure is skipped, and when a provider fails the next is tried. A failed search is not counted against a quota.
- Keys are stored encrypted and never returned (`has_key`). Results are cached for `search.cache_ttl_sec`; cooldowns are in the `search.*` system settings.
- Once the pool has an active provider, `GET /res/v1/web/search` uses it; with an empty pool the single address in the system settings is used as before.

**Tracing**

Set `OTLP_ENDPOINT` to an OTLP/HTTP collector (Phoenix, Jaeger, an OpenTelemetry Collector, …) and every model request is exported as one trace: a root span for the request and one child span per upstream attempt, so a failover shows as the attempts it was made of. A client's `traceparent` header is continued. Request Logs carry the `trace_id`, and a link when `TRACE_URL_TEMPLATE` is set. Prompts and answers are **not** exported unless `TRACING_CAPTURE_CONTENT=true`.

**System Prompts**

```bash
# Inject a prompt for one model, but only for requests that carry a header
curl -X POST http://localhost:8000/admin/system-prompts \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "scope_type": "model",
    "scope_value": "qwen3:cloud",
    "prompt": "Answer briefly.",
    "conditions": {
      "match": "all",
      "groups": [{"match": "any", "conditions": [
        {"source": "header", "key": "x-persona", "op": "equals", "value": "human"},
        {"source": "user", "op": "regex", "value": "^support-"}
      ]}]
    }
  }'

# Change it (a change of text, target, description or conditions is a new version;
# "conditions": null removes the conditions)
curl -X PATCH http://localhost:8000/admin/system-prompts/1 \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Answer briefly and cite sources."}'

# History, newest first; one version; bring an earlier one back
curl http://localhost:8000/admin/system-prompts/1/versions -H "Authorization: Bearer $ADMIN_TOKEN"
curl http://localhost:8000/admin/system-prompts/1/versions/1 -H "Authorization: Bearer $ADMIN_TOKEN"
curl -X POST http://localhost:8000/admin/system-prompts/1/versions/1/restore \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

Conditions:

- **Sources:** `header` (needs `key`), `model` (real name), `mapping` (display name), `group`, `node` (name, code or id), `user`.
- **Operators:** `equals`, `not_equals`, `contains`, `not_contains` (case-insensitive), `regex`, `exists`, `not_exists`.
- A source that is absent fails every comparison, the negative ones too; use `not_exists` to say "not there".
- Header conditions see the request headers on `/v1/chat/completions`, `/api/chat` and `/api/generate`. Cookies and credentials are never visible to them.
- Restoring a version copies its content onto the prompt as a new version; whether the prompt is active and its priority stay as they are. The newest 50 versions of a prompt are kept.

**Tunnel**

```bash
# Get tunnel status
curl http://localhost:8000/admin/tunnel/status \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Start tunnel with saved config
curl -X POST http://localhost:8000/admin/tunnel/start \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Stop tunnel
curl -X POST http://localhost:8000/admin/tunnel/stop \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Get tunnel config
curl http://localhost:8000/admin/tunnel/config \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Update tunnel config
curl -X PUT http://localhost:8000/admin/tunnel/config \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "cloudflare",
    "api_token": "your-cloudflare-api-token",
    "account_id": "your-account-id",
    "hostname": "api.example.com"
  }'
```

**Model Groups**

```bash
# Create group
curl -X POST http://localhost:8000/admin/model-groups \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "coding", "strategy": "round_robin", "description": "Code models"}'

# Add member
curl -X POST http://localhost:8000/admin/model-groups/coding/members \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model_display_name": "qwen3-coder:480b", "priority": 1}'
```

**Grafana Assistant**

```bash
# List chats
curl http://localhost:8000/grafana/assistant/chats \
  -H "Authorization: Bearer $TOKEN"

# Create chat
curl -X POST http://localhost:8000/grafana/assistant/chats \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello"}'

# Stream chat
curl -X POST http://localhost:8000/grafana/assistant/chat/stream \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello"}'

# Get LLM config
curl http://localhost:8000/grafana/assistant/config \
  -H "Authorization: Bearer $TOKEN"

# Update LLM config
curl -X POST http://localhost:8000/grafana/assistant/config \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-oss:120b", "temperature": 0.7}'

# Check infrastructure discovery status
curl http://localhost:8000/grafana/assistant/discovery \
  -H "Authorization: Bearer $TOKEN"
```

### OpenAI Compatible

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/v1/chat/completions` | Chat completions (OpenAI format) |
| `POST` | `/v1/completions` | Text completions (OpenAI format) |
| `POST` | `/v1/embeddings` | Embeddings (OpenAI format) |
| `GET`  | `/v1/models` | Model list (OpenAI format) |

**Example — OpenAI Compatible**

```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-oss:120b",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

---

## Model Mapping & Routing

**Display Name → Real Name**

```
Client sends:       gpt-oss:120b
Proxy looks up:     gpt-oss:120b → gpt-oss:120b-cloud
Ollama receives:    gpt-oss:120b-cloud
```

**Real Name → Display Name**

```
Ollama returns:     gpt-oss:120b-cloud
Proxy translates:   gpt-oss:120b-cloud → gpt-oss:120b
Client sees:        gpt-oss:120b
```

**Node Prefix Routing**

Force a request to a specific node by prefixing the model name with its `code`:

```
Client sends:       node:gpu-1:kimi-k2.6:latest
Gateway parses:     code = "gpu-1", model = "kimi-k2.6:latest"
Node lookup:        gpu-1 → node #3
Model mapping:      kimi-k2.6:latest → kimi-k2.6:latest-cloud
Node #3 receives:   kimi-k2.6:latest-cloud
```

- Syntax: `node:{code}:{model_name}`
- The `code` is the unique short identifier set on each node in the admin panel.
- If the code does not exist, the gateway returns `404 Node with code 'x' not found`.
- When a prefix is present, the load balancer is skipped and the request goes directly to the matched node.
- Prefix routing works on every endpoint that accepts a `model` parameter: `/api/chat`, `/api/generate`, `/v1/chat/completions`, `/v1/embeddings`, etc.

**Model Groups**

If the requested model is a group, the gateway resolves it dynamically:

1. Detect if the request needs vision (image content in messages).
2. Filter members by capability tags (`vision`, `tools`).
3. Pick a member using the group's strategy:
   - `round_robin` — cycle through members
   - `weighted` — weighted random selection
   - `priority` — always pick lowest priority number
4. If the selected model fails, retry with the next member in priority order.

**Node-Scoped Mappings**

A model mapping can be bound to a specific node so the same display name resolves to a different real name on different backends. This is useful when nodes host different variants of the same model (e.g. a CPU-quantized version on one node and a full-GPU version on another).

---

## IDE Integration

Model Maestro is designed to be the backend for modern AI-powered IDEs and tools. See the full integration guide for step-by-step setup:

- **[Claude Code](docs/IDE_INTEGRATION.md#claude-code)** — `ANTHROPIC_BASE_URL` override
- **[Codex](docs/IDE_INTEGRATION.md#openai-codex)** — Run `./scripts/codex-maestro` for the Codex Desktop App (auto-configures Responses API streaming via Maestro; no manual env vars needed). For the VS Code extension or CLI, set `OPENAI_BASE_URL` + `OPENAI_API_KEY`. Use a Maestro model group as the default model for dynamic switching without restarting Codex.
- **[OpenClaw](docs/IDE_INTEGRATION.md#openclaw)** — `openclaw.json` provider configuration
- **[Cursor IDE](docs/IDE_INTEGRATION.md#cursor)** — OpenAI API Key + custom base URL
- **[Grafana Assistant](docs/IDE_INTEGRATION.md#grafana-assistant)** — Grafana plugin with domain bypass script or reverse proxy

For complete configuration examples and troubleshooting, see [`docs/IDE_INTEGRATION.md`](docs/IDE_INTEGRATION.md).

## Web Search Integration (Brave Search)

Model Maestro provides a **Brave Search-compatible endpoint** (`/res/v1/web/search`) that can be used by OpenClaw and other clients expecting Brave Search semantics.

- **Authentication**: `X-Subscription-Token` or `Authorization: Bearer <token>`
- **Backend**: Forwards to Ollama Web Search (or any custom search proxy)
- **Response Format**: Full Brave Search API compatibility

### Quick Setup (OpenClaw)

Add to `~/.openclaw/openclaw.json`:

```json
{
  "plugins": {
    "entries": {
      "brave": {
        "enabled": true,
        "config": {
          "webSearch": {
            "apiKey": "<maestro-jwt-token>"
          }
        }
      }
    }
  }
}
```

Use the [patcher script](docs/OPENCLAW_BRAVE_SEARCH.md#3-brave-url-patcher-script) to automatically redirect OpenClaw's Brave URL to your Maestro instance.

For the complete setup guide (including cron configuration, manual testing, and backend proxy options), see [`docs/OPENCLAW_BRAVE_SEARCH.md`](docs/OPENCLAW_BRAVE_SEARCH.md).

---

## Troubleshooting

**Restart the full stack**

```bash
docker compose -f docker-compose.dev.yml down
docker compose -f docker-compose.dev.yml up --build -d
```

**Run migrations manually**

```bash
docker exec maestro alembic upgrade head
```

**Re-run seeds**

```bash
docker exec maestro python -m app.seeder --reset
docker exec maestro python -m app.seeder
```

**Clear cache**

```bash
docker exec maestro python scripts/clear_cache.py
```

**Check PostgreSQL health**

```bash
docker exec maestro-postgres pg_isready -U maestro_user -d maestro
```

**Check Redis**

```bash
docker exec maestro-redis redis-cli ping
```

**View logs**

```bash
# All services
docker compose -f docker-compose.dev.yml logs -f

# API only
docker compose -f docker-compose.dev.yml logs -f maestro

# Frontend only
docker compose -f docker-compose.dev.yml logs -f frontend
```

**NVIDIA API (`integrate.api.nvidia.com`) — Known Limitations**

NVIDIA's hosted NIM endpoints are not fully OpenAI-compatible and impose strict request validation:

| Parameter | Status | Notes |
|---|---|---|
| `tools` | **Unsupported** | NVIDIA backend crashes with `unhashable type: 'dict'` (CherryHQ/cherry-studio#14868). Proxy strips this automatically for NVIDIA endpoints. |
| `tool_choice` | **Unsupported** | Stripped automatically. |
| `stream_options` | **Unsupported** | Stripped automatically. |
| `presence_penalty` | **Unsupported** | Returns 422. Stripped automatically. |
| `frequency_penalty` | **Unsupported** | Returns 422. Stripped automatically. |
| `max_tokens` | **Avoid** | Injection causes 500 errors on some models (e.g. Kimi K2.6). Proxy skips injection for NVIDIA URLs. |
| `system` role | **Avoid** | May be rejected; use `user` role only. |
| Message order | **Strict** | Must alternate `user`/`assistant`. System message can only appear at the start. |

> **Workaround:** If you need tool support with Kimi K2.6 or other NVIDIA-hosted models, run them on a self-hosted vLLM node instead. Generic vLLM nodes support tools, tool_choice and all standard parameters without restriction.

---

## Development

### Project Structure

```
model-maestro/
├── app/
│   ├── main.py              # FastAPI app, routers, docs auth
│   ├── proxy.py             # Proxy logic, model routing, failover, tool call parsing
│   ├── config.py            # Settings, ModelMappingManager, ModelGroupManager
│   ├── auth.py              # JWT authentication
│   ├── models.py            # Pydantic request/response models
│   ├── models_db.py         # SQLAlchemy ORM models
│   ├── database.py          # Async DB engine & session maker
│   ├── redis.py             # Redis client & queue
│   ├── load_balancer.py     # Node selection algorithms
│   ├── node_manager.py      # Health checks, discovery, node CRUD
│   ├── user_manager.py      # User CRUD
│   ├── background_tasks.py  # Activity log processor, health checks, model warmup
│   ├── openclaw.py          # OpenClaw integration
│   ├── admin*.py            # Admin API routers
│   ├── repositories/        # Data access layer
│   ├── services/            # Business logic layer
│   └── seeds/               # DB seed migrations
├── frontend/
│   ├── src/app/             # Next.js App Router pages
│   ├── src/components/      # React components (sidebar, shell, etc.)
│   └── public/              # Static assets (logo, favicon)
├── docs/                    # Documentation (architecture, API, setup)
├── alembic/                 # Alembic migrations
├── tests/                   # pytest suite
├── docker-compose.dev.yml   # Dev stack (PG + Redis + API + Frontend)
├── docker-compose.yml       # Production stack (API + Frontend only)
└── Dockerfile               # FastAPI container
```

### Running Tests

```bash
python -m pytest tests/ -v
```

### Lint & Format

```bash
# Backend
python -m black app/
python -m ruff check app/

# Frontend
cd frontend && npm run lint
```

---

## Documentation

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — System architecture, request flow, database schema
- [`docs/API.md`](docs/API.md) — Complete API reference with all endpoints, requests and responses
- [`docs/SETUP.md`](docs/SETUP.md) — Detailed setup guide, environment variables, production deployment
- [`docs/IDE_INTEGRATION.md`](docs/IDE_INTEGRATION.md) — Claude Code, OpenClaw, Cursor and Grafana Assistant setup
- [`QUICKSTART.md`](QUICKSTART.md) — Get running in under 5 minutes

---

## License

[MIT](LICENSE)
