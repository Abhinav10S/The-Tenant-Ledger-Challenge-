import pytest
from sqlalchemy import select, text

from app.models import AuditLog, LedgerEntry
from tests.conftest import auth_headers


def test_ledger_and_audit_immutability_enforced_at_orm_and_db_levels(client, db_session_factory):
    h = auth_headers("nb_advisor")
    resp = client.post(
        "/v1/movements",
        headers=h,
        json={
            "client_ref": "CL-IMM",
            "movement_type": "deposit",
            "amount": "100.00",
            "currency": "USD",
            "effective_at": "2026-09-01",
            "external_id": "imm-1",
        },
    )
    assert resp.status_code == 201
    entry_id = resp.json()["entry"]["id"]

    with db_session_factory() as db:
        entry = db.scalar(select(LedgerEntry).where(LedgerEntry.id == entry_id))
        assert entry is not None
        entry.amount_minor = 999999
        with pytest.raises(RuntimeError, match="immutable"):
            db.commit()
        db.rollback()

        with pytest.raises(Exception):
            db.execute(text("DELETE FROM ledger_entries WHERE id = :id"), {"id": entry_id})
            db.commit()
        db.rollback()

        audit = db.scalar(select(AuditLog))
        assert audit is not None
        with pytest.raises(Exception):
            db.execute(text("UPDATE audit_logs SET reason = 'tampered' WHERE id = :id"), {"id": audit.id})
            db.commit()
        db.rollback()


def test_reversals_transfers_and_atomic_corrections(client):
    adv = auth_headers("nb_advisor")
    comp = auth_headers("nb_compliance")

    # Initial deposit & transfer
    d1 = client.post(
        "/v1/movements",
        headers=adv,
        json={
            "client_ref": "CL-REV-A",
            "movement_type": "deposit",
            "amount": "500.00",
            "currency": "USD",
            "effective_at": "2026-09-10T10:00:00Z",
            "external_id": "rev-dep-1",
        },
    )
    assert d1.status_code == 201

    tr = client.post(
        "/v1/movements",
        headers=adv,
        json={
            "client_ref": "CL-REV-A",
            "counterparty_ref": "CL-REV-B",
            "movement_type": "transfer",
            "amount": "200.00",
            "currency": "USD",
            "effective_at": "2026-09-11T10:00:00Z",
            "external_id": "rev-tr-1",
        },
    )
    assert tr.status_code == 201
    tr_out_id = tr.json()["entry"]["id"]

    # Reversing transfer reverses BOTH legs atomically
    rev = client.post(
        f"/v1/movements/{tr_out_id}/reverse",
        headers=adv,
        json={"reason": "Entered wrong recipient"},
    )
    assert rev.status_code == 200
    assert len(rev.json()) == 2

    # Double reversal is blocked
    rev2 = client.post(
        f"/v1/movements/{tr_out_id}/reverse",
        headers=adv,
        json={"reason": "Duplicate reversal"},
    )
    assert rev2.status_code == 409

    # Reversing a reversal is blocked
    reversal_entry_id = rev.json()[0]["id"]
    rev3 = client.post(
        f"/v1/movements/{reversal_entry_id}/reverse",
        headers=adv,
        json={"reason": "Reverse reversal"},
    )
    assert rev3.status_code == 409

    assert client.get("/v1/clients/CL-REV-A/balance", headers=adv).json()["balances"][0]["balance"] == "500.00"
    assert client.get("/v1/clients/CL-REV-B/balance", headers=adv).json()["balances"][0]["balance"] == "0.00"

    # Atomic correction of erroneous fee
    fee = client.post(
        "/v1/movements",
        headers=adv,
        json={
            "client_ref": "CL-REV-A",
            "movement_type": "fee",
            "amount": "150.00",
            "currency": "USD",
            "effective_at": "2026-09-12T10:00:00Z",
            "external_id": "wrong-fee",
        },
    )
    fee_id = fee.json()["entry"]["id"]

    # If correction replacement fails (e.g. negative amount), original fee remains unreversed
    bad_corr = client.post(
        f"/v1/movements/{fee_id}/correct",
        headers=adv,
        json={
            "reason": "Fix fee amount",
            "replacement": {
                "client_ref": "CL-REV-A",
                "movement_type": "fee",
                "amount": "-15.00",
                "currency": "USD",
                "effective_at": "2026-09-12T10:00:00Z",
            },
        },
    )
    assert bad_corr.status_code == 400
    assert client.get("/v1/clients/CL-REV-A/balance", headers=adv).json()["balances"][0]["balance"] == "350.00"

    # Valid correction atomically reverses 150.00 fee and posts 15.00 fee
    good_corr = client.post(
        f"/v1/movements/{fee_id}/correct",
        headers=adv,
        json={
            "reason": "Decimal typo: 150.00 -> 15.00",
            "replacement": {
                "client_ref": "CL-REV-A",
                "movement_type": "fee",
                "amount": "15.00",
                "currency": "USD",
                "effective_at": "2026-09-12T10:00:00Z",
                "external_id": "fixed-fee-1",
            },
        },
    )
    assert good_corr.status_code == 200
    assert good_corr.json()["replacement_entry"]["supersedes_entry_id"] == fee_id
    assert client.get("/v1/clients/CL-REV-A/balance", headers=adv).json()["balances"][0]["balance"] == "485.00"

    # Compliance audit trail captured everything with reasons
    logs = client.get("/v1/audit-logs", headers=comp).json()
    actions = [l["action"] for l in logs]
    assert "reverse_entry" in actions
    assert "correct_entry" in actions
    corr_log = next(l for l in logs if l["action"] == "correct_entry")
    assert corr_log["reason"] == "Decimal typo: 150.00 -> 15.00"
    assert corr_log["before_state"] is not None
    assert corr_log["after_state"] is not None


def test_point_in_time_quarter_end_balance_and_monthly_summaries(client):
    adv = auth_headers("nb_advisor")
    ana = auth_headers("nb_analyst")

    movements = [
        ("deposit", "1000.00", "2026-08-15T10:00:00Z", "m-1"),
        ("fee", "25.00", "2026-08-31T18:00:00Z", "m-2"),
        ("deposit", "500.00", "2026-09-10T10:00:00Z", "m-3"),
        ("withdrawal", "200.00", "2026-09-30T23:00:00Z", "m-4"),
        ("deposit", "300.00", "2026-10-05T10:00:00Z", "m-5"),
        ("fee", "10.00", "2026-10-15T10:00:00Z", "m-6"),
    ]
    for mtype, amt, eff, ext in movements:
        r = client.post(
            "/v1/movements",
            headers=adv,
            json={
                "client_ref": "CL-PIT",
                "movement_type": mtype,
                "amount": amt,
                "currency": "USD",
                "effective_at": eff,
                "external_id": ext,
            },
        )
        assert r.status_code == 201

    # Quarter-end balance as of 2026-09-30: 1000 - 25 + 500 - 200 = 1275.00
    q3_bal = client.get("/v1/clients/CL-PIT/balance?as_of=2026-09-30", headers=ana)
    assert q3_bal.status_code == 200
    assert q3_bal.json()["balances"][0]["balance"] == "1275.00"

    # Current balance includes October: 1275 + 300 - 10 = 1565.00
    cur_bal = client.get("/v1/clients/CL-PIT/balance", headers=ana)
    assert cur_bal.json()["balances"][0]["balance"] == "1565.00"

    # Monthly summaries match exact figures and running closing balances
    summaries = client.get("/v1/clients/CL-PIT/summary/monthly", headers=ana).json()["summaries"]
    assert [s["year_month"] for s in summaries] == ["2026-08", "2026-09", "2026-10"]

    aug, sep, oct_ = summaries
    assert aug["inflows"] == "1000.00"
    assert aug["fees"] == "25.00"
    assert aug["net_change"] == "975.00"
    assert aug["closing_balance"] == "975.00"

    assert sep["inflows"] == "500.00"
    assert sep["outflows"] == "200.00"
    assert sep["net_change"] == "300.00"
    assert sep["closing_balance"] == "1275.00"

    assert oct_["inflows"] == "300.00"
    assert oct_["fees"] == "10.00"
    assert oct_["net_change"] == "290.00"
    assert oct_["closing_balance"] == "1565.00"


def test_monthly_summary_reconciles_after_reversal_and_csv_export(client):
    adv = auth_headers("nb_advisor")
    ana = auth_headers("nb_analyst")

    d1_resp = client.post(
        "/v1/movements",
        headers={**adv, "X-Request-ID": "req-exp-1"},
        json={
            "client_ref": "CL-EXP",
            "movement_type": "deposit",
            "amount": "400.00",
            "currency": "USD",
            "effective_at": "2026-09-01T10:00:00Z",
            "external_id": "exp-1",
            "description": "=cmd|'/C calc'!A0",
        },
    )
    assert d1_resp.headers["X-Request-ID"] == "req-exp-1"
    d1 = d1_resp.json()["entry"]["id"]

    d2 = client.post(
        "/v1/movements",
        headers=adv,
        json={
            "client_ref": "CL-EXP",
            "movement_type": "deposit",
            "amount": "100.00",
            "currency": "USD",
            "effective_at": "2026-09-02T10:00:00Z",
            "external_id": "exp-2",
            "description": "Duplicate wire",
        },
    ).json()["entry"]["id"]

    # Reverse d2
    assert (
        client.post(
            f"/v1/movements/{d2}/reverse",
            headers=adv,
            json={"reason": "Duplicate custodian wire"},
        ).status_code
        == 200
    )

    summary = client.get("/v1/clients/CL-EXP/summary/monthly", headers=ana).json()["summaries"][0]
    assert summary["inflows"] == "500.00"
    assert summary["reversals_net"] == "-100.00"
    assert summary["net_change"] == "400.00"
    assert summary["closing_balance"] == "400.00"

    # CSV export includes all 3 immutable entries and neutralizes formula injection
    csv_resp = client.get("/v1/clients/CL-EXP/export?format=csv", headers=ana)
    assert csv_resp.status_code == 200
    assert "'=cmd|" in csv_resp.text
    lines = csv_resp.text.strip().splitlines()
    assert len(lines) == 4  # header + 3 entries
    assert d1 in csv_resp.text
    assert d2 in csv_resp.text

    # Bool/float amounts rejected even before coercion
    assert (
        client.post(
            "/v1/movements",
            headers=adv,
            json={
                "client_ref": "CL-EXP",
                "movement_type": "deposit",
                "amount": True,
                "currency": "USD",
                "effective_at": "2026-09-03",
            },
        ).status_code
        == 422
    )
