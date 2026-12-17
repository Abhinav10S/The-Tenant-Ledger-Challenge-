# AI Usage

## Tools Used
- **Antigravity coding assistant**: Used to scaffold the FastAPI/SQLAlchemy architecture, write the core ledger engine, design the concurrency/immutability mechanisms, and author the `pytest` verification suite.

## Key Prompts & Workflow
1. Designed the multi-tenant data model (`firms`, `api_keys`, `client_accounts`, `ledger_entries`, `monthly_client_summaries`, `audit_logs`) with strict `firm_id` scoping and integer minor-unit arithmetic.
2. Implemented per-row isolated bulk ingestion (JSON and CSV), idempotency via `(firm_id, external_id, leg)` + content-hash fallback, atomic double-entry transfers, reversals/corrections, and RBAC projections.
3. Generated targeted tests covering exact multi-currency math, concurrent overdraft races, bidirectional transfers, tenant isolation, immutability triggers, quarter-end point-in-time queries, and monthly rollups.

## What Was Corrected or Rejected
- **Rejected floating-point / implicit rounding**: Replaced naive float/Decimal rounding with strict minor-unit scale validation (`app/currencies.py`) and a Pydantic `before` validator rejecting `bool` and `float` inputs (`app/schemas.py`) so `10.123` USD or `True` never coerces silently.
- **Corrected unhandled `ValueError` in currency validation**: Initial test run surfaced a `500` when passing an unknown currency (`ZZZ`) because `get_currency_spec` raised `ValueError`; wrapped it in `_require_currency_spec` (`app/ledger.py`) to return `400`.
- **Corrected SQLite concurrency & snapshot boundary**: Identified that `get_current_principal` opens an implicit read transaction on the request's `Session`, which would leave concurrent SQLite threads on stale snapshots or trigger `DEFERRED -> RESERVED` lock errors; added `_write_transaction` to clear the auth read snapshot and serialize SQLite writes while using `SELECT ... FOR UPDATE` on PostgreSQL.
- **Corrected transfer reversals**: Rather than reversing a single leg (which would unbalance internal transfers), enforced atomic two-leg reversal via `transfer_group_id`.
