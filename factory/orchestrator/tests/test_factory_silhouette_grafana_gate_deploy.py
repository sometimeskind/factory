"""homelab#4603: how silhouette runs the Grafana gate, read from the manifests under
deploy/silhouette/. Its account reads the pods of factory-runs and nothing else, only the pods of
factory-runs may connect to it, and its token is nowhere but in its own namespace.

It reads the files, not the cluster, and not a manifest a kustomization takes from a URL. The
program itself is test_factory_silhouette_grafana_gate.py's."""

import copy
import importlib.util
import ipaddress
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy" / "silhouette"
GATE = DEPLOY / "grafana-gate"
NAMESPACE, ACCOUNT, RUNS = "grafana-gate", "grafana-gate", "factory-runs"
TOKEN = "grafana-gate-token"
PINNED = re.compile(r"^[a-z0-9.-]+\.[a-z]+/[a-z0-9._/-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")
SEALED_SCOPES = ("sealedsecrets.bitnami.com/cluster-wide", "sealedsecrets.bitnami.com/namespace-wide")


def read(path):
    return yaml.safe_load(path.read_text())


def committed():
    """Every document under deploy/silhouette/, a List's items one by one."""
    paths = sorted(p for p in DEPLOY.rglob("*") if p.suffix in (".yaml", ".yml"))
    docs = [doc for path in paths for doc in yaml.safe_load_all(path.read_text()) if isinstance(doc, dict)]
    return [o for doc in docs for o in (doc["items"] if str(doc.get("kind")).endswith("List") else [doc])]


def name_of(o):
    return (o.get("metadata") or {}).get("name")


def namespace_of(o):
    return (o.get("metadata") or {}).get("namespace")


def of_kind(kind, objects=None, namespace=NAMESPACE):
    objects = committed() if objects is None else objects
    return [o for o in objects if o.get("kind") == kind and namespace_of(o) == namespace]


def pod_spec():
    (deployment,) = of_kind("Deployment")
    return deployment["spec"]["template"]["spec"]


# --- What the account may do ------------------------------------------------------------------


def reaches(subject):
    """Whether a binding's subject is the gate's account: by name, as a user, or in a group that
    holds it."""
    kind, name = subject.get("kind"), subject.get("name")
    if kind == "ServiceAccount":
        return (name, subject.get("namespace")) == (ACCOUNT, NAMESPACE)
    if kind == "User":
        return name == f"system:serviceaccount:{NAMESPACE}:{ACCOUNT}"
    return kind == "Group" and name in (
        "system:authenticated",
        "system:serviceaccounts",
        f"system:serviceaccounts:{NAMESPACE}",
    )


def granted(objects):
    """(namespace or None for cluster-wide, group, resource, verb) for everything the bindings
    grant the account. A role whose rules are not in the files counts as all of them."""
    roles = {(o["kind"], namespace_of(o), name_of(o)): o for o in objects if o.get("kind") in ("ClusterRole", "Role")}
    found = set()
    for o in objects:
        if o.get("kind") not in ("ClusterRoleBinding", "RoleBinding"):
            continue
        if not any(reaches(subject) for subject in o.get("subjects") or []):
            continue
        namespace = namespace_of(o) if o["kind"] == "RoleBinding" else None
        ref = o["roleRef"]
        role = roles.get((ref["kind"], namespace if ref["kind"] == "Role" else None, ref["name"]))
        if role is None or role.get("aggregationRule"):
            found.add((namespace, "*", "*", "*"))
            continue
        for rule in role.get("rules") or []:
            found |= {(namespace, "", url, verb) for url in rule.get("nonResourceURLs") or [] for verb in rule["verbs"]}
            found |= {
                (namespace, group, resource, verb)
                for group in rule.get("apiGroups") or []
                for resource in rule.get("resources") or []
                for verb in rule["verbs"]
            }
    return found


NEEDED = {(RUNS, "", "pods", "get"), (RUNS, "", "pods", "list")}


def test_the_account_reads_the_run_pods_and_no_more():
    assert granted(committed()) == NEEDED
    (account,) = of_kind("ServiceAccount")
    assert name_of(account) == pod_spec()["serviceAccountName"] == ACCOUNT


OWN = {"kind": "ServiceAccount", "name": ACCOUNT, "namespace": NAMESPACE}


def with_binding(rule, subject=OWN, namespace=RUNS, role="extra"):
    """The committed objects and one more grant, cluster-wide when it has no namespace."""
    prefix = "" if namespace else "Cluster"
    metadata = {"name": "extra", **({"namespace": namespace} if namespace else {})}
    return [
        *committed(),
        {"kind": f"{prefix}Role", "metadata": metadata, "rules": [rule]},
        {
            "kind": f"{prefix}RoleBinding",
            "metadata": metadata,
            "roleRef": {"kind": f"{prefix}Role", "name": role},
            "subjects": [subject],
        },
    ]


def a_rule(resource="pods", verb="get"):
    return {"apiGroups": [""], "resources": [resource], "verbs": [verb]}


@pytest.mark.parametrize(
    "objects",
    [
        with_binding(a_rule(verb="watch")),
        with_binding(a_rule(verb="*")),
        with_binding(a_rule("pods/log")),
        with_binding(a_rule("secrets")),
        with_binding(a_rule("*")),
        with_binding(a_rule(), namespace=NAMESPACE),
        with_binding(a_rule(), namespace=None),
        with_binding(a_rule("secrets"), {"kind": "User", "name": "system:serviceaccount:grafana-gate:grafana-gate"}),
        with_binding(a_rule("secrets"), {"kind": "Group", "name": "system:serviceaccounts"}),
        with_binding(a_rule(), role="view"),
    ],
    ids=["watch", "any-verb", "logs", "secrets", "any-resource", "own-namespace", "cluster-wide", "user", "group",
         "a-role-from-elsewhere"],
)
def test_one_more_grant_is_seen(objects):
    assert granted(objects) != NEEDED


def test_another_accounts_grant_does_not_count():
    other = {"kind": "ServiceAccount", "name": ACCOUNT, "namespace": RUNS}
    assert granted(with_binding(a_rule("secrets"), other)) == NEEDED


# --- Who may connect --------------------------------------------------------------------------

FROM_RUNS = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": RUNS}}}]


def admission_faults(objects):
    """What lets another source than the pods of factory-runs, or another port than the gate's,
    into its namespace. Policies add up, so each one there counts."""
    port = pod_spec()["containers"][0]["ports"][0]["containerPort"]
    found = []
    closed = False
    for policy in of_kind("NetworkPolicy", objects):
        spec = policy["spec"]
        closed |= spec["podSelector"] == {} and "Ingress" in spec.get("policyTypes", [])
        for rule in spec.get("ingress") or []:
            if rule.get("from") != FROM_RUNS:
                found.append(f"{name_of(policy)}: another source")
            if rule.get("ports") != [{"protocol": "TCP", "port": port}]:
                found.append(f"{name_of(policy)}: another port")
    if not closed:
        found.append("no policy closes the namespace")
    # Cilium's own policies open a pod too.
    found += [
        f"{name_of(o)}: a Cilium policy"
        for o in objects
        if o.get("kind") == "CiliumClusterwideNetworkPolicy"
        or (o.get("kind") == "CiliumNetworkPolicy" and namespace_of(o) == NAMESPACE)
    ]
    return found


def changed_policy(change):
    objects = copy.deepcopy(committed())
    (policy,) = of_kind("NetworkPolicy", objects)
    change(policy["spec"])
    return objects


def test_only_run_pods_may_connect():
    assert admission_faults(committed()) == []
    (policy,) = of_kind("NetworkPolicy")
    assert policy["spec"]["ingress"], "the run pods are let in"


@pytest.mark.parametrize(
    "change",
    [
        lambda spec: spec["ingress"].append({}),
        lambda spec: spec["ingress"][0].pop("from"),
        lambda spec: spec["ingress"][0]["from"].append({"podSelector": {}}),
        lambda spec: spec["ingress"][0]["from"].append({"namespaceSelector": {}}),
        lambda spec: spec["ingress"][0]["from"].append({"ipBlock": {"cidr": "0.0.0.0/0"}}),
        lambda spec: spec["ingress"][0].pop("ports"),
        lambda spec: spec.update(policyTypes=["Egress"]),
        lambda spec: spec.update(podSelector={"matchLabels": {"app": "another"}}),
    ],
    ids=["any", "no-source", "own-namespace", "every-namespace", "a-network", "every-port", "egress-only", "other-pods"],
)
def test_a_wider_policy_is_seen(change):
    assert admission_faults(changed_policy(change))


def test_a_second_policy_counts():
    own = {"kind": "NetworkPolicy", "metadata": {"name": "extra", "namespace": NAMESPACE},
           "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{}]}}
    cilium = {"kind": "CiliumNetworkPolicy", "metadata": {"name": "extra", "namespace": NAMESPACE}, "spec": {}}
    assert admission_faults([*committed(), own])
    assert admission_faults([*committed(), cilium])


def test_nothing_exposes_the_gate_or_hides_the_caller():
    (service,) = of_kind("Service")
    spec = service["spec"]
    assert spec.get("type", "ClusterIP") == "ClusterIP" and "externalIPs" not in spec
    (deployment,) = of_kind("Deployment")
    assert spec["selector"].items() <= deployment["spec"]["template"]["metadata"]["labels"].items()
    # Fixed, in the band the API server hands out last, and not the cluster DNS's or the API's.
    address = ipaddress.ip_address(spec["clusterIP"])
    assert address in ipaddress.ip_network("10.96.0.0/24") and int(address) & 0xFF > 10
    others = [o["spec"].get("clusterIP") for o in committed() if o.get("kind") == "Service" and o != service]
    assert spec["clusterIP"] not in others
    assert not pod_spec().get("hostNetwork")
    assert [c["name"] for c in pod_spec()["containers"]] == ["grafana-gate"], "no proxy beside the gate"


# --- The token --------------------------------------------------------------------------------


def strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from strings(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value


def token_faults(objects):
    """What holds or mounts the token outside the gate's namespace (an object that states no
    namespace counts as outside), and what in it could open it to another."""
    found = []
    for o in objects:
        if namespace_of(o) != NAMESPACE:
            if any(TOKEN in text for text in strings(o)):
                found.append(f"{o.get('kind')} {name_of(o)}: names the token outside {NAMESPACE}")
        elif o.get("kind") == "Secret":
            found.append(f"Secret {name_of(o)}: not sealed")
        elif o.get("kind") == "SealedSecret":
            annotations = o["metadata"].get("annotations") or {}
            if any(scope in annotations for scope in SEALED_SCOPES):
                found.append(f"SealedSecret {name_of(o)}: opens under another name or namespace")
    return found


def test_the_token_is_in_the_gates_namespace_only():
    assert token_faults(committed()) == []
    assert "secretGenerator" not in read(GATE / "kustomization.yaml")


def test_only_the_gates_container_mounts_the_token_and_it_is_optional():
    spec = pod_spec()
    (volume,) = [v for v in spec["volumes"] if "secret" in v]
    assert volume["secret"]["secretName"] == TOKEN and volume["secret"]["optional"] is True
    mounts = [c["name"] for c in spec["initContainers"] + spec["containers"]
              for m in c["volumeMounts"] if m["name"] == volume["name"]]
    assert mounts == ["grafana-gate"]
    assert not any("valueFrom" in e or "envFrom" in c for c in spec["containers"] for e in c.get("env", []))


def in_runs(**spec):
    return {"kind": "Pod", "metadata": {"name": "extra", "namespace": RUNS}, "spec": spec}


@pytest.mark.parametrize(
    "extra",
    [
        in_runs(volumes=[{"name": "t", "secret": {"secretName": TOKEN}}]),
        in_runs(volumes=[{"name": "t", "projected": {"sources": [{"secret": {"name": TOKEN}}]}}]),
        in_runs(containers=[{"envFrom": [{"secretRef": {"name": TOKEN}}]}]),
        in_runs(containers=[{"env": [{"name": "T", "valueFrom": {"secretKeyRef": {"name": TOKEN, "key": "token"}}}]}]),
        {"kind": "SealedSecret", "metadata": {"name": TOKEN, "namespace": RUNS}, "spec": {}},
        {"kind": "Secret", "metadata": {"name": TOKEN}},
        {"kind": "Secret", "metadata": {"name": TOKEN, "namespace": NAMESPACE}},
        {"kind": "SealedSecret", "metadata": {"name": TOKEN, "namespace": NAMESPACE,
                                              "annotations": {SEALED_SCOPES[0]: "true"}}},
    ],
    ids=["volume", "projected", "env-from", "env", "sealed-elsewhere", "no-namespace", "not-sealed", "cluster-wide"],
)
def test_the_token_elsewhere_is_seen(extra):
    assert token_faults([*committed(), extra])


def test_the_operators_sealed_token_is_no_fault():
    sealed = {"kind": "SealedSecret", "metadata": {"name": TOKEN, "namespace": NAMESPACE}, "spec": {}}
    assert token_faults([*committed(), sealed]) == []


# --- What runs --------------------------------------------------------------------------------


def test_silhouette_syncs_the_gate_as_written():
    root = read(DEPLOY / "kustomization.yaml")["resources"]
    assert {"grafana-gate", RUNS} <= set(root)
    own = read(GATE / "kustomization.yaml")
    assert set(own) == {"apiVersion", "kind", "resources", "configMapGenerator"}, "nothing is patched"
    assert set(own["resources"]) == {p.name for p in GATE.glob("*.yaml")} - {"kustomization.yaml"}
    namespaces = [name_of(o) for o in committed() if o.get("kind") == "Namespace"]
    assert namespaces.count(RUNS) == namespaces.count(NAMESPACE) == 1


def test_the_images_are_pinned_and_dependabot_reads_them():
    (docker,) = [u for u in read(ROOT / ".github" / "dependabot.yml")["updates"] if u["package-ecosystem"] == "docker"]
    assert "/deploy/silhouette/grafana-gate" in docker["directories"]
    images = [c["image"] for c in pod_spec()["initContainers"] + pod_spec()["containers"]]
    assert [image for image in images if not PINNED.match(image)] == []


def test_the_program_finds_its_files():
    """The program's own settings, read with the container's environment, against its mounts."""
    spec = importlib.util.spec_from_file_location("silhouette_grafana_gate_deployed", GATE / "grafana-gate.py")
    program = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = program
    spec.loader.exec_module(program)

    pod = pod_spec()
    (main,), (init,) = pod["containers"], pod["initContainers"]
    settings = program.read_settings({e["name"]: e["value"] for e in main["env"]})
    volumes = {v["name"]: v for v in pod["volumes"]}
    mounted = {m["mountPath"]: volumes[m["name"]] for m in main["volumeMounts"]}

    generated = {g["name"]: g["files"] for g in read(GATE / "kustomization.yaml")["configMapGenerator"]}
    script = Path(main["command"][-1])
    assert main["command"] == ["python3", "-I", str(script)]
    files = generated[mounted[str(script.parent)]["configMap"]["name"]]
    # The policy's default is the file beside the program.
    assert sorted(files) == sorted([script.name, settings.policy.name])

    assert settings.port == main["ports"][0]["containerPort"]
    assert mounted[str(settings.token_file.parent)]["secret"]["secretName"] == TOKEN
    (claim,) = of_kind("PersistentVolumeClaim")
    assert mounted[str(settings.counts_dir)]["persistentVolumeClaim"]["claimName"] == name_of(claim)
    # The first container leaves the binary where the second starts it.
    assert init["command"][-1] == settings.upstream
    (copied,) = init["volumeMounts"]
    assert "emptyDir" in mounted[str(Path(settings.upstream).parent)]
    assert copied["name"] == mounted[str(Path(settings.upstream).parent)]["name"]
    assert copied["mountPath"] == str(Path(settings.upstream).parent)


def test_a_probe_is_a_tcp_connect():
    (main,) = pod_spec()["containers"]
    for probe in ("readinessProbe", "livenessProbe"):
        assert main[probe]["tcpSocket"] == {"port": "http"}
