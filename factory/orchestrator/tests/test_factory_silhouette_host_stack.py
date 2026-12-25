"""homelab#4318, homelab#4162: silhouette's metrics and logs stack, read from
deploy/silhouette/host-stack/. Images are pinned and Dependabot reads them, each store has a
retention and a disk bound, every container a memory limit, the data is on local-path claims,
what is scraped exists and may be read, and nothing is exposed or secret."""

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
    workloads = of_kind("StatefulSet") | of_kind("Deployment")
    return workloads[name]["spec"]["template"]["spec"]


def container(name):
    (only,) = pod(name)["containers"]
    return only


def flags(name):
    return dict(arg.removeprefix("-").split("=", 1) for arg in container(name)["args"])


def gib(size):
    return int(re.fullmatch(r"(\d+)Gi?B?", size).group(1))


STATEFUL = ("grafana", "victoria-logs", "victoria-metrics")
STATELESS = ("kube-state-metrics", "node-exporter")
WORKLOADS = STATEFUL + STATELESS


def granted(account):
    """(group, resource) -> verbs, of the ClusterRole bound to a ServiceAccount here."""
    (role,) = [
        b["roleRef"]["name"]
        for b in of_kind("ClusterRoleBinding").values()
        if [(s["name"], s["namespace"]) for s in b["subjects"]] == [(account, "host-stack")]
    ]
    return {
        (group, resource): set(rule["verbs"])
        for rule in of_kind("ClusterRole")[role]["rules"]
        for group in rule["apiGroups"]
        for resource in rule["resources"]
    }


def test_silhouette_syncs_the_workloads():
    assert "host-stack" in read(STACK.parent / "kustomization.yaml")["resources"]
    assert sorted(of_kind("StatefulSet")) == sorted(STATEFUL)
    assert sorted(of_kind("Deployment")) == sorted(STATELESS)
    # No workload of another kind that the tests below would miss.
    kinds = {o["kind"] for o in objects()}
    assert kinds == {
        "ClusterRole",
        "ClusterRoleBinding",
        "Deployment",
        "Namespace",
        "NetworkPolicy",
        "Service",
        "ServiceAccount",
        "StatefulSet",
    }


def test_dependabot_reads_the_images():
    updates = read(ROOT / ".github" / "dependabot.yml")["updates"]
    (docker,) = [u for u in updates if u["package-ecosystem"] == "docker"]
    assert "/deploy/silhouette/host-stack" in docker["directories"]


@pytest.mark.parametrize("name", WORKLOADS)
def test_a_workload_is_pinned_and_bounded(name):
    assert "initContainers" not in pod(name)
    assert PINNED.match(container(name)["image"])
    assert re.fullmatch(r"\d+[MG]i", container(name)["resources"]["limits"]["memory"])
    # No hostPath: the namespace is held to the restricted PodSecurity.
    assert all({"configMap", "emptyDir"} & set(v) for v in pod(name).get("volumes", []))


@pytest.mark.parametrize("name", STATEFUL)
def test_a_store_keeps_its_data_on_local_path(name):
    (claim,) = of_kind("StatefulSet")[name]["spec"]["volumeClaimTemplates"]
    assert claim["spec"]["storageClassName"] == "local-path"
    path = "/var/lib/grafana" if name == "grafana" else flags(name)["storageDataPath"]
    mounts = {m["mountPath"]: m["name"] for m in container(name)["volumeMounts"]}
    assert mounts[path] == claim["metadata"]["name"]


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
    (generated,) = [
        g
        for g in read(STACK / "kustomization.yaml")["configMapGenerator"]
        if g["files"] == ["datasources.yaml=grafana-datasources.yaml"]
    ]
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


def test_every_scraped_service_exists():
    config = read(STACK / "scrape.yaml")
    (generated,) = [
        g
        for g in read(STACK / "kustomization.yaml")["configMapGenerator"]
        if g["files"] == ["scrape.yaml"]
    ]
    (volume,) = pod("victoria-metrics")["volumes"]
    assert volume["configMap"]["name"] == generated["name"]
    mounts = {m["name"]: m["mountPath"] for m in container("victoria-metrics")["volumeMounts"]}
    path = f"{mounts[volume['name']]}/scrape.yaml"
    assert flags("victoria-metrics")["promscrape.config"] == path

    services = {f"{n}:{s['spec']['ports'][0]['port']}" for n, s in of_kind("Service").items()}
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    targets = {
        target
        for job in jobs.values()
        for static in job.get("static_configs", [])
        for target in static["targets"]
    }
    # VictoriaMetrics scrapes itself on its loopback; every other service here is a target.
    assert targets - {"127.0.0.1:8428"} == services - {"victoria-metrics:8428"}
    # Each container's CPU and memory, the CI jobs' included.
    assert jobs["cadvisor"]["metrics_path"] == "/metrics/cadvisor"


def test_the_scrapers_read_metrics_and_no_more():
    assert pod("victoria-metrics")["serviceAccountName"] == "victoria-metrics"
    assert granted("victoria-metrics") == {
        ("", "nodes"): {"get", "list", "watch"},
        ("", "nodes/metrics"): {"get"},
    }
    # kube-state-metrics logs errors for ever about a resource it is told to list and may not.
    assert pod("kube-state-metrics")["serviceAccountName"] == "kube-state-metrics"
    grants = granted("kube-state-metrics")
    (flag,) = container("kube-state-metrics")["args"]
    listed = flag.removeprefix("--resources=").split(",")
    assert sorted(resource for _, resource in grants) == sorted(listed)
    assert "secrets" not in listed
    assert all(verbs == {"list", "watch"} for verbs in grants.values())
    for name in ("grafana", "node-exporter", "victoria-logs"):
        assert pod(name)["automountServiceAccountToken"] is False
