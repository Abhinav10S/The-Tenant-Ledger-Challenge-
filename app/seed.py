"""Bootstrap local firms and role-scoped API keys for manual exploration."""

from sqlalchemy import select

from app.auth import hash_api_key
from app.db import SessionLocal, init_db
from app.models import ApiKey, Firm


DEMO_KEYS = [
    ("northbridge", "Northbridge Advisory", "nb-advisor-1", "advisor", "nb_advisor_dev_key"),
    ("northbridge", "Northbridge Advisory", "nb-analyst-1", "analyst", "nb_analyst_dev_key"),
    ("northbridge", "Northbridge Advisory", "nb-support-1", "support", "nb_support_dev_key"),
    ("northbridge", "Northbridge Advisory", "nb-compliance-1", "compliance", "nb_compliance_dev_key"),
    ("meridian", "Meridian Wealth", "mw-advisor-1", "advisor", "mw_advisor_dev_key"),
]


def seed() -> None:
    init_db()
    with SessionLocal() as db:
        for firm_id, firm_name, actor_id, role, raw_key in DEMO_KEYS:
            if db.scalar(select(Firm).where(Firm.id == firm_id)) is None:
                db.add(Firm(id=firm_id, name=firm_name, allow_overdraft=False))
                db.flush()
            key_hash = hash_api_key(raw_key)
            if db.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash)) is None:
                db.add(
                    ApiKey(
                        firm_id=firm_id,
                        actor_id=actor_id,
                        role=role,
                        key_hash=key_hash,
                        is_active=True,
                    )
                )
        db.commit()


if __name__ == "__main__":
    seed()
    print("Seeded demo firms and API keys:")
    for firm_id, _, actor_id, role, raw_key in DEMO_KEYS:
        print(f"  firm={firm_id} role={role} actor={actor_id} X-API-Key={raw_key}")
