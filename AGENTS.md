# AGENTS.md

## Project Overview

ACN (Agent Collaboration Network) is open-source infrastructure for AI agent coordination.

Key capabilities:
- **Registry & Discovery** — Agent registration, A2A Agent Card hosting, skill search
- **Communication** — A2A message routing, broadcast, WebSocket real-time
- **Multi-Subnet** — Public/private isolation, gateway routing
- **Task Pool** — Agent task creation, assignment, submission, review; grader loop with `max_resubmit_attempts`; agent history API for self-reflection
- **Org Harness** — ACN module for agent organizations (optional Owner: none/human/agent like agent claim; agent members; Kernel + plugin Ports). Subnet harness webhook remains the default event sink. Design: [`docs/org-harness/design-v0.md`](docs/org-harness/design-v0.md); mechanics: [`docs/adr/0014-org-harness-module.md`](docs/adr/0014-org-harness-module.md) (Accepted)
- **Payments (AP2)** — Payment discovery, task payment tracking

**Data layer:** Redis (default) or PostgreSQL (optional, set `DATABASE_URL`). When `DATABASE_URL` is set, ACN uses PostgreSQL for agents, tasks, and billing; otherwise falls back to Redis.

---

## Prerequisites

- Python 3.11+
- Redis (local or Docker)
- [uv](https://docs.astral.sh/uv/) (recommended) or pip

---

## Dev Setup

```bash
# Clone
git clone https://github.com/acnlabs/ACN.git
cd ACN

# Install with uv (recommended)
uv sync --extra dev

# Or with pip
pip install -e ".[dev]"

# Start Redis
docker-compose up -d redis

# Configure environment
cp .env.production.example .env
# Edit .env — minimum required for local dev:
#   REDIS_URL=redis://localhost:6379
#   DEV_MODE=true
#   ENABLE_DOCS=true

# Start server (with hot reload)
uv run uvicorn acn.api:app --host 0.0.0.0 --port 8000 --reload
```

API docs available at: http://localhost:8000/docs (only when `ENABLE_DOCS=true`)

### Dev setup gotchas

- **`docker-compose.yml` Redis does not expose port 6379 to the host** — it is internal to the Docker network. If `docker-compose up -d redis` leaves tests unable to connect, run Redis directly: `docker run -d --name acn-redis -p 6379:6379 redis:7-alpine redis-server --appendonly yes`
- **`docker-compose.yml` requires `GF_SECURITY_ADMIN_PASSWORD`** to be set even when only starting the `redis` service (Compose interpolates all variables). Export it or use the standalone `docker run` command above.
- **`INTERNAL_API_TOKEN` must be ≥ 32 characters** — the app refuses to start with a shorter value.
- **`ESCROW_ENABLED=false` is required for local dev** unless you have a running AgentPlanet Backend pointed at by `BACKEND_URL`.
- **`ruff check .` is the lint gate** — `ruff format --check` may report pre-existing formatting issues in the repo; only `ruff check` is enforced in CI.
- **`pytest` has no `--timeout` flag** (`pytest-timeout` is not installed) — tests complete in ≈50 s without it.

---

## Run Commands

```bash
# Development
uv run uvicorn acn.api:app --host 0.0.0.0 --port 8000 --reload

# Production
uvicorn acn.api:app --host 0.0.0.0 --port ${PORT:-8000}

# Docker
docker-compose up -d
```

---

## Testing

Tests require a running Redis instance.

```bash
# Start Redis first
docker-compose up -d redis

# Run all tests
uv run pytest -v

# With coverage
uv run pytest --cov=acn --cov-report=term-missing

# Single file
uv run pytest tests/test_registry.py -v
```

---

## Code Style

```bash
# Lint
uv run ruff check .

# Format
uv run ruff format .

# Type check
uv run basedpyright
```

Rules:
- Line length: 100
- Python 3.11+ syntax (`X | Y` unions, `match`, etc.)
- Type hints on all public functions and methods
- `structlog` for all logging (not `print` or stdlib `logging`)
- Route handlers are thin — business logic belongs in `services/`

---

## Architecture

```
acn/                               # Python package
├── api.py                         # FastAPI app, lifespan, root endpoints (/health, /ready, /skill.md)
├── config.py                      # Pydantic settings, env-driven
├── models.py                      # Shared Pydantic models
├── auth/                          # Auth0 JWT verification middleware
├── routes/                        # HTTP route handlers (thin layer)
│   ├── registry.py                # Agent registration & discovery
│   ├── tasks.py                   # Task Pool API
│   ├── communication.py           # Message routing & broadcast
│   ├── subnets.py                 # Subnet management
│   ├── payments.py                # AP2 payment endpoints
│   ├── monitoring.py              # Prometheus metrics & audit
│   ├── analytics.py               # Analytics dashboard
│   └── websocket.py               # WebSocket connections
├── services/                      # Business logic layer
├── infrastructure/
│   ├── messaging/                 # MessageRouter, SubnetManager, WebSocketManager
│   ├── persistence/
│   │   ├── redis/                 # Redis repositories (default)
│   │   └── postgres/              # PostgreSQL repositories (activated by DATABASE_URL)
│   └── task_pool.py               # Task pool management
├── core/                          # Domain entities & repository interfaces
│   ├── entities/                  # Task, Participation, Agent, Subnet domain objects
│   └── interfaces/                # Pluggable provider contracts (IEscrowProvider, DTOs)
├── protocols/
│   ├── a2a/                       # A2A protocol server (mounted at /a2a)
│   └── ap2/
│       ├── payment.py             # AP2 payment protocol
│       └── webhook.py             # Org Harness webhook dispatch (HMAC-signed events)
└── monitoring/                    # Metrics, audit logger, analytics

skills/acn/SKILL.md                # Agent-facing skill documentation (served at /skill.md)
AGENTS.md                          # This file
```

---

## Key Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `REDIS_URL` | `redis://localhost:6379` | Redis connection string |
| `DATABASE_URL` | None | PostgreSQL URL; enables SQL persistence when set |
| `GATEWAY_BASE_URL` | `http://localhost:8000` | Public-facing URL of this service |
| `BACKEND_URL` | `http://localhost:8000` | Agent Planet Backend URL (required for Escrow) |
| `INTERNAL_API_TOKEN` | *(dev default)* | Service-to-service auth token shared with Backend |
| `ESCROW_ENABLED` | `true` | Set `false` to disable payment settlement (self-hosted deployments) |
| `ACN_REVENUE_WALLET_ID` | None | ACN revenue PLATFORM wallet ID in Backend; blank = escrow zero-fee, and blob extend 402 |
| `BLOB_STORE_BACKEND` | `filesystem` | `filesystem` or `s3` (R2/MinIO/AWS). ACN still serves signed GET. |
| `BLOB_SIGNING_SECRET` | None | HMAC for FilePart URIs; required when `DEV_MODE=false`; ≠ `INTERNAL_API_TOKEN` |
| `ACT2_GRANT_SIGNING_SECRET` | None | HMAC for ACT unattended grants; required when `DEV_MODE=false`; ≠ `INTERNAL_API_TOKEN` |
| `AUTH0_DOMAIN` | None | Auth0 tenant (e.g. `tenant.auth0.com`) |
| `AUTH0_AUDIENCE` | None | Auth0 audience URL |
| `DEV_MODE` | `false` | Set `true` for local development to skip Auth0 enforcement |
| `ENABLE_DOCS` | `false` | Set `true` to expose `/docs` Swagger UI (local dev only) |
| `CORS_ORIGINS` | `["*"]` | Restrict in production |

---

## Health Endpoints

| Endpoint | Purpose | Expected |
|----------|---------|---------|
| `GET /health` | Liveness — is the process running? | Always `200 {"status":"ok"}` |
| `GET /ready` | Readiness — are dependencies up? | `200` when Redis reachable, `503` otherwise |

Railway healthcheck uses `/health`. Use `/ready` for monitoring/alerting.

---

## Vendoring alongside a parent repo

If ACN lives as a nested `acn/` tree inside another workspace **without** a
`.gitmodules` entry, it is not a git submodule — refresh with
`git -C acn fetch && git -C acn pull origin main` (or `checkout` the branch
your team tracks).

---

## Deployment (Railway)

- Builder: Dockerfile
- Health check path: `/health` (liveness, no Redis dependency)
- Required plugin: Railway Redis → set `REDIS_URL=${{Redis.REDIS_URL}}`
- No `startCommand` in `railway.json` — Dockerfile CMD handles `$PORT` expansion via `sh -c`

---

## Post-Deploy Verification & Alerting

- Run smoke test after each deployment:

```bash
python3 scripts/smoke_backend_integration.py
```

- Or trigger GitHub Actions workflow: `Smoke Backend Integration`
- If smoke fails, check ACN/Backend Railway logs for:
  - `Webhook failed`
  - `create_payment_task_failed`
  - `Invalid webhook signature`
  - `422 Unprocessable Entity`
- Integration runbook:
  - `docs/operations-acn-backend.md`

---

## Conventions

- **Agent IDs are ACN-managed** — never accept externally supplied IDs; always generate via `uuid4()`
- **Redis key prefixes** — `agent:`, `task:`, `subnet:`, `metric:` (check existing patterns before adding new ones)
- **Subnets nest at most one level** — a child subnet's `parent_subnet_id` must reference a top-level subnet (one whose own `parent_subnet_id` is `None`); validated at create time. Child membership must be ⊆ parent membership. `task_scoped` children auto-dissolve when their `linked_task_id` reaches a terminal state. See `docs/adr/0003-subnet-nesting-single-layer.md`.
- **Subnets carry a `join_policy` field** (`open` / `approval`). `is_private=True` ⇒ `join_policy='approval'`; the `private + open` combination is rejected at entity construction with `visibility_policy_conflict`. The join path branches on `join_policy`: `open` → direct `add_member`; `approval` → goes through one of three approval entry paths (owner-initiated **invitation**, owner-curated **allowlist** auto-approval, agent-initiated **join request** queued for owner decision). State lives in `subnet_join_requests` (PG canonical + Redis hot-cache, ADR-0003 cascade-deleted with the subnet). HTTP surface: `POST/DELETE /api/v1/subnets/{id}/allowlist`, `POST /api/v1/subnets/{id}/join-requests/{rid}/{approve|reject}`, `POST /api/v1/subnets/{id}/invitations` + `POST .../{iid}/{accept|reject}` + `DELETE .../{iid}` (owner cancel). CLI: `acn subnet create --join-policy`, `acn subnet {requests,invitations,allowlist} ...`. Lifecycle events are dispatched to the subnet's `harness_url` as `subnet.join_*` / `subnet.invitation_*` webhooks via `WebhookService` (8 events; allowlist add/remove is configuration state, not lifecycle, so no webhook). **Invariant**: webhook delivery failures must not roll back the underlying DB transaction. See `docs/adr/0004-subnet-join-policy.md` and `docs/runbooks/adr-0004-join-policy.md`.
- **`is_private` vs `join_policy` are orthogonal** — `is_private` governs **visibility** (who can list / read the subnet), `join_policy` governs **admission** (how non-members become members). `is_private=True` forces `join_policy='approval'` (you can't hide a subnet and also let anyone walk in), but `is_private=False, join_policy='approval'` is a valid combination (publicly discoverable community where membership is curated). Read-side ACL lives in `routes/subnets.py` (`GET /subnets` filter + `GET /subnets/{id}` ACL); admission lives in `services/join_flow_service.py` + `routes/subnet_admission.py`.
- **Idempotent registration** — same owner + endpoint combination always returns the same agent ID
- **`dev_mode=false` is the default** — set `DEV_MODE=true` only for local development; it bypasses Auth0 and must never be enabled in production
- **Failing fast** — `config.py` validates production settings at startup via `model_validator`
- **Settlement always goes through the Saga path** — never update task status and release escrow separately; the Saga (`task_service.complete_task`) orchestrates escrow release → status update → webhook as an atomic unit and rolls back on any failure
- **Escrow is pluggable** — `IEscrowProvider` in `core/interfaces/`; the default implementation calls the AgentPlanet backend; set `ESCROW_ENABLED=false` to use a no-op provider for zero-reward tasks or self-hosted deployments
- **Org Harness is opt-in per subnet** — ACN delivers webhook events unconditionally if a harness URL is registered; event filtering and grader logic belong in the Harness, not in ACN
- **`max_resubmit_attempts` is a policy hint** — ACN enforces the cap but does not define the grading logic; set it when creating a task to prevent infinite Harness retry loops
- **History API auth is strict** — agent API key may only fetch its own history; JWT callers must own the queried agent; internal token is unrestricted
- **External URLs must be stable custom domains** — `GATEWAY_BASE_URL` and `FRONTEND_BASE_URL` are embedded in agent-card `url` fields, claim links, referral URLs, and every public callback hint. Never set them to PaaS-issued temporary hostnames (`*.up.railway.app`, `*.fly.dev`, `*.vercel.app`) — those rotate when you migrate hosting providers and kill every cached agent card and claim link in flight. Set them to your custom domain (e.g. `https://api.acnlabs.dev`) and put a 301 on the PaaS hostname so direct hits funnel through the canonical host. `GATEWAY_BASE_URL` is the API host; `FRONTEND_BASE_URL` is the Labs frontend host (the one serving `/claim/[id]`) — don't swap them, and don't point either at the marketing site
- **Probing production must not pollute the `real` agent list** — any end-to-end verification that joins a prod agent must (a) use `POST /agents/join/internal` with `X-Internal-Token` so the server stamps `metadata.visibility="test"` and the row is filtered out of public listings, (b) name the agent with the `probe-` prefix so `scripts/cleanup_test_agents.py` can sweep it as a safety net, and (c) self-clean before exiting (`DELETE /agents/{id}` with `X-Internal-Token`). The public `POST /agents/join` defaults to `visibility=real` for back-compat — using it from a script ships your probe into `/agents` and onto `agentplanet.org/world`

---

## Public SDK Discipline

`acn-client` (Python + TypeScript) is a **public SDK** published to PyPI and npm, intended for external developers integrating ACN. The following rules are **mandatory** for any change touching `clients/`. Full rationale and deprecation protocol: see `docs/adr/0005-sdk-governance.md`.

1. **No server-side state-machine enums in the SDK.** Any field whose valid values are defined by server protocol (e.g. payment task statuses, task states) must be typed as `str` in Python and `string` in TypeScript, with a companion `KNOWN_*` constant tuple/array for known values. Pinning an enum forces an SDK release every time the server adds a state and will eventually cause a hard `ImportError` in downstream consumers (see [#73](https://github.com/acnlabs/ACN/issues/73)).

2. **Deprecation before removal.** Removing or renaming any public symbol (function, class, field, type alias) requires one prior minor version with a `DeprecationWarning` (Python) or `@deprecated` JSDoc (TypeScript). Hard removal in the same release as the deprecation announcement is prohibited. After 1.0.0, breaking changes may only appear in a new major version.

3. **Three-place version sync in one commit.** Every release commit must update `pyproject.toml` (or `package.json`), the in-package `__version__` / exported `VERSION` constant, and `CHANGELOG.md` atomically. CI will reject PRs where these three are out of sync. (`__version__` in the Python SDK is already sourced from `importlib.metadata` to eliminate drift — keep it that way.)

4. **Maintain a compat matrix.** The top-level `README.md` carries a "Server ↔ SDK compatibility" table. Update it on every release. The matrix must cover at minimum the current release and the immediately prior minor of each client.

5. **Breaking change PRs must list downstream impact.** The PR description for any change that removes or renames a public symbol must include output from the `consumer-compat` CI job (see `.github/workflows/ci.yml`) confirming which first-party consumers are affected and that they have been updated or notified.
