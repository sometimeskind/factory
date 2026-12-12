"""The satellite chain's reads (#3477): which of our images a digest PR pins, and the commit an
image was built from, read from ghcr through a fake. Digests and commits are made up."""

import json
import urllib.request

import pytest

from factory.orchestrator import chain
from factory.orchestrator.config import Chain, ChainImage

CHAIN = Chain(
    images=(
        ChainImage("music-pipeline", "sometimeskind/music-pipeline", "CI"),
        ChainImage("music-mcp", "sometimeskind/music-pipeline", "CI"),
        ChainImage("goimapnotify", "sometimeskind/homelab", "goimapnotify", "docker/goimapnotify/"),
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
