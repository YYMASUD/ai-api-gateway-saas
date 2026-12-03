# ai-api-gateway-saas

A production-grade AI API gateway sold as a SaaS. Users sign up, buy credits,
create API keys, and call an **OpenAI-compatible** endpoint (`POST /v1/chat/completions`)
that proxies to upstream models. The gateway owns authentication, per-request
credit reservation and settlement, rate limiting, spend caps, usage metering,
payments, and an operator console; the model proxy (LiteLLM) stays stateless.

The repository is a monorepo: a Next.js dashboard, a FastAPI gateway,
an ARQ background worker, infrastructure as code, and the CI/CD that ships them.

Everything runs locally with Docker Compose. **Local defaults are local-only:**
LiteLLM ships with an empty `model_list` and one zero-priced `gateway-default`
pricing row, so real inference returns `502 upstream_error` with a full
reservation refund until a provider is approved. Blank Stripe variables disable
billing (`503` on checkout, `400` on unsigned webhooks).

## Features

**Inference gateway**

- OpenAI-compatible `POST /v1/chat/completions` with streaming (SSE) and non-streaming responses
- `GET /v1/models` limited to enabled `model_pricing` rows
- OpenAI-style error envelope (`error.type`, `error.code`, `error.param`) and request IDs
- Request-size and output-token caps, upstream timeouts, connection reuse
- `Idempotency-Key` support so SDK retries are billed once (`X-Request-ID` as fallback)

**Billing and credits**

- Append-only ledger in microcredits; **$1 = 1 credit** (1 cent = 10,000 microcredits)
- Reserve estimated cost before the upstream call, settle to actual usage, refund the difference
- Full refund on upstream failure, partial charge for tokens already produced on client disconnect
- Per-user monthly spend cap (settled spend **and** open holds), streamed-window caps on requests and concurrency
- Stripe Checkout for credit packs; credits are granted only by the worker, idempotently per event
- Stripe webhooks verified against the raw body, stored exactly once, retried safely

**Accounts and security**

- Email/password registration and login, HS256 JWT access tokens, Argon2id password hashing
- API keys shown once, stored as peppered SHA-256 hashes, with scopes, 60-second auth cache and immediate purge on revoke/suspend/delete
- GDPR `GET /account/export` and `DELETE /account`
- Audit log for every admin and key mutation; structured logs with redaction

**Operations**

- Admin API (11 routes): overview, user search/detail, suspend/reactivate, spend caps, credit adjustments, key revocation, audit log, global spend circuit breaker
- Operator console at `/admin` in the web app
- Prometheus metrics on a bearer-token `/metrics`; Sentry and OTLP tracing with PII scrubbing
- Background worker: reservation expiry, hourly usage rollups, daily reconciliation, low-credit alerts, optional Resend email
- Prometheus alert rules, a load-test script, and a database restore drill

**Delivery**

- Terraform for AWS (VPC, ECS Fargate, RDS, ElastiCache, ALB, ECR, Secrets Manager, CloudWatch alarms)
- Tag-triggered deployment over GitHub OIDC, with migrations, rolling ECS update and an ALB smoke test

## Architecture

```text
Browser / API clients
        |                    |  (dashboard only)
        v                    v
+----------------+   +----------------+
|   Next.js web  |   |    FastAPI     |
|  :3000 (local) |   | :8000 (local)  |
+----------------+   +----------------+
        |                    |
        |                    +------> LiteLLM (private, :4000, master key)
        |                    |              |
        |                    |              +--> upstream model providers
        |                    +------> PostgreSQL 16 (private)
        |                    +------> Redis 7, AOF (private)
        |                    |
        +--------------------+------> FastAPI only (no DB/Redis/LiteLLM creds)

                     private Docker network: backend
```

Hard boundaries:

- Only `web` (3000) and `api` (8000) publish host ports; both bind to `127.0.0.1` in the local stack.
- `postgres`, `redis`, `litellm`, and `worker` have **no published ports**. There is exactly one network, `backend`.
- Next.js holds **no** provider keys and no Postgres/Redis/LiteLLM credentials. It talks to FastAPI only.
- Only FastAPI calls LiteLLM, using `LITELLM_MASTER_KEY` from the environment. LiteLLM runs **stateless** (no database, no virtual keys); FastAPI/PostgreSQL owns authentication, billing, spend caps, and usage metering.
- Upstream provider credentials are injected into the LiteLLM container from a secrets manager and referenced as `os.environ/<NAME>` in `infra/litellm/config.yaml`. They are never committed and never given to web/API/worker.
- All secrets come from environment variables or a secrets manager. `.env.example` is blank by design.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for details and [docs/SECURITY.md](docs/SECURITY.md) for the threat model.

## Request lifecycle: `POST /v1/chat/completions`

1. **Size cap** — `Content-Length` and the buffered body must fit `MAX_REQUEST_BYTES` (`413 request_too_large`).
2. **Schema and allowlist** — the payload must be valid chat shape and the model must be an enabled `model_pricing` row (`400`, `404 model_not_found`).
3. **API key auth** — `Authorization: Bearer sk_live_…`; revoked, suspended, or scoped-out keys are rejected (`401`, `403 insufficient_scope`).
4. **Abuse controls** — per-key request rate and in-flight concurrency, both Redis-backed and fail-open (`429 rate_limit_exceeded`), plus the platform-wide daily spend breaker (`503 global_spend_cap_reached`).
5. **Reservation** — estimate prompt tokens + `max_tokens × price`, then, in one transaction with the user row locked, check available credits and the monthly cap and write a hold (`402 insufficient_credits`, `402 monthly_spend_cap_exceeded`).
6. **Upstream call** — forward to LiteLLM with the model's timeout; stream chunks through to the client when `stream: true`.
7. **Settle or refund** — settle the hold to the true cost on success; refund in full on upstream failure; on client disconnect, charge only tokens already produced.
8. **Usage event** — one idempotent `usage_events` row per request with tokens, cost, latency, model, and status (`success`, `partial`, `error`).

Reservations expire after `RESERVATION_TTL_SECONDS` (default 900) and are released by the worker if a request never settles.

## Data model

| Table | Purpose |
| --- | --- |
| `users` | Account, role (`user`/`admin`), status (`active`/`suspended`), password hash, Stripe customer id, monthly spend cap |
| `api_keys` | Key metadata, peppered hash, prefix, scopes, `last_used_at`, revocation timestamp |
| `credit_balances` | One wallet per user: total unspent balance and amount currently reserved |
| `credit_ledger` | Append-only movements (grant, settle, refund, adjustment) with idempotency keys |
| `credit_reservations` | Open/settled/released holds per request, with expiry |
| `usage_events` | Per-request model, tokens, cost, latency, status, error code |
| `usage_rollups` | Hourly per-user/per-model aggregates written by the worker |
| `payments` | Stripe checkout sessions/events and the credits they grant |
| `webhook_events` | Raw Stripe events, unique by `stripe_event_id`, with processing state |
| `audit_logs` | Actor, action, target, IP, and redacted metadata for every mutation |
| `model_pricing` | Allowed models, prices per token, enabled flag |

`credit_balances.balance` always equals `sum(credit_ledger.amount_microcredits)`; the daily reconciliation job checks this and the other invariants without writing accounting data.

## API surface

Inference (API key):

| Method | Path | Notes |
| --- | --- | --- |
| `POST` | `/v1/chat/completions` | Streaming and non-streaming; honours `Idempotency-Key` |
| `GET` | `/v1/models` | Enabled models only |

Accounts (JWT unless noted):

| Method | Path | Notes |
| --- | --- | --- |
| `POST` | `/auth/register`, `/auth/login` | Public |
| `GET` | `/auth/me` | Current profile |
| `GET` | `/dashboard/credits` | Balance and reserved amount |
| `GET` | `/dashboard/credits/ledger` | Cursor-paginated ledger |
| `GET`/`POST` | `/dashboard/keys` | List metadata / create (plaintext returned once) |
| `DELETE` | `/dashboard/keys/{key_id}` | Revoke immediately |
| `POST` | `/billing/checkout` | Start a Stripe Checkout session for a pack |
| `GET` | `/account/export` | GDPR export |
| `DELETE` | `/account` | GDPR deletion (202) |

Admin (JWT with `role = admin`):

| Method | Path |
| --- | --- |
| `GET` | `/admin/overview`, `/admin/users`, `/admin/users/{id}`, `/admin/users/{id}/keys`, `/admin/audit-logs`, `/admin/circuit-breaker` |
| `PATCH` | `/admin/users/{id}` (status), `/admin/users/{id}/spend-cap` |
| `POST` | `/admin/users/{id}/credits`, `/admin/users/{id}/keys/{key_id}/revoke`, `/admin/circuit-breaker/reset` |

Operations and integrations:

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/healthz`, `/readyz` | Liveness / database+Redis readiness |
| `GET` | `/metrics` | Prometheus; bearer `METRICS_TOKEN`; 404 in production without a token |
| `POST` | `/webhooks/stripe` | Raw-body signature verification, stored once, processed by the worker |

Full request/response contracts, error codes, and headers are in [docs/API.md](docs/API.md).

## Credit and payment accounting

- Amounts are integers in **microcredits** (1 credit = 1,000,000; 1 cent = 10,000).
- Packs are `pack_10` ($10 → 10 credits), `pack_50`, and `pack_100`; Stripe Price IDs come from `STRIPE_PRICE_*`.
- Checkout always creates a pending `payments` row first, so a lost webhook can be reconciled by `stripe_event_id` or session id.
- The webhook endpoint verifies the signature, inserts the event (`ON CONFLICT DO NOTHING`), and enqueues a job; only the worker grants credits, keyed by the payment and event so duplicate deliveries are no-ops.
- Refunds, chargebacks, and subscription handling are not implemented; only one-off credit pack purchases.

## Security

- Argon2id password hashing; JWT pins algorithm, issuer, audience, and token type.
- API keys are `sk_live_` + 43 base62 characters; only peppered SHA-256 hashes and an 8-character prefix are stored.
- API-key auth is cached in Redis for 60 seconds; revocation, suspension, and account deletion purge the entry instead of waiting for expiry.
- Every admin and key mutation writes an `audit_logs` row in the same transaction as the change.
- Stripe signatures are verified over the raw body; the API never grants credits inline.
- Logs, metrics, and the Sentry/OTLP exporters redact key material, tokens, and prompt content.
- Prompt and completion text is never stored; `usage_events` keeps metadata only.

Details: [docs/SECURITY.md](docs/SECURITY.md).

## Repository layout

| Path | Purpose |
| --- | --- |
| `apps/web` | Next.js 15 dashboard, auth pages, operator console (`/admin`), docs page |
| `apps/api` | FastAPI gateway: public `/v1` plus dashboard, billing, admin, account, health, metrics |
| `apps/worker` | ARQ background worker (webhooks, expiry, rollups, reconciliation, alerts, email) |
| `infra/litellm` | Stateless LiteLLM proxy configuration |
| `infra/terraform` | AWS deployment as code: VPC, ECS Fargate, RDS, ElastiCache, ALB, ECR, Secrets Manager, alarms |
| `infra/monitoring` | Prometheus scrape config and alert rules (upstream errors, p95 latency, spend spikes, webhook failures, reconciliation drift) |
| `scripts` | `load_test.py` (chat-path load checks) and `db_restore_drill.sh` (restore + wallet reconciliation drill) |
| `docs` | Architecture, API, security, runbook, restore drill, delivery plan |
| `.github/workflows/ci.yml` | Lint/typecheck/test/build, Playwright journeys, secret scan, dependency audits, compose and Terraform validation |
| `.github/workflows/deploy.yml` | Tag-triggered AWS deploy via GitHub OIDC: ECR push, migrations, ECS rollout, ALB smoke test |

## Prerequisites

- Docker Engine 24+ with Compose v2
- Python 3.12 for host-side API/worker checks
- Node.js 22 and npm for host-side web checks
- Optional: `pytest`, `ruff`, `mypy` in a local virtualenv

## Local setup

1. Create the local environment file:

   ```bash
   cp .env.example .env
   ```

2. Fill every required value in `.env`. The compose file fails fast on blank mandatory secrets. Generate strong local-only values, for example:

   ```bash
   openssl rand -hex 32   # JWT_SECRET
   openssl rand -hex 32   # API_KEY_PEPPER
   openssl rand -hex 32   # LITELLM_MASTER_KEY
   openssl rand -hex 24   # POSTGRES_PASSWORD / REDIS_PASSWORD
   ```

   `DATABASE_URL` and `REDIS_URL` must point at the compose services, for example
   `postgresql+asyncpg://<user>:<password>@postgres:5432/<db>` and
   `redis://:<password>@redis:6379/0`. Use the same credentials as the
   `POSTGRES_*` and `REDIS_PASSWORD` values.

   In production, do not use a `.env` file: inject these values from the
   platform secrets manager.

   Optional operations settings (all default to off): `GLOBAL_DAILY_SPEND_CAP_MICROCREDITS` (platform-wide daily breaker), `METRICS_TOKEN` (bearer token for `/metrics`; an empty token makes it return 404 in production), `SENTRY_DSN` / `SENTRY_TRACES_SAMPLE_RATE`, and `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SERVICE_NAME`.

3. Start the stack:

   ```bash
   make dev-up
   # or: docker compose up --build -d
   ```

4. Open:

   - Web: <http://localhost:3000>
   - Dashboard signup/login: <http://localhost:3000/signup> and <http://localhost:3000/login>
   - API docs (non-production): <http://localhost:8000/docs>
   - API liveness: <http://localhost:8000/healthz>
   - API readiness: <http://localhost:8000/readyz>

5. Apply database migrations:

   ```bash
   make migrate
   # or: docker compose run --rm api alembic upgrade head
   ```

6. Stop the stack (keep volumes):

   ```bash
   make dev-down
   ```

Data is stored in the named volumes `postgres_data` and `redis_data`. Redis AOF persistence is enabled. Do not use this local stack as a production deployment.

## Useful commands

```bash
make ps
make logs
make compose-config
make build
```

## Tests and checks

Run everything:

```bash
make test
make lint
make typecheck
```

Per application:

```bash
# API
cd apps/api
pytest
ruff check app tests
ruff format --check app tests
mypy app

# Worker
cd apps/worker
pytest

# Web (login/signup/keys/admin UI tests)
cd apps/web
npm ci
npm test
npm run lint
npm run typecheck
npm run build
npx playwright install chromium   # once per machine
npm run e2e                       # desktop + Pixel 5 projects; CI runs these on every push
```

Integration tests (real PostgreSQL + Redis) live in `apps/api/tests/integration` and skip unless `TEST_DATABASE_URL` points at a disposable database — they drop and re-migrate the schema:

```bash
cd apps/api
TEST_DATABASE_URL='postgresql+asyncpg://postgres@127.0.0.1:5432/gateway_test' \
  REDIS_URL='redis://127.0.0.1:6379/0' \
  python -m pytest tests/integration
```

The web UI stores the dashboard JWT in `sessionStorage` so the dashboard can call FastAPI directly. This is an interim measure; production must move to HttpOnly cookies behind a BFF (see [docs/SECURITY.md](docs/SECURITY.md)).

## Deployment

The stack deploys to AWS with Terraform plus the tag-triggered workflow:

1. Copy `infra/terraform/terraform.tfvars.example` to `terraform.tfvars` and fill it in (account, region, CIDRs, image tag).
2. `terraform init && terraform plan && terraform apply` in `infra/terraform` provisions VPC, ECS, RDS, ElastiCache, ALB, ECR, Secrets Manager, and alarms.
3. Push a `v*.*.*` tag; `.github/workflows/deploy.yml` builds and pushes images, runs migrations, rolls the ECS services, and smoke-tests the ALB.

Nothing has been applied against a live account yet; [docs/RUNBOOK.md](docs/RUNBOOK.md) holds the full procedure, rollback steps, and the restore drill.

## Operations

- **Metrics** — request count and latency by model/status, upstream errors, credits reserved/settled, rate-limit hits, queue depth, webhook failures.
- **Alerts** — upstream error rate, p95 latency, spend spikes, webhook failures, reconciliation mismatch (`infra/monitoring/alerts.yml`).
- **Reconciliation** — daily, read-only comparison of wallet vs. ledger, open holds vs. `reserved`, and payments vs. grants; drift is emitted as a gauge and a log line.
- **Restore drill** — `scripts/db_restore_drill.sh` restores a snapshot into a scratch database and re-checks the wallet invariant.
- **Load test** — `python scripts/load_test.py` exercises the chat path with a live key (see `--help`).

## Roadmap and known gaps

- `GET /dashboard/usage` and the usage page (`apps/web/app/dashboard/usage/page.tsx` is a placeholder); hourly `usage_rollups` are written but not yet read by any endpoint.
- Real upstream providers and public model aliases pending sign-off; LiteLLM's `model_list` is empty in local dev.
- Applying the Terraform stack and running the deploy workflow against a live AWS account, plus TLS/ingress and alert routing to an on-call system.
- Refunds, chargebacks, subscription billing; durable audit-log export; SLOs.
- Migration from `sessionStorage` JWTs to HttpOnly cookies/BFF; password reset and email verification.

## Assumptions and open questions

Assumptions:

- Local development uses Docker Compose; production uses managed Postgres/Redis and a secrets manager.
- Python 3.12 and Node.js 22 are the supported runtimes.
- The API uses async SQLAlchemy with `asyncpg`; `DATABASE_URL` must use the `postgresql+asyncpg://` driver.
- Redis requires a password even on the private network. Keep `REDIS_URL` and `REDIS_PASSWORD` consistent.
- CI uses npm and expects `apps/web/package-lock.json`; run `npm install` once if the lockfile is missing.
- Public web/API host ports bind to loopback for safe local defaults. A reverse proxy will terminate TLS in deployment.
- `make migrate` runs Alembic inside the API image; migration ownership stays with the API workstream.

Open questions:

- Which upstream model providers and public model aliases are approved for the first paid launch?
- Pricing/credit-pack catalog and Stripe Price IDs are fixed for the current packs (`pack_10/50/100`; see the flagged microcredit discrepancy in `docs/API.md`); public pricing and launch currency still need product sign-off.
- Email provider choice and deliverability/domain setup are not fixed.
- Observability backend is chosen (Prometheus metrics, Sentry, OTLP tracing) but retention, alert routing, and on-call ownership are not fixed.
- Public rate-limit tiers, quota policy, and abuse controls need product sign-off.
- Timing/design of the production session migration (HttpOnly cookies via a Next.js BFF) and of password reset/email verification flows.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components, trust boundaries, request and payment flows, data model
- [docs/API.md](docs/API.md) — endpoints, headers, error codes, credit semantics
- [docs/SECURITY.md](docs/SECURITY.md) — threat model, key handling, ledger integrity, webhook defence
- [docs/RUNBOOK.md](docs/RUNBOOK.md) — deployment, incidents, rollback, restore drill
- [docs/PHASES_7_9_PLAN.md](docs/PHASES_7_9_PLAN.md) — the admin/observability/deployment delivery plan
