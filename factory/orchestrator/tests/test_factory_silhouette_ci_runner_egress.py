"""homelab#4622: on silhouette a pod of ci-runner may connect to the cluster's DNS and, on 443, to the
hosts an allowlist names. Only the runners may also connect to the Kubernetes API.

It renders deploy/silhouette with `kubectl kustomize`, as ArgoCD does, and reads no cluster. The
check takes the few forms of policy that can be judged here and calls every other one a fault, so a
policy written another way has to be taught to it first."""

import copy
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy" / "silhouette"
NAMESPACE = "ci-runner"

# The pods a policy may select. JOBS and RUNNERS share no pod and leave none out: a pod without the
# label is a job's.
EVERY_POD = {}
JOBS = {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["ci-runner"]}]}
RUNNERS = {"matchLabels": {"app": "ci-runner"}}
GROUPS = {"a job pod": JOBS, "a runner": RUNNERS}
# What a policy may hold. `egressDeny` and `enableDefaultDeny` change what the rest means.
KNOWN_KEYS = {"description", "endpointSelector", "egress"}


def on(*ports):
    return [{"port": port, "protocol": protocol} for port, protocol in ports]


# With the inspection of the answers, without which no toFQDNs rule matches.
DNS = {
    "toEndpoints": [{"matchLabels": {"io.kubernetes.pod.namespace": "kube-system", "k8s-app": "kube-dns"}}],
    "toPorts": [{"ports": on(("53", "UDP"), ("53", "TCP")), "rules": {"dns": [{"matchPattern": "*"}]}}],
}
API = {"toEntities": ["kube-apiserver"], "toPorts": [{"ports": on(("6443", "TCP"))}]}
HTTPS = [{"ports": on(("443", "TCP"))}]

# A public host's name. Its last label has a letter, so an address is none.
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
# Names that lead to the LAN or the cluster: the home's own domain is served by its private gateway.
PRIVATE = re.compile(r"(?:^|\.)(?:prins\.id|local|internal|lan|home|arpa|localhost)$")
# The names with a wildcard, one by one: a new one is a decision, since it allows what it doesn't name.
PATTERNS = {"productionresultssa*.blob.core.windows.net", "*.actions.githubusercontent.com"}


@pytest.fixture(scope="module")
def rendered():
    done = subprocess.run(
        ["kubectl", "kustomize", str(DEPLOY)], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


def name_of(o):
    return o["metadata"]["name"]


def of_kind(objects, kind):
    return [o for o in objects if o["kind"] == kind and o["metadata"].get("namespace") == NAMESPACE]


def host_fault(host):
    """What is wrong with one entry of a toFQDNs list, or None."""
    if host.keys() == {"matchName"}:
        name = host["matchName"]
        return None if HOST.fullmatch(name) and not PRIVATE.search(name) else f"{name} is no public host"
    if host.keys() == {"matchPattern"}:
        return None if host["matchPattern"] in PATTERNS else f"{host['matchPattern']} is no pattern known here"
    return f"{host} names no host"


def rule_faults(rule):
    if rule in (DNS, API):
        return []
    if rule.keys() != {"toFQDNs", "toPorts"} or not rule["toFQDNs"]:
        return [f"a destination that is no list of hosts, {rule}"]
    found = [fault for host in rule["toFQDNs"] if (fault := host_fault(host))]
    return found if rule["toPorts"] == HTTPS else [*found, f"another port than 443, {rule['toPorts']}"]


def faults(objects):
    """Where the egress of the pods of ci-runner differs from what the docstring says. Policies add
    up, so every one that selects a pod there counts."""
    found = [f"{name_of(o)}: a clusterwide policy" for o in objects if o["kind"] == "CiliumClusterwideNetworkPolicy"]
    for policy in of_kind(objects, "NetworkPolicy"):
        if "egress" in policy["spec"] or "Egress" in policy["spec"].get("policyTypes", []):
            found.append(f"{name_of(policy)}: egress in a policy that is not Cilium's")

    exits = {group: [] for group in GROUPS}
    closed = set()
    for policy in of_kind(objects, "CiliumNetworkPolicy"):
        spec = policy.get("spec") or {}
        if "specs" in policy or not spec.keys() <= KNOWN_KEYS:
            found.append(f"{name_of(policy)}: a form this check does not judge")
            continue
        selected = [group for group, selector in GROUPS.items() if spec.get("endpointSelector") in (EVERY_POD, selector)]
        if not selected:
            found.append(f"{name_of(policy)}: selects other pods than every one, the jobs' or the runners'")
        if not spec.get("egress"):
            continue  # It says nothing on egress, so it closes nothing.
        # An empty rule allows nothing. Any rule turns on default deny for the pods selected.
        rules = [rule for rule in spec["egress"] if rule]
        found += [f"{name_of(policy)}: {fault}" for rule in rules for fault in rule_faults(rule)]
        for group in selected:
            closed.add(group)
            exits[group] += rules

    found += [f"{group} is under no egress policy" for group in GROUPS if group not in closed]
    found += [f"{group} has no inspected DNS" for group in GROUPS if DNS not in exits[group]]
    if API in exits["a job pod"]:
        found.append("a job pod may connect to the Kubernetes API")
    if API not in exits["a runner"]:
        found.append("a runner has no way to the Kubernetes API")
    return found


def test_a_pod_reaches_dns_and_named_hosts_and_a_runner_the_api(rendered):
    assert faults(rendered) == []


def test_each_host_is_written_once(rendered):
    hosts = [
        value
        for policy in of_kind(rendered, "CiliumNetworkPolicy")
        for rule in policy["spec"]["egress"]
        for host in rule.get("toFQDNs", [])
        for value in host.values()
    ]
    assert hosts and sorted(hosts) == sorted(set(hosts))


def test_the_pods_are_the_ones_the_policies_mean(rendered):
    """The runners carry the label, the hooks' template gives it to no job pod, and none of them is
    on the node's network, where no policy holds."""
    (runner,) = of_kind(rendered, "StatefulSet")
    template = runner["spec"]["template"]
    assert template["metadata"]["labels"].items() >= RUNNERS["matchLabels"].items()
    job = yaml.safe_load((DEPLOY / "ci-runner" / "job-template.yaml").read_text())
    assert "app" not in ((job.get("metadata") or {}).get("labels") or {})
    for spec in (template["spec"], job["spec"]):
        assert not spec.get("hostNetwork")


# --- The check itself -------------------------------------------------------------------------

EVERY, JOB, RUNNER = "egress-every-pod", "egress-jobs", "egress-runners"


def policy(objects, name):
    (found,) = [o for o in of_kind(objects, "CiliumNetworkPolicy") if name_of(o) == name]
    return found


def changed(objects, name, change):
    objects = copy.deepcopy(objects)
    change(policy(objects, name)["spec"])
    return objects


@pytest.mark.parametrize("name", [EVERY, RUNNER])
def test_a_missing_policy_is_found(rendered, name):
    assert faults([o for o in rendered if o is not policy(rendered, name)])


def test_a_pod_under_no_policy_is_found(rendered):
    others = [o for o in rendered if o["kind"] != "CiliumNetworkPolicy"]
    assert {f"{group} is under no egress policy" for group in GROUPS} <= set(faults(others))
    # Each group's own policy closes that group only.
    left = faults([*others, policy(rendered, JOB)])
    assert "a runner is under no egress policy" in left
    assert "a job pod is under no egress policy" not in left


def to_hosts(*hosts, ports=HTTPS):
    return {"toFQDNs": list(hosts), "toPorts": ports}


@pytest.mark.parametrize("name", [EVERY, JOB, RUNNER])
@pytest.mark.parametrize(
    "rule",
    [
        {"toEntities": ["all"]},
        {"toEntities": ["world"], "toPorts": HTTPS},
        {"toEntities": ["host"]},
        {"toEntities": ["cluster"]},
        {"toEntities": ["kube-apiserver"]},
        {"toCIDR": ["192.168.11.21/32"], "toPorts": HTTPS},
        {"toCIDRSet": [{"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}], "toPorts": HTTPS},
        {"toEndpoints": [{}]},
        {"toServices": [{"k8sService": {"serviceName": "kubernetes", "namespace": "default"}}]},
        {"toPorts": HTTPS},
        {**DNS, "toPorts": [{"ports": on(("53", "ANY"))}]},
        {"toFQDNs": [{"matchName": "github.com"}]},
        to_hosts(),
        to_hosts({"matchName": "github.com"}, ports=[{"ports": on(("22", "TCP"))}]),
        to_hosts({"matchName": "github.com"}, ports=[{"ports": [{"port": "443", "endPort": 65535, "protocol": "TCP"}]}]),
        to_hosts({"matchPattern": "*"}),
        to_hosts({"matchPattern": "*.blob.core.windows.net"}),
        to_hosts({"matchName": "*.github.io"}),
        to_hosts({"matchName": "192.168.11.21"}),
        to_hosts({"matchName": "grafana.prins.id"}),
        to_hosts({"matchName": "kubernetes.default.svc.cluster.local"}),
        to_hosts({"matchName": "github.com"}, {}),
    ],
    ids=["all", "world", "the-node", "the-cluster", "the-api-on-every-port", "the-lan", "networks", "every-pod",
         "a-service", "a-port-anywhere", "dns-not-inspected", "every-port", "no-host", "ssh", "a-port-range",
         "every-name", "a-wide-pattern", "a-wildcard-as-a-name", "an-address", "a-name-of-the-home",
         "a-name-of-the-cluster", "an-empty-host"],
)
def test_another_exit_is_found(rendered, name, rule):
    assert faults(changed(rendered, name, lambda spec: spec["egress"].append(rule)))


@pytest.mark.parametrize("name", [EVERY, JOB])
def test_the_api_for_a_job_pod_is_found(rendered, name):
    found = faults(changed(rendered, name, lambda spec: spec["egress"].append(copy.deepcopy(API))))
    assert found == ["a job pod may connect to the Kubernetes API"]


@pytest.mark.parametrize(
    ("name", "change"),
    [
        (EVERY, lambda spec: spec.update(endpointSelector={"matchLabels": {"runner-pod": "runner-0"}})),
        (EVERY, lambda spec: spec.update(egress=[])),
        (EVERY, lambda spec: spec["egress"].remove(DNS)),
        (EVERY, lambda spec: spec.update(enableDefaultDeny={"egress": False})),
        (JOB, lambda spec: spec["endpointSelector"]["matchExpressions"][0].update(operator="In")),
        (RUNNER, lambda spec: spec.update(endpointSelector={})),
        (RUNNER, lambda spec: spec["egress"].remove(API)),
    ],
    ids=["some-pods", "nothing-denied", "no-dns", "no-default-deny", "the-jobs-hosts-for-the-runners",
         "the-api-for-every-pod", "no-api"],
)
def test_a_changed_policy_is_found(rendered, name, change):
    assert faults(changed(rendered, name, change))


@pytest.mark.parametrize(
    "extra",
    [
        {"kind": "CiliumClusterwideNetworkPolicy", "metadata": {"name": "extra"},
         "spec": {"endpointSelector": {}, "egress": [{"toEntities": ["all"]}]}},
        {"kind": "NetworkPolicy", "metadata": {"name": "extra", "namespace": NAMESPACE},
         "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]}},
        {"kind": "CiliumNetworkPolicy", "metadata": {"name": "extra", "namespace": NAMESPACE},
         "specs": [{"endpointSelector": {}, "egress": [{"toEntities": ["all"]}]}]},
    ],
    ids=["clusterwide", "kubernetes-own", "specs"],
)
def test_one_more_policy_is_found(rendered, extra):
    assert faults([*rendered, extra])
