"""Leftover tld_* roles (no active database credential) are reported, read-only: a log warning and the admin stats."""
import logging
from unittest.mock import patch

from app.dependencies import TenantContext, require_admin
from app.main import v1
from app.services import db_credentials as dbc


def test_warning_names_each_leftover_role(caplog):
    with patch.object(dbc, "find_leftover_db_roles", lambda: ["tld_tenant_a_0001", "tld_tenant_b_0002"]), \
         caplog.at_level(logging.WARNING, logger="tallied"):
        assert dbc.warn_about_leftover_db_roles() == ["tld_tenant_a_0001", "tld_tenant_b_0002"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "2 database role(s)" in warnings[0].getMessage()
    assert "tld_tenant_a_0001, tld_tenant_b_0002" in warnings[0].getMessage()


def test_no_warning_when_every_role_has_a_credential(caplog):
    with patch.object(dbc, "find_leftover_db_roles", lambda: []), caplog.at_level(logging.WARNING, logger="tallied"):
        assert dbc.warn_about_leftover_db_roles() == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_failed_check_is_logged_and_does_not_raise(caplog):
    def boom():
        raise RuntimeError("pg_roles unreadable")

    with patch.object(dbc, "find_leftover_db_roles", boom), caplog.at_level(logging.ERROR, logger="tallied"):
        assert dbc.warn_about_leftover_db_roles() == []
    assert any("leftover database credential roles" in r.getMessage() for r in caplog.records)


def test_admin_stats_list_leftover_roles(client):
    v1.dependency_overrides[require_admin] = lambda: TenantContext(
        user_id=1, email="claudius@tallied.dev", tenant_id=1, tenant_schema="public")
    try:
        with patch.object(dbc, "find_leftover_db_roles", lambda: ["tld_tenant_a_0001"]):
            res = client.get("/api/v1/platform/stats")
    finally:
        v1.dependency_overrides.pop(require_admin, None)
    assert res.status_code == 200, res.text
    assert res.json()["leftover_db_roles"] == ["tld_tenant_a_0001"]
