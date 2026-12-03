# Phases 7-9 delivery plan

This document records the gap analysis against `prompt.txt` and how each gap was
closed. Phases 1-6 were implemented and tested before this work.

## Gap analysis and status

| Spec requirement | State before | Action | Status |
| --- | --- | --- | --- |
| Admin dashboard: list/search users, suspend, revoke keys, adjust credits, every action audited | `app/routers/admin.py` was a 5-line placeholder; `apps/web/app/admin/page.tsx` was a placeholder panel | `AdminService`, `/admin/*` API (role `admin` only, audit trail) and the web admin console | Done and tested |
| Per-user spend caps | Column and reserve-time enforcement existed, but no way to set a cap | `GET/PATCH /admin/users/{id}` and `PUT /admin/users/{id}/spend-cap` | Done and tested |
| Global daily spend circuit breaker (alert + pause traffic) | Missing | `CircuitBreakerService` derived from `usage_events` of the UTC day, Redis baseline for an operator reset, `/v1` router-level guard returning 503, admin status/reset endpoints, Prometheus gauge and alert | Done and tested |
| GDPR export and delete endpoints | Missing | `/account/export` (JSON, no prompts) and `/account/delete` (anonymise, revoke keys, audit) | Done |
| Request ID propagated FastAPI -> LiteLLM -> logs | Implemented (Phase 4) | Keep; covered by existing tests | Done |
| Prometheus metrics: request count/latency by model and status, upstream errors, credits reserved/settled, rate-limit hits, queue depth, webhook failures | Collectors existed, no call sites | `app/core/metrics.py` plus instrumentation in `v1_chat.py`, `rate_limit` call sites, `webhooks.py`, and the `/metrics` queue snapshot | Done and tested |
| Sentry for unhandled exceptions with PII scrubbing | Missing | `app/core/observability.py`, scrubbing tests | Done |
| Alert rules: upstream error rate > 5%, p95 latency spike, spend spike, webhook failures, reconciliation mismatch | `infra/monitoring/alerts.yml` was a placeholder comment | Real Prometheus rules and scrape config | Done; rules parse as YAML, `promtool` was not available |
| Security headers, dependency audits | Implemented in Phase 1 | Keep | Done |
| Load test of `/v1` endpoints | Missing | `scripts/load_test.py` with concurrent workers and p50/p90/p95/p99/error-rate output | Done; requires a live API key to run |
| Infrastructure as code (Terraform) | Placeholder directory | VPC, ECS Fargate, RDS Postgres with PITR, ElastiCache Redis, ALB, ECR, Secrets Manager, CloudWatch alarms | Done; `terraform validate` passes, `apply` not run (no AWS account) |
| Secrets manager integration | Missing | ECS task `secrets` wiring from Secrets Manager; values are supplied through `TF_VAR_secrets` and generated random secrets | Done; no bootstrap script |
| Managed Postgres with automated backups and PITR | Missing | RDS multi-AZ, 14-day retention, PITR, deletion protection in production | Done; `apply` not run |
| Redis HA | Missing | ElastiCache replication group, automatic failover, TLS and encryption at rest | Done; `apply` not run |
| Staging and production environments with isolated databases | Missing | One root stack parameterised by `environment`; separate state keys and tfvars per environment | Done via tfvars (no separate root modules) |
| Deploy pipeline with migration step | Missing | `.github/workflows/deploy.yml`: OIDC, build/push images, `alembic upgrade head` one-off task, rolling deploy, `/healthz` smoke test | Done; not exercised against AWS |
| Runbook with a tested restore | `docs/RUNBOOK.md` covered local operations only | `scripts/db_restore_drill.sh` run against local PostgreSQL 15 on migrated schema | Done and executed |

## Design decisions

- **Money** stays integer microcredits; the circuit breaker compares integers and
  never uses floats.
- **Circuit breaker** reads settled spend from `usage_events` for the current UTC
  day. It is disabled when `GLOBAL_DAILY_SPEND_CAP_MICROCREDITS=0`. An operator
  reset stores a baseline in Redis so the next allowance starts from zero without
  deleting accounting history. The check **fails open** on database errors and
  logs a warning.
- **Enforcement point** is a router-level FastAPI dependency on `/v1`, so a paused
  gateway refuses inference before any credit is reserved, while dashboards and
  billing stay available.
- **Admin mutations** are audited in `audit_logs` with actor, target, IP and
  metadata. Metadata never includes prompts, keys or secrets. Credit adjustments
  require an `idempotency_key`; the wallet row is locked, the ledger receives an
  `adjustment` row, and a replay returns the original result.
- **GDPR delete** anonymises the user record and revokes keys instead of deleting
  ledger/payment rows, because financial records must be retained; the policy is
  documented in `docs/SECURITY.md`.
- **Metrics** use one Prometheus registry with multiprocess support. `/metrics`
  requires `METRICS_TOKEN` when configured, and returns 404 in production when no
  token is set.
- **Tracing** is optional (`pip install .[tracing]`); with `OTLP_ENDPOINT` set it
  exports FastAPI/httpx/SQLAlchemy spans and keeps the request ID as a span
  attribute.
- **Terraform** is a single root stack in `infra/terraform`, parameterised by
  `environment`, with remote state in S3 and locking in DynamoDB. Provider
  versions are pinned; `backend.hcl` and `*.tfvars` stay out of the repository.
- **Deployment** is tag-driven through GitHub OIDC; migrations run as a one-off
  ECS task before the services roll, and the pipeline fails if `/healthz` or
  `/readyz` does not return 200.

## Verification

- `pytest` unit suite: 457 passed. Admin integration suite against PostgreSQL and
  Redis: 7 passed.
- `ruff check app` clean; `mypy` limited by missing optional OpenTelemetry stubs.
- Web app: `tsc --noEmit`, `eslint`, and `next build` all pass.
- `terraform validate` and `terraform fmt -check` pass; `apply` requires AWS
  credentials and has not been run.
- Prometheus rules parse as YAML; `promtool` was not available in this workspace.
- `scripts/db_restore_drill.sh` restored a migrated local database and reported
  zero wallet mismatches, the alembic head and row counts.
- `scripts/load_test.py` compiles and lints; it needs a running gateway and API
  key, so no load numbers are recorded here.
