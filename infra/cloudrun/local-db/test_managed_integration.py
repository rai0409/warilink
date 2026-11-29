"""Tests run only against an explicitly named disposable Phase 2A database."""

import os
import subprocess

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.managed_db import ManagedDBError, check_app_database, check_product_grants, managed_engine


@pytest.fixture(scope="module")
def urls():
    app = os.environ["PHASE2A_TEST_APP_URL"]
    admin = os.environ["PHASE2A_TEST_ADMIN_URL"]
    parsed = [make_url(app), make_url(admin)]
    container = os.environ["PHASE2A_TEST_CONTAINER"]
    run_id = os.environ["PHASE2A_TEST_RUN_ID"]
    container_id = os.environ["PHASE2A_TEST_CONTAINER_ID"]
    assert container == "warilink-phase2a-" + run_id
    assert os.environ["PHASE2A_TEST_DB"] == "warilink_phase2a_" + run_id
    inspected = subprocess.check_output(
        ["docker", "inspect", "-f",
         '{{.Id}} {{index .Config.Labels "warilink.phase2a.run"}} '
         '{{(index (index .NetworkSettings.Ports "5432/tcp") 0).HostIp}} '
         '{{(index (index .NetworkSettings.Ports "5432/tcp") 0).HostPort}}', container], text=True
    ).strip().split()
    assert inspected == [container_id, run_id, "127.0.0.1", str(parsed[0].port)]
    assert all(u.host == "localhost" and u.database == os.environ["PHASE2A_TEST_DB"] and u.port for u in parsed)
    assert parsed[0].port == parsed[1].port
    return app, admin


@pytest.fixture
def admin(urls):
    engine = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    with engine.connect() as conn:
        tx = conn.begin()
        assert conn.execute(text("SELECT current_database() = :db AND current_user = 'postgres'"),
                            {"db": os.environ["PHASE2A_TEST_DB"]}).scalar_one()
        try:
            yield conn
        finally:
            tx.rollback()
    engine.dispose()


def test_actual_app_and_backup_permissions(urls):
    engine = managed_engine(urls[0])
    with engine.connect() as conn:
        check_app_database(conn)
    engine.dispose()


def test_rejects_unknown_table(admin):
    admin.execute(text("CREATE TABLE public.phase2a_unknown (id integer)"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_rejects_unknown_composite_type(admin):
    admin.execute(text("CREATE TYPE public.phase2a_unknown_type AS (id integer)"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_rejects_column_grant(admin):
    admin.execute(text("GRANT SELECT (version_num) ON public.alembic_version TO PUBLIC"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)
    admin.execute(text("REVOKE SELECT (version_num) ON public.alembic_version FROM PUBLIC"))
    admin.execute(text("GRANT UPDATE (version_num) ON public.alembic_version TO warilink_app"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_rejects_unexpected_default_privileges(admin):
    admin.execute(text("ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public "
                       "GRANT TRUNCATE ON TABLES TO warilink_app"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_rejects_backup_writes(admin):
    admin.execute(text("GRANT UPDATE ON public.groups TO warilink_backup"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_tls_rejects_bad_hostname_and_authentication(urls, caplog):
    from sqlalchemy.exc import OperationalError

    app, _ = urls
    invalid_auth = make_url(app).set(password="wrong").render_as_string(hide_password=False)
    for bad in (app.replace("@localhost:", "@127.0.0.1:"), invalid_auth):
        engine = managed_engine(bad)
        try:
            with pytest.raises(OperationalError) as error:
                with engine.connect():
                    pytest.fail("invalid TLS or authentication was accepted")
            assert make_url(app).password not in str(error.value) + caplog.text
            assert app not in str(error.value) + caplog.text
        finally:
            engine.dispose()


def test_percent_encoded_password(urls):
    password = make_url(urls[0]).password
    assert password
    encoded = f"%{ord(password[0]):02x}" + password[1:]
    engine = managed_engine(urls[0].replace(password, encoded))
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT current_user = 'warilink_app'")).scalar_one()
    finally:
        engine.dispose()


def test_pool_exhaustion_and_recovery(urls):
    import time

    from sqlalchemy.exc import TimeoutError

    engine = managed_engine(urls[0])
    connections = [engine.connect() for _ in range(4)]
    try:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            engine.connect()
        assert 4 <= time.monotonic() - start < 15
    finally:
        for conn in connections:
            conn.close()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1
    assert engine.pool.checkedout() == 0
    engine.dispose()


def test_rejects_session_role_change(admin):
    admin.execute(text("SET LOCAL ROLE warilink_app"))
    with pytest.raises(ManagedDBError):
        check_app_database(admin)


def test_migration_lock_contention(admin, urls):
    import sys

    from app.ops.cloudrun_migrate import LOCK_KEY, migrate

    before = admin.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
    admin.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
    migration_url = os.environ["PHASE2A_TEST_MIGRATOR_URL"]
    with pytest.raises(ManagedDBError, match="migration lock unavailable"):
        migrate(migration_url)
    env = {**os.environ, "WARILINK_MIGRATOR_DATABASE_URL": migration_url}
    result = subprocess.run([sys.executable, "-m", "app.ops.cloudrun_migrate"], env=env,
                            capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 1 and result.stdout.strip() == "migration: failed"
    assert migration_url not in result.stdout + result.stderr
    assert make_url(migration_url).password not in result.stdout + result.stderr
    assert admin.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all() == before


def test_rejects_public_and_grant_option(admin):
    admin.execute(text("GRANT SELECT ON public.groups TO PUBLIC"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)
    admin.execute(text("REVOKE SELECT ON public.groups FROM PUBLIC"))
    admin.execute(text("GRANT TRUNCATE ON public.groups TO PUBLIC"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)
    admin.execute(text("REVOKE TRUNCATE ON public.groups FROM PUBLIC"))
    admin.execute(text("GRANT UPDATE ON public.groups TO warilink_app WITH GRANT OPTION"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_rejects_role_membership(admin):
    admin.execute(text("GRANT warilink_backup TO warilink_app"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_rejects_maintain(admin):
    admin.execute(text("GRANT MAINTAIN ON public.groups TO warilink_app"))
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_migration_failure_rolls_back_ddl(admin, monkeypatch):
    from app.ops import cloudrun_migrate

    def fail_during_upgrade(cfg, target):
        cfg.attributes["connection"].execute(text("CREATE TABLE public.phase2a_rollback_probe (id integer)"))
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(cloudrun_migrate.command, "upgrade", fail_during_upgrade)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        cloudrun_migrate.migrate(os.environ["PHASE2A_TEST_MIGRATOR_URL"])
    assert admin.execute(text("SELECT to_regclass('public.phase2a_rollback_probe') IS NULL")).scalar_one()


def test_failure_after_privilege_adjustment_rolls_back(admin, monkeypatch):
    from app.ops import cloudrun_migrate

    def fail_after_adjustment(conn):
        conn.execute(text("CREATE TABLE public.phase2a_rollback_probe (id integer)"))
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(cloudrun_migrate, "check_product_grants", fail_after_adjustment)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        cloudrun_migrate.migrate(os.environ["PHASE2A_TEST_MIGRATOR_URL"])
    assert admin.execute(text("SELECT to_regclass('public.phase2a_rollback_probe') IS NULL")).scalar_one()


def test_rate_limit_independent_sessions_coexist(urls, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session
    from starlette.requests import Request

    from app.core import security
    from app.core.config import Settings

    engine = managed_engine(urls[0])
    settings = Settings(_env_file=None, environment="test", rate_limits_enabled=True)
    assert settings.rate_limits_active
    monkeypatch.setattr(security, "get_settings", lambda: settings)
    monkeypatch.setattr(security, "get_engine", lambda: engine)
    barrier = Barrier(2)

    def work(index):
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [],
                           "client": (f"192.0.2.{index}", 1234), "query_string": b""})
        with Session(engine) as normal:
            normal.execute(text("SELECT 1"))
            barrier.wait(timeout=10)
            security.rate_limit(request, "guest_create")
            security.record_rate_event(request, "invite_miss")
            assert normal.execute(text("SELECT 1")).scalar_one() == 1

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(work, (1, 2)))
        with engine.connect() as conn:
            count = conn.execute(text("SELECT count(*) FROM public.rate_limit_events")).scalar_one()
        assert count >= 6
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_migration_noop_preserves_data(admin):
    from app.ops.cloudrun_migrate import migrate

    before = admin.execute(text("SELECT count(*) FROM public.rate_limit_events")).scalar_one()
    migrate(os.environ["PHASE2A_TEST_MIGRATOR_URL"])
    assert admin.execute(text("SELECT count(*) FROM public.rate_limit_events")).scalar_one() == before


def test_wrong_ca_and_disabled_tls_are_rejected(urls):
    import certifi
    from sqlalchemy.exc import OperationalError

    app = make_url(urls[0])
    wrong_ca = app.set(query={"sslmode": "verify-full", "sslrootcert": certifi.where()})
    engine = managed_engine(wrong_ca.render_as_string(hide_password=False))
    try:
        with pytest.raises(OperationalError):
            with engine.connect():
                pytest.fail("untrusted CA was accepted")
    finally:
        engine.dispose()
    insecure = app.set(query={"sslmode": "disable", "sslrootcert": app.query["sslrootcert"]})
    with pytest.raises(ManagedDBError):
        managed_engine(insecure.render_as_string(hide_password=False))


def test_managed_engine_concurrent_initialization(urls, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.core import db
    from app.core.config import Settings

    settings = Settings(_env_file=None, database_profile="managed", database_url=urls[0])
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    with ThreadPoolExecutor(max_workers=16) as pool:
        engines = list(pool.map(lambda _: db.get_engine(), range(64)))
    assert all(e is engines[0] for e in engines)
    assert db._SessionLocal is not None and engines[0].pool.size() == 4
    with engines[0].connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1
    engines[0].dispose()


def test_rejects_unexpected_actual_database(urls):
    engine = managed_engine(urls[0])
    try:
        with engine.connect() as conn:
            original = engine.url
            try:
                engine.url = original.set(database="unexpected")
                with pytest.raises(ManagedDBError):
                    check_app_database(conn)
            finally:
                engine.url = original
    finally:
        engine.dispose()


def test_app_and_backup_privilege_boundaries(urls):
    from sqlalchemy.exc import DBAPIError

    app = managed_engine(urls[0])
    backup = create_engine(os.environ["PHASE2A_TEST_BACKUP_URL"], poolclass=NullPool, hide_parameters=True)
    try:
        with app.connect() as conn:
            before = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
            for statement in ("CREATE TABLE public.phase2a_forbidden (id int)", "TRUNCATE public.groups",
                              "ALTER TABLE public.groups ADD COLUMN phase2a_forbidden int",
                              "UPDATE public.alembic_version SET version_num='bad'",
                              "SET ROLE warilink_migrator"):
                with pytest.raises(DBAPIError):
                    conn.execute(text(statement))
                conn.rollback()
            assert conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all() == before
            conn.execute(text("INSERT INTO public.rate_limit_events(bucket,key_hash) VALUES ('phase2a','synthetic')"))
            conn.rollback()
        with app.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            notices = []
            conn.connection.driver_connection.add_notice_handler(lambda notice: notices.append(notice.message_primary))
            conn.exec_driver_sql("VACUUM public.groups")
            assert any("permission denied" in notice and "skipping" in notice for notice in notices)
        with backup.connect() as conn:
            identity = conn.execute(text("SELECT current_user, session_user, current_database(), "
                                         "(SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid())")).one()
            assert identity == ("warilink_backup", "warilink_backup", os.environ["PHASE2A_TEST_DB"], True)
            assert conn.execute(text("SELECT count(*) FROM public.rate_limit_events")).scalar_one() >= 0
            with pytest.raises(DBAPIError):
                conn.execute(text("DELETE FROM public.rate_limit_events"))
            conn.rollback()
    finally:
        app.dispose()
        backup.dispose()


def test_migration_cli_rejects_app_user(urls):
    import sys

    env = {**os.environ, "WARILINK_MIGRATOR_DATABASE_URL": urls[0]}
    result = subprocess.run([sys.executable, "-m", "app.ops.cloudrun_migrate"], env=env,
                            capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 3 and result.stdout.strip() == "migration: invalid configuration"
    assert urls[0] not in result.stdout + result.stderr
    assert make_url(urls[0]).password not in result.stdout + result.stderr


@pytest.mark.parametrize("revisions", [[], ["unknown"], ["8a3f6c2d9e14"], ["4e1b7a9c2d55", "unknown"]])
def test_rejects_incorrect_revision_sets(urls, revisions):
    app = managed_engine(urls[0])
    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    with admin.begin() as conn:
        assert conn.execute(text("SELECT current_database() = :db AND current_user = 'postgres'"),
                            {"db": os.environ["PHASE2A_TEST_DB"]}).scalar_one()
        original = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
        assert original == ["4e1b7a9c2d55"]
        conn.execute(text("DELETE FROM public.alembic_version"))
        for revision in revisions:
            conn.execute(text("INSERT INTO public.alembic_version(version_num) VALUES (:v)"), {"v": revision})
    try:
        with app.connect() as conn, pytest.raises(ManagedDBError):
            check_app_database(conn)
    finally:
        with admin.begin() as conn:
            conn.execute(text("DELETE FROM public.alembic_version"))
            for revision in original:
                conn.execute(text("INSERT INTO public.alembic_version(version_num) VALUES (:v)"), {"v": revision})
        app.dispose()
        admin.dispose()


def test_default_privileges_apply_to_new_objects(admin):
    admin.execute(text("SET LOCAL ROLE warilink_migrator"))
    admin.execute(text("CREATE TABLE public.phase2a_default_probe (id integer)"))
    admin.execute(text("CREATE SEQUENCE public.phase2a_default_probe_seq"))
    for role, table_privs, sequence_privs in (
        ("warilink_app", {"SELECT", "INSERT", "UPDATE", "DELETE"}, {"USAGE", "SELECT"}),
        ("warilink_backup", {"SELECT"}, {"SELECT"}),
    ):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
            actual = admin.execute(text("SELECT has_table_privilege(:role, 'public.phase2a_default_probe', :p)"),
                                   {"role": role, "p": privilege}).scalar_one()
            assert actual == (privilege in table_privs)
        for privilege in ("USAGE", "SELECT", "UPDATE"):
            actual = admin.execute(text("SELECT has_sequence_privilege(:role, 'public.phase2a_default_probe_seq', :p)"),
                                   {"role": role, "p": privilege}).scalar_one()
            assert actual == (privilege in sequence_privs)


def test_failure_after_grant_adjustment_restores_grant(urls, monkeypatch):
    from app.ops import cloudrun_migrate

    engine = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()=:db AND current_user='postgres'"),
                                {"db": os.environ["PHASE2A_TEST_DB"]}).scalar_one()
            conn.execute(text("GRANT SELECT ON public.alembic_version TO warilink_app WITH GRANT OPTION"))
        def fail_after_adjustment(conn):
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(cloudrun_migrate, "check_product_grants", fail_after_adjustment)
        with pytest.raises(RuntimeError, match="synthetic failure"):
            cloudrun_migrate.migrate(os.environ["PHASE2A_TEST_MIGRATOR_URL"])
        with engine.connect() as conn:
            assert conn.execute(text("SELECT has_table_privilege('warilink_app', 'public.alembic_version', "
                                     "'SELECT WITH GRANT OPTION')")).scalar_one()
    finally:
        with engine.begin() as conn:
            conn.execute(text("REVOKE GRANT OPTION FOR SELECT ON public.alembic_version FROM warilink_app"))
        engine.dispose()


def test_concurrent_migrations_are_exclusive(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.ops import cloudrun_migrate

    started, release = Event(), Event()
    upgrade = cloudrun_migrate.command.upgrade

    def hold_lock(cfg, target):
        started.set()
        if not release.wait(timeout=20):
            raise RuntimeError("timed out waiting for concurrent migration")
        upgrade(cfg, target)

    monkeypatch.setattr(cloudrun_migrate.command, "upgrade", hold_lock)
    url = os.environ["PHASE2A_TEST_MIGRATOR_URL"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(cloudrun_migrate.migrate, url)
        try:
            assert started.wait(timeout=15)
            with pytest.raises(ManagedDBError, match="migration lock unavailable"):
                cloudrun_migrate.migrate(url)
        finally:
            release.set()
        first.result(timeout=30)


def test_table_and_column_sets_match_metadata(urls):
    from sqlalchemy import inspect

    import app.models.tables  # noqa: F401
    from app.core.db import Base

    engine = managed_engine(urls[0])
    try:
        with engine.connect() as conn:
            inspector = inspect(conn)
            assert set(inspector.get_table_names(schema="public")) == set(Base.metadata.tables) | {"alembic_version"}
            for name, table in Base.metadata.tables.items():
                actual = {c["name"] for c in inspector.get_columns(name, schema="public")}
                assert {c.name for c in table.columns} == actual
    finally:
        engine.dispose()


def test_postgres_alembic_shared_connection_does_not_own_transaction(admin):
    from pathlib import Path

    from alembic.config import Config

    from alembic import command

    engine = managed_engine(os.environ["PHASE2A_TEST_MIGRATOR_URL"], migration=True)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            cfg = Config()
            cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[3] / "apps/api/alembic"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            assert conn.in_transaction() and not conn.closed
            conn.execute(text("CREATE TABLE public.phase2a_external_transaction (id integer)"))
            tx.rollback()
            assert not conn.closed and not conn.in_transaction()
        assert admin.execute(text("SELECT to_regclass('public.phase2a_external_transaction') IS NULL")).scalar_one()
    finally:
        engine.dispose()


def test_readiness_rejects_an_actual_non_tls_session(urls):
    insecure = make_url(urls[0]).set(query={"sslmode": "disable"})
    engine = create_engine(insecure, poolclass=NullPool, hide_parameters=True)
    try:
        with engine.connect() as conn:
            assert not conn.execute(text("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()")).scalar_one()
            with pytest.raises(ManagedDBError):
                check_app_database(conn)
    finally:
        engine.dispose()


@pytest.mark.parametrize("statement,probe", [
    ("ALTER TABLE public.groups ADD COLUMN phase2a_unexpected integer",
     "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.groups'::regclass "
     "AND attname='phase2a_unexpected' AND NOT attisdropped)"),
    ("ALTER TABLE public.audit_events DROP COLUMN safe_metadata",
     "SELECT NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.audit_events'::regclass "
     "AND attname='safe_metadata' AND NOT attisdropped)"),
    ("ALTER TABLE public.alembic_version ADD COLUMN phase2a_unexpected integer",
     "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.alembic_version'::regclass "
     "AND attname='phase2a_unexpected' AND NOT attisdropped)"),
    ("DROP SEQUENCE public.rate_limit_events_id_seq CASCADE",
     "SELECT to_regclass('public.rate_limit_events_id_seq') IS NULL"),
    ("ALTER TABLE public.groups ENABLE ROW LEVEL SECURITY",
     "SELECT relrowsecurity FROM pg_class WHERE oid='public.groups'::regclass"),
    ("ALTER TABLE public.groups FORCE ROW LEVEL SECURITY",
     "SELECT relforcerowsecurity FROM pg_class WHERE oid='public.groups'::regclass"),
])
def test_schema_contract_rejects_real_drift(admin, statement, probe):
    admin.execute(text(statement))
    assert admin.execute(text(probe)).scalar_one()
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


@pytest.mark.parametrize("statement,probe", [
    ("ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator GRANT EXECUTE ON FUNCTIONS TO PUBLIC",
     "SELECT NOT EXISTS (SELECT 1 FROM pg_default_acl d JOIN pg_roles r ON r.oid=d.defaclrole "
     "WHERE r.rolname='warilink_migrator' AND d.defaclobjtype='f' AND d.defaclnamespace=0)"),
    ("ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator GRANT EXECUTE ON FUNCTIONS TO PUBLIC, warilink_app",
     "SELECT EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
     "JOIN pg_roles r ON r.oid=d.defaclrole WHERE r.rolname='warilink_migrator' "
     "AND d.defaclobjtype='f' AND d.defaclnamespace=0 AND a.grantee=0)"),
    ("ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO PUBLIC",
     "SELECT EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
     "JOIN pg_roles r ON r.oid=d.defaclrole WHERE r.rolname='warilink_migrator' "
     "AND d.defaclobjtype='f' AND d.defaclnamespace='public'::regnamespace AND a.grantee=0)"),
    ("ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator GRANT EXECUTE ON FUNCTIONS TO warilink_app WITH GRANT OPTION",
     "SELECT EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
     "JOIN pg_roles r ON r.oid=d.defaclrole JOIN pg_roles g ON g.oid=a.grantee "
     "WHERE r.rolname='warilink_migrator' AND d.defaclobjtype='f' AND g.rolname='warilink_app' AND a.is_grantable)"),
    ("ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public "
     "GRANT EXECUTE ON FUNCTIONS TO warilink_backup",
     "SELECT EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
     "JOIN pg_roles r ON r.oid=d.defaclrole JOIN pg_roles g ON g.oid=a.grantee "
     "WHERE r.rolname='warilink_migrator' AND d.defaclobjtype='f' AND g.rolname='warilink_backup')"),
])
def test_function_default_acl_rejects_real_grants(admin, statement, probe):
    admin.execute(text(statement))
    assert admin.execute(text(probe)).scalar_one()
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_function_default_acl_applies_to_new_function(admin):
    admin.execute(text("SET LOCAL ROLE warilink_migrator"))
    admin.execute(text("CREATE FUNCTION public.phase2a_default_probe() RETURNS integer "
                       "LANGUAGE sql AS 'SELECT 1'"))
    assert not admin.execute(text("SELECT has_function_privilege('warilink_app', "
                                  "'public.phase2a_default_probe()', 'EXECUTE')")).scalar_one()
    assert not admin.execute(text("SELECT has_function_privilege('warilink_backup', "
                                  "'public.phase2a_default_probe()', 'EXECUTE')")).scalar_one()


def test_schema_drift_rolls_back_migration_privilege_adjustment(urls):
    from app.ops.cloudrun_migrate import migrate

    engine = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()=:db AND current_user='postgres'"),
                                {"db": os.environ["PHASE2A_TEST_DB"]}).scalar_one()
            conn.execute(text("ALTER TABLE public.groups ADD COLUMN phase2a_migration_drift integer"))
            conn.execute(text("GRANT SELECT ON public.alembic_version TO warilink_app WITH GRANT OPTION"))
        with pytest.raises(ManagedDBError):
            migrate(os.environ["PHASE2A_TEST_MIGRATOR_URL"])
        with engine.connect() as conn:
            assert conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE "
                                     "attrelid='public.groups'::regclass AND attname='phase2a_migration_drift' "
                                     "AND NOT attisdropped)")).scalar_one()
            assert conn.execute(text("SELECT has_table_privilege('warilink_app','public.alembic_version', "
                                     "'SELECT WITH GRANT OPTION')")).scalar_one()
    finally:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE public.groups DROP COLUMN IF EXISTS phase2a_migration_drift"))
            conn.execute(text("REVOKE GRANT OPTION FOR SELECT ON public.alembic_version FROM warilink_app"))
        engine.dispose()


def test_app_rejects_missing_version_column_before_query(urls):
    app = managed_engine(urls[0])
    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    try:
        with admin.begin() as conn:
            assert conn.execute(text("SELECT current_database()=:db AND current_user='postgres'"),
                                {"db": os.environ["PHASE2A_TEST_DB"]}).scalar_one()
            conn.execute(text("ALTER TABLE public.alembic_version RENAME COLUMN version_num TO phase2a_bad_version"))
        with app.connect() as conn, pytest.raises(ManagedDBError):
            check_app_database(conn)
    finally:
        with admin.begin() as conn:
            conn.execute(text("ALTER TABLE public.alembic_version RENAME COLUMN phase2a_bad_version TO version_num"))
        app.dispose()
        admin.dispose()


@pytest.mark.parametrize("grant,probe", [
    ("GRANT SELECT ON public.groups TO phase2a_acl_probe",
     "has_table_privilege('phase2a_acl_probe','public.groups','SELECT')"),
    ("GRANT SELECT (title) ON public.groups TO phase2a_acl_probe",
     "has_column_privilege('phase2a_acl_probe','public.groups','title','SELECT')"),
    ("GRANT USAGE ON SCHEMA public TO phase2a_acl_probe",
     "has_schema_privilege('phase2a_acl_probe','public','USAGE')"),
    ("GRANT CONNECT ON DATABASE {db} TO phase2a_acl_probe",
     "has_database_privilege('phase2a_acl_probe',current_database(),'CONNECT')"),
    ("GRANT SELECT ON SEQUENCE public.rate_limit_events_id_seq TO phase2a_acl_probe",
     "has_sequence_privilege('phase2a_acl_probe','public.rate_limit_events_id_seq','SELECT')"),
    ("GRANT SELECT ON public.alembic_version TO phase2a_acl_probe",
     "has_table_privilege('phase2a_acl_probe','public.alembic_version','SELECT')"),
    ("GRANT SELECT ON public.groups TO phase2a_acl_probe WITH GRANT OPTION",
     "has_table_privilege('phase2a_acl_probe','public.groups','SELECT WITH GRANT OPTION')"),
    ("GRANT SELECT (title) ON public.groups TO warilink_app",
     "has_column_privilege('warilink_app','public.groups','title','SELECT')"),
    ("GRANT SELECT (title) ON public.groups TO warilink_backup",
     "has_column_privilege('warilink_backup','public.groups','title','SELECT')"),
])
def test_direct_acl_rejects_unexpected_grants(admin, grant, probe):
    check_product_grants(admin)
    admin.execute(text("CREATE ROLE phase2a_acl_probe NOLOGIN"))
    db = os.environ["PHASE2A_TEST_DB"]
    admin.execute(text(grant.format(db='"' + db + '"')))
    assert admin.execute(text("SELECT " + probe)).scalar_one()
    if "(title)" in grant:
        grantee = grant.rsplit(" ", 1)[-1]
        assert admin.execute(text("""
            SELECT EXISTS (SELECT 1 FROM pg_attribute col CROSS JOIN LATERAL aclexplode(col.attacl) a
              JOIN pg_roles r ON r.oid=a.grantee WHERE col.attrelid='public.groups'::regclass
              AND col.attname='title' AND r.rolname=:role AND a.privilege_type='SELECT')
        """), {"role": grantee}).scalar_one()
    with pytest.raises(ManagedDBError):
        check_product_grants(admin)


def test_unprivileged_third_party_role_is_accepted(admin):
    check_product_grants(admin)
    admin.execute(text("CREATE ROLE phase2a_acl_probe NOLOGIN"))
    check_product_grants(admin)


def test_third_party_acl_rejected_by_app_and_migration_and_rolled_back(urls):
    from app.ops.cloudrun_migrate import migrate

    app = managed_engine(urls[0])
    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    try:
        with app.connect() as conn:
            check_app_database(conn)
        with admin.begin() as conn:
            assert conn.execute(text("SELECT current_database()=:db AND current_user='postgres'"),
                                {"db": os.environ["PHASE2A_TEST_DB"]}).scalar_one()
            conn.execute(text("CREATE ROLE phase2a_acl_probe NOLOGIN"))
            conn.execute(text("GRANT SELECT ON public.groups TO phase2a_acl_probe"))
        with admin.connect() as conn:
            assert conn.execute(text("SELECT has_table_privilege('phase2a_acl_probe','public.groups','SELECT')"))\
                .scalar_one()
        with app.connect() as conn, pytest.raises(ManagedDBError):
            check_app_database(conn)
        with admin.begin() as conn:
            conn.execute(text("GRANT SELECT ON public.alembic_version TO warilink_app WITH GRANT OPTION"))
        with pytest.raises(ManagedDBError):
            migrate(os.environ["PHASE2A_TEST_MIGRATOR_URL"])
        with admin.connect() as conn:
            assert conn.execute(text("SELECT has_table_privilege('phase2a_acl_probe','public.groups','SELECT')"))\
                .scalar_one()
            assert conn.execute(text("SELECT has_table_privilege('warilink_app','public.alembic_version', "
                                     "'SELECT WITH GRANT OPTION')")).scalar_one()
    finally:
        with admin.begin() as conn:
            conn.execute(text("REVOKE GRANT OPTION FOR SELECT ON public.alembic_version FROM warilink_app"))
            conn.execute(text("REVOKE SELECT ON public.groups FROM phase2a_acl_probe"))
            conn.execute(text("DROP ROLE phase2a_acl_probe"))
        app.dispose()
        admin.dispose()


def test_managed_app_startup_pool_and_restart(urls, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from app.core import db
    from app.core.config import get_settings
    from app.main import create_app

    monkeypatch.setenv('WARILINK_DATABASE_PROFILE', 'managed')
    monkeypatch.setenv('WARILINK_DATABASE_URL', urls[0])
    monkeypatch.setenv('WARILINK_ENVIRONMENT', 'test')
    monkeypatch.setenv('WARILINK_RATE_LIMITS_ENABLED', 'true')
    get_settings.cache_clear()
    db.dispose_engine()
    states = []

    def checked(conn):
        states.append((conn.execute(text('SHOW transaction_read_only')).scalar_one(),
                       conn.execute(text('SHOW lock_timeout')).scalar_one(),
                       conn.execute(text('SHOW statement_timeout')).scalar_one()))
        check_app_database(conn)

    monkeypatch.setattr('app.main.check_app_database', checked)
    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    try:
        app = create_app()
        with TestClient(app, headers={'X-WariLink-CSRF': '1'}) as client:
            engine = db.get_engine()
            assert client.get('/api/v1/health').json() == {'status': 'ok', 'environment': 'test'}
            assert engine.pool.size() == 4 and engine.pool._max_overflow == 0
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(lambda _: client.post('/api/v1/identity/guest'), range(2)))
            assert all(r.status_code == 201 for r in responses)
            with engine.connect() as conn:
                assert conn.execute(text('SHOW transaction_read_only')).scalar_one() == 'off'
                assert conn.execute(text('SHOW lock_timeout')).scalar_one() == '0'
                assert conn.execute(text('SHOW statement_timeout')).scalar_one() == '0'
            assert engine.pool.checkedout() == 0
        assert db._engine is None and db._SessionLocal is None
        assert not app.state.database_ready
        with admin.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM pg_stat_activity WHERE usename='warilink_app' "
                                     "AND datname=current_database() AND pid<>pg_backend_pid()")).scalar_one() == 0
        with TestClient(app) as client:
            assert client.get('/api/v1/health').status_code == 200
            assert db.get_engine() is not engine
        assert states == [('on', '5s', '10s'), ('on', '5s', '10s')]
        assert db._engine is None and db._SessionLocal is None
    finally:
        db.dispose_engine()
        get_settings.cache_clear()
        admin.dispose()


def test_managed_app_rejects_schema_drift(urls, monkeypatch):
    from fastapi.testclient import TestClient

    from app.core import db
    from app.core.config import get_settings
    from app.main import create_app

    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    monkeypatch.setenv('WARILINK_DATABASE_PROFILE', 'managed')
    monkeypatch.setenv('WARILINK_DATABASE_URL', urls[0])
    monkeypatch.setenv('WARILINK_ENVIRONMENT', 'test')
    get_settings.cache_clear()
    db.dispose_engine()
    try:
        with admin.begin() as conn:
            result = conn.execute(text('SELECT current_database()=:db'), {'db': os.environ['PHASE2A_TEST_DB']})
            assert result.scalar_one()
            conn.execute(text('ALTER TABLE public.groups ADD COLUMN phase2b_unexpected integer'))
        app = create_app()
        with pytest.raises(RuntimeError, match='managed database startup check failed') as error:
            with TestClient(app):
                pytest.fail('startup accepted schema drift')
        assert error.value.__context__ is None and db._engine is None and not app.state.database_ready
        assert TestClient(app).get('/api/v1/health').status_code == 503
    finally:
        with admin.begin() as conn:
            conn.execute(text('ALTER TABLE public.groups DROP COLUMN IF EXISTS phase2b_unexpected'))
        db.dispose_engine()
        get_settings.cache_clear()
        admin.dispose()


@pytest.mark.parametrize('failure', ['password', 'hostname', 'unreachable'])
def test_managed_app_rejects_connection_failures(urls, monkeypatch, failure):
    from fastapi.testclient import TestClient

    from app.core import db
    from app.core.config import get_settings
    from app.main import create_app

    url = make_url(urls[0])
    if failure == 'password':
        url = url.set(password='incorrect-synthetic-password')
    elif failure == 'hostname':
        url = url.set(host='127.0.0.1')
    else:
        import socket

        with socket.socket() as sock:
            assert sock.connect_ex(('127.0.0.1', 1)) != 0
        url = url.set(port=1)
    monkeypatch.setenv('WARILINK_DATABASE_PROFILE', 'managed')
    monkeypatch.setenv('WARILINK_DATABASE_URL', url.render_as_string(hide_password=False))
    monkeypatch.setenv('WARILINK_ENVIRONMENT', 'test')
    get_settings.cache_clear()
    db.dispose_engine()
    try:
        app = create_app()
        with pytest.raises(RuntimeError, match='managed database startup check failed') as error:
            with TestClient(app):
                pytest.fail('startup accepted invalid connection')
        assert error.value.__context__ is None and db._engine is None and not app.state.database_ready
        assert TestClient(app).get('/api/v1/health').json()['code'] == 'DATABASE_NOT_READY'
    finally:
        db.dispose_engine()
        get_settings.cache_clear()


@pytest.mark.parametrize('failure', ['revision', 'third_party_acl', 'role'])
def test_managed_app_rejects_database_drift(urls, monkeypatch, failure):
    from fastapi.testclient import TestClient

    from app.core import db
    from app.core.config import get_settings
    from app.main import create_app

    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    monkeypatch.setenv('WARILINK_DATABASE_PROFILE', 'managed')
    monkeypatch.setenv('WARILINK_DATABASE_URL', urls[0])
    monkeypatch.setenv('WARILINK_ENVIRONMENT', 'test')
    get_settings.cache_clear()
    db.dispose_engine()
    try:
        with admin.begin() as conn:
            result = conn.execute(text('SELECT current_database()=:db'), {'db': os.environ['PHASE2A_TEST_DB']})
            assert result.scalar_one()
            if failure == 'revision':
                conn.execute(text("UPDATE public.alembic_version SET version_num='phase2b_bad'"))
                assert conn.execute(text("SELECT version_num='phase2b_bad' FROM public.alembic_version")).scalar_one()
            elif failure == 'third_party_acl':
                conn.execute(text('CREATE ROLE phase2b_probe NOLOGIN'))
                conn.execute(text('GRANT SELECT ON public.groups TO phase2b_probe'))
                assert conn.execute(text("SELECT has_table_privilege('phase2b_probe','public.groups','SELECT')"))\
                    .scalar_one()
            else:
                conn.execute(text('ALTER ROLE warilink_app CREATEROLE'))
                assert conn.execute(text("SELECT rolcreaterole FROM pg_roles WHERE rolname='warilink_app'"))\
                    .scalar_one()
        app = create_app()
        with pytest.raises(RuntimeError, match='managed database startup check failed') as error:
            with TestClient(app):
                pytest.fail('startup accepted database drift')
        assert error.value.__context__ is None and db._engine is None and not app.state.database_ready
        assert TestClient(app).get('/api/v1/health').status_code == 503
    finally:
        with admin.begin() as conn:
            if failure == 'revision':
                conn.execute(text("UPDATE public.alembic_version SET version_num='4e1b7a9c2d55'"))
            elif failure == 'third_party_acl':
                conn.execute(text('REVOKE SELECT ON public.groups FROM phase2b_probe'))
                conn.execute(text('DROP ROLE phase2b_probe'))
            else:
                conn.execute(text('ALTER ROLE warilink_app NOCREATEROLE'))
        db.dispose_engine()
        get_settings.cache_clear()
        admin.dispose()


def test_managed_app_rejects_lock_timeout(urls, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from app.core import db
    from app.core.config import get_settings
    from app.main import create_app

    admin = create_engine(urls[1], poolclass=NullPool, hide_parameters=True)
    monkeypatch.setenv('WARILINK_DATABASE_PROFILE', 'managed')
    monkeypatch.setenv('WARILINK_DATABASE_URL', urls[0])
    monkeypatch.setenv('WARILINK_ENVIRONMENT', 'test')
    get_settings.cache_clear()
    db.dispose_engine()
    try:
        with admin.begin() as conn:
            result = conn.execute(text('SELECT current_database()=:db'), {'db': os.environ['PHASE2A_TEST_DB']})
            assert result.scalar_one()
            conn.execute(text('LOCK TABLE public.alembic_version IN ACCESS EXCLUSIVE MODE'))
            app = create_app()
            started = time.monotonic()
            with pytest.raises(RuntimeError, match='managed database startup check failed'):
                with TestClient(app):
                    pytest.fail('startup accepted locked DB')
            assert 4 <= time.monotonic() - started < 30
            assert not app.state.database_ready and db._engine is None
    finally:
        db.dispose_engine()
        get_settings.cache_clear()
        admin.dispose()


def test_managed_uvicorn_subprocess_start_and_failure(urls):
    import json
    import signal
    import socket
    import sys
    import time
    import urllib.error
    import urllib.request

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(('WARILINK_', 'PG'))}
    env.update({'WARILINK_ENVIRONMENT': 'test', 'WARILINK_DATABASE_PROFILE': 'managed',
                'WARILINK_DATABASE_URL': urls[0]})
    cmd = [sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(port),
           '--workers', '1', '--lifespan', 'on', '--timeout-keep-alive', '65', '--no-proxy-headers', '--no-access-log']
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 120
        ready = False
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/v1/health', timeout=1) as response:
                    assert json.load(response) == {'status': 'ok', 'environment': 'test'}
                ready = True
                break
            except (OSError, urllib.error.URLError):
                time.sleep(0.2)
        assert ready
        req = urllib.request.Request(f'http://127.0.0.1:{port}/api/v1/identity/guest', data=b'',
                                     headers={'X-WariLink-CSRF': '1'}, method='POST')
        with urllib.request.urlopen(req, timeout=10) as response:
            assert response.status == 201
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=20)
        # Uvicorn re-raises SIGTERM after its graceful shutdown handlers finish.
        assert proc.returncode == -signal.SIGTERM and 'Application shutdown complete.' in output
        assert urls[0] not in output
        assert make_url(urls[0]).password not in output
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)
    env['WARILINK_DATABASE_URL'] = make_url(urls[0]).set(password='invalid-phase2b-password')\
        .render_as_string(hide_password=False)
    failed = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert failed.returncode != 0 and 'managed database startup check failed' in failed.stdout + failed.stderr
    assert 'invalid-phase2b-password' not in failed.stdout + failed.stderr
    assert env['WARILINK_DATABASE_URL'] not in failed.stdout + failed.stderr


def test_readiness_sql_budget(urls, record_property):
    import time

    from sqlalchemy import event

    engine = managed_engine(urls[0])
    count = 0

    def count_query(*args):
        nonlocal count
        count += 1

    try:
        with engine.connect() as conn:
            event.listen(conn, "before_cursor_execute", count_query)
            start = time.perf_counter()
            check_app_database(conn)
            elapsed = time.perf_counter() - start
            record_property("readiness_sql_count", count)
            record_property("readiness_elapsed_seconds", elapsed)
            assert count <= 50
    finally:
        engine.dispose()
