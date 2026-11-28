import os
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import certifi
import pytest

from app.core import db
from app.core.config import Settings, UnsafeProductionConfig, ensure_safe
from app.core.managed_db import ManagedDBError, managed_engine, validate_managed_url


@pytest.fixture
def ca(monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("PG"):
            monkeypatch.delenv(key)
    path = certifi.where()
    assert path
    return quote(path, safe="")


def test_profile_standard_and_unknown():
    assert ensure_safe(Settings(_env_file=None)).database_profile == "standard"
    with pytest.raises(UnsafeProductionConfig):
        ensure_safe(Settings(_env_file=None, database_profile="other"))


def test_valid_and_invalid_urls(ca, monkeypatch):
    url = f"postgresql+psycopg://app:p%25word@db.example:5432/db?sslmode=verify-full&sslrootcert={ca}"
    assert validate_managed_url(url).password == "p%word"
    for bad in (
        url.replace("verify-full", "require"), url + "&host=elsewhere", url + "&sslmode=verify-full",
        url.replace("db.example", "db-pooler.example"), url.replace(":5432", ""),
        url.replace("postgresql+psycopg", "postgresql"), url.replace("p%25word", "p%xxword"),
        url.replace("p%25word", "p%00word"), url.replace("p%25word", "p%0aword"),
        url.replace("p%25word", "p%C2%85word"), url.replace("/db?", "/db%0a?"),
        url.replace("db.example", "db.example,other.example"),
        url.replace("db.example", "%2Fvar%2Frun%2Fpostgresql"),
        url + "&hostaddr=127.0.0.1", url + "&service=other", url + "&sslrootcert=anything",
        url.replace("sslmode=verify-full", "sslmode=verify-full%FF"),
    ):
        with pytest.raises(ManagedDBError, match="invalid managed database configuration"):
            validate_managed_url(bad)
    monkeypatch.setenv("PGHOST", "elsewhere")
    with pytest.raises(ManagedDBError):
        validate_managed_url(url)


def test_engine_rejects_wrong_role(ca):
    url = f"postgresql+psycopg://warilink_app:password@db.example:5432/db?sslmode=verify-full&sslrootcert={ca}"
    with pytest.raises(ManagedDBError):
        managed_engine(url, migration=True)
    with pytest.raises(ManagedDBError):
        managed_engine(url.replace("warilink_app", "warilink_migrator"))


def test_engine_initialization_is_single_and_atomic(monkeypatch):
    class FakeEngine:
        pass

    made = []

    def create(*args, **kwargs):
        made.append(FakeEngine())
        return made[-1]

    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(db, "create_engine", create)
    with ThreadPoolExecutor(max_workers=20) as executor:
        engines = list(executor.map(lambda _: db.get_engine(), range(100)))
    assert len(made) == 1 and all(e is made[0] for e in engines)
    assert db._SessionLocal is not None


def test_failed_engine_initialization_can_be_retried(monkeypatch):
    class FakeEngine:
        pass

    attempts = []

    def create(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("synthetic failure")
        return FakeEngine()

    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_SessionLocal", None)
    monkeypatch.setattr(db, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(db, "create_engine", create)
    with pytest.raises(RuntimeError):
        db.get_engine()
    assert db._engine is None and db._SessionLocal is None
    assert isinstance(db.get_engine(), FakeEngine)
    assert db._SessionLocal is not None


def test_alembic_shared_connection_and_offline_rejection(tmp_path):
    from pathlib import Path

    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command

    script = tmp_path / "migration"
    versions = script / "versions"
    versions.mkdir(parents=True)
    (script / "env.py").write_text((Path(__file__).resolve().parents[2] / "alembic" / "env.py").read_text())
    (versions / "revision.py").write_text(
        'from alembic import op\nimport sqlalchemy as sa\n'
        'revision = "abc123"\ndown_revision = None\n'
        'def upgrade():\n    op.create_table("sample", sa.Column("id", sa.Integer, primary_key=True))\n'
        'def downgrade():\n    op.drop_table("sample")\n'
    )
    config = Config()
    config.set_main_option("script_location", str(script))
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        tx = conn.begin()
        config.attributes["connection"] = conn
        with pytest.raises(ValueError, match="offline migration"):
            command.upgrade(config, "head", sql=True)
        command.upgrade(config, "head")
        assert conn.in_transaction() and not conn.closed
        assert inspect(conn).has_table("sample")
        tx.rollback()
        assert not conn.closed
    engine.dispose()


def test_role_sql_table_allowlist_matches_models():
    import re
    from pathlib import Path

    import app.models.tables  # noqa: F401

    sql = (Path(__file__).resolve().parents[4] / "infra/cloudrun/postgres-roles.sql").read_text()
    match = re.search(r"allowed text\[\] := ARRAY\[(.*?)\];", sql, re.S)
    assert match
    allowed = set(re.findall(r"'([a-z_]+)'", match.group(1)))
    assert allowed == set(db.Base.metadata.tables) | {"alembic_version"}


def test_role_sql_column_sequence_and_revision_contract_matches_models():
    import re
    from pathlib import Path

    import app.models.tables  # noqa: F401
    from app.core.managed_db import migration_heads

    sql = (Path(__file__).resolve().parents[4] / "infra/cloudrun/postgres-roles.sql").read_text()
    matches = re.findall(r"column_contract text\[\] := ARRAY\[(.*?)\];", sql, re.S)
    assert len(matches) == 2
    actual = re.findall(r"'([a-z0-9_]+\.[a-z0-9_]+)'", matches[0])
    expected = {f"{name}.{column.name}" for name, table in db.Base.metadata.tables.items() for column in table.columns}
    assert len(actual) == 243 and set(actual) == expected | {"alembic_version.version_num"}
    assert re.findall(r"'([a-z0-9_]+\.[a-z0-9_]+)'", matches[1]) == actual
    assert "ARRAY['deletion_tombstones_id_seq','rate_limit_events_id_seq']" in sql
    assert migration_heads() == ["4e1b7a9c2d55"]
    assert "ARRAY['4e1b7a9c2d55']" in sql
