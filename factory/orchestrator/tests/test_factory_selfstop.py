"""The self-stop's match (#3475, #3697): a page in a namespace soon after a factory merge there
gets the merge as a lead on its item, and nothing is paused; and the manifests that say where
a path deploys. The alerts, namespaces and manifests are made up, but the last test's, which
reads the checkout's own."""

import asyncio
import dataclasses
from datetime import timedelta
from pathlib import Path

import pytest
from helpers_factory import (
    HOMELAB,
    MUSIC,
    NEW_HEAD,
    NOW,
    FakeBoard,
    config,
    homelab_tree_only,
    merged,
    pr,
    pr_item,
)
from test_factory_closes_on import OnePr
from test_factory_tick import FakeGitHub

from factory.orchestrator import selfstop
from factory.orchestrator.__main__ import tick
from factory.orchestrator.reconciler import apply
from factory.orchestrator.selfstop import Route

CFG = config()
CFG = dataclasses.replace(
    CFG,
    repos=(
        dataclasses.replace(CFG.repos[0], hand_applied=(("hetzner/", "hetzner"),), cluster_applied=(("helm/", "talos"), ("talos/", "talos"))),
        *CFG.repos[1:],
    ),
)
MERGED_AT = NOW - timedelta(hours=4)
REF = "0123456789abcdef"
ROUTES = (
    Route("kubernetes/", "argocd"),
    Route("kubernetes/immich/", "immich"),
    Route("kubernetes/apps/loki.yaml", "monitoring"),
)


def alert(namespace="immich", *, after=timedelta(minutes=30), item_id="alrt0001", ref=REF, is_open=True, alertname="KubePodCrashLooping", leads=None):
    """An alert-born assess item as the board's hook writes it (factory-board#34), written
    `after` the merge."""
    labels = {"alertname": alertname, "severity": "critical"}
    if namespace is not None:
        labels["namespace"] = namespace
    item = {
        "id": item_id, "assignee": "assess", "kind": "assess", "subject": f"alert {ref}", "key": f"alert:{ref}",
        "urgent": True, "held_by": None, "open": is_open, "reasons": ["alert"],
        "created_at": (MERGED_AT + after).isoformat(),
        "fields": {"kind": "assess", "issue": None, "pr": None, "alert": {"group_key": "made-up-group", "labels": labels}, "note": None},
    }
    if not is_open:
        item |= {"closed_at": (MERGED_AT + after + timedelta(minutes=5)).isoformat(), "resolution": "superseded", "result": {"cause": "alert-resolved"}}
    if leads is not None:
        item["leads"] = leads
    return item


def merge_item(**kw):
    """The merge item the reconciler closed as done on the merge."""
    return pr_item("merge", 12, item_id="mrg00001", is_open=False, resolution="done", **kw)


def landed(files=("kubernetes/immich/deployment.yaml",), number=12, **kw):
    return merged(number, merged_at=MERGED_AT, files=files, **kw)


def lead_of(number=12, namespace="immich"):
    return {"repo": HOMELAB, "number": number, "merged_at": MERGED_AT.isoformat(), "namespaces": [namespace]}


def stops(prs, items, known=ROUTES):
    return selfstop.decide(list(prs), list(items), known, CFG)


# --- the decision ---


def test_a_page_half_an_hour_after_a_factory_merge_in_its_namespace_records_it_as_a_lead():
    (action,) = stops([landed()], [merge_item(), alert()])
    assert (action.kind, action.repo, action.number, action.subject, action.item_id) == ("lead", HOMELAB, 12, "pr", "alrt0001")
    assert action.why == ("paged-after-merge", f"alert:{REF}")
    # The PR, its merge time and the namespace: no pause, no decision, no key of its own.
    assert action.item == lead_of()
    assert action.item_key is None
    # Once per page and PR: a page that lists the PR as a lead writes nothing again.
    assert stops([landed()], [merge_item(), alert(leads=[lead_of()])]) == []


def test_a_page_the_incident_stage_works_gets_the_lead_too():
    # homelab#4070: the board's setting picks the stage; the page is the same.
    page = {**alert(), "assignee": "incident", "kind": "incident"}
    (action,) = stops([landed()], [merge_item(), page])
    assert (action.kind, action.item_id, action.item) == ("lead", "alrt0001", lead_of())


def test_two_pages_on_one_merge_get_a_lead_each():
    actions = stops([landed()], [merge_item(), alert(after=timedelta(minutes=50), item_id="alrt0002", ref="f" * 16), alert()])
    assert sorted(action.item_id for action in actions) == ["alrt0001", "alrt0002"]
    assert len({action.key for action in actions}) == 2


def test_two_merges_before_one_page_are_two_leads_and_a_known_one_is_skipped():
    other = pr_item("merge", 13, item_id="mrg00002", is_open=False, resolution="done")
    actions = stops([landed(), landed(number=13)], [merge_item(), other, alert()])
    assert [action.item for action in actions] == [lead_of(), lead_of(13)]
    actions = stops([landed(), landed(number=13)], [merge_item(), other, alert(leads=[lead_of()])])
    assert [action.item for action in actions] == [lead_of(13)]


@pytest.mark.parametrize(
    "page",
    [
        alert(after=timedelta(hours=3)),
        alert(after=timedelta(hours=2, seconds=1)),
        alert("paperless"),
        alert(None),
        alert(after=-timedelta(minutes=10)),
    ],
    ids=["three-hours-later", "just-past-two-hours", "another-namespace", "no-namespace", "before-the-merge"],
)
def test_a_page_too_late_elsewhere_or_before_the_merge_does_nothing(page):
    assert stops([landed()], [merge_item(), page]) == []


def test_a_page_at_two_hours_still_gets_the_lead_and_a_closed_one_none():
    assert len(stops([landed()], [merge_item(), alert(after=timedelta(hours=2))])) == 1
    # The board leaves a closed item as it is: nothing to record.
    assert stops([landed()], [merge_item(), alert(is_open=False)]) == []


@pytest.mark.parametrize(
    "items",
    [
        [],
        [pr_item("merge", 12, item_id="mrg00001", is_open=False, resolution="superseded")],
        [pr_item("merge", 12, item_id="mrg00001", is_open=False, resolution="done", head_sha=NEW_HEAD)],
        [pr_item("review", 12, is_open=False, resolution="done")],
    ],
    ids=["no-merge-item", "superseded", "another-head", "only-a-review"],
)
def test_a_merge_the_factory_did_not_make_does_nothing(items):
    assert stops([landed()], [*items, alert()]) == []


def test_an_open_merge_item_on_the_merged_head_is_the_factory_s_merge():
    # The pass that sees the merge closes the item as done; the page may come in that pass.
    assert len(stops([landed()], [pr_item("merge", 12, item_id="mrg00001"), alert()])) == 1


@pytest.mark.parametrize(
    "files",
    [("docs/immich.md",), ("kubernetes/immich/README.md",), ("talos/immich.yaml",), ("kubernetes/apps/loki.yaml",)],
    ids=["outside-kubernetes", "markdown", "talos", "another-application"],
)
def test_a_merge_that_deploys_nothing_to_the_namespace_does_nothing(files):
    assert stops([landed(files=files)], [merge_item(), alert()]) == []


def test_the_root_application_takes_a_path_no_other_claims():
    assert len(stops([landed(files=("kubernetes/kustomization.yaml",))], [merge_item(), alert("argocd")])) == 1
    assert len(stops([landed(files=("kubernetes/apps/loki.yaml",))], [merge_item(), alert("monitoring")])) == 1


def test_a_satellite_s_merge_and_an_open_pr_do_nothing():
    satellite = merged(12, repo=MUSIC, merged_at=MERGED_AT, files=("kubernetes/immich/deployment.yaml",))
    assert stops([satellite], [pr_item("merge", 12, repo=MUSIC, is_open=False), alert()]) == []
    still_open = pr(12, files=("kubernetes/immich/deployment.yaml",))
    assert stops([still_open], [pr_item("merge", 12, item_id="mrg00001"), alert()]) == []


def test_no_page_no_lead():
    assert stops([landed()], [merge_item()]) == []


# --- the operator's apply (homelab#4571) ---

# The apply is marked done when `landed`'s merge would be, so `alert()` is half an hour after it
# and `lead_of()` has its time; the PR itself merged a day before.
APPLIED_AT = MERGED_AT


def applied_pr(files=("talos/cluster.tf",), number=12, **kw):
    kw.setdefault("merged_at", APPLIED_AT - timedelta(days=1))
    return merged(number, files=files, **kw)


def apply_item(number=12, *, resolution="done", module="talos", repo=HOMELAB, closed_at=APPLIED_AT, item_id="appl0001"):
    """The operator's terraform-apply item as the board lists it; open when `resolution` is None."""
    item = {
        "id": item_id, "assignee": "operator", "kind": "terraform-apply", "subject": f"issue {HOMELAB}#101", "held_by": None,
        "key": f"apply:{repo.split('/')[-1]}:{number}:{module}", "open": resolution is None,
        "created_at": (APPLIED_AT - timedelta(days=1)).isoformat(),
        "fields": {"kind": "terraform-apply", "module": module, "pr": {"repo": repo, "number": number}},
    }
    if resolution is not None:
        item |= {"closed_at": closed_at.isoformat(), "resolution": resolution, "result": None}
    return item


@pytest.mark.parametrize("namespace", ["immich", "kube-system", "paperless"])
def test_a_talos_change_applied_half_an_hour_before_a_page_is_a_lead_in_any_namespace(namespace):
    # Merged a day earlier, and by hand: the apply is what counts, and its time is the lead's.
    (action,) = stops([applied_pr()], [apply_item(), alert(namespace)])
    assert (action.kind, action.number, action.item_id) == ("lead", 12, "alrt0001")
    assert action.why == ("paged-after-apply", f"alert:{REF}")
    assert action.item == lead_of(namespace=namespace)
    assert stops([applied_pr()], [apply_item(), alert(namespace, leads=[lead_of(namespace=namespace)])]) == []


@pytest.mark.parametrize(
    ("path", "namespace", "leads"),
    [
        ("helm/cilium-values.yaml", "kube-system", 1),
        ("helm/cilium-values.yaml", "argocd", 0),
        ("helm/cilium-values.yaml", "immich", 0),
        ("helm/argocd-values.yaml", "argocd", 1),
        ("helm/argocd-values.yaml", "kube-system", 0),
        ("helm/README.md", "kube-system", 0),
        ("talos/README.md", "immich", 0),
    ],
)
def test_a_helm_change_is_a_lead_in_its_charts_namespace_only(path, namespace, leads):
    assert len(stops([applied_pr((path,))], [apply_item(), alert(namespace)])) == leads


@pytest.mark.parametrize(
    "item",
    [
        apply_item(resolution=None),
        apply_item(resolution="rejected"),
        apply_item(resolution="superseded"),
        apply_item(closed_at=APPLIED_AT - timedelta(hours=1, minutes=30, seconds=1)),
        apply_item(closed_at=APPLIED_AT + timedelta(minutes=31)),
        apply_item(module="hetzner"),
        apply_item(number=13),
        apply_item(repo=MUSIC),
    ],
    ids=["open", "rejected", "superseded", "over-two-hours-before", "after-the-page", "a-hand-applied-module", "another-pr", "another-repo"],
)
def test_an_apply_that_did_not_just_go_live_is_no_lead(item):
    assert stops([applied_pr()], [item, alert()]) == []


def test_an_apply_two_hours_before_the_page_still_counts_and_a_page_with_no_namespace_never():
    assert len(stops([applied_pr()], [apply_item(closed_at=APPLIED_AT - timedelta(hours=1, minutes=30)), alert()])) == 1
    assert stops([applied_pr()], [apply_item(), alert(None)]) == []


def test_a_kubernetes_path_of_an_applied_pr_keeps_its_namespace_timed_from_the_apply():
    change = applied_pr(("helm/cilium-values.yaml", "kubernetes/immich/deployment.yaml"))
    assert [action.item for action in stops([change], [apply_item(), alert()])] == [lead_of()]
    assert stops([change], [apply_item(), alert("paperless")]) == []


def test_a_pr_that_matches_by_merge_and_by_apply_is_listed_once_with_the_applys_time():
    files = ("talos/cluster.tf", "kubernetes/immich/deployment.yaml")
    change = applied_pr(files, merged_at=APPLIED_AT - timedelta(minutes=20))
    (action,) = stops([change], [merge_item(), apply_item(), alert()])
    assert action.item == lead_of()
    # Before the apply, what the merge synced is a lead as for any factory merge.
    (action,) = stops([change], [merge_item(), apply_item(resolution=None), alert()])
    assert action.why[0] == "paged-after-merge" and action.item["merged_at"] == change.merged_at.isoformat()


def test_the_tick_asks_for_a_pr_applied_after_it_left_the_reads_window(tmp_path):
    old = applied_pr(merged_at=APPLIED_AT - timedelta(days=5))

    def leads_of(items, ones):
        board, github = FakeBoard(pipeline=items), OnePr(ones=ones)
        assert asyncio.run(tick(CFG, github, board, NOW, tmp_path / "seen.json", checkout=tmp_path / "none")) == 0
        return github.read_ones, board.leads

    assert leads_of([apply_item(), alert()], [old]) == ([(HOMELAB, 12)], [("alrt0001", lead_of())])
    # Nothing is asked for a page that lists it, or an apply that no page came soon after.
    assert leads_of([apply_item(), alert(leads=[lead_of()])], [old]) == ([], [])
    assert leads_of([apply_item(), alert(after=timedelta(hours=3))], [old]) == ([], [])
    # GitHub does not answer: no lead in this pass, and the pass does not fail.
    assert leads_of([apply_item(), alert()], []) == ([(HOMELAB, 12)], [])


# --- the write ---


def test_the_lead_is_recorded_on_the_page_and_nothing_is_paused():
    board = FakeBoard()
    written, errors = asyncio.run(apply(stops([landed()], [merge_item(), alert()]), board, write=True))
    assert (written, errors) == (1, []) and board.calls == ["record_lead"]
    assert board.leads == [("alrt0001", lead_of())]
    assert board.pauses == [] and board.operator_writes == []


def test_a_refused_lead_is_an_error_and_pauses_nothing():
    board = FakeBoard(refuse={"lead"})
    written, errors = asyncio.run(apply(stops([landed()], [merge_item(), alert()]), board, write=True))
    assert written == 0 and len(errors) == 1 and board.pauses == [] and board.leads == []


# --- the manifests ---


ROOT_APP = """\
---
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: cluster
  namespace: argocd
spec:
  project: root
  source:
    repoURL: git@github.com:sometimeskind/homelab
    targetRevision: trunk
    path: kubernetes
    kustomize: {}
  destination:
    server: https://kubernetes.default.svc
    namespace: argocd
"""

APPSET = """\
---
apiVersion: argoproj.io/v1alpha1
kind: ApplicationSet
metadata:
  name: apps
  namespace: argocd
spec:
  goTemplate: true
  generators:
  - list:
      elements:
      - name: immich
        namespace: immich
      - name: navidrome
        namespace: music
  template:
    metadata:
      name: '{{.name}}'
      namespace: argocd
    spec:
      project: '{{.name}}'
      source:
        repoURL: git@github.com:sometimeskind/homelab
        targetRevision: trunk
        path: 'kubernetes/{{.name}}'
      destination:
        server: https://kubernetes.default.svc
        namespace: '{{.namespace}}'
      syncPolicy:
        syncOptions:
        - CreateNamespace=true
  templatePatch: |
    {{- if eq .name "immich" }}
    spec:
      destination:
        namespace: decoy
    {{- end }}
"""

CHARTS = """\
---
# A chart from elsewhere, with its values inline.
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: loki
  namespace: argocd
spec:
  project: loki
  source:
    repoURL: https://charts.example.invalid
    chart: loki
    helm:
      values: |
        destination:
          namespace: decoy
        path: kubernetes/decoy

        # a comment in the values
  destination:
    server: https://kubernetes.default.svc
    namespace: monitoring
---
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: two-sources
  namespace: argocd
spec:
  sources:
  - repoURL: https://charts.example.invalid
    chart: thing
  - repoURL: "https://github.com/sometimeskind/homelab.git"
    path: kubernetes/thing-values/
  destination:
    namespace: thing  # its own
"""

# An entry less indented than the mapping before it: the reader gives up on the file.
BROKEN = """\
apiVersion: argoproj.io/v1alpha1
kind: Application
spec:
    destination:
      namespace: broken
  source: {}
"""

NOT_ARGO = """\
apiVersion: v1
kind: ConfigMap
metadata:
  namespace: decoy
"""


@pytest.fixture
def checkout(tmp_path):
    for where, text in [
        ("kubernetes/argocd-bootstrap/app.yaml", ROOT_APP),
        ("kubernetes/apps/appset.yaml", APPSET),
        ("kubernetes/apps/charts.yaml", CHARTS),
        ("kubernetes/apps/broken.yaml", BROKEN),
        ("kubernetes/decoy/config.yaml", NOT_ARGO),
    ]:
        path = tmp_path / where
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


@pytest.mark.parametrize(
    ("path", "namespaces"),
    [
        ("kubernetes/immich/deployment.yaml", {"immich"}),
        ("kubernetes/navidrome/files/config.toml", {"music"}),
        ("kubernetes/apps/charts.yaml", {"monitoring", "thing"}),
        ("kubernetes/thing-values/values.yaml", {"thing"}),
        ("kubernetes/kustomization.yaml", {"argocd"}),
        ("kubernetes/apps/appset.yaml", {"argocd"}),
        ("kubernetes/argocd-bootstrap/app.yaml", {"argocd"}),
        ("kubernetes/apps/broken.yaml", {"argocd"}),
        ("kubernetes/decoy/config.yaml", {"argocd"}),
        ("kubernetes/immich/README.md", set()),
        ("talos/immich.yaml", set()),
    ],
)
def test_each_path_goes_to_its_applications_destination(checkout, path, namespaces):
    assert selfstop.namespaces_of(path, selfstop.routes(checkout)) == namespaces


def test_nothing_in_a_block_scalar_or_an_unreadable_file_is_a_route(checkout):
    found = selfstop.routes(checkout)
    assert found and not [route for route in found if route.namespace in ("decoy", "broken")]


def test_a_checkout_without_manifests_has_no_route(tmp_path):
    assert selfstop.routes(tmp_path) == ()


def test_the_tick_reads_the_checkout_s_manifests_only_when_a_page_is_listed(checkout, tmp_path):
    board = FakeBoard(pipeline=[merge_item(), alert()])
    github = FakeGitHub([], [landed()])
    assert asyncio.run(tick(CFG, github, board, NOW, tmp_path / "seen.json", checkout=checkout)) == 0
    assert board.calls == ["record_lead"] and board.leads == [("alrt0001", lead_of())] and board.pauses == []
    quiet = FakeBoard(pipeline=[merge_item()])
    assert asyncio.run(tick(CFG, FakeGitHub([], [landed()]), quiet, NOW, tmp_path / "seen.json", checkout=tmp_path / "none")) == 0
    assert quiet.leads == [] and quiet.pauses == []


@homelab_tree_only
@pytest.mark.parametrize(
    ("path", "namespace"),
    [
        ("kubernetes/immich/kustomization.yaml", "immich"),
        ("kubernetes/navidrome/kustomization.yaml", "music"),
        ("kubernetes/apps/loki.yaml", "monitoring"),
        ("kubernetes/kustomization.yaml", "argocd"),
    ],
)
def test_the_checkout_s_own_manifests_route_its_paths(path, namespace):
    assert selfstop.namespaces_of(path, selfstop.routes()) == {namespace}


def test_the_homelab_checkout_is_the_one_the_tick_names():
    # The program runs from sometimeskind/factory, so the tick names homelab's checkout
    # (homelab#3254); without it, the tree the program sits in.
    assert selfstop.homelab_checkout({"FACTORY_HOMELAB_CHECKOUT": "/src/homelab-factory"}) == Path("/src/homelab-factory")
    assert selfstop.homelab_checkout({}) == Path(selfstop.__file__).resolve().parents[2]
