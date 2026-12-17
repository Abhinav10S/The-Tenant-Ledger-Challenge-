from app.ratelimit import rate_limiter
from tests.conftest import auth_headers


def test_strict_tenant_isolation_across_firms(client):
    nb_adv = auth_headers("nb_advisor")
    mw_adv = auth_headers("mw_advisor")
    mw_comp = auth_headers("mw_compliance")

    # Both firms have a client with the same opaque ref CL-SHARED and same external_id
    r_nb = client.post(
        "/v1/movements",
        headers=nb_adv,
        json={
            "client_ref": "CL-SHARED",
            "movement_type": "deposit",
            "amount": "500.00",
            "currency": "USD",
            "effective_at": "2026-09-01",
            "external_id": "shared-ext-1",
        },
    )
    assert r_nb.status_code == 201
    nb_entry_id = r_nb.json()["entry"]["id"]

    r_mw = client.post(
        "/v1/movements",
        headers=mw_adv,
        json={
            "client_ref": "CL-SHARED",
            "movement_type": "deposit",
            "amount": "1200.00",
            "currency": "USD",
            "effective_at": "2026-09-01",
            "external_id": "shared-ext-1",
        },
    )
    assert r_mw.status_code == 201

    # Northbridge-only client is completely invisible (404) to Meridian
    client.post(
        "/v1/movements",
        headers=nb_adv,
        json={
            "client_ref": "CL-NB-ONLY",
            "movement_type": "deposit",
            "amount": "200.00",
            "currency": "USD",
            "effective_at": "2026-09-01",
            "external_id": "nb-only-1",
        },
    )
    assert client.get("/v1/clients/CL-NB-ONLY/balance", headers=mw_adv).status_code == 404
    assert client.get("/v1/clients/CL-NB-ONLY/movements", headers=mw_adv).status_code == 404
    assert client.get("/v1/clients/CL-NB-ONLY/summary/monthly", headers=mw_adv).status_code == 404
    assert client.get("/v1/clients/CL-NB-ONLY/export", headers=mw_adv).status_code == 404

    # Meridian cannot reverse Northbridge's entry ID
    rev = client.post(
        f"/v1/movements/{nb_entry_id}/reverse",
        headers=mw_adv,
        json={"reason": "Cross-tenant attempt"},
    )
    assert rev.status_code == 404

    # Balances stay strictly separated
    assert client.get("/v1/clients/CL-SHARED/balance", headers=nb_adv).json()["balances"][0]["balance"] == "500.00"
    assert client.get("/v1/clients/CL-SHARED/balance", headers=mw_adv).json()["balances"][0]["balance"] == "1200.00"

    # Meridian compliance only sees Meridian audit logs
    mw_logs = client.get("/v1/audit-logs", headers=mw_comp).json()
    assert all(log["actor_id"].startswith("mw-") for log in mw_logs)


def test_rbac_least_privilege_for_support_analyst_advisor_compliance(client):
    nb_adv = auth_headers("nb_advisor")
    nb_sup = auth_headers("nb_support")
    nb_ana = auth_headers("nb_analyst")
    nb_comp = auth_headers("nb_compliance")

    # Unauthenticated / bad key -> 401
    assert client.get("/v1/clients/CL-1/balance").status_code == 401
    assert client.get("/v1/clients/CL-1/balance", headers={"X-API-Key": "wrong"}).status_code == 401

    client.post(
        "/v1/movements",
        headers=nb_adv,
        json={
            "client_ref": "CL-RBAC",
            "movement_type": "deposit",
            "amount": "150000.00",
            "currency": "USD",
            "effective_at": "2026-09-05",
            "external_id": "rbac-dep-1",
            "description": "Wire settlement",
        },
    )

    # Support: can view balance & minimal movement fields, cannot view sensitive internals or reports/writes
    sup_bal = client.get("/v1/clients/CL-RBAC/balance", headers=nb_sup)
    assert sup_bal.status_code == 200
    sup_mov = client.get("/v1/clients/CL-RBAC/movements", headers=nb_sup)
    assert sup_mov.status_code == 200
    row = sup_mov.json()[0]
    assert row["amount"] == "150000.00"
    assert "recorded_by" not in row
    assert "external_id" not in row
    assert "suspicious_reason" not in row
    assert "counterparty_ref" not in row

    assert client.get("/v1/clients/CL-RBAC/summary/monthly", headers=nb_sup).status_code == 403
    assert client.get("/v1/clients/CL-RBAC/export", headers=nb_sup).status_code == 403
    assert client.get("/v1/audit-logs", headers=nb_sup).status_code == 403
    assert (
        client.post(
            "/v1/movements",
            headers=nb_sup,
            json={
                "client_ref": "CL-RBAC",
                "movement_type": "deposit",
                "amount": "10.00",
                "currency": "USD",
                "effective_at": "2026-09-06",
            },
        ).status_code
        == 403
    )

    # Analyst: can read summaries & exports, cannot write or read compliance audit logs
    assert client.get("/v1/clients/CL-RBAC/summary/monthly", headers=nb_ana).status_code == 200
    assert client.get("/v1/clients/CL-RBAC/export?format=csv", headers=nb_ana).status_code == 200
    assert client.get("/v1/audit-logs", headers=nb_ana).status_code == 403
    assert (
        client.post(
            "/v1/movements",
            headers=nb_ana,
            json={
                "client_ref": "CL-RBAC",
                "movement_type": "deposit",
                "amount": "10.00",
                "currency": "USD",
                "effective_at": "2026-09-06",
            },
        ).status_code
        == 403
    )

    # Advisor: cannot read compliance-only audit logs
    assert client.get("/v1/audit-logs", headers=nb_adv).status_code == 403
    assert client.get("/v1/compliance/flagged", headers=nb_adv).status_code == 403

    # Compliance: can read audit logs & flagged entries, cannot mutate ledger
    assert client.get("/v1/audit-logs", headers=nb_comp).status_code == 200
    assert client.get("/v1/compliance/flagged", headers=nb_comp).status_code == 200
    assert (
        client.post(
            "/v1/movements",
            headers=nb_comp,
            json={
                "client_ref": "CL-RBAC",
                "movement_type": "deposit",
                "amount": "10.00",
                "currency": "USD",
                "effective_at": "2026-09-06",
            },
        ).status_code
        == 403
    )


def test_per_firm_rate_limiting_isolates_noisy_tenant(client):
    nb_adv = auth_headers("nb_advisor")
    mw_adv = auth_headers("mw_advisor")

    original_max = rate_limiter.max_requests
    rate_limiter.max_requests = 3
    rate_limiter.reset()
    try:
        for i in range(3):
            r = client.post(
                "/v1/movements",
                headers=nb_adv,
                json={
                    "client_ref": "CL-RL",
                    "movement_type": "deposit",
                    "amount": "10.00",
                    "currency": "USD",
                    "effective_at": "2026-09-01",
                    "external_id": f"rl-{i}",
                },
            )
            assert r.status_code == 201

        # 4th request from Northbridge is rate limited
        blocked = client.post(
            "/v1/movements",
            headers=nb_adv,
            json={
                "client_ref": "CL-RL",
                "movement_type": "deposit",
                "amount": "10.00",
                "currency": "USD",
                "effective_at": "2026-09-01",
                "external_id": "rl-3",
            },
        )
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers

        # Meridian is unaffected
        mw_ok = client.post(
            "/v1/movements",
            headers=mw_adv,
            json={
                "client_ref": "CL-RL",
                "movement_type": "deposit",
                "amount": "10.00",
                "currency": "USD",
                "effective_at": "2026-09-01",
                "external_id": "mw-rl-0",
            },
        )
        assert mw_ok.status_code == 201
    finally:
        rate_limiter.max_requests = original_max
        rate_limiter.reset()
