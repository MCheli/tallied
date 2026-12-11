"""Row access by table name for the Database page and the admin views: count, read a page, insert, update, delete.

The routes check `table_name` (and every column name) against the tenant schema's catalog first and 404 on
anything else. Names reach SQL only through SQLAlchemy's `table()` / `column()` constructs, which quote them
as identifiers, never through string formatting; every value is a bound parameter.
"""
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import column, delete, func, insert, select, table, update
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import TableClause


def table_ref(table_name: str, columns: Iterable[str] = (), schema: str | None = None) -> TableClause:
    """A lightweight Core table for `table_name` with the given columns (unqualified: search_path decides)."""
    return table(table_name, *(column(c) for c in columns), schema=schema)


def count_rows(db: Session, table_name: str, schema: str | None = None) -> int:
    return db.execute(select(func.count()).select_from(table_ref(table_name, schema=schema))).scalar() or 0


def max_value(db: Session, table_name: str, column_name: str) -> Any:
    t = table_ref(table_name, [column_name])
    return db.execute(select(func.max(t.c[column_name]))).scalar()


def page_rows(db: Session, table_name: str, columns: list[str], limit: int, offset: int) -> list[tuple]:
    """Rows of `table_name` as tuples in the order of `columns`."""
    t = table_ref(table_name, columns)
    return [tuple(r) for r in db.execute(select(*t.c).limit(limit).offset(offset)).fetchall()]


def _commit_returning(db: Session, statement) -> dict | None:
    try:
        row = db.execute(statement).mappings().fetchone()
        if row is None:
            db.rollback()
            return None
        db.commit()
        return dict(row)
    except Exception:
        db.rollback()
        raise


def insert_row(db: Session, table_name: str, columns: list[str], data: Mapping[str, Any]) -> dict:
    """Insert `data` (keys among `columns`) and return the stored row."""
    t = table_ref(table_name, columns)
    return _commit_returning(db, insert(t).values({t.c[k]: v for k, v in data.items()}).returning(*t.c)) or {}


def update_row(db: Session, table_name: str, columns: list[str], pk_column: str, pk_value: Any,
               data: Mapping[str, Any]) -> dict | None:
    """Update the row whose `pk_column` equals `pk_value`; the updated row, or None if there is none."""
    t = table_ref(table_name, [*columns, *([] if pk_column in columns else [pk_column])])
    statement = (update(t).where(t.c[pk_column] == pk_value)
                 .values({t.c[k]: v for k, v in data.items()}).returning(*t.c))
    return _commit_returning(db, statement)


def delete_row(db: Session, table_name: str, pk_column: str, pk_value: Any) -> bool:
    """Delete the row whose `pk_column` equals `pk_value`; False if there was none."""
    t = table_ref(table_name, [pk_column])
    try:
        deleted = db.execute(delete(t).where(t.c[pk_column] == pk_value)).rowcount
        if not deleted:
            db.rollback()
            return False
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
