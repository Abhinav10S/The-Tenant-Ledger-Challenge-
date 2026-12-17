from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.auth import hash_api_key
from app.db import create_db_engine, get_db, init_db
from app.main import app
from app.models import ApiKey, Firm
from app.ratelimit import rate_limiter


KEYS = {
    "nb_advisor": ("northbridge", "nb-advisor-1", "advisor", "nb_advisor_test_key"),
    "nb_analyst": ("northbridge", "nb-analyst-1", "analyst", "nb_analyst_test_key"),
    "nb_support": ("northbridge", "nb-support-1", "support", "nb_support_test_key"),
    "nb_compliance": ("northbridge", "nb-compliance-1", "compliance", "nb_compliance_test_key"),
    "mw_advisor": ("meridian", "mw-advisor-1", "advisor", "mw_advisor_test_key"),
    "mw_compliance": ("meridian", "mw-compliance-1", "compliance", "mw_compliance_test_key"),
}


@pytest.fixture()
def db_session_factory(tmp_path: Path):
    db_file = tmp_path / "test_ledger.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    with TestingSessionLocal() as db:
        db.add(Firm(id="northbridge", name="Northbridge Advisory", allow_overdraft=False))
        db.add(Firm(id="meridian", name="Meridian Wealth", allow_overdraft=False))
        db.flush()
        for firm_id, actor_id, role, raw_key in KEYS.values():
            db.add(
                ApiKey(
                    firm_id=firm_id,
                    actor_id=actor_id,
                    role=role,
                    key_hash=hash_api_key(raw_key),
                    is_active=True,
                )
            )
        db.commit()

    yield TestingSessionLocal
    engine.dispose()


@pytest.fixture()
def client(db_session_factory) -> Generator[TestClient, None, None]:
    rate_limiter.reset()

    def _override_get_db() -> Generator[Session, None, None]:
        db = db_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()
    rate_limiter.reset()


def auth_headers(key_alias: str) -> dict[str, str]:
    return {"X-API-Key": KEYS[key_alias][3]}
