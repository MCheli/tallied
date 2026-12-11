"""Leftover tld_* roles (no active database credential) are reported, read-only: a log warning and the admin stats.

Only roles that can still log in are warned about; NOLOGIN leftovers are counted, not warned about.
"""
import logging
from unittest.mock import patch

from app.dependencies import TenantContext, require_admin
from app.main import v1
from app.services import db_credentials as dbc
from app.services.db_credentials import LeftoverDbRoles


def test_warning_names_each_leftover_role(caplog):
    found = LeftoverDbRoles(["tld_tenant_a_0001", "tld_tenant_b_0002"], [])
    with patch.object(dbc, "find_leftover_db_roles", lambda: found), \
         caplog.at_level(logging.WARNING, logger="tallied"):
        assert dbc.warn_about_leftover_db_roles().can_login == ["tld_tenant_a_0001", "tld_tenant_b_0002"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "2 database role(s)" in warnings[0].getMessage()
    assert "can still log in" in warnings[0].getMessage()
    assert "tld_tenant_a_0001, tld_tenant_b_0002" in warnings[0].getMessage()


def test_nologin_leftovers_are_not_warned_about(caplog):
    found = LeftoverDbRoles([], ["tld_tenant_a_0001", "tld_tenant_b_0002"])
    with patch.object(dbc, "find_leftover_db_roles", lambda: found), \
         caplog.at_level(logging.INFO, logger="tallied"):
        result = dbc.warn_about_leftover_db_roles()
    assert result.can_login == []
    assert result.disabled == ["tld_tenant_a_0001", "tld_tenant_b_0002"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("disabled (NOLOGIN)" in m and "tld_tenant_a_0001" in m for m in infos)


def test_mixed_leftovers_warn_only_about_login_roles(caplog):
    found = LeftoverDbRoles(["tld_tenant_c_0003"], ["tld_tenant_a_0001"])
    with patch.object(dbc, "find_leftover_db_roles", lambda: found), \
         caplog.at_level(logging.WARNING, logger="tallied"):
        dbc.warn_about_leftover_db_roles()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "tld_tenant_c_0003" in warnings[0]
    assert "tld_tenant_a_0001" not in warnings[0]


def test_no_warning_when_every_role_has_a_credential(caplog):
    with patch.object(dbc, "find_leftover_db_roles", lambda: LeftoverDbRoles([], [])), \
         caplog.at_level(logging.WARNING, logger="tallied"):
        assert dbc.warn_about_leftover_db_roles() == LeftoverDbRoles([], [])
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_failed_check_is_logged_and_does_not_raise(caplog):
    def boom():
        raise RuntimeError("pg_roles unreadable")

    with patch.object(dbc, "find_leftover_db_roles", boom), caplog.at_level(logging.ERROR, logger="tallied"):
        assert dbc.warn_about_leftover_db_roles() == LeftoverDbRoles([], [])
    assert any("leftover database credential roles" in r.getMessage() for r in caplog.records)


def test_admin_stats_list_leftover_roles(client):
    v1.dependency_overrides[require_admin] = lambda: TenantContext(
        user_id=1, email="claudius@tallied.dev", tenant_id=1, tenant_schema="public")
    try:
        found = LeftoverDbRoles(["tld_tenant_a_0001"], ["tld_tenant_b_0002", "tld_tenant_c_0003"])
        with patch.object(dbc, "find_leftover_db_roles", lambda: found):
            res = client.get("/api/v1/platform/stats")
    finally:
        v1.dependency_overrides.pop(require_admin, None)
    assert res.status_code == 200, res.text
    assert res.json()["leftover_db_roles"] == ["tld_tenant_a_0001"]
    assert res.json()["disabled_leftover_db_roles"] == 2
