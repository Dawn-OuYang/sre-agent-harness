import argparse
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict, make_conninfo

from sre_agent_harness.config import load_settings
from sre_agent_harness.db import migrate_pg, open_conn


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply ordered PostgreSQL schema migrations")
    parser.add_argument("--dsn", help="Target admin DSN (default: PG_ADMIN_DSN)")
    parser.add_argument(
        "--ensure-test-db",
        action="store_true",
        help="Also create and migrate sre_harness_test on the same server",
    )
    args = parser.parse_args()
    dsn = args.dsn or load_settings().pg_admin_dsn
    if args.ensure_test_db:
        with open_conn(make_conninfo(dsn, dbname="postgres"), autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", ("sre_harness_test",)
            ).fetchone()
            if exists is None:
                conn.execute("CREATE DATABASE sre_harness_test")

    directory = Path(__file__).resolve().parents[1] / "db" / "migrations"
    migrate_pg(dsn, directory)
    if args.ensure_test_db and conninfo_to_dict(dsn).get("dbname") != "sre_harness_test":
        migrate_pg(make_conninfo(dsn, dbname="sre_harness_test"), directory)


if __name__ == "__main__":
    main()
