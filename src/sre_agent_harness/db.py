import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

_ALLOWED_RESET_HOSTS = {"127.0.0.1", "localhost", "::1", "pg16"}


def assert_safe_reset_dsn(dsn: str) -> str:
    if not dsn.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("Refusing reset without an explicit PostgreSQL URI")
    try:
        params = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError as exc:
        raise RuntimeError("Invalid PostgreSQL reset DSN") from exc
    host = str(params.get("host", "")).lower()
    db_name = str(params.get("dbname", ""))
    if params.get("service") or os.getenv("PGSERVICE"):
        raise RuntimeError("Refusing reset with indirect service configuration")
    hostaddr = params.get("hostaddr") or os.getenv("PGHOSTADDR")
    if hostaddr and hostaddr not in {"127.0.0.1", "::1"}:
        raise RuntimeError("Refusing reset on non-local host address")
    if host not in _ALLOWED_RESET_HOSTS:
        raise RuntimeError(f"Refusing reset on non-local host: {host!r}")
    if not db_name.endswith("_test"):
        raise RuntimeError(f"Refusing reset on non-test database: {db_name!r}")
    return db_name


def open_conn(
    dsn: str,
    *,
    autocommit: bool = False,
    connect_timeout: int | None = None,
    statement_timeout_ms: int | None = None,
) -> psycopg.Connection:
    kwargs: dict[str, object] = {"autocommit": autocommit, "row_factory": dict_row}
    if connect_timeout is not None:
        kwargs["connect_timeout"] = connect_timeout
    if statement_timeout_ms is not None:
        kwargs["options"] = f"-c statement_timeout={int(statement_timeout_ms)}"
    return psycopg.connect(dsn, **kwargs)  # type: ignore[arg-type]


@contextmanager
def db_session(dsn: str, *, autocommit: bool = False) -> Iterator[psycopg.Connection]:
    conn = open_conn(dsn, autocommit=autocommit)
    try:
        yield conn
        if not autocommit:
            conn.commit()
    except Exception:
        if not autocommit:
            conn.rollback()
        raise
    finally:
        conn.close()


def apply_sql_file(dsn: str, sql_path: Path) -> None:
    sql_text = sql_path.read_text(encoding="utf-8")
    with open_conn(dsn, autocommit=True) as conn:
        conn.execute(sql_text)


def migrate_pg(dsn: str, directory: Path = Path("db/migrations")) -> None:
    migrations = sorted(directory.glob("*.sql"))
    if not migrations:
        raise RuntimeError(f"No SQL migrations found in {directory}")
    for migration in migrations:
        apply_sql_file(dsn, migration)


def reset_seed_db(dsn: str, seed_path: Path) -> None:
    expected_db = assert_safe_reset_dsn(dsn)
    sql_text = seed_path.read_text(encoding="utf-8")
    with open_conn(dsn, autocommit=True) as conn:
        row = conn.execute("SELECT current_database() AS db").fetchone()
        actual_db = row["db"] if row else ""
        if actual_db != expected_db:
            raise RuntimeError(
                f"Refusing seed reset: connected DB {actual_db!r} != expected {expected_db!r}"
            )
        conn.execute(sql_text)
