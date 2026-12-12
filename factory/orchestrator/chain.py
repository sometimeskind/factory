"""The satellite chain's reads (#3477): which of our images a digest PR pins, and which commit
an image was built from.

A merge that builds one of our images (`config.Chain`) goes live through Renovate's digest PR
in homelab. Which merges a digest PR carries is read from the images it pins: each image's
config has the `org.opencontainers.image.revision` label that docker/metadata-action writes,
the commit the build ran on, and a merge is carried when that commit is the merge or a later
one of its repo (`GitHub.includes`). The label is read from ghcr.io with its anonymous pull
token, since the images are public: no credential here. A digest never changes what it
points at, so one answer a digest is enough; the caller keeps it.

Nothing here decides anything yet: the reconciler's side of the chain is the next change.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable

from .config import Chain

# The label docker/metadata-action sets to the commit the build ran on.
REVISION_LABEL = "org.opencontainers.image.revision"
# A full commit SHA: the only revision label the chain takes.
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# How long one registry request may take.
TIMEOUT_SECONDS = 20
# A manifest or an image config is small: a body past this is no answer.
BODY_MAX = 4 * 1024 * 1024
# The manifest types asked for: an index (several platforms, and the build's attestations) or
# one image's manifest, in OCI's spelling and Docker's.
_INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
_MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
_ACCEPT = ", ".join((*_INDEX_TYPES, *_MANIFEST_TYPES))
# The platform whose manifest is read from an index when it has several: pilot's.
_PLATFORM = ("linux", "amd64")

# One GET: the URL and the request's headers in, the status and the body out. The status is 0
# when no answer came.
Fetch = Callable[[str, dict[str, str]], tuple[int, bytes]]


class _DropAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """ghcr answers a blob with a redirect to its storage: the pull token is not sent there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_DropAuthOnRedirect)


def _fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers=headers)
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read(BODY_MAX + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, b""


def pins(text: str, chain: Chain) -> set[tuple[str, str]]:
    """The images of the chain's table a text pins, as (image, `sha256:<hex>`): every
    `<registry>/<image>[:<tag>]@sha256:<hex>` in it whose image is in the table. Read from the
    lines a digest PR's diff adds, or from a manifest; an image outside the table or another
    registry's counts for nothing."""
    names = {image.name for image in chain.images}
    found = set()
    pattern = re.compile(rf"{re.escape(chain.registry)}/([a-z0-9][a-z0-9._-]*)(?::[A-Za-z0-9_][A-Za-z0-9._-]*)?@(sha256:[0-9a-f]{{64}})")
    for image, digest in pattern.findall(text):
        if image in names:
            found.add((image, digest))
    return found


def added_lines(files: Iterable[dict]) -> str:
    """The lines a diff adds, as REST's `compare` or `pulls/<n>/files` lists its files
    (`patch`), one a line: where a digest PR's new pins are."""
    lines = []
    for entry in files:
        patch = entry.get("patch")
        if not isinstance(patch, str):
            continue
        lines += [line[1:] for line in patch.split("\n") if line.startswith("+") and not line.startswith("+++")]
    return "\n".join(lines)


def _json(status: int, body: bytes) -> dict | None:
    if status != 200 or len(body) > BODY_MAX:
        return None
    try:
        found = json.loads(body)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _platform_manifest(index: dict) -> str | None:
    """The digest of the image manifest an index points at: pilot's platform's, or the only
    one there is. An attestation (platform `unknown`) is no image."""
    images = []
    for entry in index.get("manifests") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("digest"), str):
            continue
        platform = entry.get("platform") or {}
        if platform.get("os") == "unknown" or entry.get("mediaType") not in _MANIFEST_TYPES:
            continue
        images.append((platform.get("os"), platform.get("architecture"), entry["digest"]))
    for os_name, architecture, digest in images:
        if (os_name, architecture) == _PLATFORM:
            return digest
    return images[0][2] if len(images) == 1 else None


def revision(registry: str, image: str, digest: str, fetch: Fetch = _fetch) -> str | None:
    """The commit an image was built from: the `org.opencontainers.image.revision` label of
    `<registry>/<image>@<digest>`'s config, read with ghcr's anonymous pull token. None when
    ghcr did not answer, or the image has no such label or one that is not a full commit SHA:
    the caller asks again later, or takes the image as carrying no known merge."""
    if not _DIGEST.fullmatch(digest):
        return None
    host, _, owner = registry.partition("/")
    repository = f"{owner}/{image}"
    scope = urllib.parse.quote(f"repository:{repository}:pull", safe="")
    token = (_json(*fetch(f"https://{host}/token?scope={scope}&service={host}", {})) or {}).get("token")
    if not isinstance(token, str) or not token:
        return None
    auth = {"Authorization": f"Bearer {token}"}
    manifest = _json(*fetch(f"https://{host}/v2/{repository}/manifests/{digest}", {**auth, "Accept": _ACCEPT}))
    # OCI lets an index leave its mediaType out: its `manifests` say what it is.
    if manifest is not None and (manifest.get("mediaType") in _INDEX_TYPES or "manifests" in manifest):
        one = _platform_manifest(manifest)
        if one is None or not _DIGEST.fullmatch(one):
            return None
        manifest = _json(*fetch(f"https://{host}/v2/{repository}/manifests/{one}", {**auth, "Accept": _ACCEPT}))
    config = (manifest or {}).get("config") or {}
    blob = config.get("digest") if isinstance(config, dict) else None
    if not isinstance(blob, str) or not _DIGEST.fullmatch(blob):
        return None
    found = _json(*fetch(f"https://{host}/v2/{repository}/blobs/{blob}", auth)) or {}
    labels = (found.get("config") or {}).get("Labels") if isinstance(found.get("config"), dict) else None
    label = (labels or {}).get(REVISION_LABEL) if isinstance(labels, dict) else None
    return label if isinstance(label, str) and _SHA.fullmatch(label) else None
