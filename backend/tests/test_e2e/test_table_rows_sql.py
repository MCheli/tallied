"""Database page row editing and the sync NOTIFY on real Postgres: names go through SQLAlchemy constructs,
values are bound, so SQL-looking input is stored as plain data (Semgrep triage, 2026-12-11)."""
import select
import uuid

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.e2e

NASTY = "Robert'); DROP TABLE accounts; -- \"quoted\" :pw %s {schema}"


def _account_payload(**extra):
    return {"data": {"id": str(uuid.uuid4()), "name": NASTY, "institution": "Test Bank",
                     "account_type": "cash", "display_group": "cash", "include_in_nw": True, "is_active": True,
                     **extra}}


def test_insert_update_delete_row_binds_values(client, seed_test_data):
    payload = _account_payload(**{'name" = 1; --': "ignored, not a column"})
    resp = client.post("/api/v1/admin/tables/accounts/rows", json=payload)
    assert resp.status_code == 200, resp.text
    row = resp.json()["row"]
    assert row["id"] == payload["data"]["id"]
    assert row["name"] == NASTY

    # The table is still there and holds the value verbatim.
    preview = client.get("/api/v1/admin/tables/accounts/preview", params={"limit": 100})
    assert preview.status_code == 200
    assert any(r["id"] == row["id"] and r["name"] == NASTY for r in preview.json()["rows"])

    resp = client.put(f"/api/v1/admin/tables/accounts/rows/{row['id']}",
                      json={"data": {"institution": "x' OR '1'='1", "id": "not-updated"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["row"]["institution"] == "x' OR '1'='1"
    assert resp.json()["row"]["id"] == row["id"]  # the primary key is not editable

    assert client.delete(f"/api/v1/admin/tables/accounts/rows/{row['id']}").json() == {"deleted": True}
    assert client.delete(f"/api/v1/admin/tables/accounts/rows/{row['id']}").status_code == 404
    assert client.put(f"/api/v1/admin/tables/accounts/rows/{row['id']}",
                      json={"data": {"institution": "gone"}}).status_code == 404


def test_row_where_clause_is_bound(client, seed_test_data):
    """A primary-key value that looks like SQL matches nothing instead of every row."""
    before = client.get("/api/v1/admin/tables/accounts").json()["total"]
    resp = client.delete("/api/v1/admin/tables/accounts/rows/x' OR '1'='1")
    assert resp.status_code == 404
    assert client.get("/api/v1/admin/tables/accounts").json()["total"] == before


def test_unknown_table_names_are_refused(client, seed_test_data):
    for name in ('accounts"; DROP TABLE accounts; --', "users", "pg_authid"):
        assert client.get(f"/api/v1/admin/tables/{name}/preview").status_code == 404
        assert client.post(f"/api/v1/admin/tables/{name}/rows", json=_account_payload()).status_code == 404


def test_table_list_counts_and_dates(client, seed_test_data):
    tables = {t["table"]: t for t in client.get("/api/v1/admin/tables").json()}
    assert tables["transactions"]["row_count"] >= 3
    assert tables["transactions"]["most_recent_date"] is not None


def test_notify_sync_request_sends_payload_as_bound_value(pg_engine):
    from app.services.sync_scheduler import NOTIFY_CHANNEL, notify_sync_request

    raw = pg_engine.raw_connection()
    try:
        pg = raw.driver_connection
        pg.autocommit = True
        with pg.cursor() as cur:
            cur.execute(f"LISTEN {NOTIFY_CHANNEL}")
        schema, provider = "tenant_x'; SELECT pg_sleep(5); --", "simple'fin"
        notify_sync_request(schema, provider)
        payloads = []
        for _ in range(20):
            if select.select([pg], [], [], 0.25)[0]:
                pg.poll()
                payloads += [n.payload for n in pg.notifies if n.channel == NOTIFY_CHANNEL]
                pg.notifies.clear()
            if payloads:
                break
        assert payloads == [f"{schema}|{provider}"]
        with pg.cursor() as cur:
            cur.execute(f"UNLISTEN {NOTIFY_CHANNEL}")
    finally:
        raw.close()


def test_search_path_helper_on_postgres(pg_engine, e2e_setup):
    from app.services.tenant_service import search_path_sql

    with pg_engine.connect() as conn:
        conn.execute(search_path_sql(e2e_setup["tenant_schema"], include_public=False))
        assert conn.execute(text("SHOW search_path")).scalar().strip('"') == e2e_setup["tenant_schema"]
        conn.rollback()
