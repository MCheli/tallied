"""app.sql_identifiers: the one place names are formatted into SQL text."""
import pytest

from app.services.tenant_service import search_path_sql
from app.sql_identifiers import UnsafeIdentifier, ident, identifier_sql


@pytest.mark.parametrize("name", ["tenant_claudius", "tallied_sql_runner_tenant_ab12cd34", "Accounts", "_x", "a" * 63])
def test_plain_identifiers_are_quoted(name):
    assert ident(name) == f'"{name}"'


@pytest.mark.parametrize("name", [
    "", "a" * 64, "1abc", 'tenant_x"; DROP TABLE users; --', "tenant x", "tenant-x", "tenant.x",
    "tenant_x'", "tenant_x;", "tenant_é", "tenant_x\n",
])
def test_anything_else_is_refused(name):
    with pytest.raises(UnsafeIdentifier):
        ident(name)


@pytest.mark.parametrize("value", [None, 5.0, b"tenant_x", True])
def test_non_string_names_are_refused(value):
    with pytest.raises((UnsafeIdentifier, TypeError)):
        identifier_sql("SET search_path TO {schema}", schema=value)


def test_identifier_sql_quotes_names_formats_ints_and_keeps_binds():
    clause = identifier_sql("ALTER ROLE {role} CONNECTION LIMIT {limit} PASSWORD :pw", role="tld_x", limit=5)
    assert clause.text == 'ALTER ROLE "tld_x" CONNECTION LIMIT 5 PASSWORD :pw'
    assert "pw" in clause._bindparams


def test_identifier_sql_refuses_injection_in_any_part():
    with pytest.raises(UnsafeIdentifier):
        identifier_sql("GRANT USAGE ON SCHEMA {schema} TO {role}", schema="tenant_a", role='x" WITH SUPERUSER --')


def test_search_path_sql():
    assert search_path_sql("tenant_claudius").text == 'SET search_path TO "tenant_claudius", public'
    assert search_path_sql("tenant_claudius", include_public=False).text == 'SET search_path TO "tenant_claudius"'
    with pytest.raises(UnsafeIdentifier):
        search_path_sql('tenant_a", pg_catalog')
