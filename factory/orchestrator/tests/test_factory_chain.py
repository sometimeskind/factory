"""The satellite chain's reads (#3477): which of our images a digest PR pins, and the commit an
image was built from, read from ghcr through a fake. Digests and commits are made up."""

import dataclasses
import json
import urllib.request
from datetime import timedelta

import pytest
from helpers_factory import HOMELAB, MUSIC, NOW, config, merged, pr, pr_item

from factory.orchestrator import chain
from factory.orchestrator.config import Chain, ChainImage
from factory.orchestrator.github import BUILD_FAILED, BUILDING, BUILT, NO_BUILD

CHAIN = Chain(
    images=(
        ChainImage("music-pipeline", "sometimeskind/music-pipeline", "CI"),
        ChainImage("music-mcp", "sometimeskind/music-pipeline", "CI"),
        ChainImage("goimapnotify", "sometimeskind/homelab", "goimapnotify", "docker/goimapnotify/"),
        ChainImage("a-ci-image", "sometimeskind/music-pipeline", "CI image", chained=False),
    ),
    outside=("proton-bridge",),
)
DIGEST = "sha256:" + "1" * 64
OTHER = "sha256:" + "2" * 64
IMAGE = "sha256:" + "3" * 64
CONFIG = "sha256:" + "4" * 64
REVISION = "d" * 40
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


# ---- pins ----


def test_a_pin_of_a_chained_image_is_found_with_or_without_its_tag():
    text = "\n".join([
        f"        image: ghcr.io/sometimeskind/music-mcp:latest@{DIGEST}",
        f"        image: ghcr.io/sometimeskind/music-pipeline@{OTHER}",
    ])
    assert chain.pins(text, CHAIN) == {("music-mcp", DIGEST), ("music-pipeline", OTHER)}


@pytest.mark.parametrize(
    "line",
    [
        # Outside the chain, not in its table, or another registry's.
        f"image: ghcr.io/sometimeskind/proton-bridge:3.27.2@{DIGEST}",
        f"image: ghcr.io/sometimeskind/prins.id:sha-abc0f43@{DIGEST}",
        # In the table for its attestation alone (homelab#4835).
        f"image: ghcr.io/sometimeskind/a-ci-image:latest@{DIGEST}",
        f"image: docker.io/sometimeskind/music-mcp@{DIGEST}",
        f"image: ghcr.io/someone-else/music-mcp@{DIGEST}",
        # A tag alone pins no digest.
        "image: ghcr.io/sometimeskind/music-mcp:latest",
    ],
)
def test_anything_else_pins_nothing(line):
    assert chain.pins(line, CHAIN) == set()


def test_the_added_lines_of_a_diff_are_where_its_new_pins_are():
    files = [
        {"filename": "kubernetes/music-mcp/music-mcp.yaml", "patch": "\n".join([
            "@@ -46 +46 @@ spec:",
            f"-        image: ghcr.io/sometimeskind/music-mcp:latest@{OTHER}",
            f"+        image: ghcr.io/sometimeskind/music-mcp:latest@{DIGEST}",
        ])},
        {"filename": "a-binary.png"},
    ]
    assert chain.pins(chain.added_lines(files), CHAIN) == {("music-mcp", DIGEST)}


# ---- the revision label ----


class FakeRegistry:
    """ghcr as the read meets it: a token, the manifests and the config blobs, by URL."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, url, headers):
        self.calls.append((url, headers))
        status, body = self.answers.get(url.split("?")[0], (404, b""))
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def registry(manifest=None, labels=None, **more):
    base = "https://ghcr.io/v2/sometimeskind/music-mcp"
    answers = {
        "https://ghcr.io/token": (200, {"token": "an-anonymous-token"}),
        f"{base}/manifests/{DIGEST}": (200, manifest if manifest is not None else {
            "mediaType": INDEX,
            "manifests": [
                {"mediaType": MANIFEST, "digest": IMAGE, "platform": {"os": "linux", "architecture": "amd64"}},
                {"mediaType": MANIFEST, "digest": OTHER, "platform": {"os": "unknown", "architecture": "unknown"}},
            ],
        }),
        f"{base}/manifests/{IMAGE}": (200, {"mediaType": MANIFEST, "config": {"digest": CONFIG}}),
        f"{base}/blobs/{CONFIG}": (200, {"config": {"Labels": labels if labels is not None else {chain.REVISION_LABEL: REVISION}}}),
    }
    answers.update(more)
    return FakeRegistry(answers)


def test_the_revision_is_read_through_an_index_to_pilots_platform_and_its_config():
    fetch = registry()
    assert chain.revision("ghcr.io/sometimeskind", "music-mcp", DIGEST, fetch) == REVISION
    urls = [url for url, _ in fetch.calls]
    assert urls == [
        "https://ghcr.io/token?scope=repository%3Asometimeskind%2Fmusic-mcp%3Apull&service=ghcr.io",
        f"https://ghcr.io/v2/sometimeskind/music-mcp/manifests/{DIGEST}",
        f"https://ghcr.io/v2/sometimeskind/music-mcp/manifests/{IMAGE}",
        f"https://ghcr.io/v2/sometimeskind/music-mcp/blobs/{CONFIG}",
    ]
    # The anonymous token, and no other credential, on every registry request.
    assert fetch.calls[0][1] == {}
    assert all(headers["Authorization"] == "Bearer an-anonymous-token" for _, headers in fetch.calls[1:])


def test_an_image_manifest_is_read_without_an_index():
    fetch = registry({"mediaType": MANIFEST, "config": {"digest": CONFIG}})
    assert chain.revision("ghcr.io/sometimeskind", "music-mcp", DIGEST, fetch) == REVISION
    assert len(fetch.calls) == 3


def test_an_index_with_one_image_and_its_attestation_needs_no_platform_match():
    fetch = registry({"manifests": [
        {"mediaType": MANIFEST, "digest": IMAGE, "platform": {"os": "linux", "architecture": "arm64"}},
        {"mediaType": MANIFEST, "digest": OTHER, "platform": {"os": "unknown", "architecture": "unknown"}},
    ]})
    assert chain.revision("ghcr.io/sometimeskind", "music-mcp", DIGEST, fetch) == REVISION


@pytest.mark.parametrize(
    "fetch",
    [
        # ghcr gave no token, or did not answer.
        registry(**{"https://ghcr.io/token": (200, {})}),
        registry(**{"https://ghcr.io/token": (0, b"")}),
        # The manifest is not there, or not JSON.
        registry(**{f"https://ghcr.io/v2/sometimeskind/music-mcp/manifests/{DIGEST}": (404, b"")}),
        registry(**{f"https://ghcr.io/v2/sometimeskind/music-mcp/manifests/{DIGEST}": (200, b"not json")}),
        # Two platforms and none of them pilot's: which one was built is not known.
        registry({"manifests": [
            {"mediaType": MANIFEST, "digest": IMAGE, "platform": {"os": "linux", "architecture": "arm64"}},
            {"mediaType": MANIFEST, "digest": OTHER, "platform": {"os": "linux", "architecture": "s390x"}},
        ]}),
        # No label, one that is no full commit, or no labels at all.
        registry(labels={}),
        registry(labels={chain.REVISION_LABEL: "main"}),
        registry(labels={chain.REVISION_LABEL: REVISION[:12]}),
        registry(**{f"https://ghcr.io/v2/sometimeskind/music-mcp/blobs/{CONFIG}": (200, {"config": {}})}),
    ],
)
def test_no_full_revision_is_none(fetch):
    assert chain.revision("ghcr.io/sometimeskind", "music-mcp", DIGEST, fetch) is None


def test_a_digest_that_is_not_one_is_never_asked_for():
    fetch = registry()
    assert chain.revision("ghcr.io/sometimeskind", "music-mcp", "sha256:../../token", fetch) is None
    assert fetch.calls == []


def test_the_token_is_not_sent_to_the_storage_a_blob_redirects_to():
    handler = chain._DropAuthOnRedirect()
    request = urllib.request.Request(
        f"https://ghcr.io/v2/sometimeskind/music-mcp/blobs/{CONFIG}", headers={"Authorization": "Bearer an-anonymous-token"}
    )
    elsewhere = handler.redirect_request(request, None, 307, "Temporary Redirect", {}, "https://storage.invalid/blob")
    assert not elsewhere.has_header("Authorization")
    same = handler.redirect_request(request, None, 307, "Temporary Redirect", {}, "https://ghcr.io/v2/elsewhere")
    assert same.get_header("Authorization") == "Bearer an-anonymous-token"


# ---- the link (#3978) ----

LINKED = config(chain=CHAIN)
EARLY, LATE = "e" * 40, "f" * 40


class Reader:
    """GitHub as the link reads it: a digest PR's files by number, whether a revision includes
    a merge by (merge, revision), a build by (merge, workflow). What was asked is kept."""

    def __init__(self, files=None, includes=None, builds=None):
        self.files, self.included, self.builds, self.asked = files or {}, includes or {}, builds or {}, []

    def pr_files(self, repo, number):
        self.asked.append(("files", number))
        return self.files.get(number)

    def includes(self, repo, commit, later):
        self.asked.append(("includes", repo, commit, later))
        return self.included.get((commit, later))

    def build(self, repo, sha, workflow):
        self.asked.append(("build", repo, sha, workflow))
        return self.builds.get((sha, workflow))


def labelled(revisions):
    """ghcr for the link: each digest's image manifest names a config whose revision label is
    `revisions[digest]`. The URLs asked are kept in `calls`."""
    calls = []

    def fetch(url, headers):
        calls.append(url)
        path = url.split("?")[0]
        if path == "https://ghcr.io/token":
            return 200, json.dumps({"token": "an-anonymous-token"}).encode()
        digest = path.rsplit("/", 1)[1]
        if "/manifests/" in path:
            return 200, json.dumps({"mediaType": MANIFEST, "config": {"digest": digest}}).encode()
        return 200, json.dumps({"config": {"Labels": {chain.REVISION_LABEL: revisions[digest]}}}).encode()

    fetch.calls = calls
    return fetch


def source(number, sha, hours_ago):
    """A merged music-pipeline PR at `sha`: every merge there builds its two images."""
    return dataclasses.replace(merged(number, repo=MUSIC, merged_at=NOW - timedelta(hours=hours_ago)), merge_sha=sha)


def digest_files(image="music-pipeline", digest=DIGEST):
    return [{"filename": f"kubernetes/{image}/{image}.yaml", "patch": "\n".join([
        "@@ -20 +20 @@ spec:",
        f"-        image: ghcr.io/sometimeskind/{image}@{OTHER}",
        f"+        image: ghcr.io/sometimeskind/{image}@{digest}",
    ])}]


def renovate(number=30, *, state="open", **kw):
    kw.setdefault("files", ("kubernetes/music-pipeline/music-pipeline.yaml",))
    if state == "merged":
        return merged(number, author="app/renovate", **kw)
    return pr(number, author="app/renovate", **kw)


def test_a_digest_prs_pinned_revision_carries_the_earlier_and_the_same_merge(tmp_path):
    # One digest PR carrying two merges: its pin was built from the later one.
    early, late = source(7, EARLY, 2), source(8, LATE, 1)
    github = Reader(files={30: digest_files()}, includes={(EARLY, LATE): True, (LATE, LATE): True})
    links = chain.read([early, late, renovate()], [], LINKED, github, tmp_path / chain.CHAIN_FILE, fetch=labelled({DIGEST: LATE}))
    assert links.carriers == {(MUSIC, 7): ((HOMELAB, 30),), (MUSIC, 8): ((HOMELAB, 30),)}
    assert links.builds == {} and links.errors == []
    assert ("includes", MUSIC, EARLY, LATE) in github.asked and ("includes", MUSIC, LATE, LATE) in github.asked


def test_the_links_by_the_digest_pr_and_the_digest_prs_that_carry_one_of_some_merges():
    links = chain.Links(carriers={(MUSIC, 8): ((HOMELAB, 30),), (MUSIC, 7): ((HOMELAB, 30), (HOMELAB, 31))})
    assert links.merges() == {(HOMELAB, 30): ((MUSIC, 7), (MUSIC, 8)), (HOMELAB, 31): ((MUSIC, 7),)}
    assert links.with_carriers([(MUSIC, 8)]) == {(MUSIC, 8), (HOMELAB, 30)}
    # One no digest PR carries is itself alone.
    assert links.with_carriers([(HOMELAB, 12)]) == {(HOMELAB, 12)} and links.with_carriers([]) == frozenset()


def test_a_revision_before_the_merge_does_not_carry_it_and_the_merge_has_its_build_read(tmp_path):
    early, late = source(7, EARLY, 2), source(8, LATE, 1)
    github = Reader(files={30: digest_files()}, includes={(EARLY, EARLY): True, (LATE, EARLY): False}, builds={(LATE, "CI"): BUILT})
    links = chain.read([early, late, renovate()], [], LINKED, github, tmp_path / chain.CHAIN_FILE, fetch=labelled({DIGEST: EARLY}))
    assert links.carriers == {(MUSIC, 7): ((HOMELAB, 30),)}
    # The merge's two images are built by one workflow: one read.
    assert links.builds == {(MUSIC, 8): BUILT}
    assert [ask for ask in github.asked if ask[0] == "build"] == [("build", MUSIC, LATE, "CI")]


def test_a_pin_of_another_repos_image_carries_no_merge(tmp_path):
    github = Reader(files={30: digest_files("goimapnotify")}, builds={(LATE, "CI"): BUILT})
    links = chain.read([source(8, LATE, 1), renovate()], [], LINKED, github, tmp_path / chain.CHAIN_FILE, fetch=labelled({DIGEST: LATE}))
    assert links.carriers == {} and links.builds == {(MUSIC, 8): BUILT}
    assert not any(ask[0] == "includes" for ask in github.asked)


def test_a_digest_pr_merged_before_the_merge_or_closed_unmerged_is_not_read(tmp_path):
    before = renovate(30, state="merged", merged_at=NOW - timedelta(hours=3))
    closed = dataclasses.replace(renovate(31), state="closed")
    github = Reader(files={30: digest_files(), 31: digest_files()}, builds={(LATE, "CI"): BUILT})
    links = chain.read([source(8, LATE, 1), before, closed], [], LINKED, github, tmp_path / chain.CHAIN_FILE, fetch=labelled({}))
    assert links.carriers == {} and not any(ask[0] == "files" for ask in github.asked)


def test_what_cant_change_is_read_once_and_kept(tmp_path):
    path = tmp_path / chain.CHAIN_FILE
    prs = [source(7, EARLY, 2), source(8, LATE, 1), renovate()]
    github = Reader(files={30: digest_files()}, includes={(EARLY, LATE): True, (LATE, LATE): False}, builds={(LATE, "CI"): BUILT})
    fetch = labelled({DIGEST: LATE})
    first = chain.read(prs, [], LINKED, github, path, fetch=fetch)
    again = Reader()
    fetched = len(fetch.calls)
    second = chain.read(prs, [], LINKED, again, path, fetch=fetch)
    assert (second.carriers, second.builds) == (first.carriers, first.builds) == ({(MUSIC, 7): ((HOMELAB, 30),)}, {(MUSIC, 8): BUILT})
    # The head's pins, the digest's revision, both inclusions and the build: nothing asked again.
    assert again.asked == [] and len(fetch.calls) == fetched


def test_a_read_without_an_answer_counts_for_nothing_and_is_asked_again(tmp_path):
    path = tmp_path / chain.CHAIN_FILE
    prs = [source(8, LATE, 1), renovate()]
    github = Reader(files={30: digest_files()})
    links = chain.read(prs, [], LINKED, github, path, fetch=labelled({DIGEST: LATE}))
    # GitHub did not say whether the revision includes the merge, nor how the build went.
    assert links.carriers == {} and links.builds == {(MUSIC, 8): None}
    again = Reader()
    chain.read(prs, [], LINKED, again, path, fetch=labelled({DIGEST: LATE}))
    assert ("includes", MUSIC, LATE, LATE) in again.asked and ("build", MUSIC, LATE, "CI") in again.asked


def test_nothing_is_read_while_no_chained_merge_waits(tmp_path):
    # Its deploy check is on the board, or the merge builds no image of the chain.
    checked = pr_item("deploy-check", 8, repo=MUSIC)
    elsewhere = merged(12, files=("docker/proton-bridge/Dockerfile",))
    github = Reader(files={30: digest_files()})
    links = chain.read([source(8, LATE, 1), elsewhere, renovate()], [checked], LINKED, github, tmp_path / chain.CHAIN_FILE)
    assert (links.carriers, links.builds, github.asked) == ({}, {}, [])
    assert not (tmp_path / chain.CHAIN_FILE).exists()


def test_the_merges_that_wait_and_the_images_each_builds():
    homelab = merged(12, files=("docker/goimapnotify/Dockerfile", "kubernetes/goimapnotify/goimapnotify.yaml"))
    proton = merged(13, files=("docker/proton-bridge/Dockerfile",))
    assert [image.name for image in chain.images(homelab, LINKED)] == ["goimapnotify"]
    assert chain.images(proton, LINKED) == ()
    assert [image.name for image in chain.images(source(8, LATE, 1), LINKED)] == ["music-pipeline", "music-mcp"]
    assert chain.waiting([homelab, proton, source(8, LATE, 1), renovate()], [], LINKED) == [homelab, source(8, LATE, 1)]


@pytest.mark.parametrize(
    "found, build",
    [
        ([BUILT, BUILD_FAILED], BUILT),
        ([None, BUILDING], None),
        ([BUILDING, BUILD_FAILED], BUILDING),
        ([BUILD_FAILED, NO_BUILD], BUILD_FAILED),
        ([NO_BUILD, NO_BUILD], NO_BUILD),
    ],
)
def test_a_merges_build_from_its_workflows(found, build):
    assert chain.build_of(found) == build
