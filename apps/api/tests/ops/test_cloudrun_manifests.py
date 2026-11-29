"""Static checks for the intentionally non-deployable Cloud Run examples."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[4]
CLOUDRUN = ROOT / "infra/cloudrun"


def test_service_matches_budget_and_startup_contract():
    service = yaml.safe_load((CLOUDRUN / "service.yaml.example").read_text())
    budget = json.loads((CLOUDRUN / "connection-budget.json").read_text())
    revision = service["spec"]["template"]
    spec = revision["spec"]
    assert spec["containerConcurrency"] == budget["container_concurrency"]
    assert int(revision["metadata"]["annotations"]["autoscaling.knative.dev/minScale"]) == budget["min_instances"]
    assert int(revision["metadata"]["annotations"]["autoscaling.knative.dev/maxScale"]) == budget[
        "max_instances_per_revision"
    ]
    dependencies = json.loads(revision["metadata"]["annotations"]["run.googleapis.com/container-dependencies"])
    assert dependencies == {"web": ["api"], "caddy": ["web"]}
    containers = {item["name"]: item for item in spec["containers"]}
    assert set(containers) == {"api", "web", "caddy"}
    assert containers["caddy"]["ports"] == [{"containerPort": 8080}]
    assert all("ports" not in containers[name] for name in ("api", "web"))
    api = containers["api"]
    assert api["command"] == ["uvicorn"]
    assert api["args"] == ["app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1",
                           "--lifespan", "on", "--timeout-keep-alive", "65", "--no-proxy-headers", "--no-access-log"]
    env = {v["name"]: v for v in api["env"]}
    assert env["WARILINK_DEPLOYMENT_TARGET"]["value"] == "cloudrun"
    assert env["WARILINK_DATABASE_PROFILE"]["value"] == "managed"
    assert env["WARILINK_RATE_LIMIT_SOURCE"]["value"] == "iap"
    assert api["startupProbe"] == {"httpGet": {"path": "/api/v1/health", "port": 8000},
                                   "initialDelaySeconds": 0, "periodSeconds": 10,
                                   "timeoutSeconds": 5, "failureThreshold": 12}
    assert containers["web"]["startupProbe"]["tcpSocket"]["port"] == 3000


def test_job_is_separate_and_finite():
    job = yaml.safe_load((CLOUDRUN / "migration-job.yaml.example").read_text())
    spec = job["spec"]["template"]["spec"]
    assert (spec["taskCount"], spec["parallelism"]) == (1, 1)
    task = spec["template"]["spec"]
    assert (task["maxRetries"], task["timeoutSeconds"]) == (0, 300)
    assert task["serviceAccountName"] == "PLACEHOLDER_MIGRATION_SERVICE_ACCOUNT"
    container = task["containers"][0]
    assert container["command"] == ["python", "-m", "app.ops.cloudrun_migrate"]
    assert [env["name"] for env in container["env"]] == ["WARILINK_MIGRATOR_DATABASE_URL"]
