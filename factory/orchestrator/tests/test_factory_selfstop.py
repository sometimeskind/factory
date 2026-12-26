"""The self-stop's match (#3475, #3697): a page in a namespace soon after a factory merge there
gets the merge as a lead on its item, and nothing is paused; and the manifests that say where
a path deploys. The alerts, namespaces and manifests are made up, but the last test's, which
reads the checkout's own."""

import asyncio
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
from test_factory_tick import FakeGitHub

from factory.orchestrator import selfstop
from factory.orchestrator.__main__ import tick
from factory.orchestrator.reconciler import apply
from factory.orchestrator.selfstop import Route

CFG = config()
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
