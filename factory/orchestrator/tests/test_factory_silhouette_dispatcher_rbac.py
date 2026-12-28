"""homelab#4663: what silhouette's factory-runs/factory-dispatcher may do. One Role in factory-runs
grants it what starting, watching, collecting and removing a run needs, no more and no less, and no
other binding reaches it.

It renders deploy/silhouette with `kubectl kustomize`, as ArgoCD does, and reads no cluster. So an
account whose file is in no kustomization is missing here too."""

import copy
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "silhouette"
ACCOUNT, NAMESPACE = "factory-dispatcher", "factory-runs"
USER = f"system:serviceaccount:{NAMESPACE}:{ACCOUNT}"
GROUPS = ("system:authenticated", "system:serviceaccounts", f"system:serviceaccounts:{NAMESPACE}")

# (namespace, API group, resource, verb)
NEEDED = {
    (NAMESPACE, "", resource, verb)
    for resource, verbs in {
        "pods": ("get", "list", "watch", "create", "delete"),
        "pods/exec": ("get", "create"),
        "secrets": ("create", "update", "delete"),
    }.items()
    for verb in verbs
}


@pytest.fixture(scope="module")
def rendered():
    done = subprocess.run(
        ["kubectl", "kustomize", str(DEPLOY)], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    docs = [doc for doc in yaml.safe_load_all(done.stdout) if doc]
    return [o for doc in docs for o in (doc["items"] if doc["kind"].endswith("List") else [doc])]


def name_of(o):
    return o["metadata"]["name"]


def namespace_of(o):
    return o["metadata"].get("namespace")


def reaches(subject):
    """Whether a binding's subject is the account: by name, as a user, or in a group that holds it."""
    kind, name = subject.get("kind"), subject.get("name")
    if kind == "ServiceAccount":
        return (name, subject.get("namespace")) == (ACCOUNT, NAMESPACE)
    return (kind == "User" and name == USER) or (kind == "Group" and name in GROUPS)


def bindings(objects):
    return [
        o for o in objects
        if o["kind"] in ("ClusterRoleBinding", "RoleBinding")
        and any(reaches(subject) for subject in o.get("subjects") or [])
    ]


def granted(objects):
    """(namespace or None for cluster-wide, group, resource, verb) for everything the bindings grant
    the account, as the rules write it. A role whose rules are not in the files counts as all of
    them, and a rule for named objects only counts as another resource."""
    roles = {(o["kind"], namespace_of(o), name_of(o)): o for o in objects if o["kind"] in ("ClusterRole", "Role")}
    found = set()
    for binding in bindings(objects):
        namespace = namespace_of(binding) if binding["kind"] == "RoleBinding" else None
        ref = binding["roleRef"]
        role = roles.get((ref["kind"], namespace if ref["kind"] == "Role" else None, ref["name"]))
        if role is None or role.get("aggregationRule"):
            found.add((namespace, "*", "*", "*"))
            continue
        for rule in role.get("rules") or []:
            only = f" named {rule['resourceNames']}" if rule.get("resourceNames") else ""
            found |= {(namespace, "", url, verb) for url in rule.get("nonResourceURLs") or [] for verb in rule["verbs"]}
            found |= {
                (namespace, group, resource + only, verb)
                for group in rule.get("apiGroups") or []
                for resource in rule.get("resources") or []
                for verb in rule["verbs"]
            }
    return found


def faults(objects):
    """Where the account's grants differ from NEEDED through one Role in factory-runs, a line each."""
    bound = [(o["kind"], namespace_of(o), o["roleRef"]["kind"]) for o in bindings(objects)]
    found = [] if bound == [("RoleBinding", NAMESPACE, "Role")] else [f"bound by {bound}"]
    has = granted(objects)
    found += [f"may also {grant}" for grant in sorted(has - NEEDED, key=str)]
    found += [f"may not {grant}" for grant in sorted(NEEDED - has)]
    return found


def test_the_account_may_run_runs_and_no_more(rendered):
    assert faults(rendered) == []


def test_silhouette_syncs_the_account_and_no_token(rendered):
    (account,) = [o for o in rendered if o["kind"] == "ServiceAccount" and name_of(o) == ACCOUNT]
    assert namespace_of(account) == NAMESPACE
    assert account["automountServiceAccountToken"] is False
    assert not [o for o in rendered if o["kind"] == "Secret" and o.get("type") == "kubernetes.io/service-account-token"]
    pod_specs = [o["spec"]["template"]["spec"] for o in rendered if "template" in (o.get("spec") or {})]
    assert pod_specs
    assert not [spec for spec in pod_specs if spec.get("serviceAccountName") == ACCOUNT]


# --- The check itself -------------------------------------------------------------------------

OWN = {"kind": "ServiceAccount", "name": ACCOUNT, "namespace": NAMESPACE}
ALREADY = {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}


def with_binding(objects, subject=OWN, namespace=None, role_kind="ClusterRole", role="extra"):
    """The rendered objects and one more binding, of a role that grants nothing new. It is
    cluster-wide when it has no namespace."""
    place = {"namespace": namespace} if namespace else {}
    return [
        *objects,
        {"kind": role_kind, "metadata": {"name": "extra", **(place if role_kind == "Role" else {})}, "rules": [ALREADY]},
        {
            "kind": "RoleBinding" if namespace else "ClusterRoleBinding",
            "metadata": {"name": "extra", **place},
            "roleRef": {"kind": role_kind, "name": role},
            "subjects": [subject],
        },
    ]


def own_role(objects):
    (role,) = [o for o in objects if o["kind"] == "Role" and (namespace_of(o), name_of(o)) == (NAMESPACE, ACCOUNT)]
    return role


SUBJECTS = [OWN, {"kind": "User", "name": USER}, *({"kind": "Group", "name": name} for name in GROUPS)]


@pytest.mark.parametrize("subject", SUBJECTS, ids=lambda subject: subject["name"])
@pytest.mark.parametrize(
    ("namespace", "role_kind"),
    [(None, "ClusterRole"), ("argocd", "ClusterRole"), ("argocd", "Role"), (NAMESPACE, "ClusterRole"), (NAMESPACE, "Role")],
)
def test_a_second_binding_is_found(rendered, subject, namespace, role_kind):
    assert faults(with_binding(rendered, subject, namespace, role_kind))


@pytest.mark.parametrize("namespace", [None, "argocd"])
def test_the_only_binding_somewhere_else_is_found(rendered, namespace):
    """The account's own binding gone, and the same Role's rules bound outside factory-runs."""
    own = bindings(rendered)
    changed = with_binding([o for o in rendered if o not in own], namespace=namespace)
    changed[-2]["rules"] = own_role(rendered)["rules"]
    assert faults(changed)


def test_a_binding_of_another_account_does_not_count(rendered):
    others = [
        {**OWN, "namespace": "argocd"},
        {**OWN, "name": "default"},
        {"kind": "Group", "name": "system:serviceaccounts:argocd"},
    ]
    for other in others:
        assert faults(with_binding(rendered, other)) == []


def test_a_role_whose_rules_are_elsewhere_is_found(rendered):
    changed = with_binding(rendered, namespace=NAMESPACE, role="view")
    assert f"may also {(NAMESPACE, '*', '*', '*')}" in faults(changed)


@pytest.mark.parametrize(
    ("group", "resource", "verb"),
    [
        ("", "secrets", "get"),
        ("", "secrets", "list"),
        ("", "secrets", "watch"),
        ("", "secrets", "patch"),
        ("", "secrets", "deletecollection"),
        ("", "secrets", "*"),
        ("", "pods", "patch"),
        ("", "pods", "update"),
        ("", "pods", "*"),
        ("", "pods/log", "get"),
        ("", "pods/attach", "create"),
        ("", "pods/portforward", "create"),
        ("", "pods/ephemeralcontainers", "patch"),
        ("", "serviceaccounts/token", "create"),
        ("", "configmaps", "get"),
        ("", "*", "get"),
        ("", "pods/*", "get"),
        ("*", "pods", "get"),
        ("batch", "jobs", "create"),
        ("rbac.authorization.k8s.io", "rolebindings", "create"),
    ],
)
def test_one_more_grant_is_found(rendered, group, resource, verb):
    changed = copy.deepcopy(rendered)
    own_role(changed)["rules"].append({"apiGroups": [group], "resources": [resource], "verbs": [verb]})
    assert faults(changed) == [f"may also {(NAMESPACE, group, resource, verb)}"]


@pytest.mark.parametrize("grant", sorted(NEEDED), ids=lambda grant: f"{grant[2]}-{grant[3]}")
def test_a_missing_grant_is_found(rendered, grant):
    _, _, resource, verb = grant
    changed = copy.deepcopy(rendered)
    for rule in own_role(changed)["rules"]:
        if resource in rule["resources"]:
            rule["verbs"].remove(verb)
    assert faults(changed) == [f"may not {grant}"]


def test_a_grant_on_named_objects_only_is_found(rendered):
    changed = copy.deepcopy(rendered)
    for rule in own_role(changed)["rules"]:
        rule["resourceNames"] = ["one"]
    assert {f"may not {grant}" for grant in NEEDED} <= set(faults(changed))


def test_a_missing_account_is_found(rendered):
    own = bindings(rendered)
    assert faults([o for o in rendered if o not in own])
