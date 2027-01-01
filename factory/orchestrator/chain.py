"""The satellite chain's reads (#3477): which of our images a digest PR pins, and which commit
an image was built from.

A merge that builds one of our images (`config.Chain`) goes live through Renovate's digest PR
in homelab. Which merges a digest PR carries is read from the images it pins: each image's
config has the `org.opencontainers.image.revision` label that docker/metadata-action writes,
the commit the build ran on, and a merge is carried when that commit is the merge or a later
one of its repo (`GitHub.includes`). The label is read from ghcr.io with its anonymous pull
token, since the images are public: no credential here. A digest never changes what it
points at, so one answer a digest is enough: `read` keeps it in `CHAIN_FILE`.

`read` is the tick's link (#3978): for each chained merge whose deploy check is not written
yet (`waiting`), the digest PRs that carry it and, while none does, how its build went. The
reconciler decides on that (`pull_requests._chained`).
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import Chain, ChainImage, Config
from .github import (
    BUILD_FAILED,
    BUILDING,
    BUILT,
    DEPENDENCY_AUTHORS,
    NO_BUILD,
    PullRequest,
)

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
    """The chained images of the chain's table a text pins, as (image, `sha256:<hex>`): every
    `<registry>/<image>[:<tag>]@sha256:<hex>` in it whose image is one. Read from the
    lines a digest PR's diff adds, or from a manifest; an image outside the table, one with
    `chained = false` or another registry's counts for nothing."""
    names = {image.name for image in chain.images if image.chained}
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


# --- the link (#3978) ---

# The state file beside the tick's others that keeps what the chain's reads found and what
# can't change: a digest PR head's pins, a digest's revision label, whether a revision
# includes a merge, and a build that succeeded.
CHAIN_FILE = "chain.json"


def images(pr: PullRequest, cfg: Config) -> tuple[ChainImage, ...]:
    """The chain's images a merged PR builds: a satellite's every one (its every merge runs
    the workflow), and in a repo with deploy_paths those whose `path` a changed path is under.
    An image the chain leaves out (`outside`) is in no entry, so a homelab PR that
    changes only its directory builds none. One with `chained = false` counts for none either:
    its digest PR deploys nothing, so that PR's check would never have an outcome to carry
    (homelab#4835). Only the paths the read has count."""
    return tuple(
        image
        for image in cfg.chain.of(pr.repo)
        if image.chained and (image.path is None or any(path.startswith(image.path) for path in pr.files))
    )


def waiting(prs: Sequence[PullRequest], pipeline_items: Sequence[dict[str, Any]], cfg: Config) -> list[PullRequest]:
    """The chained merges whose deploy check is not written yet: merged with a merge commit,
    not by an ignored author (the PR side skips those), building an image of the chain
    (`images`), and with no deploy-check item on the board, open or closed."""
    checked = set()
    for item in pipeline_items:
        fields = item.get("fields") or {}
        if item.get("kind") == "deploy-check":
            checked.add((fields.get("repo"), fields.get("number")))
    return [
        pr
        for pr in prs
        if pr.state == "merged"
        and pr.merge_sha is not None
        and pr.merged_at is not None
        and pr.author not in cfg.ignored_authors
        and (pr.repo, pr.number) not in checked
        and images(pr, cfg)
    ]


def digest_prs(prs: Sequence[PullRequest], cfg: Config) -> list[PullRequest]:
    """The PRs that may carry a chained merge: a dependency bot's in the issue repo, not from a
    fork, open or merged. One closed unmerged deploys nothing."""
    return [
        pr
        for pr in prs
        if pr.repo == cfg.issue_repo and pr.author in DEPENDENCY_AUTHORS and not pr.from_fork and pr.state in ("open", "merged")
    ]


def build_of(found: Iterable[str | None]) -> str | None:
    """One merge's build from its workflows' (`GitHub.build`, one a workflow): built when one
    built, unknown (None) while one did not answer, else building while one runs, else failed
    when one failed, else none."""
    found = list(found)
    for state in (BUILT, None, BUILDING, BUILD_FAILED):
        if state in found:
            return state
    return NO_BUILD


class Reader(Protocol):
    def pr_files(self, repo: str, number: int) -> list[dict] | None: ...

    def includes(self, repo: str, commit: str, later: str) -> bool | None: ...

    def build(self, repo: str, sha: str, workflow: str) -> str | None: ...


@dataclass
class Links:
    """What `read` found, by the chained merge as (repo, number): the digest PRs that carry it
    (`carriers`, as (repo, number), in number order), and the build of each merge no digest PR
    carries (`builds`: a `GitHub.build` answer, None when GitHub did not answer)."""

    carriers: dict[tuple[str, int], tuple[tuple[str, int], ...]] = field(default_factory=dict)
    builds: dict[tuple[str, int], str | None] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def merges(self) -> dict[tuple[str, int], tuple[tuple[str, int], ...]]:
        """The same links by the digest PR: the chained merges each one carries, in order."""
        found: dict[tuple[str, int], list[tuple[str, int]]] = {}
        for source, carriers in sorted(self.carriers.items()):
            for carrier in carriers:
                found.setdefault(carrier, []).append(source)
        return {carrier: tuple(sources) for carrier, sources in found.items()}

    def with_carriers(self, prs: Iterable[tuple[str, int]]) -> frozenset[tuple[str, int]]:
        """`prs` and the digest PRs that carry the merge of one of them."""
        prs = frozenset(prs)
        return prs | {carrier for source in prs for carrier in self.carriers.get(source, ())}


def _pairs(found: object) -> bool:
    """A kept head's pins in their shape: a list of [image, digest] pairs."""
    return isinstance(found, list) and all(
        isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair) for pair in found
    )


def _kept(path: Path) -> dict[str, dict]:
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        found = {}
    found = found if isinstance(found, dict) else {}
    return {name: found[name] if isinstance(found.get(name), dict) else {} for name in ("pins", "revisions", "includes", "built")}


def read(
    prs: Sequence[PullRequest],
    pipeline_items: Sequence[dict[str, Any]],
    cfg: Config,
    github: Reader,
    path: Path,
    *,
    fetch: Fetch = _fetch,
) -> Links:
    """The link for each chained merge that waits (`waiting`), asked only while one does. Each
    digest PR (`digest_prs`) open, or merged no earlier than the merge, has its head's pins
    read from the lines its diff adds (`pins`, `added_lines`), and each pinned image of the
    merge's has its revision label read (`revision`): the PR carries the merge when the label
    is the merge or a later commit of the image's repo (`GitHub.includes`). A merge no digest
    PR carries has its build read (`GitHub.build`, one a workflow, `build_of`). A read that
    gets no answer counts for nothing in this pass, and is asked again in the next.

    What can't change is kept in `path` (`CHAIN_FILE`): a head's pins, a digest's revision, an
    inclusion GitHub answered, a build that succeeded. The file keeps only what this pass
    used. A file that can't be read is none; one that can't be written is an error, and the
    pass reads again."""
    sources = waiting(prs, pipeline_items, cfg)
    links = Links()
    if not sources:
        return links
    kept = _kept(path)
    used: dict[str, dict] = {"pins": {}, "revisions": {}, "includes": {}, "built": {}}
    by_image = {image.name: image for image in cfg.chain.images}
    first = min(source.merged_at for source in sources if source.merged_at is not None)
    pinned: list[tuple[PullRequest, list[tuple[str, str]]]] = []
    for carrier in digest_prs(prs, cfg):
        if carrier.state == "merged" and (carrier.merged_at is None or carrier.merged_at < first):
            continue
        key = f"{carrier.repo}#{carrier.number}@{carrier.head_sha}"
        found = kept["pins"].get(key)
        if not _pairs(found):
            files = github.pr_files(carrier.repo, carrier.number)
            if files is None:
                continue
            found = sorted([image, digest] for image, digest in pins(added_lines(files), cfg.chain))
        used["pins"][key] = found
        pinned.append((carrier, [(image, digest) for image, digest in found]))
    revisions: dict[str, str] = {}
    for _, found in pinned:
        for image, digest in found:
            key = f"{image}@{digest}"
            if key in revisions:
                continue
            label = kept["revisions"].get(key)
            if not (isinstance(label, str) and _SHA.fullmatch(label)):
                label = revision(cfg.chain.registry, image, digest, fetch)
            if label is not None:
                revisions[key] = used["revisions"][key] = label
    for source in sources:
        names = {image.name for image in images(source, cfg)}
        carried = []
        for carrier, found in pinned:
            if carrier.state == "merged" and carrier.merged_at is not None and source.merged_at is not None and carrier.merged_at < source.merged_at:
                continue
            for image, digest in found:
                label = revisions.get(f"{image}@{digest}")
                if image not in names or label is None:
                    continue
                key = f"{source.repo}@{source.merge_sha}@{label}"
                answer = kept["includes"].get(key)
                if not isinstance(answer, bool):
                    answer = github.includes(by_image[image].repo, str(source.merge_sha), label)
                if answer is None:
                    continue
                used["includes"][key] = answer
                if answer:
                    carried.append((carrier.repo, carrier.number))
                    break
        if carried:
            links.carriers[(source.repo, source.number)] = tuple(sorted(set(carried)))
            continue
        states = []
        for workflow in sorted({image.workflow for image in images(source, cfg)}):
            key = f"{source.repo}@{source.merge_sha}@{workflow}"
            state = BUILT if kept["built"].get(key) is True else github.build(source.repo, str(source.merge_sha), workflow)
            if state == BUILT:
                used["built"][key] = True
            states.append(state)
        links.builds[(source.repo, source.number)] = build_of(states)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(used, sort_keys=True))
    except OSError as exc:
        links.errors.append(f"chain: {CHAIN_FILE} not written: {str(exc)[:120]}")
    return links
