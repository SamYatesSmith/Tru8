"""scripts.usage_report: every query compiles for Postgres and excludes founders."""

from sqlalchemy import bindparam, text
from sqlalchemy.dialects import postgresql

from scripts import usage_report


def test_every_query_compiles_for_postgres():
    for sql in usage_report.QUERIES.values():
        stmt = text(sql)
        if ":excluded" in sql:
            stmt = stmt.bindparams(bindparam("excluded", expanding=True))
        stmt.compile(dialect=postgresql.dialect())


def test_user_scoped_queries_exclude_founder_accounts():
    # Only the agent-rail query may count everyone: it has no user link.
    unscoped = [t for t, s in usage_report.QUERIES.items() if ":excluded" not in s]
    assert unscoped == ["Agent rail spend"]
