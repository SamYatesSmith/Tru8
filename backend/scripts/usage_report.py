"""Has anybody used Tru8? Read-only usage report, founder accounts excluded.

Answers the question mcp_usage.py cannot: it counts everyone, the founder
included. This report drops every user on ADMIN_EMAILS (plus any address
passed with --exclude) and shows what is left: sign-ups, checks by route,
paying subscriptions, agent-rail spend, API keys in use, and where new users
said they heard about us. Emails are masked; nothing is written.

Run against production:
    railway ssh "python -m scripts.usage_report"
    railway ssh "python -m scripts.usage_report --days 90 --exclude me@example.com"
"""

import argparse
import asyncio
import sys

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings

# Every query takes :excluded (lower-cased emails) and :days.
_HUMANS = """
    SELECT id FROM "user"
    WHERE lower(email) NOT IN :excluded
"""

QUERIES = {
    "Sign-ups (non-founder)": f"""
        SELECT
            COUNT(*)                                                            AS total,
            COUNT(*) FILTER (WHERE created_at > now() - make_interval(days => :days)) AS in_window,
            MAX(created_at)                                                     AS latest
        FROM "user" WHERE id IN ({_HUMANS})
    """,
    "Checks by route (non-founder)": f"""
        SELECT
            COALESCE(client, initiated_via, 'web')                              AS route,
            COUNT(*)                                                            AS total,
            COUNT(*) FILTER (WHERE created_at > now() - make_interval(days => :days)) AS in_window,
            COUNT(*) FILTER (WHERE status = 'completed')                        AS completed,
            COUNT(*) FILTER (WHERE status = 'failed')                           AS failed,
            COUNT(DISTINCT user_id)                                             AS users,
            MAX(created_at)                                                     AS latest
        FROM "check" WHERE user_id IN ({_HUMANS})
        GROUP BY 1 ORDER BY total DESC
    """,
    "Checks per month (non-founder)": f"""
        SELECT to_char(date_trunc('month', created_at), 'YYYY-MM') AS month,
               COUNT(*) AS checks, COUNT(DISTINCT user_id) AS users
        FROM "check" WHERE user_id IN ({_HUMANS})
        GROUP BY 1 ORDER BY 1
    """,
    "Most active users in window (masked)": f"""
        SELECT left(u.email, 2) || '***@' || split_part(u.email, '@', 2)   AS user,
               COUNT(c.id) AS checks, MIN(c.created_at) AS first, MAX(c.created_at) AS latest
        FROM "user" u JOIN "check" c ON c.user_id = u.id
        WHERE u.id IN ({_HUMANS})
          AND c.created_at > now() - make_interval(days => :days)
        GROUP BY u.email ORDER BY checks DESC LIMIT 15
    """,
    "Subscriptions (non-founder)": f"""
        SELECT plan, status, billing_interval, COUNT(*) AS n
        FROM subscription WHERE user_id IN ({_HUMANS})
        GROUP BY 1, 2, 3 ORDER BY n DESC
    """,
    "Agent rail spend": """
        SELECT provider, tier, status, COUNT(*) AS n,
               SUM(amount_pence) AS pence, MAX(created_at) AS latest
        FROM agent_transaction
        WHERE created_at > now() - make_interval(days => :days)
        GROUP BY 1, 2, 3 ORDER BY n DESC
    """,
    "API keys used in window (non-founder)": f"""
        SELECT COUNT(*) AS keys, COALESCE(SUM(usage_count), 0) AS lifetime_calls,
               MAX(last_used_at) AS latest
        FROM api_key
        WHERE user_id IN ({_HUMANS})
          AND last_used_at > now() - make_interval(days => :days)
    """,
    "Heard about (non-founder, all time)": f"""
        SELECT COALESCE(heard_about, '(not answered)') AS answer, COUNT(*) AS n
        FROM "user" WHERE id IN ({_HUMANS})
        GROUP BY 1 ORDER BY n DESC
    """,
}


def _print_table(title: str, keys, rows) -> None:
    print(f"\n## {title}")
    if not rows:
        print("(none)")
        return
    cells = [[("-" if v is None else str(v)[:19]) for v in r] for r in rows]
    widths = [max(len(k), *(len(c[i]) for c in cells)) for i, k in enumerate(keys)]
    print("  ".join(k.ljust(w) for k, w in zip(keys, widths)))
    for c in cells:
        print("  ".join(v.ljust(w) for v, w in zip(c, widths)))


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--days", type=int, default=30, help="window in days (default 30)"
    )
    parser.add_argument(
        "--exclude", action="append", default=[], help="extra email to exclude"
    )
    args = parser.parse_args()

    excluded = sorted({e.lower() for e in [*settings.ADMIN_EMAILS, *args.exclude] if e})
    if not excluded:
        print(
            "No ADMIN_EMAILS set and no --exclude given; founder usage would be counted.",
            file=sys.stderr,
        )
        return 2

    db_url = getattr(settings, "DATABASE_URL", "")
    if not db_url:
        print("DATABASE_URL not configured", file=sys.stderr)
        return 2
    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    print(
        f"Tru8 usage report — window {args.days} days — {len(excluded)} founder address(es) excluded"
    )
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            for title, sql in QUERIES.items():
                stmt = text(sql)
                if ":excluded" in sql:
                    stmt = stmt.bindparams(bindparam("excluded", expanding=True))
                params = {"days": args.days}
                if ":excluded" in sql:
                    params["excluded"] = excluded
                result = await conn.execute(stmt, params)
                _print_table(title, list(result.keys()), result.all())
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
