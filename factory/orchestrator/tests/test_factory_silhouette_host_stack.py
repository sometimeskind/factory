"""homelab#4318, homelab#4162: silhouette's metrics and logs stack, read from
deploy/silhouette/host-stack/. Images are pinned and Dependabot reads them, each store has a
retention and a disk bound, every container a memory limit, the data is on local-path claims,
what is scraped exists and may be read, and nothing is exposed or secret.

homelab#4840: its alert rules pass promtool, and each has a severity and a test of both its states.

homelab#4845: its Alertmanager's routes, asked of the real amtool, and the real Alertmanager started
without its two Secrets, which it reads when it sends.

homelab#4917: its vmalert, started from the pinned image beside those of VictoriaMetrics and the
Alertmanager: the heartbeat arrives, the alert state outlives a restart, and without VictoriaMetrics
the heartbeat stops."""

import datetime
import hashlib
import http.server
import json
import os
import platform
import queue
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
STACK = ROOT / "deploy" / "silhouette" / "host-stack"
PINNED = re.compile(r"^[a-z0-9.-]+\.[a-z]+/[a-z0-9._/-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")
LOGS_PLUGIN = "victoriametrics-logs-datasource"
# The promtool that homelab's Validate checks its rules with. Bumped by hand, both lines together.
PROMTOOL_VERSION = "3.17.0"
PROMTOOL_SHA256 = "9a73a05033c76ccec9dba2285eabdd897d347186908fa79417356f915fdb9427"
# The amtool and Alertmanager that read alertmanager-config.yaml here. Bumped by hand after
# Dependabot's bump of the image, both lines together.
ALERTMANAGER_VERSION = "0.35.1"
ALERTMANAGER_SHA256 = "626bb9ae4486e14044705a6d6a0394f2ad8e3bf40df918f18f15b3d3775aa069"
# The Secrets the operator seals for the Alertmanager, and their keys.
SEALED = {"pushover-credentials": {"user_key", "token"}, "alertmanager-heartbeat-url": {"url"}}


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
    return dict(arg.lstrip("-").split("=", 1) for arg in container(name)["args"])


def gib(size):
    return int(re.fullmatch(r"(\d+)Gi?B?", size).group(1))


STATEFUL = ("alertmanager", "grafana","victoria-logs", "victoria-metrics")
STATELESS = ("kube-state-metrics", "node-exporter", "vmalert")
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
    # No workload of another kind that the tests below would miss. The operator adds SealedSecrets.
    kinds = {o["kind"] for o in objects()}
    assert kinds - {"SealedSecret"} == {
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
    kinds = {"configMap", "emptyDir"} | ({"secret"} if name == "alertmanager" else set())
    assert all(kinds & set(v) for v in pod(name).get("volumes", []))


@pytest.mark.parametrize("name", STATEFUL)
def test_a_store_keeps_its_data_on_local_path(name):
    (claim,) = of_kind("StatefulSet")[name]["spec"]["volumeClaimTemplates"]
    assert claim["spec"]["storageClassName"] == "local-path"
    if name == "grafana":
        path = "/var/lib/grafana"
    else:
        path = flags(name)["storage.path" if name == "alertmanager" else "storageDataPath"]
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


def sealed_faults(doc):
    """What in a SealedSecret is not sealed, not one of the two, or lets it open elsewhere."""
    metadata, spec = doc["metadata"], doc["spec"]
    template, values = spec.get("template") or {}, spec.get("encryptedData") or {}
    found = []
    if metadata.get("namespace") != "host-stack" or set(values) != SEALED.get(metadata.get("name")):
        found.append("another name, namespace or key than the Alertmanager mounts")
    if any("sealedsecrets.bitnami.com" in a for a in metadata.get("annotations") or {}):
        found.append("opens under another name or namespace")
    # kubeseal's output has these fields; a template's `data` would be in plain text.
    if set(doc) - {"apiVersion", "kind", "metadata", "spec"} or set(spec) - {"encryptedData", "template"}:
        found.append("a field that kubeseal does not write")
    if set(template) - {"metadata", "type"}:
        found.append("a template with more than metadata")
    # It starts with the length of an RSA-encrypted key of 512 bytes, then the key and the value.
    if not all(re.fullmatch(r"Ag[A-Za-z0-9+/]{690,}=*", str(value)) for value in values.values()):
        found.append("a value that is not sealed")
    return found


def secret_faults(text):
    found = []
    for part in re.split(r"^---.*$", text, flags=re.MULTILINE):
        doc = yaml.safe_load(part)
        if isinstance(doc, dict) and doc.get("kind") == "SealedSecret":
            found += sealed_faults(doc)
            continue
        settings = "\n".join(line.split("#")[0] for line in part.splitlines())
        pattern = r"password|\btoken:|secure_?json|kind: Secret|secretGenerator"
        found += re.findall(pattern, settings, re.IGNORECASE)
    return found


def test_no_secret_is_committed():
    assert {path.name: secret_faults(path.read_text()) for path in STACK.iterdir()} == {
        path.name: [] for path in STACK.iterdir()
    }


def a_sealed_secret(name="pushover-credentials", **changes):
    metadata = {"name": name, "namespace": "host-stack"}
    values = {key: "AgB" + "x" * 700 + "==" for key in SEALED.get(name, {"token"})}
    doc = {
        "apiVersion": "bitnami.com/v1alpha1",
        "kind": "SealedSecret",
        "metadata": metadata | changes.get("metadata", {}),
        "spec": {"encryptedData": values, "template": {"metadata": metadata}} | changes.get("spec", {}),
    }
    return "---\n" + yaml.safe_dump(doc)


@pytest.mark.parametrize("name", SEALED)
def test_the_operators_sealed_files_are_admitted(name):
    assert secret_faults(a_sealed_secret(name)) == []


A_SECRET = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: pushover-credentials\nstringData:\n  user_key: x\n"


@pytest.mark.parametrize(
    "text",
    [
        A_SECRET,
        a_sealed_secret() + "---\n" + A_SECRET,
        a_sealed_secret("another"),
        a_sealed_secret(metadata={"namespace": "default"}),
        a_sealed_secret(metadata={"annotations": {"sealedsecrets.bitnami.com/cluster-wide": "true"}}),
        a_sealed_secret(spec={"encryptedData": {"user_key": "x" * 30, "token": "x" * 30}}),
        a_sealed_secret(spec={"template": {"data": {"token": "x"}}}),
        a_sealed_secret(spec={"data": "x"}),
        "secretGenerator:\n- name: pushover-credentials\n  literals: [user_key=x]\n",
    ],
    ids=["plain", "plain-beside-a-sealed-one", "another-name", "another-namespace", "cluster-wide", "not-sealed",
         "plain-in-the-template", "another-field", "generated"],
)
def test_a_secret_that_is_not_sealed_is_seen(text):
    assert secret_faults(text)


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
    for name in ("alertmanager", "grafana", "node-exporter", "victoria-logs", "vmalert"):
        assert pod(name)["automountServiceAccountToken"] is False


def no_release(project, why):
    """Elsewhere a machine without it may skip its tests; in CI nothing else does what they do."""
    if os.environ.get("CI"):
        pytest.fail(f"CI can't get {project}'s release, so nothing checks what its programs read: {why}")
    pytest.skip(f"no {project} release: {why}")


@pytest.fixture(scope="module")
def released(request, tmp_path_factory):
    """Gets programs out of a pinned release of a Prometheus project, kept in pytest's cache."""

    def get(project, version, sha256, *programs):
        kept = request.config.cache.mkdir(f"{project}-{version}")
        if all((kept / program).exists() for program in programs):
            return [kept / program for program in programs]
        if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
            no_release(project, "the pinned release is Linux x86_64's")
        name = f"{project}-{version}.linux-amd64"
        url = f"https://github.com/prometheus/{project}/releases/download/v{version}/{name}.tar.gz"
        archive = tmp_path_factory.mktemp(project) / "release.tar.gz"
        retry = ["--retry", "5", "--retry-delay", "20", "--retry-all-errors"] if os.environ.get("CI") else []
        try:
            subprocess.run(["curl", "-fsSL", "--connect-timeout", "10", *retry, "-o", str(archive), url], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            no_release(project, exc)
        got = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert got == sha256, f"{url} has the SHA-256 {got}"
        with tarfile.open(archive) as release:
            for program in programs:
                unpacked = kept / f"{program}.{os.getpid()}"
                unpacked.write_bytes(release.extractfile(f"{name}/{program}").read())
                unpacked.chmod(0o755)
                unpacked.rename(kept / program)
        return [kept / program for program in programs]

    return get


@pytest.fixture(scope="module")
def promtool(released):
    (program,) = released("prometheus", PROMTOOL_VERSION, PROMTOOL_SHA256, "promtool")
    return program


@pytest.fixture(scope="module")
def alertmanager_release(released):
    return released("alertmanager", ALERTMANAGER_VERSION, ALERTMANAGER_SHA256, "alertmanager", "amtool")


@pytest.fixture(scope="module")
def amtool(alertmanager_release):
    return alertmanager_release[1]


@pytest.mark.parametrize("args", [("check", "rules", "rules.yaml"), ("test", "rules", "rules.test.yaml")])
def test_the_rules_pass_promtool(promtool, args):
    done = subprocess.run([promtool, *args], cwd=STACK, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr


def alerts():
    return {rule["alert"]: rule for group in read(STACK / "rules.yaml")["groups"] for rule in group["rules"]}


def test_each_alert_has_a_severity_that_home_routes():
    severities = {name: rule["labels"]["severity"] for name, rule in alerts().items()}
    assert severities.pop("Watchdog") == "none"
    assert set(severities.values()) == {"critical", "warning"}
    for name, severity in severities.items():
        # A warning without it reaches nobody's phone.
        assert alerts()[name]["labels"].get("push") == ("true" if severity == "warning" else None)


def test_each_alert_is_tested_firing_and_quiet():
    """promtool passes a rule that no test names."""
    seen = {name: set() for name in alerts()}
    for test in read(STACK / "rules.test.yaml")["tests"]:
        for case in test["alert_rule_test"]:
            seen[case["alertname"]].add(bool(case["exp_alerts"]))
    assert seen.pop("Watchdog") == {True}
    assert all(states == {True, False} for states in seen.values()), seen


def test_the_rules_fit_what_is_scraped():
    """promtool's series are made up, so a wrong job or threshold passes it."""
    exprs = {name: rule["expr"] for name, rule in alerts().items()}
    jobs = {job["job_name"] for job in read(STACK / "scrape.yaml")["scrape_configs"]}
    assert set(re.findall(r'job="([^"]+)"', " ".join(exprs.values()))) <= jobs
    # Under its floor of free space VictoriaMetrics takes no samples, the free space's included.
    floor = gib(flags("victoria-metrics")["storage.minFreeDiskSpaceBytes"])
    low, critical = (
        int(re.search(r"< (\d+) \* 2\^30$", exprs[name]).group(1))
        for name in ("LocalPathSpaceLow", "LocalPathSpaceCritical")
    )
    assert low > critical > floor


# --- The Alertmanager (homelab#4845) -----------------------------------------------------------

ROUTING = STACK / "alertmanager-config.yaml"


def receivers():
    return {r["name"]: {k: v for k, v in r.items() if k != "name"} for r in read(ROUTING)["receivers"]}


def seconds(duration):
    units = {"h": 3600, "m": 60, "s": 1}
    parts = re.findall(r"(\d+)([hms])", duration)
    assert "".join(n + unit for n, unit in parts) == duration
    return sum(int(n) * units[unit] for n, unit in parts)


def run(*command):
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def test_the_alertmanager_reads_its_config_and_the_two_optional_secrets():
    (generated,) = [
        g
        for g in read(STACK / "kustomization.yaml")["configMapGenerator"]
        if g["files"] == ["alertmanager.yaml=alertmanager-config.yaml"]
    ]
    volumes = {v["name"]: v for v in pod("alertmanager")["volumes"]}
    mounts = {m["name"]: m["mountPath"] for m in container("alertmanager")["volumeMounts"]}
    (config,) = [name for name, v in volumes.items() if v.get("configMap", {}).get("name") == generated["name"]]
    assert flags("alertmanager")["config.file"] == f"{mounts[config]}/alertmanager.yaml"

    secrets = {v["secret"]["secretName"]: (name, v["secret"]) for name, v in volumes.items() if "secret" in v}
    assert set(secrets) == set(SEALED)
    assert all(secret["optional"] is True for _, secret in secrets.values())
    named = set(re.findall(r"^[ -]*(?:url|user_key|token)_file: (\S+)$", ROUTING.read_text(), re.MULTILINE))
    assert named == {f"{mounts[secrets[name][0]]}/{key}" for name, keys in SEALED.items() for key in keys}


def test_a_sent_alert_is_remembered_past_the_longest_repeat():
    root = read(ROUTING)["route"]
    assert not any("routes" in route for route in root["routes"])
    repeats = [seconds(route["repeat_interval"]) for route in (root, *root["routes"]) if "repeat_interval" in route]
    assert seconds(flags("alertmanager")["data.retention"]) > max(repeats) == 365 * 24 * 3600


def test_the_config_passes_amtool(amtool):
    run(amtool, "check-config", ROUTING)


@pytest.mark.parametrize(
    ("labels", "receiver"),
    [
        ({"alertname": "Watchdog", "severity": "none"}, "heartbeat"),
        ({"severity": "critical"}, "pushover-critical"),
        ({"severity": "critical", "push": "true"}, "pushover-critical"),
        ({"severity": "warning", "push": "true"}, "pushover-warning"),
        ({"severity": "warning", "push": "false"}, "null"),
        ({"severity": "warning"}, "null"),
        ({"severity": "info", "push": "true"}, "null"),
        ({"severity": "none"}, "null"),
        ({}, "null"),
    ],
)
def test_an_alert_goes_to_its_receiver(amtool, labels, receiver):
    labels = {"alertname": "Any", "namespace": "host-stack"} | labels
    pairs = [f"{name}={value}" for name, value in labels.items()]
    assert run(amtool, "config", "routes", "test", f"--config.file={ROUTING}", *pairs).split() == [receiver]


def test_each_receiver_sends_where_it_says():
    pushover = {"pushover-critical", "pushover-warning"}
    assert {name: list(kinds) for name, kinds in receivers().items()} == {
        "null": [],
        "heartbeat": ["webhook_configs"],
        **{name: ["pushover_configs"] for name in pushover},
    }
    (heartbeat,) = receivers()["heartbeat"]["webhook_configs"]
    assert heartbeat["send_resolved"] is False
    for name in pushover:
        (config,) = receivers()[name]["pushover_configs"]
        assert config["send_resolved"] is True


def test_the_heartbeat_is_sent_every_3_minutes():
    """At each group_interval it is sent again if repeat_interval has passed since the last send was
    done. That is just after a tick, so a repeat that is a multiple of the interval waits one more."""
    (route,) = [r for r in read(ROUTING)["route"]["routes"] if r["receiver"] == "heartbeat"]
    tick, repeat = seconds(route["group_interval"]), seconds(route["repeat_interval"])
    assert (repeat // tick + 1) * tick == 180


@pytest.mark.parametrize(
    ("receiver", "status", "priority", "title"),
    [
        ("pushover-critical", "firing", "1", "silhouette: NodeMemoryLow"),
        ("pushover-critical", "resolved", "-1", "[RESOLVED] silhouette: NodeMemoryLow"),
        ("pushover-warning", "firing", "0", "silhouette: NodeMemoryLow"),
        ("pushover-warning", "resolved", "-1", "[RESOLVED] silhouette: NodeMemoryLow"),
    ],
)
def test_what_pushover_gets(amtool, tmp_path, receiver, status, priority, title):
    (config,) = receivers()[receiver]["pushover_configs"]
    data = tmp_path / "data.json"
    data.write_text(json.dumps({
        "receiver": receiver,
        "status": status,
        "commonLabels": {"alertname": "NodeMemoryLow"},
        "alerts": [{"status": status, "annotations": {"summary": summary}} for summary in ("one", "two")],
    }))
    templates = tmp_path / "none.tmpl"
    templates.write_text('{{ define "none" }}{{ end }}')

    def rendered(field):
        return run(amtool, "template", "render", f"--template.glob={templates}", f"--template.data={data}",
                   f"--template.text={config[field]}").strip()

    assert rendered("priority") == priority
    assert rendered("title") == title
    assert rendered("message").splitlines() == ["one", "two"]


class Monitor(http.server.BaseHTTPRequestHandler):
    """Stands in for the heartbeat's monitor."""

    def do_POST(self):
        self.server.received.put(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def monitor():
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Monitor) as server:
        server.received = queue.Queue()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


def test_it_starts_without_the_secrets_and_reads_them_when_it_sends(alertmanager_release, monitor, tmp_path):
    """With the manifest's own flags. The operator seals the Secrets after it runs."""
    program = alertmanager_release[0]
    secrets, config, log = tmp_path / "secrets", tmp_path / "alertmanager.yaml", tmp_path / "log"
    text = ROUTING.read_text()
    assert "/etc/alertmanager/secrets/" in text and "group_wait: 30s" in text
    config.write_text(text.replace("/etc/alertmanager/secrets/", f"{secrets}/").replace("group_wait: 30s", "group_wait: 1s"))
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{free.getsockname()[1]}"
    own = {"config.file": config, "storage.path": tmp_path / "data", "web.listen-address": address}
    command = [str(program), *(f"--{name}={value}" for name, value in (flags("alertmanager") | own).items())]

    def ready():
        try:
            path = container("alertmanager")["readinessProbe"]["httpGet"]["path"]
            with urllib.request.urlopen(f"http://{address}{path}", timeout=5) as answer:
                return answer.status == 200
        except (urllib.error.URLError, OSError):
            return False

    with log.open("w") as out, subprocess.Popen(command, stdout=out, stderr=out) as process:
        try:
            deadline = time.monotonic() + 30
            while not ready():
                assert process.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.2)
            assert not secrets.exists()

            (secrets / "alertmanager-heartbeat-url").mkdir(parents=True)
            url = f"http://127.0.0.1:{monitor.server_port}/heartbeat"
            (secrets / "alertmanager-heartbeat-url" / "url").write_text(url)
            alert = [{"labels": {"alertname": "Watchdog", "severity": "none"}}]
            urllib.request.urlopen(urllib.request.Request(
                f"http://{address}/api/v2/alerts", json.dumps(alert).encode(), {"Content-Type": "application/json"},
            ), timeout=5).close()
            try:
                sent = monitor.received.get(timeout=30)
            except queue.Empty:
                pytest.fail(f"no heartbeat came: {log.read_text()}")
            assert (sent["receiver"], sent["status"]) == ("heartbeat", "firing")
        finally:
            process.terminate()


# --- vmalert (homelab#4917) --------------------------------------------------------------------


def test_vmalert_reads_the_rules_and_keeps_its_state_in_victoria_metrics():
    (generated,) = [
        g for g in read(STACK / "kustomization.yaml")["configMapGenerator"] if g["files"] == ["rules.yaml"]
    ]
    (volume,) = pod("vmalert")["volumes"]
    assert volume["configMap"]["name"] == generated["name"]
    (mount,) = container("vmalert")["volumeMounts"]
    assert mount["name"] == volume["name"]

    ports = {name: s["spec"]["ports"][0]["port"] for name, s in of_kind("Service").items()}
    metrics = f"http://victoria-metrics:{ports['victoria-metrics']}"
    assert flags("vmalert") == {
        "rule": f"{mount['mountPath']}/rules.yaml",
        "datasource.url": metrics,
        "notifier.url": f"http://alertmanager:{ports['alertmanager']}",
        "remoteWrite.url": metrics,
        "remoteRead.url": metrics,
        # What the rules are tested at.
        "evaluationInterval": read(STACK / "rules.test.yaml")["evaluation_interval"],
    }


class Containers:
    """The stack's pinned images, each under its Service's name on a network of their own."""

    def __init__(self, engine, network):
        self.engine, self.network, self.names = engine, network, []

    def __call__(self, *args):
        return run(self.engine, *args).strip()

    def own(self, name):
        return f"{self.network}-{name}"

    def start(self, name, args, *options):
        """As the manifest runs it: its image, its user, no capability, a read-only root."""
        image, port = container(name)["image"], container(name)["ports"][0]["containerPort"]
        user = pod(name)["securityContext"]["runAsUser"]
        for left in (2, 1, 0):
            pulled = subprocess.run([self.engine, "pull", image], capture_output=True, text=True, check=False)
            if pulled.returncode == 0:
                break
            if not left:
                no_containers(f"{image}: {pulled.stderr}")
            time.sleep(10)
        self.names.append(name)
        self(
            "run", "-d", "--name", self.own(name), "--network", self.network, "--network-alias", name,
            "-p", f"127.0.0.1::{port}", "--user", f"{user}:{user}", "--read-only", "--cap-drop=ALL",
            "--security-opt", "label=disable", *options, image, *args,
        )

    def get(self, name, path, **query):
        port = container(name)["ports"][0]["containerPort"]
        address = self("port", self.own(name), str(port)).splitlines()[0]
        url = f"http://{address}{path}?{urllib.parse.urlencode(query)}"
        with urllib.request.urlopen(url, timeout=5) as answer:
            return answer.read().decode()

    def wait(self, what, check):
        """What `check` returns, once it is true."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if found := check():
                    return found
            except OSError:  # It does not listen yet.
                pass
            time.sleep(0.5)
        logs = ""
        for name in self.names:
            done = subprocess.run([self.engine, "logs", "--tail", "40", self.own(name)],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
            logs += f"\n--- {name}\n{done.stdout}"
        pytest.fail(f"not within 60 s: {what}{logs}")


def no_containers(why):
    if os.environ.get("CI"):
        pytest.fail(f"CI can't run the stack's images, so nothing shows that vmalert works: {why}")
    pytest.skip(f"no containers: {why}")


@pytest.fixture
def containers():
    engine = shutil.which("docker") or shutil.which("podman")
    if not engine:
        no_containers("neither docker nor podman is here")
    network = f"host-stack-{uuid.uuid4().hex[:8]}"
    made = subprocess.run([engine, "network", "create", network], capture_output=True, text=True, check=False)
    if made.returncode:
        no_containers(made.stderr)
    stack = Containers(engine, network)
    try:
        yield stack
    finally:
        for name in stack.names:
            subprocess.run([engine, "rm", "-f", stack.own(name)], capture_output=True, check=False)
        subprocess.run([engine, "network", "rm", network], capture_output=True, check=False)


def test_vmalert_sends_and_restores_and_stops_without_victoria_metrics(containers):
    """With the manifest's own flags but the interval. VictoriaMetrics scrapes nothing here, so
    VictoriaMetricsDown is pending from the start, for the 5 minutes of its `for`."""
    data = flags("victoria-metrics")["storageDataPath"]
    containers.start("victoria-metrics", [f"-storageDataPath={data}"], "--tmpfs", f"{data}:mode=1777")
    config, data = flags("alertmanager")["config.file"], flags("alertmanager")["storage.path"]
    containers.start("alertmanager", container("alertmanager")["args"], "--tmpfs", f"{data}:mode=1777",
                     "-v", f"{ROUTING}:{config}:ro")
    for name in ("victoria-metrics", "alertmanager"):
        path = container(name)["readinessProbe"]["httpGet"]["path"]
        containers.wait(f"{name} is ready", lambda name=name, path=path: containers.get(name, path) or True)

    args = [f"-{name}={value}" for name, value in (flags("vmalert") | {"evaluationInterval": "1s"}).items()]
    containers.start("vmalert", args, "-v", f"{STACK / 'rules.yaml'}:{flags('vmalert')['rule']}:ro")
    path = container("vmalert")["readinessProbe"]["httpGet"]["path"]
    containers.wait("vmalert is ready", lambda: containers.get("vmalert", path) or True)

    def sent():
        alerts = json.loads(containers.get("alertmanager", "/api/v2/alerts", active="true"))
        return {alert["labels"]["alertname"] for alert in alerts}

    def active_since():
        """By vmalert: when VictoriaMetricsDown began, in whole seconds as its state keeps it."""
        for alert in json.loads(containers.get("vmalert", "/api/v1/alerts"))["data"]["alerts"]:
            if alert["name"] == "VictoriaMetricsDown":
                assert alert["state"] == "pending"
                return int(datetime.datetime.fromisoformat(alert["activeAt"]).timestamp())
        return None

    def written():
        """The same from VictoriaMetrics, once it holds more than two seconds of samples."""
        series = 'ALERTS_FOR_STATE{alertname="VictoriaMetricsDown"}'
        lines = containers.get("victoria-metrics", "/api/v1/export", **{"match[]": series}).splitlines()
        values = [value for line in lines for value in json.loads(line)["values"]]
        return set(values) if len(values) > 3 else None

    containers.wait("the heartbeat is at the Alertmanager", lambda: "Watchdog" in sent())
    since = containers.wait("vmalert has the pending alert", active_since)
    assert containers.wait("the alert state is in VictoriaMetrics", written) == {since}

    containers("restart", containers.own("vmalert"))
    containers.wait("the restarted vmalert has the alert's old start", lambda: active_since() == since)

    containers("stop", containers.own("victoria-metrics"))
    containers.wait("the heartbeat stops without VictoriaMetrics", lambda: "Watchdog" not in sent())
