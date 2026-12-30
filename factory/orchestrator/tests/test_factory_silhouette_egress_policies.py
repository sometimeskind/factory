"""homelab#4356: on silhouette a run's pod may connect to its own stage's egress proxy, to the Grafana
gate when the gate's policy serves the stage, and to nothing else. A pod of factory-runs with no
stage, or with a stage that has no proxy, may connect to nothing.

It renders deploy/silhouette with `kubectl kustomize`, as ArgoCD does, and reads no cluster. The
check takes the few forms of policy that can be judged here and calls every other one a fault, so a
policy written another way has to be taught to it first."""

import copy
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy" / "silhouette"
RUNS, GATE = "factory-runs", "grafana-gate"
STAGE_LABEL, PROXY_LABEL = "factory.prins.id/stage", "factory.prins.id/proxy"
GATE_STAGES = tomllib.loads((DEPLOY / GATE / "grafana-gate-policy.toml").read_text())["stages"]
WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet")

# Every pod of the namespace that is not a proxy, whatever else it carries.
NOT_A_PROXY = {"matchExpressions": [{"key": PROXY_LABEL, "operator": "DoesNotExist"}]}
# What a policy may hold. `egressDeny` and `enableDefaultDeny` change what the rest means.
KNOWN_KEYS = {"description", "endpointSelector", "egress", "ingress", "ingressDeny"}


def to(labels, port):
    return {
        "toEndpoints": [{"matchLabels": labels}],
        "toPorts": [{"ports": [{"port": str(port), "protocol": "TCP"}]}],
    }


def to_proxy(stage):
    return to({PROXY_LABEL: stage}, 3128)


TO_GATE = to({"io.kubernetes.pod.namespace": GATE, "app": GATE}, 8080)


@pytest.fixture(scope="module")
def rendered():
    done = subprocess.run(
        ["kubectl", "kustomize", str(DEPLOY)], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


def name_of(o):
    return o["metadata"]["name"]


def of_kind(objects, kind, namespace=RUNS):
    return [o for o in objects if o["kind"] == kind and o["metadata"].get("namespace") == namespace]


def pods(objects):
    """(namespace, workload, its pods' labels, the ports of their containers)."""
    for o in objects:
        if o["kind"] in WORKLOADS:
            template = o["spec"]["template"]
            ports = {p["containerPort"] for c in template["spec"]["containers"] for p in c.get("ports", [])}
            yield o["metadata"].get("namespace"), name_of(o), template["metadata"]["labels"], ports


def stages_with_a_proxy(objects):
    return {labels[PROXY_LABEL] for namespace, _, labels, _ in pods(objects) if namespace == RUNS and PROXY_LABEL in labels}


def stages_selected(selector):
    """The stages a selector takes when the stage is its only condition, else None."""
    for stage in (selector.get("matchLabels") or {}).values():
        if selector == {"matchLabels": {STAGE_LABEL: stage}}:
            return [stage]
    for expression in selector.get("matchExpressions") or []:
        values = expression.get("values")
        if selector == {"matchExpressions": [{"key": STAGE_LABEL, "operator": "In", "values": values}]}:
            return values
    return None


def faults(objects):
    """Where the egress of the pods of factory-runs differs from what the docstring says. Policies
    add up, so every one that selects a pod there counts."""
    found = [f"{name_of(o)}: a clusterwide policy" for o in objects if o["kind"] == "CiliumClusterwideNetworkPolicy"]
    for policy in of_kind(objects, "NetworkPolicy"):
        if "egress" in policy["spec"] or "Egress" in policy["spec"].get("policyTypes", []):
            found.append(f"{name_of(policy)}: egress in a policy that is not Cilium's")

    exits, closed = {}, False
    for policy in of_kind(objects, "CiliumNetworkPolicy"):
        spec = policy.get("spec") or {}
        if "specs" in policy or not spec.keys() <= KNOWN_KEYS:
            found.append(f"{name_of(policy)}: a form this check does not judge")
            continue
        if not spec.get("egress"):
            continue  # It says nothing on egress.
        # An empty rule allows nothing. Any rule turns on default deny for the pods selected.
        rules = [rule for rule in spec["egress"] if rule]
        if spec["endpointSelector"] == NOT_A_PROXY:
            closed = True
            if rules:
                found.append(f"{name_of(policy)}: a pod with no stage has an exit")
            continue
        stages = stages_selected(spec["endpointSelector"])
        if stages is None:
            found.append(f"{name_of(policy)}: selects pods by something else than their stage")
            continue
        for stage in stages:
            exits.setdefault(stage, []).extend(rules)
    if not closed:
        found.append("no policy closes the egress of every pod that is not a proxy")

    proxied = stages_with_a_proxy(objects)
    for stage in sorted(proxied | exits.keys()):
        has = exits.get(stage, [])
        may = [to_proxy(stage)] if stage in proxied else []
        if stage in GATE_STAGES:
            may.append(TO_GATE)
        found += [f"{stage}: no way to {rule['toEndpoints']}" for rule in may if rule not in has]
        found += [f"{stage}: another exit, {rule}" for rule in has if rule not in may]
    return found


def test_a_run_pod_reaches_its_own_proxy_and_the_gate_and_no_more(rendered):
    assert stages_with_a_proxy(rendered)
    assert faults(rendered) == []


def test_the_exits_are_the_proxies_and_the_gate(rendered):
    """The labels in the rules select the pods they are meant for and no other, on a port those have."""
    for stage in stages_with_a_proxy(rendered):
        reached = [
            (name, ports) for namespace, name, labels, ports in pods(rendered)
            if namespace == RUNS and labels.get(PROXY_LABEL) == stage
        ]
        assert reached == [(f"egress-proxy-{stage}", {3128})]
    assert [
        (name, ports) for namespace, name, labels, ports in pods(rendered)
        if namespace == GATE and labels.get("app") == GATE
    ] == [(GATE, {8080})]


def test_a_health_run_pod_reaches_the_gate(rendered):
    """homelab#4782: by name, since the checks above take the stages from the gate's policy and
    would hold as well with `health` in neither list."""
    spec = policy(rendered, "run-egress-grafana-gate")["spec"]
    assert "health" in GATE_STAGES
    assert "health" in stages_selected(spec["endpointSelector"]) and TO_GATE in spec["egress"]


# --- The check itself -------------------------------------------------------------------------


def policy(objects, name):
    (found,) = [o for o in of_kind(objects, "CiliumNetworkPolicy") if name_of(o) == name]
    return found


def without(objects, name):
    return [o for o in objects if o is not policy(objects, name)]


def test_a_stage_with_a_proxy_and_no_policy_is_found(rendered):
    for stage in stages_with_a_proxy(rendered):
        assert any(f.startswith(f"{stage}: no way to ") for f in faults(without(rendered, f"run-egress-{stage}")))


@pytest.mark.parametrize("name", ["run-egress-default-deny", "run-egress-grafana-gate"])
def test_a_missing_policy_is_found(rendered, name):
    assert faults(without(rendered, name))


def test_a_policy_of_a_stage_with_no_proxy_is_found(rendered):
    assert faults([o for o in rendered if name_of(o) != "egress-proxy-work"])


DNS = {
    "toEndpoints": [{"matchLabels": {"io.kubernetes.pod.namespace": "kube-system", "k8s-app": "kube-dns"}}],
    "toPorts": [{"ports": [{"port": "53", "protocol": "ANY"}]}],
}


@pytest.mark.parametrize("name", ["run-egress-work", "run-egress-grafana-gate", "run-egress-default-deny"])
@pytest.mark.parametrize(
    "rule",
    [
        DNS,
        to_proxy("plan"),
        to({}, 3128),
        {"toEndpoints": [{"matchLabels": {PROXY_LABEL: "work"}}]},
        {"toEntities": ["all"]},
        {"toEntities": ["kube-apiserver"]},
        {"toCIDR": ["192.168.0.0/16"]},
        {"toFQDNs": [{"matchPattern": "*"}]},
        {"toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}]}]},
    ],
    ids=["dns", "another-stages-proxy", "every-pod", "every-port", "all", "the-api", "the-lan", "names", "a-port-anywhere"],
)
def test_another_exit_is_found(rendered, name, rule):
    changed = copy.deepcopy(rendered)
    policy(changed, name)["spec"]["egress"].append(rule)
    assert faults(changed)


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("run-egress-work", lambda spec: spec.update(endpointSelector={})),
        ("run-egress-work", lambda spec: spec.update(endpointSelector={"matchLabels": {"app": "run"}})),
        ("run-egress-work", lambda spec: spec["endpointSelector"]["matchLabels"].update({STAGE_LABEL: "plan"})),
        ("run-egress-work", lambda spec: spec["egress"][0]["toEndpoints"].append({"matchLabels": {}})),
        ("run-egress-work", lambda spec: spec["egress"][0]["toPorts"][0]["ports"][0].update(endPort=65535)),
        ("run-egress-work", lambda spec: spec.update(enableDefaultDeny={"egress": False})),
        ("run-egress-grafana-gate", lambda spec: spec["endpointSelector"]["matchExpressions"][0]["values"].append("plan")),
        ("run-egress-grafana-gate", lambda spec: spec["endpointSelector"]["matchExpressions"][0]["values"].remove("work")),
        ("run-egress-grafana-gate", lambda spec: spec["endpointSelector"]["matchExpressions"][0].update(operator="NotIn")),
        ("run-egress-default-deny", lambda spec: spec.update(endpointSelector={})),
        ("run-egress-default-deny",
         lambda spec: spec.update(endpointSelector={"matchExpressions": [{"key": STAGE_LABEL, "operator": "Exists"}]})),
        ("run-egress-default-deny", lambda spec: spec.update(egress=[])),
    ],
    ids=["every-pod", "no-stage", "another-stage", "a-second-destination", "more-ports", "no-default-deny",
         "the-gate-for-one-more", "the-gate-for-one-less", "the-gate-for-the-others", "the-proxies-closed",
         "no-stage-left-open", "nothing-denied"],
)
def test_a_changed_policy_is_found(rendered, name, change):
    changed = copy.deepcopy(rendered)
    change(policy(changed, name)["spec"])
    assert faults(changed)


@pytest.mark.parametrize(
    "extra",
    [
        {"kind": "CiliumClusterwideNetworkPolicy", "metadata": {"name": "extra"},
         "spec": {"endpointSelector": {}, "egress": [{"toEntities": ["all"]}]}},
        {"kind": "NetworkPolicy", "metadata": {"name": "extra", "namespace": RUNS},
         "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]}},
        {"kind": "CiliumNetworkPolicy", "metadata": {"name": "extra", "namespace": RUNS},
         "specs": [{"endpointSelector": {}, "egress": [{"toEntities": ["all"]}]}]},
    ],
    ids=["clusterwide", "kubernetes-own", "specs"],
)
def test_one_more_policy_is_found(rendered, extra):
    assert faults([*rendered, extra])
