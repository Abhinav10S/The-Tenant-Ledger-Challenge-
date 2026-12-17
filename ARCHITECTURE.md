# Architecture & API Guide

## 1. Problems Solved & Design Mapping

| Problem | Solution | Implementation |
| --- | --- | --- |
| Multi-tenant isolation & opaque clients | Every table and query scoped by `firm_id`; cross-tenant probes return `404`; `client_ref` rejects emails/PII | `app/models.py`, `app/ledger.py` |
| Bad bulk rows blocking whole files | Per-row isolated transactions in JSON bulk & CSV upload (`accepted`, `duplicate`, `rejected`) | `POST /v1/movements/bulk`, `POST /v1/movements/bulk-csv` |
| Duplicate transactions on retries | Unique `(firm_id, external_id, leg)` idempotency + `409` on parameter mismatch + content-hash dedup | `app/ledger.py` |
| Exact money & multi-currency safety | Integer minor-unit storage (`amount_minor`), ISO currency allowlist (`USD`, `EUR`, `GBP`, `CAD`, `AUD`, `CHF`, `SGD`, `JPY`), strict float/bool/sub-minor rejection | `app/currencies.py`, `app/schemas.py` |
| Quarter-end point-in-time balances | `as_of` (and optional bitemporal `recorded_as_of`) balance aggregation per currency | `GET /v1/clients/{client_ref}/balance` |
| Slow monthly summaries on large clients | Incrementally maintained `monthly_client_summaries` updated atomically in the write transaction ($O(\text{months})$ reads) | `GET /v1/clients/{client_ref}/summary/monthly` |
| Corrections without rewriting history | Append-only `ledger_entries` guarded by ORM listeners + SQLite triggers; two-leg transfer reversal & atomic `correct` | `POST /v1/movements/{id}/reverse`, `POST /v1/movements/{id}/correct` |
| Compliance audit trail & anomalies | Immutable `audit_logs` with actor, role, reason, before/after JSON snapshots; large-amount & rapid near-duplicate flagging | `GET /v1/audit-logs`, `GET /v1/compliance/flagged` |
| Support least-privilege lookup | Role-scoped views: `support` receives stripped `SupportMovementRecordOut` without internal/audit fields | `app/auth.py`, `app/schemas.py` |
| Noisy-neighbor protection & concurrency | Per-firm sliding-window rate limiter (`429` + `Retry-After`), sorted `(client_ref, currency)` locks, SQLite write serialization + Postgres `FOR UPDATE` | `app/ratelimit.py`, `app/ledger.py` |

## 2. Data Model

- **`firms`**: Tenant configuration (`id`, `name`, `allow_overdraft`).
- **`api_keys`**: SHA-256 hashed credentials bound to `(firm_id, actor_id, role)`.
- **`client_accounts`**: Per-`(firm_id, client_ref, currency)` balance anchor used for atomic concurrency locking and $O(1)$ current balance lookups.
- **`ledger_entries`**: Append-only monetary movements (`deposit`, `withdrawal`, `fee`, `transfer_in`, `transfer_out`, `reversal`), storing `amount_minor`, `signed_amount_minor`, `effective_at`, `recorded_at`, `external_id`, `content_hash`, `transfer_group_id`, `reverses_entry_id`, `supersedes_entry_id`, and `flagged_suspicious`.
- **`monthly_client_summaries`**: Atomic rollup per `(firm_id, client_ref, currency, YYYY-MM)` tracking `inflows_minor`, `outflows_minor`, `fees_minor`, `transfers_in_minor`, `transfers_out_minor`, `reversals_net_minor`, `net_change_minor`, and `entry_count`.
- **`audit_logs`**: Append-only compliance log capturing `actor_id`, `actor_role`, `action`, `resource_type`, `resource_id`, `reason`, `before_state`, `after_state`, and `created_at`.

## 3. Role-Based Access Control (RBAC)

Authenticate requests with `X-API-Key: <key>`. Seeded demo keys from `python -m app.seed`:

| Role | Demo Key (`northbridge`) | Allowed Capabilities |
| --- | --- | --- |
| `support` | `nb_support_dev_key` | Client balance (`as_of`), stripped client movement lookup |
| `analyst` | `nb_analyst_dev_key` | Client balance, full client movements, monthly summaries, CSV/JSON history export |
| `advisor` | `nb_advisor_dev_key` | All `analyst` reads + single/bulk/CSV movement posting, reversals, corrections |
| `compliance` | `nb_compliance_dev_key` | Read client reports + exclusive access to `GET /v1/audit-logs` and `GET /v1/compliance/flagged` |

A second seeded firm (`meridian`, key `mw_advisor_dev_key`) is included to verify cross-tenant isolation manually.

## 4. API Endpoints

- `GET /health` — Service liveness check.
- `POST /v1/movements` — Record a single `deposit`, `withdrawal`, `fee`, or `transfer` (`201` created, `200` duplicate, `409` idempotency conflict, `422` insufficient funds).
- `POST /v1/movements/bulk` — JSON bulk ingestion with per-row status reporting.
- `POST /v1/movements/bulk-csv` — Multipart CSV upload (`client_ref,movement_type,amount,currency,effective_at[,external_id,counterparty_ref,description]`).
- `POST /v1/movements/{entry_id}/reverse` — Reverse an entry (or both legs of a transfer) with mandatory `reason`.
- `POST /v1/movements/{entry_id}/correct` — Atomically reverse an erroneous entry and post its replacement linked via `supersedes_entry_id`.
- `GET /v1/clients/{client_ref}/balance` — Current or historical balance (`?as_of=YYYY-MM-DD` or ISO-8601; optional `?recorded_as_of=...`).
- `GET /v1/clients/{client_ref}/movements` — Paginated client history (`currency`, `movement_type`, `from_date`, `to_date`, `limit`, `offset`).
- `GET /v1/clients/{client_ref}/summary/monthly` — Fast monthly cashflow breakdown (`from_month`, `to_month`, `currency`).
- `GET /v1/clients/{client_ref}/export` — Export client history (`?format=csv` or `?format=json`; neutralizes CSV spreadsheet formula prefixes).
- `GET /v1/audit-logs` — Firm-scoped compliance audit trail (`resource_id`, `actor_id`, `limit`).
- `GET /v1/compliance/flagged` — Firm-scoped suspicious movements.

## 5. Verification & Configuration

- **Environment variables** (`LEDGER_` prefix in `app/config.py`): `LEDGER_DATABASE_URL` (defaults to `sqlite:///./ledger.db`, supports PostgreSQL URLs), `LEDGER_ALLOW_OVERDRAFT` (`false`), `LEDGER_MAX_BULK_ROWS` (`5000`), `LEDGER_RATE_LIMIT_PER_MINUTE` (`300`).
- **Test suite**: `.venv/bin/pytest -v` runs 14 tests covering exact minor-unit multi-currency math, input validation, partial-success bulk JSON/CSV, suspicious flagging, tenant isolation, RBAC least privilege, per-firm rate limiting, idempotency, multi-threaded overdraft & bidirectional transfer concurrency, ORM/DB immutability, reversals/corrections, quarter-end balances, and monthly summary reconciliation.
