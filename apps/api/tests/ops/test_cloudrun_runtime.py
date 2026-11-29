import json
from pathlib import Path
from urllib.parse import quote

import certifi
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from app.core import db
from app.core.config import Settings
from app.core.managed_db import managed_engine
from app.main import create_app


class FakeConnection:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def begin(self):
        return self

    def execute(self, statement):
        self.statements.append(str(statement))


class FakeEngine:
    def __init__(self, url):
        self.url = make_url(url)
        self.connection = FakeConnection()
        self.disposed = False

    def connect(self):
        return self.connection

    def dispose(self):
        self.disposed = True


def test_standard_profile_never_initializes_db(monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(_env_file=None, environment="development"))
    monkeypatch.setattr("app.main.get_engine", lambda: pytest.fail("unexpected database"))
    with TestClient(create_app()) as client:
        assert client.get('/api/v1/health').json() == {'status': 'ok', 'environment': 'development'}


def test_managed_gate_lifecycle_and_same_engine(monkeypatch):
    settings = Settings(_env_file=None, database_profile="managed", environment="development")
    engine = FakeEngine(settings.database_url)
    seen = []
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.get_engine", lambda: engine)
    monkeypatch.setattr("app.main.check_app_database", lambda conn: seen.append(conn))
    monkeypatch.setattr("app.main.dispose_engine", engine.dispose)
    app = create_app()
    assert TestClient(app).get('/api/v1/health').json()['code'] == 'DATABASE_NOT_READY'
    with TestClient(app) as client:
        assert client.get('/api/v1/health').json() == {'status': 'ok', 'environment': 'development'}
        assert seen == [engine.connection]
        assert engine.connection.statements == ["SET TRANSACTION READ ONLY", "SET LOCAL lock_timeout = '5s'",
                                                "SET LOCAL statement_timeout = '10s'",
                                                "SET LOCAL transaction_timeout = '90s'"]
    assert engine.disposed and not app.state.database_ready
    assert TestClient(app).get('/api/v1/health').status_code == 503


def test_failed_startup_is_sanitized_and_disposes(monkeypatch):
    settings = Settings(_env_file=None, database_profile="managed")
    engine = FakeEngine(settings.database_url)
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.get_engine", lambda: engine)

    def fail(_conn):
        raise ValueError("synthetic confidential value")

    monkeypatch.setattr("app.main.check_app_database", fail)
    monkeypatch.setattr("app.main.dispose_engine", engine.dispose)
    app = create_app()
    with pytest.raises(RuntimeError, match="managed database startup check failed") as exc:
        with TestClient(app):
            pytest.fail("startup should fail")
    assert exc.value.__context__ is None and engine.disposed
    assert not app.state.database_ready and 'synthetic confidential value' not in str(exc.value)


def test_engine_disposal_is_idempotent_and_reinitializes(monkeypatch):
    made = []

    def create(*args, **kwargs):
        engine = FakeEngine('postgresql+psycopg://user:pass@localhost/db')
        made.append(engine)
        return engine

    monkeypatch.setattr(db, '_engine', None)
    monkeypatch.setattr(db, '_SessionLocal', None)
    monkeypatch.setattr(db, 'get_settings', lambda: Settings(_env_file=None))
    monkeypatch.setattr(db, 'create_engine', create)
    first = db.get_engine()
    factory = db._SessionLocal
    db.dispose_engine()
    db.dispose_engine()
    assert first.disposed and db._engine is None and db._SessionLocal is None
    assert db.get_engine() is not first and db._SessionLocal is not factory
    db.dispose_engine()


def test_connection_budget_matches_pool(monkeypatch):
    from app.core import managed_db

    for key in list(__import__('os').environ):
        if key.upper().startswith('PG'):
            monkeypatch.delenv(key)
    budget = json.loads((Path(__file__).resolve().parents[4] / 'infra/cloudrun/connection-budget.json').read_text())
    assert budget == {
        'schema_version': 1, 'workers_per_instance': 1, 'container_concurrency': 2, 'min_instances': 0,
        'max_instances_per_revision': 2, 'overlapping_revisions': 2, 'pool_size': 4, 'max_overflow': 0,
        'pool_timeout_seconds': 5, 'pool_recycle_seconds': 300, 'connect_timeout_seconds': 5,
        'normal_api_connections': 8, 'revision_overlap_connections': 8, 'migration_connections': 1,
        'other_jobs_reserved_connections': 4, 'safety_headroom_connections': 11, 'required_available_connections': 32,
    }
    normal = budget['workers_per_instance'] * budget['max_instances_per_revision'] * (
        budget['pool_size'] + budget['max_overflow'])
    assert normal == budget['normal_api_connections'] == 8
    assert normal * (budget['overlapping_revisions'] - 1) == budget['revision_overlap_connections'] == 8
    assert sum(budget[k] for k in ('normal_api_connections', 'revision_overlap_connections', 'migration_connections',
                                    'other_jobs_reserved_connections', 'safety_headroom_connections')) == 32
    assert budget['required_available_connections'] == 32 and budget['container_concurrency'] == 2
    ca = quote(certifi.where(), safe='')
    url = f'postgresql+psycopg://warilink_app:sample@db.example:5432/db?sslmode=verify-full&sslrootcert={ca}'
    options = []
    original = managed_db.create_engine

    def capture(*args, **kwargs):
        options.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(managed_db, 'create_engine', capture)
    engine = managed_engine(url)
    try:
        assert engine.pool.size() == budget['pool_size']
        assert engine.pool._max_overflow == budget['max_overflow']
        assert engine.pool._timeout == budget['pool_timeout_seconds']
        assert engine.pool._recycle == budget['pool_recycle_seconds']
        assert engine.pool._pre_ping
        assert options[0]['connect_args']['connect_timeout'] == budget['connect_timeout_seconds']
    finally:
        engine.dispose()


def test_not_ready_precedes_iap_and_sets_security_headers(monkeypatch):
    settings = Settings(_env_file=None, database_profile='managed', rate_limit_source='iap')
    monkeypatch.setattr('app.main.get_settings', lambda: settings)
    monkeypatch.setattr('app.main.iap.verify_assertion', lambda *args: pytest.fail('IAP should not run'))
    response = TestClient(create_app()).get('/api/v1/identity/me', headers={'x-goog-iap-jwt-assertion': 'synthetic'})
    assert response.status_code == 503 and response.json()['code'] == 'DATABASE_NOT_READY'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'


def test_startup_rejects_engine_settings_mismatch(monkeypatch):
    settings = Settings(_env_file=None, database_profile='managed')
    engine = FakeEngine('postgresql+psycopg://other:pass@localhost/db')
    monkeypatch.setattr('app.main.get_settings', lambda: settings)
    monkeypatch.setattr('app.main.get_engine', lambda: engine)
    monkeypatch.setattr('app.main.dispose_engine', engine.dispose)
    app = create_app()
    with pytest.raises(RuntimeError, match='managed database startup check failed'):
        with TestClient(app):
            pytest.fail('mismatched connection was accepted')
    assert engine.disposed and not app.state.database_ready


@pytest.mark.parametrize("marker", ["K_SERVICE", "K_REVISION", "K_CONFIGURATION"])
def test_cloudrun_service_markers_fail_closed(monkeypatch, marker):
    monkeypatch.setenv(marker, "")
    with pytest.raises(RuntimeError, match="Cloud Run service startup is disabled"):
        create_app()


@pytest.mark.parametrize("target", ["cloudrun", "unknown", ""])
def test_deployment_target_fail_closed(monkeypatch, target):
    monkeypatch.setenv("WARILINK_DEPLOYMENT_TARGET", target)
    with pytest.raises(RuntimeError):
        create_app()


@pytest.mark.parametrize("marker", ["CLOUD_RUN_JOB", "CLOUD_RUN_EXECUTION", "CLOUD_RUN_TASK_INDEX"])
def test_cloudrun_job_markers_do_not_imply_service(monkeypatch, marker):
    monkeypatch.setenv(marker, "fixture")
    assert create_app() is not None


def test_unknown_deployment_target_is_sanitized(monkeypatch):
    monkeypatch.setenv("WARILINK_DEPLOYMENT_TARGET", "sensitive-fixture-value")
    with pytest.raises(RuntimeError, match="invalid deployment target") as error:
        create_app()
    assert "sensitive-fixture-value" not in str(error.value)
    assert error.value.__cause__ is None
