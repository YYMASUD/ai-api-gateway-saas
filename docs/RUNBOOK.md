# Runbook

## Scope and status

The stack is local-only. There is no production deployment, on-call rotation, or alert routing yet. This runbook covers local operations and the failure modes most likely while developing the stack. Phase 1 established the topology, health/readiness, and data layer; Phase 2 added email/password auth and API-key management; Phase 3 added the credit ledger service and dashboard credit reads; Phase 4 added the OpenAI-compatible `/v1` inference surface with API-key scopes, request size caps, rate limiting, and the reserve/settle/refund lifecycle; Phase 5 added Stripe Checkout and worker-executed webhook credit grants. Phase 6 adds scheduled reservation expiry, hourly usage rollups, daily read-only reconciliation, low-credit alerts, and optional Resend email. Usage dashboard endpoints and production deployment remain TODO.

## Start and stop

Prerequisites: Docker Engine with Compose v2, a filled-in `.env`.

```bash
cp .env.example .env          # once, then fill values
make dev-up                   # docker compose up --build -d
make ps
make logs
make dev-down                 # keeps postgres_data and redis_data volumes
```

Apply schema changes:

```bash
make migrate                  # docker compose run --rm api alembic upgrade head
```

Check service health:

```bash
curl -fsS http://localhost:8000/healthz
curl -fsS http://localhost:8000/readyz
docker compose ps
docker compose logs --tail=200 api worker litellm postgres redis web
```

Expected Phase 1 behavior:

- `/healthz` returns `{"status":"ok"}` while the API process is running.
- `/readyz` returns 200 only when Postgres, Redis, and LiteLLM are reachable; otherwise 503 with per-dependency status.
- LiteLLM started Phase 1 with an empty model list; liveness existed, but no inference routes were configured. (Phase 4 wires inference through LiteLLM while keeping `model_list` empty locally — see the Phase 4 section below.)
- Worker jobs run privately on the ARQ queue. Expiry runs every minute; usage rollups hourly at :00:05 UTC; low-credit alerts hourly at :05; read-only reconciliation daily at 02:00 UTC. Stripe grants remain event-driven.

Expected Phase 2 behavior:

- `POST /auth/register` returns 201 with a `TokenResponse` envelope (`access_token`, `token_type`, `expires_in`, `user`). Re-registering the same email returns 409.
- `POST /auth/login` returns 200 with the same envelope on success, or a generic 401 for any invalid-credential case (no enumeration of whether the email exists).
- `GET /auth/me` returns 200 with the `UserResponse` for the JWT's `sub`; 401 for missing/expired/invalid tokens.
- `GET /dashboard/keys` returns a bare JSON array of key metadata (no plaintext keys). `POST /dashboard/keys` returns the key exactly once in `CreatedApiKey.key`; `DELETE /dashboard/keys/{id}` returns 204 and invalidates the Redis cache entry.
- JWT `expires_in` equals `JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60` (default 3600s). The web UI stores the token in `sessionStorage` (interim; see SECURITY.md).

Expected Phase 3 behavior:

- `GET /dashboard/credits` returns 200 with `balance_microcredits`, `reserved_microcredits`, and `available_microcredits` for the JWT's owner (`available = balance - reserved`).
- `GET /dashboard/credits/ledger` returns 200 with a keyset-paginated envelope (`items`, `next_cursor`), newest first; pass `next_cursor` as `cursor` for the next page. Entries are append-only and never change.
- The credit service (reserve/settle/refund/release_expired/grant_purchase) is idempotent per key, locks rows in the order users → credit_balances → credit_reservations, and enforces the per-user UTC-month spend cap on reserve. Reservations expire after 15 minutes by default.

Expected Phase 4 behavior:

- `GET /v1/models` (API key, scope `models:read`) returns the enabled `model_pricing` rows. Local dev seeds a single placeholder `gateway-default` at 0 microcredits/1k tokens, so the list has one entry.
- `POST /v1/chat/completions` (API key, scope `chat:completions`) supports streaming and non-streaming. It runs size cap → validation → rate limit → reserve → forward to LiteLLM → settle/refund → `usage_events`.
- **A real inference call in local dev returns `502 upstream_error`** because LiteLLM `model_list` is empty (no provider configured). This is expected: the reservation is **fully refunded**, so no credits are consumed. The 502 confirms the reserve/refund lifecycle works.
- Rate limiting is per key: `RATE_LIMIT_REQUESTS_PER_MINUTE` (default 60) sliding window plus `RATE_LIMIT_MAX_CONCURRENT` (default 8) in-flight cap; breaches return `429` with `Retry-After`. It fails open if Redis is down.
- A 1-microcredit floor is reserved even for zero-priced models; settlement charges the true cost and releases the hold.

Expected Phase 5 behavior (Stripe):

- With all Stripe variables blank (the default from `.env.example`), `POST /billing/checkout` returns **`503 stripe_not_configured`** and `POST /webhooks/stripe` returns **`400 invalid_signature`**. This is the intended local-only default; no keys are invented.
- With test-mode Stripe values configured, `POST /billing/checkout` (JWT) returns `201` with `checkout_url`, `session_id`, `amount_cents`, `credits`, and `microcredits`, and creates a `payments` row with `status = pending`. It grants **no** credits.
- `POST /webhooks/stripe` has no JWT. A verified signature produces `200 {"status":"queued"}` (first delivery) or `200 {"status":"already_processed"}` (replay); a bad signature produces `400 {"code":"invalid_signature"}`. The handler never grants credits inline.
- The private worker consumes `process_webhook`, calls `grant_purchase` with `idempotency_key = stripe:<session_id>`, sets `payments.status = "completed"`, and sets `webhook_events.processed_at`. Five deliveries → one grant.
- Receipt email is optional. Configure `RESEND_API_KEY` and `EMAIL_FROM` on the worker to enable it; email delivery failures do not roll back or reverse a successful credit grant.

## Phase 6 worker troubleshooting

- Inspect worker logs with `docker compose logs --tail=200 worker`; jobs emit structured summaries and do not log prompt/completion bodies or recipient email addresses.
- The `usage_rollups` table is a rebuildable reporting cache derived from `usage_events`; it is not billing authority. A rollup upserts the prior complete UTC hour and can safely be retried.
- Reconciliation is read-only. Alerts include aggregate mismatch counts and a capped set of opaque user IDs; never repair balances manually or mutate the ledger.
- For low-credit email, verify `WORKER_LOW_CREDIT_THRESHOLD_MICROCREDITS`, `RESEND_API_KEY`, `EMAIL_FROM`, and Redis availability (dedupe depends on Redis). A configured threshold of `0` disables the job.
- Alert webhook delivery is optional via `ALERT_WEBHOOK_URL`; alert delivery failures are logged and do not interrupt reconciliation.

## Common failures

| Symptom | Cause | Action |
| --- | --- | --- |
| `docker compose config` fails with `required variable is not set` | Blank/missing mandatory env vars | Fill `.env`; never commit it. CI uses temporary fake values only for validation. |
| API container unhealthy | `/healthz` not responding | Check `docker compose logs api`; confirm port 8000 is in use only by this stack. |
| `/readyz` returns 503 for `litellm` | LiteLLM not started or master key mismatch | Check `docker compose logs litellm`; confirm `LITELLM_MASTER_KEY` matches API env; verify health endpoint `/health/liveliness`. |
| `/readyz` returns 503 for `redis` | Auth mismatch or Redis not healthy | Confirm `REDIS_URL` contains the same password as `REDIS_PASSWORD`; check `redis-cli` health via logs. |
| `/readyz` returns 503 for `database` | Postgres not ready or DB URL mismatch | Check `POSTGRES_*` and `DATABASE_URL` alignment; `docker compose logs postgres`; rerun `make migrate`. |
| Web build shows wrong API origin | `NEXT_PUBLIC_API_BASE_URL` is baked at build time | Set the public origin before `npm run build`/`docker compose build`; never use a secret there. |
| Web client health call 404 | `NEXT_PUBLIC_API_BASE_URL` points at the wrong origin | Set the public FastAPI origin before building; the client targets `/healthz`. |
| Migration fails | Database unreachable or no revision applied | Wait for Postgres health, check `DATABASE_URL`, then run `make migrate`. |
| Port conflict | Host 3000/8000 already used | Stop the conflicting process; Compose binds to `127.0.0.1` only. |

## Phase 2 authentication and key troubleshooting

| Symptom | Cause | Action |
| --- | --- | --- |
| `POST /auth/register` returns 409 | Email already registered | Login instead, or register with a different address. There is no self-service password reset yet. |
| `POST /auth/register` returns 422 | Email format, or password outside 12–128 chars | Fix the input; pydantic returns the field location in the error body. |
| `POST /auth/login` returns 401 for a known account | Generic invalid-credential response (anti-enumeration) | Verify the password; if the user truly forgot, wait for a later-phase password-reset flow. Do not bypass by editing the DB directly. |
| `GET /auth/me` returns 401 | Missing `Authorization` header, expired JWT, or wrong `iss`/`aud` | Re-login to obtain a fresh token. `expires_in` matches `JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60` (default 3600s). |
| JWT accepted locally but rejected elsewhere | Different `JWT_ISSUER`/`JWT_AUDIENCE`/`JWT_SECRET` on the verifier | Ensure every service that validates tokens shares the same three values. HS256 is pinned; `JWT_ALGORITHM` rejects anything else. |
| Change to `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` has no effect on existing sessions | TTL is enforced by the `exp` claim baked into issued tokens | Existing tokens keep their original expiry. New logins pick up the new TTL. Range is 5–1440 minutes. |
| `/dashboard/keys*` returns 404 | Key ID does not exist or belongs to a different user (existence is deliberately not revealed) | Use the owning account; do not weaken the 404 behavior. |
| `POST /dashboard/keys` returns 422 | Blank/oversized name (>64 chars), unknown scope, or an empty scopes list | Use only `chat:completions` and/or `models:read`, with at least one scope. |
| Revoked key still authenticates for up to ~60s | Stale Redis lookup cache (bounded) | Confirm the `DELETE /dashboard/keys/{id}` returned 204 and that `api_keys.revoked_at` is set. Cache entries are deleted on revoke; if the delete failed, the key remains usable for at most the 60s TTL. `/v1` routes authenticate with the same key (Phase 4), so the bounded window applies there too. |
| Verifying revocation locally | Check the key's current authentication result | Call `GET /v1/models` with the revoked key and expect `401 invalid_api_key` (allow up to ~60s for cache expiry). Also check `audit_logs` for `api_key.revoke` rows, list keys via `GET /dashboard/keys` (revoked keys show `revoked_at`), or query Redis (`KEYS apikey:*`) to confirm the entry is gone. |
| Password reset needed for a local account | Not yet implemented | Create a second account via `/auth/register`, or (destructive) reset the local DB via `make migrate` after deleting the user row. Do not store plaintext passwords while working around this. |

### 401 vs 403 quick reference

- **401 Unauthorized** — the request has no valid credentials (missing/expired/malformed JWT, login failure, invalid/revoked API key). Re-authenticate.
- **403 Forbidden** — credentials are valid but the account is suspended on an authenticated route (`user_suspended`), or the API key lacks the scope required by the `/v1` endpoint (`insufficient_scope`). Do not retry with the same token/key unless you have added the required scope.

## Phase 3 credit troubleshooting

| Symptom | Cause | Action |
| --- | --- | --- |
| Reserve fails with `402 insufficient_credits` | `available = balance - reserved` is below the requested amount | Check `GET /dashboard/credits`. Open reservations hold credits until settled or released (15-minute default expiry). Top up via `grant_purchase` (local testing) or wait for holds to clear. Do not hand-edit balances. |
| Reserve fails with `402 monthly_spend_cap_exceeded` | Spend in the current UTC calendar month would exceed `users.spend_cap_monthly_microcredits` | `0` disables the cap. The window resets at the UTC month boundary, not local time. For local testing, adjust the per-user column deliberately; never bypass the check in code. |
| Settle/refund returns `404 reservation_not_found` | Reservation unknown, or it belongs to another user (existence is deliberately not revealed) | Use the owning account and the exact `request_id` used at reserve time. Do not weaken the 404 behavior. |
| Settle returns `410 reservation_expired` | The reservation passed `expires_at` (default 15 minutes) and can no longer be settled | The hold is freed via `release_expired`. Re-reserve with a new `request_id` if the work must be retried; do not extend or edit the old reservation. |
| Operation returns `409 idempotency_conflict` | An idempotency key was reused with different parameters | Retries must repeat the original key **and** parameters to get the original outcome; new work needs a new key. Never delete ledger rows to "fix" a conflict. |
| Open reservations pile up past `expires_at` | Worker schedule or database connectivity issue | Check `docker compose logs worker`; confirm the ARQ process is connected to Redis/Postgres and `expire_reservations` runs each minute. The job calls the shared `CreditService.release_expired` and never changes total balance. |

### Ledger vs balance consistency

`credit_balances` is materialised and must equal the append-only ledger; `reserved` must equal the sum of open reservations. Read-only check for one user (replace `<user-uuid>`):

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
SELECT
  (SELECT COALESCE(SUM(amount_microcredits), 0) FROM credit_ledger
    WHERE user_id = '<user-uuid>') AS ledger_balance,
  (SELECT balance FROM credit_balances WHERE user_id = '<user-uuid>') AS balance_row,
  (SELECT COALESCE(SUM(amount_microcredits), 0) FROM credit_reservations
    WHERE user_id = '<user-uuid>' AND status = 'open') AS open_reserved,
  (SELECT reserved FROM credit_balances WHERE user_id = '<user-uuid>') AS reserved_row;
"
```

- `ledger_balance` must equal `balance_row`, and `open_reserved` must equal `reserved_row`. Re-run outside busy traffic: in-flight transactions can show a transient difference.
- A persistent mismatch is an incident: preserve logs/evidence and follow the incident-response steps below. The ledger is append-only (a trigger rejects UPDATE/DELETE) — never edit ledger rows or balances by hand. Reconciliation is read-only; an admin-only rebuild (replaying the ledger into `credit_balances`) is a later-phase tool.

## Phase 4 `/v1` troubleshooting

| Symptom | Cause | Action |
| --- | --- | --- |
| `POST /v1/chat/completions` returns `401 invalid_api_key` in local dev | Missing/malformed/revoked API key, or the `sk_live_` key was not created after signup | Create a key via `POST /dashboard/keys` and send it as `Authorization: Bearer <key>`. Confirm `API_KEY_PEPPER` is unchanged; rotating it invalidates existing keys. |
| `GET /v1/models` returns `403 insufficient_scope` | Key lacks `models:read` | Create a key with `models:read` in `scopes` (or both scopes). `403 user_suspended` instead means the owning account is suspended — do not retry. |
| `POST /v1/chat/completions` returns `403 insufficient_scope` | Key lacks `chat:completions` (e.g. a models-only key) | Issue a key with `chat:completions`. Scope checks are per endpoint; a key for `/v1/models` is intentionally read-only. |
| `404 model_not_found` | Model name is not an enabled `model_pricing` row | Check `GET /v1/models` for the exact alias. In local dev the only seeded alias is `gateway-default`. Real aliases require product sign-off and a `model_pricing` row. |
| `402 insufficient_credits` | `available = balance - reserved` cannot cover the reservation (including the 1-microcredit floor) | Check `GET /dashboard/credits`. Look for open holds; they clear on settle/refund or at `RESERVATION_TTL_SECONDS` (default 900s). Do not hand-edit balances. |
| `402 monthly_spend_cap_exceeded` | Per-user UTC-month cap would be exceeded | `users.spend_cap_monthly_microcredits = 0` disables the cap. The window resets at UTC month boundary. Adjust deliberately for local testing only. |
| `413 request_too_large` | Body exceeds `MAX_REQUEST_BYTES` (default 1048576) | Shrink messages/payload or deliberately raise `MAX_REQUEST_BYTES` for local testing. The request is rejected before validation and before any reservation. |
| `422 max_tokens_exceeded` | `max_tokens` exceeds `MAX_OUTPUT_TOKENS` (default 4096) | Lower `max_tokens`, or deliberately change `MAX_OUTPUT_TOKENS` for local testing. |
| `429 rate_limit_exceeded` with `Retry-After` | Per-key sliding-window (default 60/min) or concurrent in-flight cap (default 8) hit | Wait the number of seconds in `Retry-After`, reduce concurrency (`RATE_LIMIT_MAX_CONCURRENT`), or space requests. If Redis is down, rate limiting fails open by design — check `/readyz` and `docker compose logs redis`. |
| `502 upstream_error` | LiteLLM returned an error or has no routable model | **Expected in local dev:** `infra/litellm/config.yaml` keeps `model_list: []`, so no provider is configured. Confirm the reservation was fully refunded (`GET /dashboard/credits` shows available balance restored) and check `docker compose logs litellm api`. Do not add provider keys locally. |
| `504 upstream_timeout` | LiteLLM/provider exceeded the read timeout (300s) | Check provider latency and `docker compose logs litellm api`. LiteLLM `request_timeout` is 300s, matching `HTTP_READ_TIMEOUT`; the reservation should be fully refunded. |
| Streaming response stops early / `usage_events.status = partial` | Client disconnected mid-stream | Expected: only tokens actually produced are charged. Check the usage row and reservation status rather than assuming a full charge. |
| Open reservation stuck after `502`/`504` or a crash | Reservation was not settled/refunded before the process died | Verify `credit_reservations.status` and `expires_at`. After `RESERVATION_TTL_SECONDS` (default 900s), run the credit service's `release_expired` locally; held credits are freed with a zero-amount `refund` row. Never edit ledger rows by hand. |
| Zero-priced model shows a reservation | 1-microcredit floor applies even when the estimate is 0 | Expected: the hold exercises the reservation lifecycle and is released at settlement (true cost 0). Check for a `released`/`settled` reservation, not a stranded `open` one. |

## Stripe / webhook troubleshooting (Phase 5)

| Symptom | Cause | Action |
| --- | --- | --- |
| `POST /billing/checkout` returns `503 stripe_not_configured` | `STRIPE_SECRET_KEY` is blank (local default) | Fill a **test-mode** `sk_test_...` key in `.env` (local only) or inject it from the secrets manager. Checkout is deliberately disabled while blank; no credits are granted. |
| `POST /billing/checkout` returns `422` | Unknown `pack_id`, malformed body, or a redirect URL that is neither HTTPS nor a local HTTP URL | Use `pack_10`/`pack_50`/`pack_100`; use HTTPS redirects (plain HTTP only on `localhost`/`127.0.0.1`/`::1`). |
| `POST /billing/checkout` returns `502 upstream_error` | Stripe SDK call failed | Check `docker compose logs api` (only the exception **type** and payment ID are logged, never card data). Confirm the Price IDs `STRIPE_PRICE_10/50/100` exist in the test account. The payment row is marked `failed` — never grant credits manually. |
| `POST /webhooks/stripe` returns `400 invalid_signature` | Wrong `STRIPE_WEBHOOK_SECRET`, missing/malformed `Stripe-Signature` header, or the body was re-serialized/proxy-rewritten before verification | Confirm the API and the Stripe endpoint use the **same** signing secret. Send the exact raw body Stripe signed (no reformatting). Rotate the endpoint secret in both places if it leaked. |
| Webhook returns `200 {"status":"queued"}` but no credits appear | Worker did not complete `process_webhook`, or it failed | Check `docker compose logs --tail=200 worker`; query `webhook_events.error` and `webhook_events.attempts` for the event; verify `payments.status` became `completed` and `credits_granted > 0`. Confirm the worker has `DATABASE_URL`/`REDIS_URL` and is on the same `backend` network. Do not hand-edit credits. |
| `webhook_events.processed_at` set but `payments.status` still `pending` | Worker partially failed or was interrupted after the ledger grant | Check the `credit_ledger` row with `idempotency_key = stripe:<session_id>` **before** retrying. If the grant exists, only reconcile the payment status; re-running the grant is a no-op but must not be duplicated. |
| Duplicate grant symptoms: two `purchase` ledger rows for one Checkout session, or balance credited twice | Ledger idempotency key bypassed, or `webhook_events` rows were deleted to force a replay | Stop retries immediately. Check `credit_ledger` for all rows with the `stripe:<session_id>` idempotency key and the `payments`/`webhook_events` rows. Preserve evidence, then escalate for a compensating ledger entry — never delete ledger rows. |
| Replay returned `200 {"status":"already_processed"}` but the first job failed | Event recorded but worker failed; replay alone will not requeue | See "Safely replay a failed event" below. Do **not** delete the `webhook_events` row. |
| No receipt email after a successful top-up | Resend may be unconfigured or delivery may have failed | Check worker logs for `email_delivery`/`email_delivery_failed`; verify `RESEND_API_KEY` and `EMAIL_FROM`. Confirm credits via `GET /dashboard/credits`; email is not part of payment settlement. |

### Query webhook/payment state (read-only)

Replace `<event-id>` and `<session-id>` with the Stripe event/session IDs from the dashboard or `X-Request-ID` correlation.

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
SELECT stripe_event_id, type, processed_at, attempts, error, created_at
  FROM webhook_events WHERE stripe_event_id = '<event-id>';
"
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
SELECT id, user_id, amount_cents, credits_granted, status, stripe_session_id, created_at
  FROM payments WHERE stripe_session_id = '<session-id>';
"
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
SELECT id, type, amount_microcredits, idempotency_key, created_at
  FROM credit_ledger WHERE idempotency_key = 'stripe:<session-id>';
"
```

`error`/`attempts` come from the failed job; `processed_at IS NOT NULL` is the terminal success marker. A single `purchase` row for the session is correct.

### Safely replay a failed event

1. Confirm the grant did **not** happen: no `credit_ledger` row for `stripe:<session-id>`, `payments.status` is `pending`/`failed`, and `webhook_events.processed_at IS NULL`.
2. Check the worker is healthy and connected to Postgres/Redis (`docker compose ps`, `docker compose logs worker`), then fix the underlying cause (e.g. DB outage or a bad migration).
3. Replay from **Stripe** (Dashboard → event → "Send test webhook" / replay) with the same raw payload and signing secret, or re-enqueue `process_webhook(event_id)` using the existing `webhook_events.id` if the event is already recorded. Replays of an already-recorded event return `already_processed` and do **not** enqueue — enqueue the job explicitly instead.
4. Verify afterwards: exactly one `purchase` ledger row with `idempotency_key = stripe:<session-id>`, `payments.status = 'completed'`, and `webhook_events.processed_at` set.
5. **Never** delete `webhook_events` rows, clear `processed_at`, or remove ledger idempotency keys to force a re-grant. If the grant already exists, escalate for a compensating entry through the normal incident process.

## Data and persistence

- Postgres data: named volume `postgres_data` at `/var/lib/postgresql/data`.
- Redis data: named volume `redis_data` at `/data`, with AOF (`appendonly yes`, `appendfsync everysec`).
- Volumes survive `make dev-down`. To reset local data (destructive), use `docker compose down -v` only when you intend to discard it.

Local backup example (credentials are read from your shell `.env`, not written into the command output):

```bash
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" > ai_gateway_local_dump.sql
```

Restore (destructive; use a fresh database):

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < ai_gateway_local_dump.sql
```

TODO for production: managed snapshots, tested point-in-time recovery, encrypted backups, and documented RPO/RTO.

## Secret rotation (local)

1. Stop dependent services (`make dev-down` or stop API/worker/litellm).
2. Generate a new value in your shell; update `.env` only.
3. Restart/rebuild affected services.
4. Verify `/healthz`, `/readyz`, and logs.

Notes:

- Rotating `API_KEY_PEPPER` invalidates previously hashed API keys; planned key migration/rotation is a later-phase requirement. Also flush the API-key lookup cache in Redis after rotation (the cached hashes reference the old pepper).
- Rotating `JWT_SECRET` invalidates existing dashboard JWTs; users must sign in again. Changing `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` affects only newly issued tokens.
- Rotating `LITELLM_MASTER_KEY` requires updating both API and LiteLLM env values and restarting both.
- Rotating `POSTGRES_PASSWORD`/`REDIS_PASSWORD` requires updating the DSNs too (`DATABASE_URL`, `REDIS_URL`).
- Rotating `STRIPE_SECRET_KEY`/`STRIPE_WEBHOOK_SECRET`: update the API environment and the matching Stripe endpoint (webhook signing secret), then restart `api`; worker does not receive Stripe keys. Preserve `STRIPE_PRICE_*`/redirect config and verify that replay attempts with the old secret return `400`.

If any secret may have leaked, rotate immediately and preserve evidence before deleting logs.

## Logs

Application logs are structured JSON. Sensitive keys and known token formats are redacted. Do not disable redaction processors. Use request IDs (`X-Request-ID`) to correlate API logs with client errors.

TODO: central log store, retention policy, alert rules, dashboards, and trace sampling configuration via `OTEL_*`.

## Incident response (Phase 1 placeholder)

1. Declare the incident and record start time.
2. Preserve logs and container state (`docker compose ps`, `docker compose logs`).
3. Rotate exposed secrets first; then stop affected services if needed.
4. Communicate through the repository owner; do not post sensitive details publicly.
5. Write a post-incident note with timeline, root cause, and follow-up actions.

Production on-call ownership, paging, and severity definitions are TODO.

## Production deployment (Phase 9)

The stack is Terraform in `infra/terraform` and deploys through
`.github/workflows/deploy.yml` on a `v*.*.*` tag.

1. **Plan**: `cd infra/terraform && terraform init -backend-config=backend.hcl && terraform plan -var-file=envs/production.tfvars`.
   State lives in S3 with DynamoDB locking; never commit `backend.hcl`, tfvars
   with secrets, or `.terraform/`.
2. **Apply**: apply from CI or an operator workstation with the deploy role.
   The ALB, ECS services, RDS (PITR, 14-day retention), Redis (AOF, TLS,
   encryption at rest) and Secrets Manager entries are created there.
3. **Deploy**: push a tag. CI builds `api`, `worker`, `web` images to ECR,
   runs `alembic upgrade head` as a one-off ECS task, forces a new deployment
   and smoke-tests `/healthz` and `/readyz` through the ALB.
4. **Rollback**: `aws ecs update-service --cluster <cluster> --service <svc>
   --task-definition <previous-revision>`; the pipeline keeps the last
   revision, and migrations are additive so the old image stays compatible.

### Backups and restore drill

RDS keeps automated backups (14 days, point-in-time recovery) and Redis keeps
7 days of snapshots. Run the restore drill quarterly and after any schema
change:

```bash
DATABASE_URL=postgresql://gateway@host/gateway scripts/db_restore_drill.sh
```

It dumps the source, restores into a scratch database, then prints wallet
mismatches (must be 0), row counts and the alembic head. For a real incident,
restore the RDS snapshot into a new instance and point `DATABASE_URL` at it
before promoting.

### Alerts

`infra/monitoring/alerts.yml` covers upstream error rate > 5%, p95 latency,
spend spikes, webhook failures, queue backlog, breaker state and reconciliation
mismatch. CloudWatch alarms in `infra/terraform/observability.tf` cover the
managed plane (ALB 5xx, unhealthy targets, RDS storage/CPU, Redis CPU) and
publish to the `*-alerts` SNS topic.

### Secrets

Application secrets live in Secrets Manager under `<project>-<env>/app` and are
injected into ECS tasks by key (`DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`,
`API_KEY_PEPPER`, `METRICS_TOKEN`). Rotate by writing a new secret version and
forcing a new deployment; no secret value belongs in tfvars or the repo.

## Later-phase runbook TODOs

- Managed database/Redis failover and restore procedures
- Deployment rollback procedure and health-gated rollout
- LiteLLM provider outage/fallback operations and model disablement
- Stripe webhook replay/reconciliation procedure (Phase 5 local procedure is documented above; production alerting and on-call ownership are TODO)
- Production rate-limit/quota tuning and incident playbook (Phase 4 limits exist locally; production tiers need product sign-off)
- Alert routing, SLOs, and dashboards
- Password reset / email verification recovery procedures
- Production session migration from `sessionStorage` to HttpOnly cookies via a BFF
