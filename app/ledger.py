import csv
import hashlib
import io
import json
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import Principal
from app.config import settings
from app.currencies import format_minor_to_decimal_str, get_currency_spec, parse_amount_to_minor
from app.models import AuditLog, ClientAccount, Firm, LedgerEntry, MonthlyClientSummary, utcnow
from app.schemas import (
    AuditLogOut,
    BulkMovementResponse,
    BulkRowResultOut,
    ClientBalanceResponse,
    CorrectionResponse,
    CurrencyBalanceOut,
    MonthlySummaryItemOut,
    MonthlySummaryResponse,
    MovementRecordOut,
    MovementRequest,
    SupportMovementRecordOut,
)

CLIENT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$")
ALLOWED_INPUT_TYPES = {"deposit", "withdrawal", "fee", "transfer"}

# Serializes SQLite write transactions within the process so concurrent threads
# never collide on SQLite's DEFERRED -> RESERVED lock upgrade or read stale snapshots.
_SQLITE_WRITE_LOCK = threading.RLock()


class LedgerError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@contextmanager
def _write_transaction(db: Session):
    """Acquire safe write serialization for SQLite and clear stale read snapshots."""
    is_sqlite = db.bind is not None and db.bind.dialect.name == "sqlite"
    if is_sqlite:
        with _SQLITE_WRITE_LOCK:
            if db.in_transaction():
                db.rollback()
            yield
    else:
        if db.in_transaction():
            db.commit()
        yield


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _require_currency_spec(currency: str):
    try:
        return get_currency_spec(currency)
    except ValueError as exc:
        raise LedgerError(str(exc), 400) from exc


def validate_client_ref(client_ref: str, field_name: str = "client_ref") -> str:
    if not isinstance(client_ref, str):
        raise LedgerError(f"{field_name} must be a string", 400)
    cleaned = client_ref.strip()
    if "@" in cleaned or not CLIENT_REF_RE.match(cleaned):
        raise LedgerError(
            f"{field_name} must be an opaque reference (2-64 chars, alphanumeric/._-, no PII/emails)",
            400,
        )
    return cleaned


def parse_effective_at(raw_value: str, *, end_of_day_if_date_only: bool = False) -> datetime:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise LedgerError("effective_at is required", 400)
    text = raw_value.strip()

    if len(text) == 10 and re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        try:
            d = datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise LedgerError(f"Invalid date: {raw_value!r}", 400) from exc
        if end_of_day_if_date_only:
            return datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=timezone.utc)
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise LedgerError(f"Invalid ISO-8601 timestamp: {raw_value!r}", 400) from exc

    return _ensure_utc(dt)


def validate_movement_effective_at(raw_value: str) -> datetime:
    dt = parse_effective_at(raw_value, end_of_day_if_date_only=False)
    now = utcnow()
    if dt > now + timedelta(seconds=5):
        raise LedgerError("effective_at cannot be in the future", 400)
    oldest_allowed = now - timedelta(days=settings.max_backdate_days)
    if dt < oldest_allowed:
        raise LedgerError(
            f"effective_at cannot be older than {settings.max_backdate_days} days", 400
        )
    return dt


def _compute_content_hash(
    firm_id: str,
    client_ref: str,
    movement_type: str,
    amount_minor: int,
    currency: str,
    effective_at: datetime,
    counterparty_ref: str | None,
) -> str:
    payload = "|".join(
        [
            firm_id,
            client_ref,
            movement_type,
            str(amount_minor),
            currency,
            _ensure_utc(effective_at).isoformat(),
            counterparty_ref or "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get_or_create_locked_accounts(
    db: Session,
    firm_id: str,
    account_keys: list[tuple[str, str]],
) -> dict[tuple[str, str], ClientAccount]:
    """Fetch and lock client accounts in deterministic order to avoid deadlocks."""
    is_postgres = db.bind is not None and db.bind.dialect.name != "sqlite"
    ordered_keys = sorted(set(account_keys))
    accounts: dict[tuple[str, str], ClientAccount] = {}

    for client_ref, currency in ordered_keys:
        stmt = select(ClientAccount).where(
            ClientAccount.firm_id == firm_id,
            ClientAccount.client_ref == client_ref,
            ClientAccount.currency == currency,
        )
        if is_postgres:
            stmt = stmt.with_for_update()

        acct = db.scalar(stmt)
        if acct is None:
            acct = ClientAccount(
                firm_id=firm_id,
                client_ref=client_ref,
                currency=currency,
                balance_minor=0,
                entry_count=0,
                version=1,
            )
            try:
                with db.begin_nested():
                    db.add(acct)
                    db.flush()
            except IntegrityError:
                stmt2 = select(ClientAccount).where(
                    ClientAccount.firm_id == firm_id,
                    ClientAccount.client_ref == client_ref,
                    ClientAccount.currency == currency,
                )
                if is_postgres:
                    stmt2 = stmt2.with_for_update()
                acct = db.scalar(stmt2)
                if acct is None:
                    raise
        accounts[(client_ref, currency)] = acct

    return accounts


def _apply_to_monthly_summary(
    db: Session,
    firm_id: str,
    client_ref: str,
    currency: str,
    effective_at: datetime,
    movement_type: str,
    amount_minor: int,
    signed_amount_minor: int,
) -> None:
    ym = _ensure_utc(effective_at).strftime("%Y-%m")
    is_postgres = db.bind is not None and db.bind.dialect.name != "sqlite"
    stmt = select(MonthlyClientSummary).where(
        MonthlyClientSummary.firm_id == firm_id,
        MonthlyClientSummary.client_ref == client_ref,
        MonthlyClientSummary.currency == currency,
        MonthlyClientSummary.year_month == ym,
    )
    if is_postgres:
        stmt = stmt.with_for_update()

    summary = db.scalar(stmt)
    if summary is None:
        summary = MonthlyClientSummary(
            firm_id=firm_id,
            client_ref=client_ref,
            currency=currency,
            year_month=ym,
            inflows_minor=0,
            outflows_minor=0,
            fees_minor=0,
            transfers_in_minor=0,
            transfers_out_minor=0,
            reversals_net_minor=0,
            net_change_minor=0,
            entry_count=0,
        )
        db.add(summary)
        db.flush()

    if movement_type == "deposit":
        summary.inflows_minor += amount_minor
    elif movement_type == "withdrawal":
        summary.outflows_minor += amount_minor
    elif movement_type == "fee":
        summary.fees_minor += amount_minor
    elif movement_type == "transfer_in":
        summary.transfers_in_minor += amount_minor
    elif movement_type == "transfer_out":
        summary.transfers_out_minor += amount_minor
    elif movement_type == "reversal":
        summary.reversals_net_minor += signed_amount_minor

    summary.net_change_minor += signed_amount_minor
    summary.entry_count += 1


def _record_audit(
    db: Session,
    principal: Principal,
    action: str,
    resource_type: str,
    resource_id: str,
    *,
    reason: str | None = None,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> None:
    db.add(
        AuditLog(
            firm_id=principal.firm_id,
            actor_id=principal.actor_id,
            actor_role=principal.role.value,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            reason=reason,
            before_state=json.dumps(before_state, default=str) if before_state is not None else None,
            after_state=json.dumps(after_state, default=str) if after_state is not None else None,
        )
    )


def _entry_to_out(entry: LedgerEntry) -> MovementRecordOut:
    return MovementRecordOut(
        id=entry.id,
        client_ref=entry.client_ref,
        movement_type=entry.movement_type,
        currency=entry.currency,
        amount=format_minor_to_decimal_str(entry.amount_minor, entry.currency),
        signed_amount=format_minor_to_decimal_str(entry.signed_amount_minor, entry.currency),
        effective_at=_ensure_utc(entry.effective_at),
        recorded_at=_ensure_utc(entry.recorded_at),
        external_id=entry.external_id,
        counterparty_ref=entry.counterparty_ref,
        transfer_group_id=entry.transfer_group_id,
        reverses_entry_id=entry.reverses_entry_id,
        supersedes_entry_id=entry.supersedes_entry_id,
        description=entry.description,
        flagged_suspicious=entry.flagged_suspicious,
        suspicious_reason=entry.suspicious_reason,
        recorded_by=entry.recorded_by,
    )


def _entry_to_support_out(entry: LedgerEntry) -> SupportMovementRecordOut:
    return SupportMovementRecordOut(
        id=entry.id,
        client_ref=entry.client_ref,
        movement_type=entry.movement_type,
        currency=entry.currency,
        amount=format_minor_to_decimal_str(entry.amount_minor, entry.currency),
        signed_amount=format_minor_to_decimal_str(entry.signed_amount_minor, entry.currency),
        effective_at=_ensure_utc(entry.effective_at),
        description=entry.description,
        is_reversal=entry.movement_type == "reversal",
    )


def _entry_snapshot(entry: LedgerEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "client_ref": entry.client_ref,
        "movement_type": entry.movement_type,
        "currency": entry.currency,
        "amount_minor": entry.amount_minor,
        "signed_amount_minor": entry.signed_amount_minor,
        "effective_at": _ensure_utc(entry.effective_at).isoformat(),
        "external_id": entry.external_id,
        "counterparty_ref": entry.counterparty_ref,
        "transfer_group_id": entry.transfer_group_id,
    }


def _evaluate_suspicious(
    db: Session,
    firm_id: str,
    currency: str,
    amount_minor: int,
    content_hash: str,
    external_id: str | None,
) -> tuple[bool, str | None]:
    reasons: list[str] = []
    spec = get_currency_spec(currency)
    if amount_minor >= spec.large_threshold_minor:
        reasons.append("unusually_large_amount")

    if external_id is not None:
        cutoff = utcnow() - timedelta(minutes=10)
        recent_match = db.scalar(
            select(LedgerEntry.id).where(
                LedgerEntry.firm_id == firm_id,
                LedgerEntry.content_hash == content_hash,
                LedgerEntry.recorded_at >= cutoff,
                LedgerEntry.external_id != external_id,
            )
        )
        if recent_match is not None:
            reasons.append("potential_duplicate_different_external_id")

    if not reasons:
        return False, None
    return True, "; ".join(reasons)


def _post_movement_in_tx(
    db: Session,
    principal: Principal,
    req: MovementRequest,
    *,
    batch_id: str | None = None,
    supersedes_entry_id: str | None = None,
) -> tuple[str, LedgerEntry, LedgerEntry | None]:
    client_ref = validate_client_ref(req.client_ref, "client_ref")
    if req.movement_type not in ALLOWED_INPUT_TYPES:
        raise LedgerError(f"Invalid movement_type: {req.movement_type!r}", 400)

    spec = _require_currency_spec(req.currency)
    try:
        amount_minor = parse_amount_to_minor(req.amount, spec.code)
    except ValueError as exc:
        raise LedgerError(str(exc), 400) from exc

    effective_at = validate_movement_effective_at(req.effective_at)

    external_id: str | None = None
    if req.external_id is not None:
        external_id = req.external_id.strip()
        if not external_id:
            raise LedgerError("external_id cannot be blank whitespace", 400)

    counterparty_ref: str | None = None
    if req.movement_type == "transfer":
        if not req.counterparty_ref:
            raise LedgerError("counterparty_ref is required for transfers", 400)
        counterparty_ref = validate_client_ref(req.counterparty_ref, "counterparty_ref")
        if counterparty_ref == client_ref:
            raise LedgerError("Self-transfers are not permitted", 400)
    elif req.counterparty_ref is not None:
        raise LedgerError("counterparty_ref is only allowed for transfers", 400)

    content_hash = _compute_content_hash(
        principal.firm_id,
        client_ref,
        req.movement_type,
        amount_minor,
        spec.code,
        effective_at,
        counterparty_ref,
    )

    # Idempotency check by (firm_id, external_id)
    if external_id is not None:
        expected_leg = "out" if req.movement_type == "transfer" else "single"
        existing = db.scalar(
            select(LedgerEntry).where(
                LedgerEntry.firm_id == principal.firm_id,
                LedgerEntry.external_id == external_id,
                LedgerEntry.leg == expected_leg,
            )
        )
        if existing is None:
            # Also check if external_id was previously used with a different leg/type
            other_existing = db.scalar(
                select(LedgerEntry).where(
                    LedgerEntry.firm_id == principal.firm_id,
                    LedgerEntry.external_id == external_id,
                )
            )
            if other_existing is not None:
                raise LedgerError(
                    f"external_id '{external_id}' already used with different movement parameters",
                    409,
                )
        else:
            if existing.content_hash != content_hash:
                raise LedgerError(
                    f"external_id '{external_id}' already used with different movement parameters",
                    409,
                )
            counterparty_entry = None
            if existing.transfer_group_id:
                counterparty_entry = db.scalar(
                    select(LedgerEntry).where(
                        LedgerEntry.firm_id == principal.firm_id,
                        LedgerEntry.transfer_group_id == existing.transfer_group_id,
                        LedgerEntry.leg == "in",
                    )
                )
            return "duplicate", existing, counterparty_entry
    else:
        # Without external_id, detect exact content duplicates that have not been reversed
        reversed_ids_subq = select(LedgerEntry.reverses_entry_id).where(
            LedgerEntry.firm_id == principal.firm_id,
            LedgerEntry.reverses_entry_id.is_not(None),
        )
        existing = db.scalar(
            select(LedgerEntry).where(
                LedgerEntry.firm_id == principal.firm_id,
                LedgerEntry.content_hash == content_hash,
                LedgerEntry.leg.in_(["single", "out"]),
                LedgerEntry.id.not_in(reversed_ids_subq),
            )
        )
        if existing is not None:
            counterparty_entry = None
            if existing.transfer_group_id:
                counterparty_entry = db.scalar(
                    select(LedgerEntry).where(
                        LedgerEntry.firm_id == principal.firm_id,
                        LedgerEntry.transfer_group_id == existing.transfer_group_id,
                        LedgerEntry.leg == "in",
                    )
                )
            return "duplicate", existing, counterparty_entry

    firm = db.scalar(select(Firm).where(Firm.id == principal.firm_id))
    if firm is None:
        raise LedgerError("Firm not found", 404)

    account_keys = [(client_ref, spec.code)]
    if counterparty_ref:
        account_keys.append((counterparty_ref, spec.code))
    accounts = _get_or_create_locked_accounts(db, principal.firm_id, account_keys)

    source_account = accounts[(client_ref, spec.code)]
    is_debit = req.movement_type in {"withdrawal", "fee", "transfer"}
    if is_debit and not firm.allow_overdraft and source_account.balance_minor < amount_minor:
        raise LedgerError(
            f"Insufficient funds for client '{client_ref}' in {spec.code}",
            422,
        )

    flagged, suspicious_reason = _evaluate_suspicious(
        db, principal.firm_id, spec.code, amount_minor, content_hash, external_id
    )
    now = utcnow()

    if req.movement_type == "transfer":
        assert counterparty_ref is not None
        transfer_group_id = str(uuid.uuid4())
        out_entry = LedgerEntry(
            firm_id=principal.firm_id,
            client_ref=client_ref,
            movement_type="transfer_out",
            leg="out",
            currency=spec.code,
            amount_minor=amount_minor,
            signed_amount_minor=-amount_minor,
            external_id=external_id,
            content_hash=content_hash,
            transfer_group_id=transfer_group_id,
            counterparty_ref=counterparty_ref,
            supersedes_entry_id=supersedes_entry_id,
            effective_at=effective_at,
            recorded_at=now,
            recorded_by=principal.actor_id,
            description=req.description,
            batch_id=batch_id,
            flagged_suspicious=flagged,
            suspicious_reason=suspicious_reason,
        )
        in_entry = LedgerEntry(
            firm_id=principal.firm_id,
            client_ref=counterparty_ref,
            movement_type="transfer_in",
            leg="in",
            currency=spec.code,
            amount_minor=amount_minor,
            signed_amount_minor=amount_minor,
            external_id=external_id,
            content_hash=content_hash,
            transfer_group_id=transfer_group_id,
            counterparty_ref=client_ref,
            supersedes_entry_id=supersedes_entry_id,
            effective_at=effective_at,
            recorded_at=now,
            recorded_by=principal.actor_id,
            description=req.description,
            batch_id=batch_id,
            flagged_suspicious=flagged,
            suspicious_reason=suspicious_reason,
        )
        db.add(out_entry)
        db.add(in_entry)
        db.flush()

        dest_account = accounts[(counterparty_ref, spec.code)]
        source_account.balance_minor -= amount_minor
        source_account.entry_count += 1
        source_account.version += 1
        source_account.updated_at = now

        dest_account.balance_minor += amount_minor
        dest_account.entry_count += 1
        dest_account.version += 1
        dest_account.updated_at = now

        _apply_to_monthly_summary(
            db, principal.firm_id, client_ref, spec.code, effective_at, "transfer_out", amount_minor, -amount_minor
        )
        _apply_to_monthly_summary(
            db, principal.firm_id, counterparty_ref, spec.code, effective_at, "transfer_in", amount_minor, amount_minor
        )

        _record_audit(
            db,
            principal,
            "record_transfer",
            "ledger_entry",
            out_entry.id,
            after_state={"out": _entry_snapshot(out_entry), "in": _entry_snapshot(in_entry)},
        )
        return "accepted", out_entry, in_entry

    signed_minor = amount_minor if req.movement_type == "deposit" else -amount_minor
    entry = LedgerEntry(
        firm_id=principal.firm_id,
        client_ref=client_ref,
        movement_type=req.movement_type,
        leg="single",
        currency=spec.code,
        amount_minor=amount_minor,
        signed_amount_minor=signed_minor,
        external_id=external_id,
        content_hash=content_hash,
        supersedes_entry_id=supersedes_entry_id,
        effective_at=effective_at,
        recorded_at=now,
        recorded_by=principal.actor_id,
        description=req.description,
        batch_id=batch_id,
        flagged_suspicious=flagged,
        suspicious_reason=suspicious_reason,
    )
    db.add(entry)
    db.flush()

    source_account.balance_minor += signed_minor
    source_account.entry_count += 1
    source_account.version += 1
    source_account.updated_at = now

    _apply_to_monthly_summary(
        db, principal.firm_id, client_ref, spec.code, effective_at, req.movement_type, amount_minor, signed_minor
    )
    _record_audit(
        db,
        principal,
        f"record_{req.movement_type}",
        "ledger_entry",
        entry.id,
        after_state=_entry_snapshot(entry),
    )
    return "accepted", entry, None


def post_movement(
    db: Session,
    principal: Principal,
    req: MovementRequest,
) -> tuple[str, MovementRecordOut, MovementRecordOut | None]:
    with _write_transaction(db):
        try:
            status_val, entry, cp_entry = _post_movement_in_tx(db, principal, req)
            db.commit()
        except Exception:
            db.rollback()
            raise
        return status_val, _entry_to_out(entry), (_entry_to_out(cp_entry) if cp_entry else None)


def post_bulk_movements(
    db: Session,
    principal: Principal,
    rows: list[dict[str, Any]],
) -> BulkMovementResponse:
    if len(rows) > settings.max_bulk_rows:
        raise LedgerError(f"Batch exceeds maximum allowed {settings.max_bulk_rows} rows", 400)

    batch_id = str(uuid.uuid4())
    results: list[BulkRowResultOut] = []
    accepted = 0
    duplicates = 0
    rejected = 0

    for idx, raw_row in enumerate(rows):
        raw_ext_id = raw_row.get("external_id") if isinstance(raw_row, dict) else None
        ext_id_str = str(raw_ext_id).strip() if raw_ext_id is not None else None
        try:
            if not isinstance(raw_row, dict):
                raise LedgerError("Row must be a JSON object", 400)
            req = MovementRequest.model_validate(raw_row)
            with _write_transaction(db):
                try:
                    status_val, entry, cp_entry = _post_movement_in_tx(
                        db, principal, req, batch_id=batch_id
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
            if status_val == "accepted":
                accepted += 1
            else:
                duplicates += 1
            results.append(
                BulkRowResultOut(
                    row_index=idx,
                    external_id=entry.external_id,
                    status=status_val,  # type: ignore[arg-type]
                    entry_id=entry.id,
                    counterparty_entry_id=cp_entry.id if cp_entry else None,
                    flagged_suspicious=entry.flagged_suspicious,
                    suspicious_reason=entry.suspicious_reason,
                )
            )
        except LedgerError as exc:
            rejected += 1
            results.append(
                BulkRowResultOut(
                    row_index=idx,
                    external_id=ext_id_str,
                    status="rejected",
                    error=exc.message,
                )
            )
        except Exception as exc:
            rejected += 1
            results.append(
                BulkRowResultOut(
                    row_index=idx,
                    external_id=ext_id_str,
                    status="rejected",
                    error=str(exc),
                )
            )

    return BulkMovementResponse(
        batch_id=batch_id,
        total_rows=len(rows),
        accepted_count=accepted,
        duplicate_count=duplicates,
        rejected_count=rejected,
        results=results,
    )


def parse_csv_movements(csv_bytes: bytes) -> list[dict[str, Any]]:
    try:
        text = csv_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise LedgerError("CSV file must be valid UTF-8", 400) from exc

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise LedgerError("CSV file is empty or missing headers", 400)

    required_cols = {"client_ref", "movement_type", "amount", "currency", "effective_at"}
    present_cols = {col.strip() for col in reader.fieldnames if col}
    missing = sorted(required_cols - present_cols)
    if missing:
        raise LedgerError(f"CSV missing required columns: {', '.join(missing)}", 400)

    rows: list[dict[str, Any]] = []
    for raw in reader:
        cleaned: dict[str, Any] = {}
        for key, val in raw.items():
            if key is None:
                continue
            k = key.strip()
            v = val.strip() if isinstance(val, str) else val
            if v == "":
                v = None
            cleaned[k] = v
        rows.append(cleaned)

    if not rows:
        raise LedgerError("CSV file contains no data rows", 400)
    return rows


def _reverse_entry_in_tx(
    db: Session,
    principal: Principal,
    entry_id: str,
    reason: str,
    effective_at_override: str | None = None,
) -> tuple[list[LedgerEntry], list[LedgerEntry]]:
    target = db.scalar(
        select(LedgerEntry).where(
            LedgerEntry.id == entry_id,
            LedgerEntry.firm_id == principal.firm_id,
        )
    )
    if target is None:
        raise LedgerError("Ledger entry not found", 404)
    if target.movement_type == "reversal":
        raise LedgerError("Cannot reverse a reversal entry", 409)

    entries_to_reverse = [target]
    if target.transfer_group_id:
        pair = db.scalars(
            select(LedgerEntry)
            .where(
                LedgerEntry.firm_id == principal.firm_id,
                LedgerEntry.transfer_group_id == target.transfer_group_id,
            )
            .order_by(LedgerEntry.leg.asc())
        ).all()
        entries_to_reverse = list(pair)

    target_ids = [e.id for e in entries_to_reverse]
    already_reversed = db.scalar(
        select(LedgerEntry.id).where(LedgerEntry.reverses_entry_id.in_(target_ids))
    )
    if already_reversed is not None:
        raise LedgerError("Ledger entry has already been reversed", 409)

    rev_effective_at: datetime | None = None
    if effective_at_override is not None:
        rev_effective_at = validate_movement_effective_at(effective_at_override)
        for orig in entries_to_reverse:
            if rev_effective_at < _ensure_utc(orig.effective_at):
                raise LedgerError(
                    "Reversal effective_at cannot precede original entry effective_at", 400
                )

    firm = db.scalar(select(Firm).where(Firm.id == principal.firm_id))
    assert firm is not None

    account_keys = [(e.client_ref, e.currency) for e in entries_to_reverse]
    accounts = _get_or_create_locked_accounts(db, principal.firm_id, account_keys)

    for orig in entries_to_reverse:
        acct = accounts[(orig.client_ref, orig.currency)]
        reversal_signed = -orig.signed_amount_minor
        if reversal_signed < 0 and not firm.allow_overdraft and acct.balance_minor + reversal_signed < 0:
            raise LedgerError(
                f"Cannot reverse entry: client '{orig.client_ref}' has insufficient {orig.currency} balance",
                422,
            )

    now = utcnow()
    reversals: list[LedgerEntry] = []
    for orig in entries_to_reverse:
        acct = accounts[(orig.client_ref, orig.currency)]
        eff = rev_effective_at or _ensure_utc(orig.effective_at)
        reversal_signed = -orig.signed_amount_minor
        c_hash = _compute_content_hash(
            principal.firm_id,
            orig.client_ref,
            "reversal",
            orig.amount_minor,
            orig.currency,
            eff,
            orig.counterparty_ref,
        )
        rev = LedgerEntry(
            firm_id=principal.firm_id,
            client_ref=orig.client_ref,
            movement_type="reversal",
            leg="single" if not orig.transfer_group_id else f"rev_{orig.leg}",
            currency=orig.currency,
            amount_minor=orig.amount_minor,
            signed_amount_minor=reversal_signed,
            external_id=None,
            content_hash=c_hash,
            transfer_group_id=orig.transfer_group_id,
            counterparty_ref=orig.counterparty_ref,
            reverses_entry_id=orig.id,
            effective_at=eff,
            recorded_at=now,
            recorded_by=principal.actor_id,
            description=f"Reversal: {reason}",
        )
        db.add(rev)
        db.flush()
        reversals.append(rev)

        acct.balance_minor += reversal_signed
        acct.entry_count += 1
        acct.version += 1
        acct.updated_at = now

        _apply_to_monthly_summary(
            db,
            principal.firm_id,
            orig.client_ref,
            orig.currency,
            eff,
            "reversal",
            orig.amount_minor,
            reversal_signed,
        )

    return entries_to_reverse, reversals


def reverse_entry(
    db: Session,
    principal: Principal,
    entry_id: str,
    reason: str,
    effective_at_override: str | None = None,
) -> list[MovementRecordOut]:
    cleaned_reason = reason.strip()
    if len(cleaned_reason) < 3:
        raise LedgerError("Reversal reason must be at least 3 characters", 400)

    with _write_transaction(db):
        try:
            originals, reversals = _reverse_entry_in_tx(
                db, principal, entry_id, cleaned_reason, effective_at_override
            )
            _record_audit(
                db,
                principal,
                "reverse_entry",
                "ledger_entry",
                entry_id,
                reason=cleaned_reason,
                before_state={"reversed": [_entry_snapshot(o) for o in originals]},
                after_state={"reversals": [_entry_snapshot(r) for r in reversals]},
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        return [_entry_to_out(r) for r in reversals]


def correct_entry(
    db: Session,
    principal: Principal,
    entry_id: str,
    reason: str,
    replacement: MovementRequest,
) -> CorrectionResponse:
    cleaned_reason = reason.strip()
    if len(cleaned_reason) < 3:
        raise LedgerError("Correction reason must be at least 3 characters", 400)

    with _write_transaction(db):
        try:
            originals, reversals = _reverse_entry_in_tx(
                db, principal, entry_id, f"Correction: {cleaned_reason}"
            )
            status_val, rep_entry, rep_cp_entry = _post_movement_in_tx(
                db, principal, replacement, supersedes_entry_id=entry_id
            )
            if status_val == "duplicate":
                raise LedgerError(
                    "Replacement movement duplicates an existing unreversed entry", 409
                )

            _record_audit(
                db,
                principal,
                "correct_entry",
                "ledger_entry",
                entry_id,
                reason=cleaned_reason,
                before_state={"originals": [_entry_snapshot(o) for o in originals]},
                after_state={
                    "reversals": [_entry_snapshot(r) for r in reversals],
                    "replacement": _entry_snapshot(rep_entry),
                },
            )
            db.commit()
        except Exception:
            db.rollback()
            raise

        return CorrectionResponse(
            reversed_entry_ids=[o.id for o in originals],
            reversal_entry_ids=[r.id for r in reversals],
            replacement_entry=_entry_to_out(rep_entry),
            replacement_counterparty_entry=_entry_to_out(rep_cp_entry) if rep_cp_entry else None,
        )


def get_client_balance(
    db: Session,
    principal: Principal,
    client_ref: str,
    *,
    as_of: str | None = None,
    recorded_as_of: str | None = None,
) -> ClientBalanceResponse:
    cleaned_ref = validate_client_ref(client_ref, "client_ref")
    as_of_dt = parse_effective_at(as_of, end_of_day_if_date_only=True) if as_of else None
    rec_dt = parse_effective_at(recorded_as_of, end_of_day_if_date_only=True) if recorded_as_of else None

    # Verify client exists within this firm (prevent cross-tenant probing)
    has_any = db.scalar(
        select(ClientAccount.id).where(
            ClientAccount.firm_id == principal.firm_id,
            ClientAccount.client_ref == cleaned_ref,
        )
    )
    if has_any is None:
        raise LedgerError("Client not found", 404)

    if as_of_dt is None and rec_dt is None:
        accounts = db.scalars(
            select(ClientAccount)
            .where(
                ClientAccount.firm_id == principal.firm_id,
                ClientAccount.client_ref == cleaned_ref,
            )
            .order_by(ClientAccount.currency.asc())
        ).all()
        balances = [
            CurrencyBalanceOut(
                currency=a.currency,
                balance=format_minor_to_decimal_str(a.balance_minor, a.currency),
                balance_minor=a.balance_minor,
                entry_count=a.entry_count,
            )
            for a in accounts
        ]
        return ClientBalanceResponse(client_ref=cleaned_ref, as_of=None, balances=balances)

    stmt = (
        select(
            LedgerEntry.currency,
            func.coalesce(func.sum(LedgerEntry.signed_amount_minor), 0),
            func.count(LedgerEntry.id),
        )
        .where(
            LedgerEntry.firm_id == principal.firm_id,
            LedgerEntry.client_ref == cleaned_ref,
        )
        .group_by(LedgerEntry.currency)
        .order_by(LedgerEntry.currency.asc())
    )
    if as_of_dt is not None:
        stmt = stmt.where(LedgerEntry.effective_at <= as_of_dt)
    if rec_dt is not None:
        stmt = stmt.where(LedgerEntry.recorded_at <= rec_dt)

    rows = db.execute(stmt).all()
    balances = [
        CurrencyBalanceOut(
            currency=cur,
            balance=format_minor_to_decimal_str(int(total_minor), cur),
            balance_minor=int(total_minor),
            entry_count=int(cnt),
        )
        for cur, total_minor, cnt in rows
    ]
    return ClientBalanceResponse(
        client_ref=cleaned_ref,
        as_of=as_of_dt,
        recorded_as_of=rec_dt,
        balances=balances,
    )


def get_client_movements(
    db: Session,
    principal: Principal,
    client_ref: str,
    *,
    currency: str | None = None,
    movement_type: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 100,
    offset: int = 0,
    support_view: bool = False,
) -> list[MovementRecordOut] | list[SupportMovementRecordOut]:
    cleaned_ref = validate_client_ref(client_ref, "client_ref")
    has_any = db.scalar(
        select(ClientAccount.id).where(
            ClientAccount.firm_id == principal.firm_id,
            ClientAccount.client_ref == cleaned_ref,
        )
    )
    if has_any is None:
        raise LedgerError("Client not found", 404)

    stmt = select(LedgerEntry).where(
        LedgerEntry.firm_id == principal.firm_id,
        LedgerEntry.client_ref == cleaned_ref,
    )
    if currency:
        stmt = stmt.where(LedgerEntry.currency == _require_currency_spec(currency).code)
    if movement_type:
        stmt = stmt.where(LedgerEntry.movement_type == movement_type.strip().lower())
    if from_date:
        stmt = stmt.where(
            LedgerEntry.effective_at >= parse_effective_at(from_date, end_of_day_if_date_only=False)
        )
    if to_date:
        stmt = stmt.where(
            LedgerEntry.effective_at <= parse_effective_at(to_date, end_of_day_if_date_only=True)
        )

    stmt = stmt.order_by(LedgerEntry.effective_at.desc(), LedgerEntry.recorded_at.desc()).offset(offset).limit(limit)
    entries = db.scalars(stmt).all()
    if support_view:
        return [_entry_to_support_out(e) for e in entries]
    return [_entry_to_out(e) for e in entries]


def get_monthly_summaries(
    db: Session,
    principal: Principal,
    client_ref: str,
    *,
    currency: str | None = None,
    from_month: str | None = None,
    to_month: str | None = None,
) -> MonthlySummaryResponse:
    cleaned_ref = validate_client_ref(client_ref, "client_ref")
    has_any = db.scalar(
        select(ClientAccount.id).where(
            ClientAccount.firm_id == principal.firm_id,
            ClientAccount.client_ref == cleaned_ref,
        )
    )
    if has_any is None:
        raise LedgerError("Client not found", 404)

    ym_re = re.compile(r"^\d{4}-\d{2}$")
    if from_month and not ym_re.match(from_month):
        raise LedgerError("from_month must be YYYY-MM", 400)
    if to_month and not ym_re.match(to_month):
        raise LedgerError("to_month must be YYYY-MM", 400)

    stmt = select(MonthlyClientSummary).where(
        MonthlyClientSummary.firm_id == principal.firm_id,
        MonthlyClientSummary.client_ref == cleaned_ref,
    )
    if currency:
        stmt = stmt.where(MonthlyClientSummary.currency == _require_currency_spec(currency).code)
    stmt = stmt.order_by(MonthlyClientSummary.currency.asc(), MonthlyClientSummary.year_month.asc())

    rows = db.scalars(stmt).all()

    running_by_currency: dict[str, int] = {}
    output: list[MonthlySummaryItemOut] = []
    for row in rows:
        running_by_currency[row.currency] = running_by_currency.get(row.currency, 0) + row.net_change_minor
        if from_month and row.year_month < from_month:
            continue
        if to_month and row.year_month > to_month:
            continue
        cur = row.currency
        output.append(
            MonthlySummaryItemOut(
                year_month=row.year_month,
                currency=cur,
                inflows=format_minor_to_decimal_str(row.inflows_minor, cur),
                outflows=format_minor_to_decimal_str(row.outflows_minor, cur),
                fees=format_minor_to_decimal_str(row.fees_minor, cur),
                transfers_in=format_minor_to_decimal_str(row.transfers_in_minor, cur),
                transfers_out=format_minor_to_decimal_str(row.transfers_out_minor, cur),
                reversals_net=format_minor_to_decimal_str(row.reversals_net_minor, cur),
                net_change=format_minor_to_decimal_str(row.net_change_minor, cur),
                closing_balance=format_minor_to_decimal_str(running_by_currency[cur], cur),
                entry_count=row.entry_count,
            )
        )

    return MonthlySummaryResponse(client_ref=cleaned_ref, summaries=output)


def export_client_history_csv(
    db: Session,
    principal: Principal,
    client_ref: str,
) -> str:
    cleaned_ref = validate_client_ref(client_ref, "client_ref")
    has_any = db.scalar(
        select(ClientAccount.id).where(
            ClientAccount.firm_id == principal.firm_id,
            ClientAccount.client_ref == cleaned_ref,
        )
    )
    if has_any is None:
        raise LedgerError("Client not found", 404)

    entries = db.scalars(
        select(LedgerEntry)
        .where(
            LedgerEntry.firm_id == principal.firm_id,
            LedgerEntry.client_ref == cleaned_ref,
        )
        .order_by(LedgerEntry.effective_at.asc(), LedgerEntry.recorded_at.asc())
    ).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "id",
            "client_ref",
            "movement_type",
            "currency",
            "amount",
            "signed_amount",
            "effective_at",
            "recorded_at",
            "external_id",
            "counterparty_ref",
            "transfer_group_id",
            "reverses_entry_id",
            "supersedes_entry_id",
            "description",
            "flagged_suspicious",
            "suspicious_reason",
        ]
    )
    def _csv_safe_text(value: str | None) -> str:
        if not value:
            return ""
        if value[0] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + value
        return value

    for e in entries:
        writer.writerow(
            [
                e.id,
                e.client_ref,
                e.movement_type,
                e.currency,
                format_minor_to_decimal_str(e.amount_minor, e.currency),
                format_minor_to_decimal_str(e.signed_amount_minor, e.currency),
                _ensure_utc(e.effective_at).isoformat(),
                _ensure_utc(e.recorded_at).isoformat(),
                _csv_safe_text(e.external_id),
                e.counterparty_ref or "",
                e.transfer_group_id or "",
                e.reverses_entry_id or "",
                e.supersedes_entry_id or "",
                _csv_safe_text(e.description),
                str(e.flagged_suspicious).lower(),
                _csv_safe_text(e.suspicious_reason),
            ]
        )
    return buf.getvalue()


def get_audit_logs(
    db: Session,
    principal: Principal,
    *,
    resource_id: str | None = None,
    actor_id: str | None = None,
    limit: int = 100,
) -> list[AuditLogOut]:
    stmt = select(AuditLog).where(AuditLog.firm_id == principal.firm_id)
    if resource_id:
        stmt = stmt.where(AuditLog.resource_id == resource_id)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    stmt = stmt.order_by(AuditLog.created_at.desc()).limit(limit)

    logs = db.scalars(stmt).all()
    return [
        AuditLogOut(
            id=log.id,
            actor_id=log.actor_id,
            actor_role=log.actor_role,
            action=log.action,
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            reason=log.reason,
            before_state=json.loads(log.before_state) if log.before_state else None,
            after_state=json.loads(log.after_state) if log.after_state else None,
            created_at=_ensure_utc(log.created_at),
        )
        for log in logs
    ]


def get_flagged_entries(
    db: Session,
    principal: Principal,
    *,
    limit: int = 100,
) -> list[MovementRecordOut]:
    entries = db.scalars(
        select(LedgerEntry)
        .where(
            LedgerEntry.firm_id == principal.firm_id,
            LedgerEntry.flagged_suspicious.is_(True),
        )
        .order_by(LedgerEntry.recorded_at.desc())
        .limit(limit)
    ).all()
    return [_entry_to_out(e) for e in entries]
