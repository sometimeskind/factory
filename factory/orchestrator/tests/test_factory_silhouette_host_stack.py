"""homelab#4318: silhouette's metrics and logs stack, read from deploy/silhouette/host-stack/.
Images are pinned and Dependabot reads them, each store has a retention and a disk bound, every
container a memory limit, the data is on local-path claims, and nothing is exposed or secret."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
STACK = ROOT / "deploy" / "silhouette" / "host-stack"
PINNED = re.compile(r"^[a-z0-9.-]+\.[a-z]+/[a-z0-9._/-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")
LOGS_PLUGIN = "victoriametrics-logs-datasource"


def read(path):
    return yaml.safe_load(path.read_text())


def objects():
    """Every object the kustomization names."""
    names = read(STACK / "kustomization.yaml")["resources"]
    return [doc for name in names for doc in yaml.safe_load_all((STACK / name).read_text())]


def of_kind(kind):
    return {o["metadata"]["name"]: o for o in objects() if o["kind"] == kind}


def pod(name):
    return of_kind("StatefulSet")[name]["spec"]["template"]["spec"]


def container(name):
    (only,) = pod(name)["containers"]
    return only


def flags(name):
    return dict(arg.removeprefix("-").split("=", 1) for arg in container(name)["args"])


def gib(size):
    return int(re.fullmatch(r"(\d+)Gi?B?", size).group(1))


WORKLOADS = ("grafana", "victoria-logs", "victoria-metrics")


def test_silhouette_syncs_the_three_workloads():
    assert "host-stack" in read(STACK.parent / "kustomization.yaml")["resources"]
    assert sorted(of_kind("StatefulSet")) == sorted(WORKLOADS)
    # No workload of another kind that the tests below would miss.
    kinds = {o["kind"] for o in objects()}
    assert kinds == {"Namespace", "NetworkPolicy", "Service", "StatefulSet"}


def test_dependabot_reads_the_images():
    updates = read(ROOT / ".github" / "dependabot.yml")["updates"]
    (docker,) = [u for u in updates if u["package-ecosystem"] == "docker"]
    assert "/deploy/silhouette/host-stack" in docker["directories"]


@pytest.mark.parametrize("name", WORKLOADS)
def test_a_workload_is_pinned_bounded_and_keeps_its_data_on_local_path(name):
    assert "initContainers" not in pod(name)
    assert PINNED.match(container(name)["image"])
    assert re.fullmatch(r"\d+[MG]i", container(name)["resources"]["limits"]["memory"])

    (claim,) = of_kind("StatefulSet")[name]["spec"]["volumeClaimTemplates"]
    assert claim["spec"]["storageClassName"] == "local-path"
    path = "/var/lib/grafana" if name == "grafana" else flags(name)["storageDataPath"]
    mounts = {m["mountPath"]: m["name"] for m in container(name)["volumeMounts"]}
    assert mounts[path] == claim["metadata"]["name"]
    assert all("configMap" in volume for volume in pod(name).get("volumes", []))


def test_each_store_has_a_retention_in_days_and_a_disk_bound():
    metrics, logs = flags("victoria-metrics"), flags("victoria-logs")
    for store in (metrics, logs):
        assert re.fullmatch(r"[1-9]\d*d", store["retentionPeriod"])
    # Single-node VictoriaMetrics has no cap, only a floor of free space.
    assert gib(metrics["storage.minFreeDiskSpaceBytes"]) >= 5
    (claim,) = of_kind("StatefulSet")["victoria-logs"]["spec"]["volumeClaimTemplates"]
    size = claim["spec"]["resources"]["requests"]["storage"]
    assert 0 < gib(logs["retention.maxDiskSpaceUsageBytes"]) < gib(size)


def test_grafana_provisions_both_stores():
    (generated,) = read(STACK / "kustomization.yaml")["configMapGenerator"]
    assert generated["files"] == ["datasources.yaml=grafana-datasources.yaml"]
    (volume,) = pod("grafana")["volumes"]
    assert volume["configMap"]["name"] == generated["name"]
    mounts = {m["name"]: m["mountPath"] for m in container("grafana")["volumeMounts"]}
    assert mounts[volume["name"]] == "/etc/grafana/provisioning/datasources"

    urls = {d["type"]: d["url"] for d in read(STACK / "grafana-datasources.yaml")["datasources"]}
    ports = {name: s["spec"]["ports"][0]["port"] for name, s in of_kind("Service").items()}
    assert urls == {
        "prometheus": f"http://victoria-metrics:{ports['victoria-metrics']}",
        LOGS_PLUGIN: f"http://victoria-logs:{ports['victoria-logs']}",
    }
    env = {e["name"]: e["value"] for e in container("grafana")["env"]}
    assert re.fullmatch(LOGS_PLUGIN + r"@\d+\.\d+\.\d+", env["GF_PLUGINS_PREINSTALL_SYNC"])


def test_nothing_is_exposed():
    for service in of_kind("Service").values():
        assert service["spec"].get("type", "ClusterIP") == "ClusterIP"
        assert "externalIPs" not in service["spec"]
    for name in WORKLOADS:
        assert not pod(name).get("hostNetwork")
        assert all("hostPort" not in port for port in container(name)["ports"])
    (policy,) = of_kind("NetworkPolicy").values()
    assert policy["spec"] == {
        "podSelector": {},
        "policyTypes": ["Ingress"],
        "ingress": [{"from": [{"podSelector": {}}]}],
    }


def test_no_secret_is_committed():
    for path in STACK.iterdir():
        settings = "\n".join(line.split("#")[0] for line in path.read_text().splitlines())
        assert not re.search(r"password|\btoken:|secure_?json|kind: Secret", settings, re.IGNORECASE)
