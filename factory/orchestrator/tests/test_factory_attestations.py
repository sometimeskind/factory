"""The provenance of our own images (homelab#3152): which digests are asked about, what counts
as verified, and what an unverified one does to its PR. `gh` is a fake; digests are made up."""

import asyncio
import dataclasses
import json
import subprocess
import threading
from datetime import timedelta

import pytest
from helpers_factory import (
    HEAD,
    HOMELAB,
    NEW_HEAD,
    NOW,
    FakeBoard,
    config,
    merging,
    pr,
    pr_item,
    reviewed_item,
)
from test_factory_merge import FakeMerges
from test_factory_tick import FakeGitHub

from factory.orchestrator import attestations, merge, verdicts
from factory.orchestrator import config as config_module
from factory.orchestrator.__main__ import tick
from factory.orchestrator.config import Chain, ChainImage
from factory.orchestrator.pull_requests import decide, merge_block
from factory.orchestrator.reconciler import RECONCILER

D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64
OURS = "ghcr.io/sometimeskind"
CHAIN = Chain(
    images=(
        ChainImage("meals-mcp", "sometimeskind/meals-mcp", "CI", workflow_file="ci.yml"),
        ChainImage("music-mcp", "sometimeskind/music-pipeline", "CI", workflow_file="service.yml"),
        ChainImage("mail-sync", HOMELAB, "mail-sync", "docker/mail-sync/"),
    ),
    unattested=frozenset({"mail-sync"}),
)
CFG = merging(chain=CHAIN)
OPERATOR = CFG.operator
UPSTREAM = ("docker.io/library/redis:8-alpine", D2)
MEALS = (f"{OURS}/meals-mcp:latest", D1)
KEY = f"unverified-image:homelab:12:{HEAD[:12]}"


def bump(*pins, **kw):
    """Renovate's green digest-only PR that pins these."""
    fields = {"author": "app/renovate", "head_ref": "renovate/image-digests", "files": ("kubernetes/made-up/deployment.yaml",), "digest_only": True}
    return dataclasses.replace(pr(**{**fields, **kw}), image_pins=pins)


class FakeGh:
    """`gh attestation verify`: exit 0 for the digests in `good`; `fails` raises for any."""

    def __init__(self, *good, fails=None):
        self.good, self.fails, self.calls = good, fails, []

    def __call__(self, args):
        self.calls.append(args)
        if self.fails is not None:
            raise self.fails
        ok = args[2].split("@")[1] in self.good
        return subprocess.CompletedProcess(args, 0 if ok else 1, "", "" if ok else "\nError: HTTP 404: Not Found")


def never(args):
    raise AssertionError(f"asked: {args}")


def read(tmp_path, *prs, gh=never, cfg=CFG, now=NOW):
    found, lines, errors = attestations.read(list(prs), cfg, tmp_path / attestations.STATE_FILE, now, run=gh)
    assert errors == []
    return found, lines


def what(found, items=(), now=NOW, cfg=CFG):
    return [(a.kind, a.why[0]) for a in decide([found], list(items), {}, cfg, now=now)]


# --- what the committed config exempts ---


def test_the_committed_config_verifies_the_switched_on_images_and_can_verify_each():
    chain = config_module.load().chain
    # An image goes on this list once the digest homelab pins verifies (homelab#3152).
    assert {image.name for image in chain.images} - chain.unattested == {
        "bridge-monitor", "document-pipeline", "factory-board", "factory-gateway", "meals-mcp", "transaction-pipeline",
    }
    assert set(chain.outside) <= chain.unattested
    # homelab's own moved to a public repo (homelab#3152): GitHub attests nothing for a private one.
    assert [image.name for image in chain.images if image.workflow_file is None or image.repo == HOMELAB] == []


def test_an_exempt_images_digest_pr_goes_as_before_and_nobody_is_asked(tmp_path, monkeypatch, capsys):
    # The whole tick, over a PR that pins every image the committed config exempts.
    monkeypatch.setattr(attestations, "_gh", never)
    chain = config_module.load().chain
    names = sorted(chain.unattested)
    pinned = bump(*((f"{OURS}/{name}:latest", D1) for name in names), UPSTREAM)
    plain = bump()

    def passes(found, path):
        github, board = FakeGitHub([], [found]), FakeBoard()
        assert asyncio.run(tick(merging(chain=chain), github, board, NOW, path / "seen.json")) == 0
        return github.statuses, board.writes, board.operator_writes

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with_images, without = passes(pinned, tmp_path / "a"), passes(plain, tmp_path / "b")
    assert with_images == without and [status[2] for status in with_images[0]] == ["success"]
    assert not list(tmp_path.rglob(attestations.STATE_FILE))
    assert "event=attestation" not in capsys.readouterr().out
    done = bump(*pinned.image_pins, verdict="success")
    assert what(done, cfg=merging(chain=chain)) == [("merge", "passed-and-green")]


# --- what is asked ---


def test_a_digest_is_verified_against_its_repo_workflow_and_branch(tmp_path):
    gh = FakeGh(D1)
    (found,), lines = read(tmp_path, bump(MEALS), gh=gh)
    assert gh.calls == [[
        "attestation", "verify", f"oci://{OURS}/meals-mcp@{D1}", "--repo", "sometimeskind/meals-mcp",
        "--signer-workflow", "sometimeskind/meals-mcp/.github/workflows/ci.yml",
        "--source-ref", "refs/heads/main", "--deny-self-hosted-runners",
    ]]
    assert attestations.unverified(found, CFG) == () and found.unverified_since is None
    assert lines == [{"image": "meals-mcp", "digest": D1, "does": "verified"}]


def test_the_committed_homelab_ci_digest_is_verified_on_trunk_and_every_chained_image_on_main(tmp_path):
    # homelab#4835: factory builds homelab-ci, and its default branch is trunk. homelab pins it in
    # its workflows alone, so it is in attest_only: chain.images is what homelab's manifests pin.
    chain = dataclasses.replace(config_module.load().chain, unattested=frozenset())
    cfg = merging(chain=chain)
    gh = FakeGh(D1)
    for name in ("homelab-ci", *(image.name for image in chain.images)):
        (found,), _ = read(tmp_path, bump((f"{OURS}/{name}:latest", D1), files=(".github/workflows/validate.yaml",)), gh=gh, cfg=cfg)
        assert attestations.unverified(found, cfg) == (), name
    asked = {args[2].removeprefix(f"oci://{OURS}/").split("@")[0]: args for args in gh.calls}
    assert asked.pop("homelab-ci") == [
        "attestation", "verify", f"oci://{OURS}/homelab-ci@{D1}", "--repo", "sometimeskind/factory",
        "--signer-workflow", "sometimeskind/factory/.github/workflows/homelab-ci-image.yml",
        "--source-ref", "refs/heads/trunk", "--deny-self-hosted-runners",
    ]
    assert set(asked) == {image.name for image in chain.images}
    assert {args[args.index("--source-ref") + 1] for args in asked.values()} == {"refs/heads/main"}


def test_the_rooms_images_are_verified_from_factorys_trunk(tmp_path):
    # Listed for this alone (homelab#4864): built in this repo, whose default branch is trunk.
    cfg = merging(chain=config_module.load().chain)
    names = ("agent-matrix-daemon", "room-session")
    gh = FakeGh(D1)
    (found,), _ = read(tmp_path, bump(*((f"{OURS}/{name}:latest", D1) for name in names)), gh=gh, cfg=cfg)
    assert sorted(gh.calls) == [[
        "attestation", "verify", f"oci://{OURS}/{name}@{D1}", "--repo", "sometimeskind/factory",
        "--signer-workflow", "sometimeskind/factory/.github/workflows/rooms-images.yml",
        "--source-ref", "refs/heads/trunk", "--deny-self-hosted-runners",
    ] for name in names]
    assert attestations.unverified(found, cfg) == ()
    (refused,), _ = read(tmp_path, bump((f"{OURS}/room-session:latest", D2)), gh=FakeGh(), cfg=cfg)
    assert attestations.unverified(refused, cfg) == ("room-session",)


def test_a_verified_digest_is_kept_and_a_new_one_is_asked_about(tmp_path):
    read(tmp_path, bump(MEALS), gh=FakeGh(D1))
    (kept,), lines = read(tmp_path, bump(MEALS), now=NOW + timedelta(days=1))
    assert attestations.unverified(kept, CFG) == () and lines == []
    (moved,), _ = read(tmp_path, bump((MEALS[0], D2)), gh=FakeGh(D1))
    assert attestations.unverified(moved, CFG) == ("meals-mcp",)


def test_a_verified_digest_is_kept_after_its_pr_merged_for_a_while(tmp_path):
    path = tmp_path / attestations.STATE_FILE
    read(tmp_path, bump(MEALS, (f"{OURS}/meals-mcp:latest", D2)), gh=FakeGh(D1))
    # Its PR gone, another one in the pass: the verified one stays, the unverified one goes.
    other = bump((f"{OURS}/music-mcp:latest", D2))
    read(tmp_path, other, gh=FakeGh(D2), now=NOW + timedelta(days=1))
    assert attestations.attested(path) == {f"meals-mcp@{D1}", f"music-mcp@{D2}"} and len(json.loads(path.read_text())) == 2
    # Past KEEP it goes, unless an open PR still pins it, which asks nothing again.
    read(tmp_path, other, now=NOW + attestations.KEEP)
    assert attestations.attested(path) == {f"music-mcp@{D2}"}
    read(tmp_path, other, now=NOW + 2 * attestations.KEEP)
    assert attestations.attested(path) == {f"music-mcp@{D2}"}


@pytest.mark.parametrize(
    "found",
    [
        bump(UPSTREAM),
        bump(("ghcr.io/someone-else/meals-mcp:latest", D1)),
        bump((f"{OURS}/mail-sync:latest", D1)),
        bump(MEALS, digest_only=False),
        bump(MEALS, state="closed", closed_at=NOW),
    ],
    ids=["upstream", "another-owner", "exempt", "not-digest-only", "closed"],
)
def test_nothing_is_asked_where_no_attestation_is_needed(tmp_path, found):
    assert read(tmp_path, found) == ([found], [])
    assert not (tmp_path / attestations.STATE_FILE).exists()


@pytest.mark.parametrize(
    ("reference", "digest", "named"),
    [
        (f"{OURS}/made-up:latest", D1, "made-up"),
        (f"{OURS}/meals-mcp/--repo=evil", D1, attestations.UNREADABLE),
        (f"{OURS}/--bundle=x", D1, attestations.UNREADABLE),
        (f"{OURS}/meals-mcp;id", D1, attestations.UNREADABLE),
        ("GHCR.io/SometimesKind/meals-mcp", D1, attestations.UNREADABLE),
        (f"docker://{OURS}/meals-mcp", D1, attestations.UNREADABLE),
        (f"{OURS}/meals-mcp", "sha256:short --repo evil", attestations.UNREADABLE),
    ],
)
def test_a_name_or_digest_the_config_doesnt_know_reaches_no_command_and_stays_unverified(tmp_path, reference, digest, named):
    (found,), _ = read(tmp_path, bump((reference, digest)))
    assert attestations.unverified(found, CFG) == (named,) and merge_block(found, [], "", CFG) == "unverified-image"


@pytest.mark.parametrize("fails", [subprocess.TimeoutExpired("gh", 20), OSError("no gh")])
def test_a_verification_that_gives_no_answer_is_not_verified_and_does_not_fail_the_pass(tmp_path, fails):
    (found,), lines = read(tmp_path, bump(MEALS), gh=FakeGh(D1, fails=fails))
    assert attestations.unverified(found, CFG) == ("meals-mcp",) and lines[0]["does"] == "unverified"


def test_the_command_has_a_timeout(monkeypatch):
    seen = {}
    monkeypatch.setattr(attestations.subprocess, "run", lambda args, **kw: seen.update(kw, args=args))
    attestations._gh(["attestation"])
    assert seen["timeout"] == attestations.TIMEOUT_SECONDS and seen["args"] == ["gh", "attestation"]


def test_a_pass_asks_about_a_few_side_by_side_and_gets_round_to_the_rest(tmp_path):
    digests = ["sha256:" + f"{n:064x}" for n in range(6)]
    found = bump(*((f"{OURS}/meals-mcp:latest", digest) for digest in digests))

    # Every call waits until all of the pass's are under way: one after another breaks it.
    together = threading.Barrier(attestations.MAX_ASKS, timeout=10)

    def waits(args):
        together.wait()
        return gh(args)

    gh = FakeGh()
    read(tmp_path, found, gh=waits)
    assert len(gh.calls) == attestations.MAX_ASKS
    read(tmp_path, found, gh=gh, now=NOW + timedelta(minutes=1))
    assert {args[2].split("@")[1] for args in gh.calls} == set(digests) and len(gh.calls) == 6
    # All asked: none again until RETRY is over.
    read(tmp_path, found, now=NOW + timedelta(minutes=2))


@pytest.mark.parametrize("text", ["", "{", "[]", json.dumps({f"meals-mcp@{D1}": True}), json.dumps({f"meals-mcp@{D1}": {"verified": "yes"}})])
def test_a_state_file_that_cant_be_read_means_asking_again(tmp_path, text):
    (tmp_path / attestations.STATE_FILE).write_text(text)
    assert attestations.attested(tmp_path / attestations.STATE_FILE) == frozenset()
    gh = FakeGh(D1)
    (found,), _ = read(tmp_path, bump(MEALS), gh=gh)
    assert len(gh.calls) == 1 and attestations.unverified(found, CFG) == ()


def test_a_write_that_fails_leaves_the_old_file_whole_and_is_an_error(tmp_path, monkeypatch):
    path = tmp_path / attestations.STATE_FILE
    read(tmp_path, bump(MEALS), gh=FakeGh(D1))
    before = path.read_text()

    def refuse(*_):
        raise OSError("disk full")

    monkeypatch.setattr(attestations.os, "replace", refuse)
    _, _, errors = attestations.read([bump((MEALS[0], D2))], CFG, path, NOW, run=FakeGh())
    assert path.read_text() == before and errors == ["attestations: attestations.json not written: disk full"]


# --- what an unverified digest does ---


def test_an_unverified_digest_pr_gets_no_status_no_review_and_no_merge():
    # Not even asked about yet: no fact is no proof.
    found = bump(MEALS)
    assert what(found) == [] and verdicts.decide([found], [], CFG) == []
    # Whatever stands on the head, a status or a review that passed.
    for items in ([], [reviewed_item("pass")]):
        assert merge_block(bump(MEALS, verdict="success"), items, "", CFG) == "unverified-image"


def test_a_pr_that_mixes_ours_and_upstreams_waits_whole_and_another_pr_does_not():
    mixed, upstream = bump(UPSTREAM, MEALS), bump(UPSTREAM, number=13, verdict="success")
    found = decide([mixed, upstream], [], {}, CFG, now=NOW)
    assert [(a.kind, a.number) for a in found] == [("merge", 13)]
    assert [(a.number, a.why) for a in verdicts.decide([mixed, dataclasses.replace(upstream, verdict=None)], [], CFG)] == [(13, ("success",))]


def test_one_unverified_image_of_two_holds_the_pr(tmp_path):
    (found,), _ = read(tmp_path, bump(MEALS, (f"{OURS}/music-mcp:latest", D2)), gh=FakeGh(D1))
    assert attestations.unverified(found, CFG) == ("music-mcp",)


def test_the_operators_approval_of_the_head_still_merges_it():
    found = bump(MEALS, approved_by=(OPERATOR,))
    assert [a.why for a in verdicts.decide([found], [], CFG)] == [("success",)]
    assert what(bump(MEALS, approved_by=(OPERATOR,), verdict="success")) == [("merge", "passed-and-green")]


def test_a_success_from_before_is_withdrawn_and_trips_nothing():
    found = bump(MEALS, verdict="success")
    assert verdicts.decide_tripwire([found], [], CFG) == []
    (action,) = verdicts.decide([found], [], CFG)
    assert action.why == ("error", "unverified-image") and action.item["description"] == verdicts.UNVERIFIED
    # Another PR's success nobody accounts for still trips.
    assert len(verdicts.decide_tripwire([dataclasses.replace(found, digest_only=False)], [], CFG)) == 1


def test_a_code_owned_one_asks_for_the_approval_only_once_it_verified():
    owners = {HOMELAB: "/kubernetes/ @sometimeskind\n"}
    found = bump(MEALS)
    assert decide([found], [], owners, CFG, now=NOW) == []
    good = dataclasses.replace(found, attested=frozenset({f"meals-mcp@{D1}"}))
    assert [a.kind for a in decide([good], [], owners, CFG, now=NOW)] == ["pr-approve"]


# --- the operator's decision ---


def waited(minutes, **kw):
    return dataclasses.replace(bump(MEALS, **kw), unverified_since=NOW - timedelta(minutes=minutes))


def decision(**kw):
    """The reconciler's, as the board lists it: the operator holds it."""
    item = {"id": "dec00001", "kind": "decision", "key": KEY, "open": True, "fields": {}, "subject": ""}
    return item | {"created_by": RECONCILER, "held_by": "human:tom"} | kw


def test_the_operator_is_asked_once_after_the_wait():
    assert what(waited(29)) == []
    (action,) = decide([waited(30)], [], {}, CFG, now=NOW)
    assert (action.kind, action.item_key) == ("pr-decision", KEY)
    assert "meals-mcp" in action.item["summary"] and len(action.item["options"]) == 3
    assert what(waited(60), [decision()]) == []
    assert what(waited(60), [decision(open=False, resolution="answered")]) == []


def test_the_wait_counts_from_the_first_time_the_digest_was_seen(tmp_path):
    for minutes in (0, 10, 31):
        (found,), _ = read(tmp_path, bump(MEALS), gh=FakeGh(), now=NOW + timedelta(minutes=minutes))
    assert found.unverified_since == NOW


@pytest.mark.parametrize(
    ("found", "why"),
    [
        (dataclasses.replace(bump(MEALS), attested=frozenset({f"meals-mcp@{D1}"})), "verified"),
        (bump(MEALS, approved_by=(OPERATOR,)), "approved"),
        (bump(MEALS, head_sha=NEW_HEAD), "head-moved"),
        (bump(MEALS, state="closed", closed_at=NOW), "closed"),
    ],
)
def test_the_decision_goes_when_its_fact_does(found, why):
    assert ("supersede", why) in what(found, [decision()])


# --- the merge script ---


@pytest.mark.parametrize(("attested", "does"), [(frozenset(), "skip"), (frozenset({f"meals-mcp@{D1}"}), "merged")])
def test_the_merge_scripts_own_read_is_held_to_the_same_rule(attested, does):
    github = FakeMerges(bump(MEALS, verdict="success"))
    cfg = dataclasses.replace(CFG, merge_mode="run")
    outcomes, _ = asyncio.run(merge.step(cfg, github, FakeBoard(), [pr_item("merge")], {}, set(), attested))
    assert [outcome.does for outcome in outcomes] == [does] and len(github.merges) == (does == "merged")


def test_a_tick_verifies_then_writes_the_success(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(attestations, "_gh", FakeGh(D1))
    github = FakeGitHub([], [bump(MEALS)])
    assert asyncio.run(tick(config(chain=CHAIN), github, FakeBoard(), NOW, tmp_path / "seen.json")) == 0
    assert [status[:3] for status in github.statuses] == [(HOMELAB, HEAD, "success")]
    assert f"event=attestation image=meals-mcp digest={D1} does=verified" in capsys.readouterr().out
    assert json.loads((tmp_path / attestations.STATE_FILE).read_text()) == {f"meals-mcp@{D1}": {"verified": True, "at": NOW.isoformat()}}
