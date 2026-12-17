from datetime import datetime, timedelta, timezone

from tests.conftest import auth_headers


def test_exact_multi_currency_arithmetic_and_balances(client):
    h = auth_headers("nb_advisor")

    # USD deposits & fees with exact cents
    r1 = client.post(
        "/v1/movements",
        headers=h,
        json={
            "client_ref": "CL-101",
            "movement_type": "deposit",
            "amount": "1000.25",
            "currency": "usd",
            "effective_at": "2026-09-01T10:00:00Z",
            "external_id": "dep-usd-1",
        },
    )
    assert r1.status_code == 201
    assert r1.json()["entry"]["currency"] == "USD"
    assert r1.json()["entry"]["amount"] == "1000.25"

    r2 = client.post(
        "/v1/movements",
        headers=h,
        json={
            "client_ref": "CL-101",
            "movement_type": "fee",
            "amount": "12.50",
            "currency": "USD",
            "effective_at": "2026-09-02T10:00:00Z",
            "external_id": "fee-usd-1",
        },
    )
    assert r2.status_code == 201

    # JPY deposit (0 decimal places)
    r3 = client.post(
        "/v1/movements",
        headers=h,
        json={
            "client_ref": "CL-101",
            "movement_type": "deposit",
            "amount": "50000",
            "currency": "JPY",
            "effective_at": "2026-09-03T10:00:00Z",
            "external_id": "dep-jpy-1",
        },
    )
    assert r3.status_code == 201

    # USD balance cannot cover a JPY withdrawal
    r4 = client.post(
        "/v1/movements",
        headers=h,
        json={
            "client_ref": "CL-101",
            "movement_type": "withdrawal",
            "amount": "60000",
            "currency": "JPY",
            "effective_at": "2026-09-04T10:00:00Z",
            "external_id": "wd-jpy-over",
        },
    )
    assert r4.status_code == 422

    bal = client.get("/v1/clients/CL-101/balance", headers=h)
    assert bal.status_code == 200
    by_cur = {b["currency"]: b for b in bal.json()["balances"]}
    assert by_cur["JPY"]["balance"] == "50000"
    assert by_cur["USD"]["balance"] == "987.75"
    assert by_cur["USD"]["balance_minor"] == 98775


def test_validation_rejects_bad_financial_inputs(client):
    h = auth_headers("nb_advisor")
    future_ts = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()

    bad_payloads = [
        # Negative amount
        {
            "client_ref": "CL-200",
            "movement_type": "deposit",
            "amount": "-50.00",
            "currency": "USD",
            "effective_at": "2026-09-01",
        },
        # Zero amount
        {
            "client_ref": "CL-200",
            "movement_type": "deposit",
            "amount": "0.00",
            "currency": "USD",
            "effective_at": "2026-09-01",
        },
        # Sub-minor precision (never silently round)
        {
            "client_ref": "CL-200",
            "movement_type": "deposit",
            "amount": "10.123",
            "currency": "USD",
            "effective_at": "2026-09-01",
        },
        # JPY fractional amount
        {
            "client_ref": "CL-200",
            "movement_type": "deposit",
            "amount": "100.5",
            "currency": "JPY",
            "effective_at": "2026-09-01",
        },
        # Unknown currency
        {
            "client_ref": "CL-200",
            "movement_type": "deposit",
            "amount": "100",
            "currency": "ZZZ",
            "effective_at": "2026-09-01",
        },
        # Future effective_at
        {
            "client_ref": "CL-200",
            "movement_type": "deposit",
            "amount": "100",
            "currency": "USD",
            "effective_at": future_ts,
        },
        # PII email as client_ref
        {
            "client_ref": "jane@example.com",
            "movement_type": "deposit",
            "amount": "100",
            "currency": "USD",
            "effective_at": "2026-09-01",
        },
        # Self-transfer
        {
            "client_ref": "CL-200",
            "movement_type": "transfer",
            "amount": "100",
            "currency": "USD",
            "effective_at": "2026-09-01",
            "counterparty_ref": "CL-200",
        },
    ]

    for payload in bad_payloads:
        resp = client.post("/v1/movements", headers=h, json=payload)
        assert resp.status_code in (400, 422), f"Expected rejection for {payload}, got {resp.status_code}"


def test_bulk_json_and_csv_partial_success_isolation(client):
    h = auth_headers("nb_advisor")

    # JSON bulk with valid, duplicate, bad currency, negative, future, and overdraft rows
    future_ts = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    resp = client.post(
        "/v1/movements/bulk",
        headers=h,
        json={
            "movements": [
                {
                    "client_ref": "CL-300",
                    "movement_type": "deposit",
                    "amount": "500.00",
                    "currency": "USD",
                    "effective_at": "2026-09-01",
                    "external_id": "bulk-1",
                },
                {
                    "client_ref": "CL-300",
                    "movement_type": "deposit",
                    "amount": "-10.00",
                    "currency": "USD",
                    "effective_at": "2026-09-01",
                    "external_id": "bulk-bad-neg",
                },
                {
                    "client_ref": "CL-300",
                    "movement_type": "deposit",
                    "amount": "500.00",
                    "currency": "USD",
                    "effective_at": "2026-09-01",
                    "external_id": "bulk-1",  # duplicate of row 0
                },
                {
                    "client_ref": "CL-300",
                    "movement_type": "deposit",
                    "amount": "100.00",
                    "currency": "USD",
                    "effective_at": future_ts,
                    "external_id": "bulk-bad-future",
                },
                {
                    "client_ref": "CL-300",
                    "movement_type": "withdrawal",
                    "amount": "150.00",
                    "currency": "USD",
                    "effective_at": "2026-09-02",
                    "external_id": "bulk-2",
                },
            ]
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_rows"] == 5
    assert body["accepted_count"] == 2
    assert body["duplicate_count"] == 1
    assert body["rejected_count"] == 2
    assert [r["status"] for r in body["results"]] == [
        "accepted",
        "rejected",
        "duplicate",
        "rejected",
        "accepted",
    ]

    # CSV upload with mixed good + bad + retry rows
    csv_data = (
        "client_ref,movement_type,amount,currency,effective_at,external_id,counterparty_ref,description\n"
        "CL-300,transfer,100.00,USD,2026-09-03,csv-tr-1,CL-301,Rebalance\n"
        "CL-300,fee,10.00,UNKNOWN,2026-09-03,csv-bad-cur,,Bad cur\n"
        "CL-300,transfer,100.00,USD,2026-09-03,csv-tr-1,CL-301,Retry same transfer\n"
    )
    csv_resp = client.post(
        "/v1/movements/bulk-csv",
        headers=h,
        files={"file": ("custodian.csv", csv_data.encode("utf-8"), "text/csv")},
    )
    assert csv_resp.status_code == 200
    csv_body = csv_resp.json()
    assert csv_body["accepted_count"] == 1
    assert csv_body["rejected_count"] == 1
    assert csv_body["duplicate_count"] == 1

    # Verify exact balances: CL-300 = 500 - 150 - 100 = 250.00; CL-301 = 100.00
    b300 = client.get("/v1/clients/CL-300/balance", headers=h).json()["balances"][0]
    b301 = client.get("/v1/clients/CL-301/balance", headers=h).json()["balances"][0]
    assert b300["balance"] == "250.00"
    assert b301["balance"] == "100.00"


def test_suspicious_activity_flagging(client):
    adv_h = auth_headers("nb_advisor")
    comp_h = auth_headers("nb_compliance")

    # Large deposit >= 100,000 USD
    r1 = client.post(
        "/v1/movements",
        headers=adv_h,
        json={
            "client_ref": "CL-400",
            "movement_type": "deposit",
            "amount": "150000.00",
            "currency": "USD",
            "effective_at": "2026-09-10T12:00:00Z",
            "external_id": "big-1",
        },
    )
    assert r1.status_code == 201
    assert r1.json()["entry"]["flagged_suspicious"] is True
    assert "unusually_large_amount" in r1.json()["entry"]["suspicious_reason"]

    # Rapid near-duplicate with a DIFFERENT external_id
    r2 = client.post(
        "/v1/movements",
        headers=adv_h,
        json={
            "client_ref": "CL-400",
            "movement_type": "deposit",
            "amount": "250.00",
            "currency": "USD",
            "effective_at": "2026-09-11T12:00:00Z",
            "external_id": "dup-check-1",
        },
    )
    assert r2.status_code == 201
    assert r2.json()["entry"]["flagged_suspicious"] is False

    r3 = client.post(
        "/v1/movements",
        headers=adv_h,
        json={
            "client_ref": "CL-400",
            "movement_type": "deposit",
            "amount": "250.00",
            "currency": "USD",
            "effective_at": "2026-09-11T12:00:00Z",
            "external_id": "dup-check-2",
        },
    )
    assert r3.status_code == 201
    assert r3.json()["entry"]["flagged_suspicious"] is True
    assert "potential_duplicate_different_external_id" in r3.json()["entry"]["suspicious_reason"]

    flagged = client.get("/v1/compliance/flagged", headers=comp_h)
    assert flagged.status_code == 200
    assert len(flagged.json()) == 2
