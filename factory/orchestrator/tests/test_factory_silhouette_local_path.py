"""homelab#4906: silhouette's local-path-provisioner has 5 s to answer its readiness probe, not
Kubernetes' default of 1 s, and its probes are upstream's in all else.

It renders deploy/silhouette with `kubectl kustomize`, as ArgoCD does, and reads no cluster."""

import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "silhouette"
NAME = "local-path-provisioner"


def probes(manifests):
    """The provisioner's probes, by their field's name."""
    (deployment,) = [
        doc
        for doc in yaml.safe_load_all(manifests)
        if doc and doc["kind"] == "Deployment" and doc["metadata"]["name"] == NAME
    ]
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return {field: value for field, value in container.items() if field.endswith("Probe")}


@pytest.fixture(scope="module")
def rendered():
    done = subprocess.run(
        ["kubectl", "kustomize", str(DEPLOY)], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return probes(done.stdout)


def test_the_readiness_probe_waits_5_seconds(rendered):
    assert rendered["readinessProbe"].get("timeoutSeconds") == 5


def test_the_probes_are_upstreams_in_all_else(rendered):
    upstream = probes((DEPLOY / "local-path" / "local-path-storage.yaml").read_text())
    ours, theirs = (
        found | {"readinessProbe": {k: v for k, v in found["readinessProbe"].items() if k != "timeoutSeconds"}}
        for found in (rendered, upstream)
    )
    assert ours == theirs
