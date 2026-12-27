"""SQL runner isolation against real PostgreSQL (PLAT-DB-001)."""
import pytest

pytestmark = pytest.mark.e2e


def _run(client, sql):
    return client.post("/api/v1/admin/query", json={"sql": sql, "limit": 10})


class TestSqlRunnerIsolation:
    def test_select_inside_tenant_schema_works(self, client, seed_test_data):
        resp = _run(client, "SELECT count(*) AS n FROM accounts")
        assert resp.status_code == 200, resp.text
        assert resp.json()["rows"][0]["n"] >= 3

    @pytest.mark.parametrize("sql", [
        "SELECT email FROM users",
        'SELECT * FROM "public"."users"',
        "SELECT * FROM api_keys",
        "SELECT rolname FROM pg_authid",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT * FROM tenants",
    ])
    def test_platform_tables_and_superuser_functions_are_refused(self, client, seed_test_data, sql):
        resp = _run(client, sql)
        assert resp.status_code == 400, resp.text
        assert "password" not in resp.text.lower() or "permission denied" in resp.text.lower()

    def test_other_tenant_schema_is_refused(self, client, seed_test_data, second_tenant_setup):
        other = second_tenant_setup["tenant_schema"]
        resp = _run(client, f'SELECT * FROM "{other}".accounts')
        assert resp.status_code == 400

    def test_writes_are_refused_even_if_wrapped(self, client, seed_test_data):
        resp = _run(client, "WITH x AS (SELECT nextval('accounts_id_seq')) SELECT 1")
        assert resp.status_code == 400

    @pytest.mark.parametrize("sql", [
        "SELECT g FROM generate_series(1, 5000) g LIMIT 5000",
        "SELECT g FROM generate_series(1, 5000) g -- limit",
        "WITH s AS (SELECT generate_series(1, 5000) AS g) SELECT g, g FROM s ORDER BY g LIMIT 4000",
    ])
    def test_row_cap_holds_whatever_the_query_says(self, client, seed_test_data, sql):
        resp = _run(client, sql)
        assert resp.status_code == 200, resp.text
        assert resp.json()["row_count"] == 1000
        assert resp.json()["rows"][0]["g"] == 1

    def test_result_size_cap(self, client, seed_test_data):
        from app.services.sql_runner import MAX_RESULT_BYTES

        resp = _run(client, f"SELECT repeat('x', {MAX_RESULT_BYTES + 1}) AS big")
        assert resp.status_code == 400, resp.text[:300]
        assert "too large" in resp.text.lower() and len(resp.content) < 2000
        # Many rows that are each small enough add up the same way.
        resp = _run(client, f"SELECT repeat('x', {MAX_RESULT_BYTES // 500}) AS big FROM generate_series(1, 600) LIMIT 600")
        assert resp.status_code == 400, resp.text[:300]
        resp = _run(client, "SELECT repeat('x', 100000) AS big, 7 AS n")
        assert resp.status_code == 200, resp.text[:300]
        body = resp.json()
        assert body["columns"] == ["big", "n"] and body["row_count"] == 1
        assert len(body["rows"][0]["big"]) == 100000 and body["rows"][0]["n"] == 7

    def test_result_size_cap_whatever_the_columns_are_called(self, client, seed_test_data):
        """The wrapper's own names (r, rr, s, n, runner_result_bytes) may also be the query's column names."""
        from app.services.sql_runner import MAX_RESULT_BYTES

        resp = _run(client, f"SELECT repeat('x', {MAX_RESULT_BYTES + 1}) AS big, 1 AS r, 2 AS rr, 3 AS s, 4 AS n")
        assert resp.status_code == 400, resp.text[:300]
        assert "too large" in resp.text.lower() and len(resp.content) < 2000
        resp = _run(client, "SELECT 1 AS r, 2 AS rr, 3 AS s, 4 AS n, 'five' AS runner_result_bytes, 6 AS runner_result")
        assert resp.status_code == 200, resp.text[:300]
        body = resp.json()
        assert body["columns"] == ["r", "rr", "s", "n", "runner_result_bytes", "runner_result"]
        assert body["rows"] == [{"r": 1, "rr": 2, "s": 3, "n": 4, "runner_result_bytes": "five", "runner_result": 6}]

    def test_rows_keep_their_order_and_types(self, client, seed_test_data):
        resp = _run(client, "SELECT g, g::text AS t, NULL AS nothing FROM generate_series(1, 300) g ORDER BY g DESC")
        assert resp.status_code == 200, resp.text[:300]
        body = resp.json()
        assert body["columns"] == ["g", "t", "nothing"] and body["row_count"] == 10
        assert [r["g"] for r in body["rows"]] == list(range(300, 290, -1))
        assert body["rows"][0] == {"g": 300, "t": "300", "nothing": None}

    def test_empty_result_has_columns_and_no_rows(self, client, seed_test_data):
        resp = _run(client, "SELECT id, name FROM accounts WHERE 1 = 0")
        assert resp.status_code == 200, resp.text
        assert resp.json()["columns"] == ["id", "name"]
        assert resp.json()["rows"] == [] and resp.json()["row_count"] == 0

    def test_explain_still_runs(self, client, seed_test_data):
        resp = _run(client, "EXPLAIN SELECT count(*) FROM accounts")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["columns"] == ["QUERY PLAN"] and body["row_count"] >= 1
        assert body["rows"][0]["QUERY PLAN"].startswith("Limit")  # the page's LIMIT is added, as before
        assert any("Aggregate" in r["QUERY PLAN"] for r in body["rows"])
        resp = _run(client, "EXPLAIN (VERBOSE, FORMAT JSON) SELECT count(*) FROM accounts")
        assert resp.status_code == 200, resp.text
        assert resp.json()["rows"][0]["QUERY PLAN"][0]["Plan"]["Node Type"] == "Limit"

    @pytest.mark.parametrize("options", ["VERBOSE", "VERBOSE, FORMAT JSON"])
    def test_explain_plan_size_cap(self, client, seed_test_data, options):
        """An inlined CTE of one 100 KB literal, scanned 220 times: VERBOSE prints the literal at every scan,
        so a 105 KB query plans to ~22 MB. Measured on PostgreSQL 16 at ~220 MB of backend memory; a wide
        column fan-out reaches the same plan size only at ~750 MB, which a 512 MiB database cannot hold."""
        lit = "x" * 100_000
        body = " UNION ALL ".join(["SELECT * FROM c"] * 220)
        resp = _run(client, f"EXPLAIN ({options}) WITH c AS NOT MATERIALIZED (SELECT '{lit}'::text AS a) {body}")
        assert resp.status_code == 400, resp.text[:300]
        assert "too large" in resp.text.lower() and len(resp.content) < 2000

    def test_statement_timeout_applies(self, client, seed_test_data):
        resp = _run(client, "SELECT pg_sleep(8)")
        assert resp.status_code == 400
        assert "timeout" in resp.text.lower() or "canceling" in resp.text.lower()


class TestSqlRunnerPerTenantRole:
    """Each tenant's queries run as its own role, so text tricks that slip past the regex still hit a
    permission error. Before 2026-10-31 one shared role held SELECT on every tenant that had run a query."""

    @pytest.mark.parametrize("sql", [
        "SELECT query_to_xml('select * from '||'{other}'||'.accounts', true, false, '')",
        'SELECT * FROM U&"{other_escaped}".accounts',
        "SELECT set_config('search_path', '{other}', true), query_to_xml('select * from accounts', true, false, '')",
    ])
    def test_other_tenant_is_refused_even_when_the_regex_is_bypassed(
            self, client, client2, seed_test_data, second_tenant_setup, sql):
        other = second_tenant_setup["tenant_schema"]
        # The other tenant runs a query first, which is what used to grant the shared role its schema.
        assert client2.post("/api/v1/admin/query", json={"sql": "SELECT 1 AS one", "limit": 1}).status_code == 200
        escaped = "\\0074" + other[1:]  # U&"\0074enant_..." names the schema without matching tenant_\w
        resp = _run(client, sql.format(other=other, other_escaped=escaped))
        assert resp.status_code == 400, resp.text
        # Refused up front (these functions and escapes are not available), or by Postgres if one got through.
        text = resp.text.lower()
        assert "not available" in text or "permission denied" in text or "does not exist" in text

    def test_the_runner_role_cannot_be_dropped_inside_the_query(self, client, seed_test_data):
        resp = _run(client, "SELECT set_config('role', 'none', true) AS r")
        assert resp.status_code == 400, resp.text
        assert "not available" in resp.text.lower()

    def test_tenants_get_distinct_runner_roles(self, pg_engine, seed_test_data, second_tenant_setup, e2e_setup):
        from sqlalchemy import text

        from app.services.sql_runner import LEGACY_SHARED_ROLE, ensure_runner_role

        mine = ensure_runner_role(e2e_setup["tenant_schema"])
        theirs = ensure_runner_role(second_tenant_setup["tenant_schema"])
        assert mine != theirs
        with pg_engine.connect() as conn:
            can_read = conn.execute(
                text("SELECT has_schema_privilege(:role, :schema, 'USAGE')"),
                {"role": mine, "schema": second_tenant_setup["tenant_schema"]},
            ).scalar()
            legacy = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": LEGACY_SHARED_ROLE}).scalar()
        assert can_read is False
        assert legacy is None


class TestSqlRunnerOwnLogin:
    """Since 2026-12-04 (#193) the query runs on a connection logged in as the tenant's runner role, never on
    the application role's connection, so even SQL that skips the validator has only that tenant's SELECT."""

    def test_the_page_runs_as_the_tenant_runner_login(self, client, seed_test_data, e2e_setup):
        from app.services.sql_runner import runner_role

        resp = _run(client, "SELECT session_user AS s, current_user AS c")
        assert resp.status_code == 200, resp.text
        row = resp.json()["rows"][0]
        assert row["s"] == row["c"] == runner_role(e2e_setup["tenant_schema"])

    def test_runner_role_is_a_login_with_no_memberships(self, pg_engine, seed_test_data, e2e_setup):
        from sqlalchemy import text

        from app.services.sql_runner import ensure_runner_role

        role = ensure_runner_role(e2e_setup["tenant_schema"])
        with pg_engine.connect() as conn:
            attrs = conn.execute(text(
                "SELECT rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolconnlimit "
                "FROM pg_roles WHERE rolname = :r"), {"r": role}).one()
            member_of = conn.execute(text(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = :r"),
                {"r": role}).scalar()
        assert attrs.rolcanlogin is True
        assert not (attrs.rolsuper or attrs.rolcreaterole or attrs.rolcreatedb or attrs.rolbypassrls)
        assert 0 < attrs.rolconnlimit <= 5
        assert member_of == 0

    def test_role_setup_works_for_a_createrole_app_role_that_is_not_superuser(self, pg_engine):
        """Production's tallied_app has CREATEROLE but is not a superuser; CI's database role is. PostgreSQL 16
        refuses some ALTER ROLE attributes to such a role (2026-12-04: the demo's first query failed on them)."""
        import secrets as _secrets

        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url

        from app.services.sql_runner import _ensure_role, runner_role

        suffix = _secrets.token_hex(4)
        app_role, app_pw = f"e2e_app_{suffix}", _secrets.token_urlsafe(16)
        schema = f"tenant_e2enosu{suffix}"
        role = runner_role(schema)
        with pg_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as su:
            su.execute(text(f"CREATE ROLE {app_role} LOGIN CREATEROLE NOSUPERUSER NOCREATEDB PASSWORD :pw"), {"pw": app_pw})
        app_engine = create_engine(make_url(pg_engine.url).set(username=app_role, password=app_pw))
        try:
            with app_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                _ensure_role(conn, role, schema)
                _ensure_role(conn, role, schema)  # a later process: the role exists, password set again
            with pg_engine.connect() as su:
                attrs = su.execute(text("SELECT rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolconnlimit "
                                        "FROM pg_roles WHERE rolname = :r"), {"r": role}).one()
            assert attrs.rolcanlogin and attrs.rolconnlimit > 0
            assert not (attrs.rolsuper or attrs.rolcreaterole or attrs.rolcreatedb)
        finally:
            app_engine.dispose()
            with pg_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as su:
                su.execute(text(f"DROP ROLE IF EXISTS {role}"))
                su.execute(text(f"DROP ROLE IF EXISTS {app_role}"))

    @pytest.mark.parametrize("sql", [
        "SELECT email FROM public.users",
        "SELECT * FROM {other}.accounts",
        "RESET ROLE",
        "INSERT INTO accounts (name) VALUES ('x')",
        "SELECT set_config('default_transaction_read_only', 'off', false)",
    ])
    def test_unvalidated_sql_on_the_runner_connection_is_refused_by_postgres(
            self, seed_test_data, second_tenant_setup, e2e_setup, sql):
        """Straight on the runner's connection, past validate_sql: Postgres itself refuses or the statement
        gains nothing (RESET ROLE and set_config leave the login role and its read-only transaction)."""
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError

        from app.services.sql_runner import _runner_engine, ensure_runner_role

        role = ensure_runner_role(e2e_setup["tenant_schema"])
        ensure_runner_role(second_tenant_setup["tenant_schema"])
        statement = sql.format(other=f'"{second_tenant_setup["tenant_schema"]}"')
        with _runner_engine(role).connect() as conn:
            try:
                conn.execute(text(statement))
            except DBAPIError as e:
                msg = str(e.orig).lower()
                assert "permission denied" in msg or "read-only transaction" in msg, msg
                return
            conn.commit()  # keep whatever the statement changed for the session
            # It ran (RESET ROLE, set_config): the session is still the runner and still has nothing more.
            assert conn.execute(text("SELECT session_user")).scalar() == role
            assert conn.execute(text("SELECT current_user")).scalar() == role
            for denied in ("SELECT email FROM public.users", "INSERT INTO accounts (name) VALUES ('x')"):
                with pytest.raises(DBAPIError, match="permission denied|read-only transaction"):
                    conn.execute(text(denied))
                conn.rollback()
