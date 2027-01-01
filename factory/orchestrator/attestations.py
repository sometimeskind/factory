"""Provenance of our own images (homelab#3152): a digest-only dependency PR that pins an image
of ours merges with no review only when GitHub's attestation says which workflow built that
digest.

The read keeps the image references a dependency PR's diff adds (`PullRequest.image_pins`,
`github.image_pins`: the diff of the head, by its SHA). An image is ours when it is under
`[chain] registry`; every other one is left alone. One of ours needs an attestation unless
`[chain] unattested` lists it. `[[chain.attest_only]]` has those no homelab manifest pins
(homelab#4864, homelab#4835), which are asked about the same way. A name in no table can't be
verified, so a new image fails closed until someone lists it.

`read` is the tick's part: it asks `gh attestation verify` about each digest that needs it and
puts what is known on the PR (`attested`, `unverified_since`). `unverified` is the rule over
those facts, for the verdict writer, the merge conditions and the reconciler's items. **Only an
exit 0 counts**: a timeout, an outage and a missing attestation are one answer, "not verified",
since gh says the same fact in several ways. The reason it gave is for the log.

One pass asks about at most MAX_ASKS digests, side by side, each for at most TIMEOUT_SECONDS,
and about one that failed again only after RETRY, so a slow Sigstore costs the tick one timeout.
A digest never changes what it points at, so one that verified is kept in STATE_FILE and not
asked again. It stays there for KEEP after it verified, its PR merged or not: the invariants
check (invariants.py) reads there whether a merged PR's images had verified.
"""

import json
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Chain, ChainImage, Config
from .github import PullRequest

STATE_FILE = "attestations.json"
# A verification took 7 to 8 s on pilot (2026-12-22).
TIMEOUT_SECONDS = 20
MAX_ASKS = 4
RETRY = timedelta(minutes=5)
# How long a verified digest is kept once no open PR pins it: far past any window of the
# invariants check, and the file stays small.
KEEP = timedelta(days=90)
# The operator is asked about a digest that has not verified this long after it was first seen:
# the attest job runs after the push, and GitHub, ghcr or Sigstore may be down for a while.
WAIT = timedelta(minutes=30)
# A reference under our registry whose name can't be read: ours, and never verified.
UNREADABLE = "unreadable-name"

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

Run = Callable[[list[str]], subprocess.CompletedProcess]


def _gh(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)


def _needed(pr: PullRequest, chain: Chain) -> list[tuple[str, str]]:
    """The pins of the PR that need an attestation, as (image, digest)."""
    exact = re.compile(rf"{re.escape(chain.registry)}/([a-z0-9][a-z0-9._-]*)(?::[A-Za-z0-9_][A-Za-z0-9._-]*)?")
    found = set()
    for reference, digest in pr.image_pins:
        if f"{chain.registry}/" not in reference.lower():
            continue
        named = exact.fullmatch(reference)
        image = named.group(1) if named is not None and _DIGEST.fullmatch(digest) else UNREADABLE
        if image not in chain.unattested:
            found.add((image, digest))
    return sorted(found)


def unverified(pr: PullRequest, cfg: Config) -> tuple[str, ...]:
    """The images of ours a digest-only PR pins that need an attestation and have none this
    read knows of: never asked about, no answer and refused are the same here."""
    return tuple(sorted({image for image, digest in _needed(pr, cfg.chain) if f"{image}@{digest}" not in pr.attested}))


def _verify(image: ChainImage, digest: str, registry: str, run: Run) -> str | None:
    """None when gh verified the digest, else why not. Every argument is the config's but the
    digest, which `_needed` matched whole."""
    args = [
        "attestation", "verify", f"oci://{registry}/{image.name}@{digest}",
        "--repo", image.repo,
        "--signer-workflow", f"{image.repo}/.github/workflows/{image.workflow_file}",
        "--source-ref", f"refs/heads/{image.branch}",
        "--deny-self-hosted-runners",
    ]
    try:
        done = run(args)
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    return None if done.returncode == 0 else " ".join((done.stderr or "").split())[-200:] or f"exit {done.returncode}"


def _time(value: object) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _kept(path: Path) -> dict[str, dict]:
    """The state file by `<image>@<digest>`: `verified` and when (`at`), or `since` and `asked`. One that is
    missing or can't be read is empty, so everything is asked again."""
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {key: entry for key, entry in found.items() if isinstance(entry, dict)} if isinstance(found, dict) else {}


def attested(path: Path) -> frozenset[str]:
    """The digests known to verify, as `<image>@<digest>`: what the merge script and the
    invariants check put on their own read of a PR."""
    return frozenset(key for key, entry in _kept(path).items() if entry.get("verified") is True)


def read(
    prs: Sequence[PullRequest], cfg: Config, path: Path, now: datetime, *, run: Run | None = None
) -> tuple[list[PullRequest], list[dict[str, str]], list[str]]:
    """The PRs with what is known of their images' provenance, a log line's fields for each
    digest asked about, and the errors. Nothing is asked, read or written while no open
    digest-only PR pins an image that needs an attestation. The file keeps this pass's
    digests, and the verified ones of the last KEEP."""
    images = {image.name: image for image in (*cfg.chain.images, *cfg.chain.attest_only) if image.workflow_file is not None}
    pins = {
        (pr.repo, pr.number): needed
        for pr in prs
        if pr.state == "open" and pr.digest_only and (needed := _needed(pr, cfg.chain))
    }
    if not pins:
        return list(prs), [], []
    kept, digests = _kept(path), {}
    state = {
        key: {"verified": True, "at": at.isoformat()}
        for key, entry in kept.items()
        if entry.get("verified") is True and now - (at := _time(entry.get("at")) or now) < KEEP
    }
    for image, digest in sorted({pin for needed in pins.values() for pin in needed}):
        key = f"{image}@{digest}"
        digests[key] = (image, digest)
        was = kept.get(key, {})
        if was.get("verified") is True:
            state[key] = {"verified": True, "at": (_time(was.get("at")) or now).isoformat()}
            continue
        state[key] = {
            "since": (_time(was.get("since")) or now).isoformat(),
            "asked": asked.isoformat() if (asked := _time(was.get("asked"))) is not None else None,
        }

    def last(key: str) -> datetime:
        return _time(state[key]["asked"]) or datetime.min.replace(tzinfo=UTC)

    # The one asked longest ago first, so a few that keep failing don't hold back the rest.
    due = [key for key, entry in state.items() if "verified" not in entry and digests[key][0] in images and now - last(key) >= RETRY]
    due = sorted(due, key=last)[:MAX_ASKS]
    lines = []
    if due:
        with ThreadPoolExecutor(max_workers=MAX_ASKS) as pool:
            answers = list(pool.map(lambda key: _verify(images[digests[key][0]], digests[key][1], cfg.chain.registry, run or _gh), due))
        for key, why in zip(due, answers, strict=True):
            if why is None:
                state[key] = {"verified": True, "at": now.isoformat()}
            else:
                state[key]["asked"] = now.isoformat()
            said = {"does": "verified"} if why is None else {"does": "unverified", "why": json.dumps(why)}
            lines.append({"image": digests[key][0], "digest": digests[key][1], **said})
    errors = []
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".tmp")
        partial.write_text(json.dumps(state, sort_keys=True))
        os.replace(partial, path)
    except OSError as exc:
        errors.append(f"attestations: {STATE_FILE} not written: {str(exc)[:120]}")
    good = frozenset(key for key, entry in state.items() if "verified" in entry)
    found = []
    for pr in prs:
        keys = [f"{image}@{digest}" for image, digest in pins.get((pr.repo, pr.number), ())]
        waits = [_time(state[key]["since"]) for key in keys if key not in good]
        found.append(replace(pr, attested=good, unverified_since=min(waits, default=None)) if keys else pr)
    return found, lines, errors
