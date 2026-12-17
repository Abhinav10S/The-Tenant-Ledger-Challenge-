import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, File, Query, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.auth import Principal, Role, require_roles
from app.db import get_db, init_db
from app.ledger import (
    LedgerError,
    correct_entry,
    export_client_history_csv,
    get_audit_logs,
    get_client_balance,
    get_client_movements,
    get_flagged_entries,
    get_monthly_summaries,
    parse_csv_movements,
    post_bulk_movements,
    post_movement,
    reverse_entry,
)
from app.schemas import (
    AuditLogOut,
    BulkMovementRequest,
    BulkMovementResponse,
    ClientBalanceResponse,
    CorrectionResponse,
    CorrectRequest,
    MonthlySummaryResponse,
    MovementRecordOut,
    MovementRequest,
    MovementResultOut,
    ReverseRequest,
    SupportMovementRecordOut,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Tenant Ledger Platform",
    version="1.0.0",
    description="Multi-tenant immutable money-movement ledger for advisory firms",
    lifespan=lifespan,
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(LedgerError)
def handle_ledger_error(_request, exc: LedgerError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post(
    "/v1/movements",
    response_model=MovementResultOut,
    status_code=status.HTTP_201_CREATED,
)
def create_movement(
    payload: MovementRequest,
    response: Response,
    principal: Principal = Depends(require_roles(Role.ADVISOR)),
    db: Session = Depends(get_db),
):
    result_status, entry, cp_entry = post_movement(db, principal, payload)
    if result_status == "duplicate":
        response.status_code = status.HTTP_200_OK
    return MovementResultOut(
        status=result_status,  # type: ignore[arg-type]
        entry=entry,
        counterparty_entry=cp_entry,
    )


@app.post("/v1/movements/bulk", response_model=BulkMovementResponse)
def create_bulk_movements(
    payload: BulkMovementRequest,
    principal: Principal = Depends(require_roles(Role.ADVISOR)),
    db: Session = Depends(get_db),
):
    return post_bulk_movements(db, principal, payload.movements)


@app.post("/v1/movements/bulk-csv", response_model=BulkMovementResponse)
async def upload_bulk_csv(
    file: UploadFile = File(...),
    principal: Principal = Depends(require_roles(Role.ADVISOR)),
    db: Session = Depends(get_db),
):
    raw_bytes = await file.read()
    rows = parse_csv_movements(raw_bytes)
    return post_bulk_movements(db, principal, rows)


@app.post("/v1/movements/{entry_id}/reverse", response_model=list[MovementRecordOut])
def reverse_ledger_entry(
    entry_id: str,
    payload: ReverseRequest,
    principal: Principal = Depends(require_roles(Role.ADVISOR)),
    db: Session = Depends(get_db),
):
    return reverse_entry(
        db,
        principal,
        entry_id,
        payload.reason,
        effective_at_override=payload.effective_at,
    )


@app.post("/v1/movements/{entry_id}/correct", response_model=CorrectionResponse)
def correct_ledger_entry(
    entry_id: str,
    payload: CorrectRequest,
    principal: Principal = Depends(require_roles(Role.ADVISOR)),
    db: Session = Depends(get_db),
):
    return correct_entry(db, principal, entry_id, payload.reason, payload.replacement)


@app.get("/v1/clients/{client_ref}/balance", response_model=ClientBalanceResponse)
def read_client_balance(
    client_ref: str,
    as_of: str | None = Query(default=None),
    recorded_as_of: str | None = Query(default=None),
    principal: Principal = Depends(
        require_roles(Role.SUPPORT, Role.ANALYST, Role.ADVISOR, Role.COMPLIANCE)
    ),
    db: Session = Depends(get_db),
):
    return get_client_balance(db, principal, client_ref, as_of=as_of, recorded_as_of=recorded_as_of)


@app.get(
    "/v1/clients/{client_ref}/movements",
    response_model=list[MovementRecordOut] | list[SupportMovementRecordOut],
)
def read_client_movements(
    client_ref: str,
    currency: str | None = Query(default=None),
    movement_type: str | None = Query(default=None),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(
        require_roles(Role.SUPPORT, Role.ANALYST, Role.ADVISOR, Role.COMPLIANCE)
    ),
    db: Session = Depends(get_db),
):
    return get_client_movements(
        db,
        principal,
        client_ref,
        currency=currency,
        movement_type=movement_type,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
        support_view=(principal.role == Role.SUPPORT),
    )


@app.get("/v1/clients/{client_ref}/summary/monthly", response_model=MonthlySummaryResponse)
def read_monthly_summary(
    client_ref: str,
    currency: str | None = Query(default=None),
    from_month: str | None = Query(default=None),
    to_month: str | None = Query(default=None),
    principal: Principal = Depends(require_roles(Role.ANALYST, Role.ADVISOR, Role.COMPLIANCE)),
    db: Session = Depends(get_db),
):
    return get_monthly_summaries(
        db,
        principal,
        client_ref,
        currency=currency,
        from_month=from_month,
        to_month=to_month,
    )


@app.get("/v1/clients/{client_ref}/export")
def export_client_history(
    client_ref: str,
    format: str = Query(default="csv", pattern="^(csv|json)$"),
    principal: Principal = Depends(require_roles(Role.ANALYST, Role.ADVISOR, Role.COMPLIANCE)),
    db: Session = Depends(get_db),
):
    if format == "json":
        return get_client_movements(db, principal, client_ref, limit=10_000, offset=0)
    csv_body = export_client_history_csv(db, principal, client_ref)
    return PlainTextResponse(
        content=csv_body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{client_ref}-history.csv"'},
    )


@app.get("/v1/audit-logs", response_model=list[AuditLogOut])
def read_audit_logs(
    resource_id: str | None = Query(default=None),
    actor_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    principal: Principal = Depends(require_roles(Role.COMPLIANCE)),
    db: Session = Depends(get_db),
):
    return get_audit_logs(db, principal, resource_id=resource_id, actor_id=actor_id, limit=limit)


@app.get("/v1/compliance/flagged", response_model=list[MovementRecordOut])
def read_flagged_entries(
    limit: int = Query(default=100, ge=1, le=1000),
    principal: Principal = Depends(require_roles(Role.COMPLIANCE)),
    db: Session = Depends(get_db),
):
    return get_flagged_entries(db, principal, limit=limit)
