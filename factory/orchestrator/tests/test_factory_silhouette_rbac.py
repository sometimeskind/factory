"""homelab#4349: what silhouette's kube-system/factory-agent may do, read from the manifests
under deploy/silhouette/. Every binding that reaches the account grants get, list and watch
only, and none of Secrets, tokens, pod logs or a way into a pod.

It reads the files, not the cluster, and not the one manifest local-path/ takes from a URL."""

from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "silhouette"
ACCOUNT, NAMESPACE = "factory-agent", "kube-system"
READ = ("get", "list", "watch")
# All in the core group. nodes/proxy is the kubelet's API, which reads logs and execs too.
FORBIDDEN = (
    "secrets",
    "serviceaccounts/token",
    "pods/exec",
    "pods/attach",
    "pods/portforward",
    "pods/log",
    "nodes/proxy",
)
NEEDED = (
    ("", "pods"),
    ("", "events"),
    ("apps", "deployments"),
    ("apps", "statefulsets"),
    ("apps", "daemonsets"),
    ("apps", "replicasets"),
    ("argoproj.io", "applications"),
)


def documents(path):
    """A file's objects, a List's items one by one."""
    for doc in yaml.safe_load_all(path.read_text()):
        if isinstance(doc, dict):
            yield from doc["items"] if str(doc.get("kind")).endswith("List") else [doc]


def committed():
    paths = sorted(p for p in DEPLOY.rglob("*") if p.suffix in (".yaml", ".yml"))
    return [doc for path in paths for doc in documents(path)]


def reaches(subject):
    """Whether a binding's subject is the account: by name, as a user, or in a group that
    holds every ServiceAccount."""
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


def grants(objects):
    """(binding's name, its namespace or None for cluster-wide, role) for every binding that
    reaches the account. The role is None when it isn't defined here."""
    roles = {
        (o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]): o
        for o in objects
        if o.get("kind") in ("ClusterRole", "Role")
    }
    for o in objects:
        if o.get("kind") not in ("ClusterRoleBinding", "RoleBinding"):
            continue
        if any(reaches(subject) for subject in o.get("subjects") or []):
            namespace = o["metadata"].get("namespace") if o["kind"] == "RoleBinding" else None
            ref = o["roleRef"]
            key = (ref["kind"], namespace if ref["kind"] == "Role" else None, ref["name"])
            yield o["metadata"]["name"], namespace, roles.get(key)


def covers(rule, group, resource):
    """Whether a rule is about `resource` in `group`, wildcards included. RBAC's own subresource
    wildcard is `*/log`; `pods/*` matches nothing there, and is taken for what it was meant as."""
    groups, resources = rule.get("apiGroups") or [], rule.get("resources") or []
    names = {"*", resource}
    if "/" in resource:
        kind, subresource = resource.split("/")
        names |= {f"*/{subresource}", f"{kind}/*"}
    return bool({"*", group} & set(groups)) and bool(names & set(resources))


def faults(objects):
    """What the bindings that reach the account grant beyond reading, one line each."""
    found = []
    for name, _, role in grants(objects):
        if role is None:
            found.append(f"{name}: a role that deploy/silhouette/ doesn't define")
            continue
        if role.get("aggregationRule"):
            found.append(f"{name}: an aggregated role, whose rules are not in the file")
        for rule in role.get("rules") or []:
            found += [f"{name}: verb {verb}" for verb in rule["verbs"] if verb not in READ]
            found += [f"{name}: {resource}" for resource in FORBIDDEN if covers(rule, "", resource)]
    return found


def reads(objects, verb, group, resource):
    """Whether the account may do it in every namespace."""
    return any(
        verb in rule["verbs"] and covers(rule, group, resource)
        for _, namespace, role in grants(objects)
        if namespace is None and role
        for rule in role.get("rules") or []
    )


def test_the_account_only_reads():
    assert faults(committed()) == []


@pytest.mark.parametrize("verb", READ)
@pytest.mark.parametrize(("group", "resource"), NEEDED)
def test_the_account_reads_what_a_deploy_check_needs(verb, group, resource):
    assert reads(committed(), verb, group, resource)


def test_the_account_is_applied_as_written():
    """Its directory is in the root kustomization, which lists its files and patches nothing."""
    root = yaml.safe_load((DEPLOY / "kustomization.yaml").read_text())
    own = yaml.safe_load((DEPLOY / "factory-agent" / "kustomization.yaml").read_text())
    assert "factory-agent" in root["resources"]
    for kustomization in (root, own):
        assert set(kustomization) == {"apiVersion", "kind", "resources"}
    files = {path.name for path in (DEPLOY / "factory-agent").iterdir()}
    assert set(own["resources"]) == files - {"kustomization.yaml"}


def test_the_account_has_no_token_secret():
    objects = committed()
    accounts = [
        o["metadata"]
        for o in objects
        if o.get("kind") == "ServiceAccount" and o["metadata"]["name"] == ACCOUNT
    ]
    assert [account["namespace"] for account in accounts] == [NAMESPACE]
    assert not [
        o
        for o in objects
        if o.get("kind") == "Secret" and o.get("type") == "kubernetes.io/service-account-token"
    ]


# The check itself: one more binding beside the committed ones has to be seen.

SERVICE_ACCOUNT = {"kind": "ServiceAccount", "name": ACCOUNT, "namespace": NAMESPACE}


def with_binding(rule, subject=SERVICE_ACCOUNT, kind="ClusterRole", binding="ClusterRoleBinding"):
    place = {"namespace": "argocd"} if binding == "RoleBinding" else {}
    role_place = place if kind == "Role" else {}
    return [
        *committed(),
        {"kind": kind, "metadata": {"name": "extra", **role_place}, "rules": [rule]},
        {
            "kind": binding,
            "metadata": {"name": "extra", **place},
            "roleRef": {"kind": kind, "name": "extra"},
            "subjects": [subject],
        },
    ]


def rule(resource, group="", verb="get"):
    return {"apiGroups": [group], "resources": [resource], "verbs": [verb]}


@pytest.mark.parametrize(
    "verb",
    ["create", "update", "patch", "delete", "deletecollection", "impersonate", "bind", "escalate", "*"],
)
def test_another_verb_is_a_fault(verb):
    assert faults(with_binding(rule("deployments", "apps", verb))) == [f"extra: verb {verb}"]


@pytest.mark.parametrize("resource", FORBIDDEN)
@pytest.mark.parametrize("group", ["", "*"])
def test_a_forbidden_resource_is_a_fault(resource, group):
    assert faults(with_binding(rule(resource, group))) == [f"extra: {resource}"]


@pytest.mark.parametrize("group", ["", "*"])
def test_a_wildcard_resource_covers_every_forbidden_one(group):
    assert faults(with_binding(rule("*", group))) == [f"extra: {resource}" for resource in FORBIDDEN]


@pytest.mark.parametrize("resource", [name for name in FORBIDDEN if "/" in name])
def test_a_subresource_wildcard_covers_a_forbidden_one(resource):
    kind, subresource = resource.split("/")
    assert f"extra: {resource}" in faults(with_binding(rule(f"*/{subresource}")))
    assert f"extra: {resource}" in faults(with_binding(rule(f"{kind}/*")))


@pytest.mark.parametrize(
    "subject",
    [
        {"kind": "User", "name": "system:serviceaccount:kube-system:factory-agent"},
        {"kind": "Group", "name": "system:authenticated"},
        {"kind": "Group", "name": "system:serviceaccounts"},
        {"kind": "Group", "name": "system:serviceaccounts:kube-system"},
    ],
)
def test_a_binding_that_reaches_the_account_by_another_name_counts(subject):
    assert faults(with_binding(rule("secrets"), subject)) == ["extra: secrets"]


@pytest.mark.parametrize("kind", ["Role", "ClusterRole"])
def test_a_binding_in_one_namespace_counts(kind):
    assert faults(with_binding(rule("secrets"), kind=kind, binding="RoleBinding")) == ["extra: secrets"]


def test_a_binding_of_another_account_does_not_count():
    other = {"kind": "ServiceAccount", "name": ACCOUNT, "namespace": "ci-runner"}
    assert faults(with_binding(rule("secrets"), other)) == []


def test_a_role_whose_rules_are_elsewhere_is_a_fault():
    """The built-in view, edit and admin roles read pod logs."""
    objects = with_binding(rule("pods"))
    objects[-1]["roleRef"]["name"] = "view"
    assert faults(objects) == ["extra: a role that deploy/silhouette/ doesn't define"]
    objects = with_binding(rule("pods"))
    objects[-2]["aggregationRule"] = {"clusterRoleSelectors": []}
    assert faults(objects) == ["extra: an aggregated role, whose rules are not in the file"]
