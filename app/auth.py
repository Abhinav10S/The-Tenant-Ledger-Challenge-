import hashlib
from dataclasses import dataclass
from enum import StrEnum

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import ApiKey
from app.ratelimit import rate_limiter


class Role(StrEnum):
    SUPPORT = "support"
    ANALYST = "analyst"
    ADVISOR = "advisor"
    COMPLIANCE = "compliance"


@dataclass(frozen=True)
class Principal:
    firm_id: str
    actor_id: str
    role: Role


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def get_current_principal(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> Principal:
    if not x_api_key or not x_api_key.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key header",
        )

    key_hash = hash_api_key(x_api_key.strip())
    api_key = db.scalar(
        select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True))
    )
    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive API key",
        )

    rate_limiter.check(api_key.firm_id)

    return Principal(
        firm_id=api_key.firm_id,
        actor_id=api_key.actor_id,
        role=Role(api_key.role),
    )


def require_roles(*allowed_roles: Role):
    allowed = set(allowed_roles)

    def _dependency(principal: Principal = Depends(get_current_principal)) -> Principal:
        if principal.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{principal.role.value}' is not permitted for this operation",
            )
        return principal

    return _dependency
