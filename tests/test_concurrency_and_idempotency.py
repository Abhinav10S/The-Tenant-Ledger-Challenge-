from concurrent.futures import ThreadPoolExecutor

from tests.conftest import auth_headers


def test_idempotency_and_content_duplicate_detection(client):
    h = auth_headers("nb_advisor")

    payload = {
        "client_ref": "CL-IDEM",
        "movement_type": "deposit",
        "amount": "250.00",
        "currency": "USD",
        "effective_at": "2026-09-10T09:00:00Z",
        "external_id": "idem-key-1",
    }
    r1 = client.post("/v1/movements", headers=h, json=payload)
    assert r1.status_code == 201
    assert r1.json()["status"] == "accepted"

    # Exact retry returns 200 duplicate without changing balance
    r2 = client.post("/v1/movements", headers=h, json=payload)
    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate"
    assert r2.json()["entry"]["id"] == r1.json()["entry"]["id"]

    # Same external_id with mismatched payload returns 409 conflict
    conflict = client.post(
        "/v1/movements",
        headers=h,
        json={**payload, "amount": "999.00"},
    )
    assert conflict.status_code == 409

    # Missing external_id submitted twice also deduplicates safely
    no_ext = {
        "client_ref": "CL-IDEM",
        "movement_type": "deposit",
        "amount": "40.00",
        "currency": "USD",
        "effective_at": "2026-09-11T09:00:00Z",
    }
    n1 = client.post("/v1/movements", headers=h, json=no_ext)
    n2 = client.post("/v1/movements", headers=h, json=no_ext)
    assert n1.status_code == 201
    assert n2.status_code == 200
    assert n2.json()["status"] == "duplicate"

    bal = client.get("/v1/clients/CL-IDEM/balance", headers=h).json()["balances"][0]
    assert bal["balance"] == "290.00"


def test_concurrent_withdrawals_never_overdraw_or_lose_updates(client):
    h = auth_headers("nb_advisor")

    seed = client.post(
        "/v1/movements",
        headers=h,
        json={
            "client_ref": "CL-RACE",
            "movement_type": "deposit",
            "amount": "100.00",
            "currency": "USD",
            "effective_at": "2026-09-15T10:00:00Z",
            "external_id": "race-seed",
        },
    )
    assert seed.status_code == 201

    def _withdraw(idx: int) -> int:
        resp = client.post(
            "/v1/movements",
            headers=h,
            json={
                "client_ref": "CL-RACE",
                "movement_type": "withdrawal",
                "amount": "20.00",
                "currency": "USD",
                "effective_at": "2026-09-15T11:00:00Z",
                "external_id": f"race-wd-{idx}",
            },
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(_withdraw, range(12)))

    assert statuses.count(201) == 5
    assert statuses.count(422) == 7

    bal = client.get("/v1/clients/CL-RACE/balance", headers=h).json()["balances"][0]
    assert bal["balance"] == "0.00"
    assert bal["balance_minor"] == 0


def test_concurrent_bidirectional_transfers_preserve_total_value_without_deadlock(client):
    h = auth_headers("nb_advisor")

    for cref, ext in (("CL-TA", "seed-ta"), ("CL-TB", "seed-tb")):
        r = client.post(
            "/v1/movements",
            headers=h,
            json={
                "client_ref": cref,
                "movement_type": "deposit",
                "amount": "1000.00",
                "currency": "USD",
                "effective_at": "2026-09-15T09:00:00Z",
                "external_id": ext,
            },
        )
        assert r.status_code == 201

    def _transfer(idx: int) -> int:
        src, dst = ("CL-TA", "CL-TB") if idx % 2 == 0 else ("CL-TB", "CL-TA")
        resp = client.post(
            "/v1/movements",
            headers=h,
            json={
                "client_ref": src,
                "counterparty_ref": dst,
                "movement_type": "transfer",
                "amount": "10.00",
                "currency": "USD",
                "effective_at": "2026-09-15T10:00:00Z",
                "external_id": f"xfer-{idx}",
            },
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(_transfer, range(20)))

    assert all(s == 201 for s in statuses)
    bal_a = client.get("/v1/clients/CL-TA/balance", headers=h).json()["balances"][0]["balance_minor"]
    bal_b = client.get("/v1/clients/CL-TB/balance", headers=h).json()["balances"][0]["balance_minor"]
    assert bal_a + bal_b == 2000_00
