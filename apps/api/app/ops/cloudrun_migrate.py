"""Run managed PostgreSQL migrations under a transaction-scoped lock."""

import os
from pathlib import Path

from alembic.config import Config
from sqlalchemy import text

from alembic import command
from app.core.managed_db import (
    ManagedDBError,
    check_product_grants,
    managed_engine,
    migration_heads,
    validate_managed_url,
)

LOCK_KEY = 0x574152494D494752


def migrate(url: str) -> None:
    engine = managed_engine(url, migration=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text("SET LOCAL statement_timeout = '120s'"))
            role = conn.execute(text("""
                SELECT current_user, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls,
                  (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()),
                  has_schema_privilege(current_user, 'public', 'CREATE'), session_user, current_database(),
                  (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public')
                FROM pg_roles WHERE rolname=current_user
            """)).one()
            if (role[0] != "warilink_migrator" or any(role[1:6]) or not role[6] or not role[7]
                    or role[8] != role[0] or role[9] != engine.url.database or role[10] != role[0]):
                raise ManagedDBError("invalid migration role")
            if conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = "
                                 "(SELECT oid FROM pg_roles WHERE rolname = current_user))")).scalar_one():
                raise ManagedDBError("invalid migration role membership")
            if not conn.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": LOCK_KEY}).scalar_one():
                raise ManagedDBError("migration lock unavailable")
            cfg = Config()
            cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.execute(text("REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN "
                              "ON TABLE public.alembic_version FROM warilink_app, warilink_backup"))
            conn.execute(text("REVOKE GRANT OPTION FOR SELECT ON TABLE public.alembic_version "
                              "FROM warilink_app, warilink_backup"))
            revisions = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
            heads = migration_heads()
            if len(heads) != 1 or revisions != heads:
                raise ManagedDBError("invalid migration revision")
            for p in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                if conn.execute(text("SELECT has_table_privilege('warilink_app', "
                                     "'public.alembic_version', :p)"), {"p": p}).scalar_one():
                    raise ManagedDBError("invalid migration permissions")
            if not conn.execute(text("SELECT has_table_privilege('warilink_app', "
                                     "'public.alembic_version', 'SELECT')")).scalar_one():
                raise ManagedDBError("invalid migration permissions")
            from app.core.db import Base  # noqa: PLC0415

            tables = set(conn.execute(text("""
                SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='public' AND c.relkind IN ('r','p')
            """)).scalars())
            if tables != set(Base.metadata.tables) | {"alembic_version"}:
                raise ManagedDBError("invalid table set")
            check_product_grants(conn)
    finally:
        engine.dispose()


def main() -> int:
    url = os.environ.get("WARILINK_MIGRATOR_DATABASE_URL")
    if not url:
        print("migration: invalid configuration")
        return 3
    try:
        if validate_managed_url(url).username != "warilink_migrator":
            raise ManagedDBError("invalid managed database configuration")
    except ManagedDBError:
        print("migration: invalid configuration")
        return 3
    try:
        migrate(url)
    except Exception:  # noqa: BLE001
        print("migration: failed")
        return 1
    print("migration: success")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
