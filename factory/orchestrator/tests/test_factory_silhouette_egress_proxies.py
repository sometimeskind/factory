"""homelab#4599: on silhouette each stage with an egress allowlist has one proxy in factory-runs,
with that stage's list and a fixed address of its own.

It renders deploy/silhouette/factory-runs with `kubectl kustomize`, as CI's Manifests job and
ArgoCD do, since the names and labels are kustomize's work. It reads no cluster."""

import ipaddress
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
RUNS = ROOT / "deploy" / "silhouette" / "factory-runs"
PROXY_LABEL = "factory.prins.id/proxy"
PORT = 3128
PINNED = re.compile(r"^ghcr\.io/sometimeskind/factory-egress-proxy:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")
# The part of the service range Kubernetes hands out last, so no other Service is given one of
# these addresses before its own Service exists.
STATIC_BAND = ipaddress.ip_network("10.96.0.0/24")
LISTED = sorted(path.parent.name for path in RUNS.glob("stages/*/allowlist.txt"))


def render(directory):
    done = subprocess.run(
        ["kubectl", "kustomize", str(directory)], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


@pytest.fixture(scope="module")
def rendered():
    return render(RUNS)


def of_kind(objects, kind):
    return {o["metadata"]["name"]: o for o in objects if o["kind"] == kind}


def faults(objects, stage, text):
    """What is wrong with one stage's proxy; empty when it is complete and has the list `text`."""
    name = f"egress-proxy-{stage}"
    deployment = of_kind(objects, "Deployment").get(name)
    service = of_kind(objects, "Service").get(name)
    if deployment is None or service is None:
        return [f"{stage}: no proxy Deployment or Service"]
    found = []
    template = deployment["spec"]["template"]
    pod = template["spec"]
    (container,) = pod["containers"]
    labels = template["metadata"]["labels"]
    if labels.get(PROXY_LABEL) != stage or deployment["spec"]["selector"]["matchLabels"].get(PROXY_LABEL) != stage:
        found.append(f"{stage}: the Deployment's pods are not labelled as this stage's")
    # The Service has to reach this Deployment's pods and no other's.
    reached = [
        o["metadata"]["name"]
        for o in of_kind(objects, "Deployment").values()
        if service["spec"]["selector"].items() <= o["spec"]["template"]["metadata"]["labels"].items()
    ]
    if reached != [name]:
        found.append(f"{stage}: the Service selects the pods of {reached}")
    if [(p["port"], p["targetPort"]) for p in service["spec"]["ports"]] != [(PORT, "proxy")]:
        found.append(f"{stage}: the Service's port")
    if f"--listen=0.0.0.0:{PORT}" not in container["args"]:
        found.append(f"{stage}: the proxy listens elsewhere")
    # The file the proxy reads, followed to its text.
    (path,) = [a.split("=", 1)[1] for a in container["args"] if a.startswith("--allowlist=")]
    directory, _, key = path.rpartition("/")
    volumes = {v["name"]: v for v in pod["volumes"]}
    (mount,) = [m for m in container["volumeMounts"] if m["mountPath"] == directory]
    config = of_kind(objects, "ConfigMap").get(volumes[mount["name"]]["configMap"]["name"])
    if config is None or config["data"].get(key) != text:
        found.append(f"{stage}: the proxy does not read this stage's list")
    return found


def list_of(stage):
    return (RUNS / "stages" / stage / "allowlist.txt").read_text()


def test_every_stage_of_the_factory_has_a_list():
    stages = {tomllib.loads(p.read_text()).get("name", p.parent.name) for p in (ROOT / "factory/stages").glob("*/stage.toml")}
    assert stages
    assert stages <= set(LISTED)


@pytest.mark.parametrize("stage", LISTED)
def test_a_listed_stage_has_its_proxy_with_its_own_list(rendered, stage):
    assert faults(rendered, stage, list_of(stage)) == []


@pytest.mark.parametrize("stage", LISTED)
def test_each_list_names_its_stage(stage):
    """The lists of some stages differ in their comments only, so a mix-up shows here."""
    assert list_of(stage).startswith(f"# The {stage} stage's allowlist ")


@pytest.mark.parametrize("stage", ["assess", "health", "postmortem"])
def test_a_stage_that_reads_the_cluster_reaches_its_api_server(stage):
    """homelab#4674, homelab#4726: a health and a postmortem run have read-only kubectl, as an
    assess run has."""
    assert tomllib.loads((ROOT / "factory" / "stages" / stage / "stage.toml").read_text())["kubectl"] is True
    assert "[fd00:0:0:11::32]:6443" in list_of(stage).splitlines()


@pytest.mark.parametrize("server", ["192.168.11.32:6443", "[fd00:0:0:11::32]:6443"])
def test_a_deploy_check_run_reaches_the_home_api_server_by_either_address(server):
    """homelab#4919: a deploy-check pod's kubeconfig names the IPv4 address, pilot's the IPv6 one."""
    assert server in list_of("deploy-check").splitlines()


def test_there_is_no_proxy_without_a_list(rendered):
    want = {f"egress-proxy-{stage}" for stage in LISTED}
    assert set(of_kind(rendered, "Deployment")) == set(of_kind(rendered, "Service")) == want


def test_each_proxy_has_a_fixed_address_of_its_own():
    services = [o for o in render(RUNS.parent) if o["kind"] == "Service"]
    fixed = [o["spec"]["clusterIP"] for o in services if o["spec"].get("clusterIP", "None") != "None"]
    assert len(fixed) == len(set(fixed))
    proxies = [o for o in services if o["metadata"]["name"].startswith("egress-proxy-")]
    assert len(proxies) == len(LISTED)
    for service in proxies:
        assert ipaddress.ip_address(service["spec"].get("clusterIP")) in STATIC_BAND


def test_the_proxies_are_unprivileged_pinned_and_not_labelled_as_runs(rendered):
    for deployment in of_kind(rendered, "Deployment").values():
        template = deployment["spec"]["template"]
        pod = template["spec"]
        (container,) = pod["containers"]
        assert pod["securityContext"]["runAsNonRoot"] is True
        assert pod["automountServiceAccountToken"] is False
        assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
        assert PINNED.match(container["image"])
        # What names a run's pod (README.md, "The two labels"): a proxy is none.
        assert not {"factory.prins.id/run", "factory.prins.id/stage"} & template["metadata"]["labels"].keys()


def test_the_readme_has_each_proxys_address(rendered):
    readme = (RUNS.parent / "README.md").read_text()
    for stage in LISTED:
        address = of_kind(rendered, "Service")[f"egress-proxy-{stage}"]["spec"]["clusterIP"]
        assert f"| `{stage}` | `{address}:{PORT}` |" in readme


# --- The check itself -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["Deployment", "Service"])
def test_a_missing_object_is_found(rendered, kind):
    left = [o for o in rendered if (o["kind"], o["metadata"]["name"]) != (kind, "egress-proxy-work")]
    assert faults(left, "work", list_of("work"))


def test_another_stages_list_is_found(rendered):
    assert faults(rendered, "work", list_of("plan"))
