"""SQL whose identifiers (schema, role, table names) cannot be bound parameters.

Postgres takes values as bound parameters but not names: `SET search_path`, `CREATE ROLE`, `GRANT ... ON
SCHEMA` and friends need the schema or role written into the statement. This module is the one place in
the application that formats names into SQL text:

- `ident(name)` accepts only a plain identifier (letters, digits, underscores; at most 63 characters, the
  Postgres limit) and returns it double-quoted, so nothing that passes can close the quote or add SQL;
- `identifier_sql(template, **parts)` fills `{placeholders}` in a template written in code with `ident()`
  for names and the decimal form for integers (code constants such as a timeout), and nothing else.
  Values still go in as bound parameters (`:pw`), passed to `execute()` as usual.

Callers pass names from the server side (a validated tenant schema name, a role this code generated, a
table name read from the catalog), never raw request input; `ident()` is the backstop if one ever does.
"""
import re

from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause

_PLAIN_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


class UnsafeIdentifier(ValueError):
    """A name that is not a plain SQL identifier was about to be written into SQL."""


def ident(name: str) -> str:
    """`name` double-quoted, after checking it is a plain identifier. Raises UnsafeIdentifier otherwise."""
    if not isinstance(name, str) or not _PLAIN_IDENTIFIER.fullmatch(name):
        raise UnsafeIdentifier(f"Not a plain SQL identifier: {name!r}")
    return f'"{name}"'


def identifier_sql(template: str, **parts: str | int) -> TextClause:
    """`text(template)` with each `{part}` replaced by `ident(value)` (str) or its decimal form (int).

    `template` must be a literal in code; bind values with `:name` in it and pass them to execute().
    """
    rendered: dict[str, str] = {}
    for key, value in parts.items():
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise TypeError(f"identifier_sql part {key!r} must be an identifier (str) or an int")
        rendered[key] = ident(value) if isinstance(value, str) else str(int(value))
    # Only names checked by ident() and integers are formatted in; values stay bound parameters.
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
    return text(template.format(**rendered))
