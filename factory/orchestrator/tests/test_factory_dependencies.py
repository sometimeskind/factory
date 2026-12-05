"""A dependency PR's update type, and when it needs the operator's approval (#3001)."""

import pytest
from helpers_factory import pr

from factory.orchestrator.dependencies import (
    operator_approves,
    semver_step,
    update_type,
)

MANIFEST = ("kubernetes/made-up/deployment.yaml",)


def renovate(*labels, **kw):
    return pr(author="app/renovate", labels=labels, files=kw.pop("files", MANIFEST), **kw)


def dependabot(title, **kw):
    return pr(author="app/dependabot", title=title, files=kw.pop("files", ("pyproject.toml",)), **kw)


@pytest.mark.parametrize(
    ("labels", "kind"),
    [
        (("update:patch",), "patch"),
        (("update:minor",), "minor"),
        (("update:major",), "major"),
        # Not digest-only by the strict rule: the patch-or-minor path.
        (("update:digest",), "patch"),
        (("update:pin",), "patch"),
        (("update:pinDigest",), "patch"),
        # Several: the largest counts.
        (("update:patch", "update:minor"), "minor"),
        (("update:minor", "update:major"), "major"),
        # Not a version step, or nothing to read.
        (("update:lockFileMaintenance",), "major"),
        (("update:replacement",), "major"),
        (("update:patch", "update:rollback"), "major"),
        ((), "major"),
        (("dependencies",), "major"),
    ],
)
def test_renovate_is_read_from_its_update_label(labels, kind):
    assert update_type(renovate(*labels)) == kind


def test_the_title_and_body_of_a_renovate_pr_say_nothing():
    assert update_type(renovate(title="Update made-up to v1.2.4 (patch)")) == "major"


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("Bump requests from 2.32.3 to 2.32.4", "patch"),
        ("Bump requests from 2.32.3 to 2.33.0", "minor"),
        ("Bump requests from 2.32.3 to 3.0.0", "major"),
        ("chore(deps): bump fastmcp from v2.3.1 to v2.4.0 in /mcp", "minor"),
        ("Bump node from 22.4-alpine to 22.5-alpine", "minor"),
        ("Bump actions/checkout from 4 to 5", "major"),
        ("Bump ruff from 0.9 to 0.9.1", "patch"),
        # Suffixes that differ, versions that go down or nowhere, or are no numbers.
        ("Bump node from 22.4-alpine to 22.5-slim", "major"),
        ("Bump made-up from 2.0.0 to 1.9.0", "major"),
        ("Bump made-up from 2.0.0 to 2.0.0", "major"),
        ("Bump made-up from abc123 to def456", "major"),
        # A grouped update names no single step.
        ("Bump the pip group across 1 directory with 3 updates", "major"),
        ("Update a thing", "major"),
    ],
)
def test_dependabot_is_read_from_its_title_as_semver(title, kind):
    assert update_type(dependabot(title)) == kind


@pytest.mark.parametrize(("path"), ["Dockerfile", "mcp/Dockerfile", "docker/made-up/Dockerfile.dev", "build/app.Containerfile"])
def test_a_minor_that_touches_a_dockerfile_counts_as_a_major(path):
    assert update_type(dependabot("Bump python from 3.14-slim to 3.15-slim in /", files=(path,))) == "major"
    assert update_type(renovate("update:minor", files=(path,))) == "major"
    # A patch of the runtime image is still a patch.
    assert update_type(dependabot("Bump python from 3.14.1-slim to 3.14.2-slim in /", files=(path,))) == "patch"


def test_a_digest_only_pr_is_digest_whatever_its_label():
    assert update_type(renovate("update:major", digest_only=True)) == "digest"


def test_anyone_elses_pr_reads_as_a_major():
    assert update_type(pr(labels=("update:patch",))) == "major"


def test_semver_step_pads_short_versions():
    assert semver_step("1", "1.1") == "minor"
    assert semver_step("v1.2", "v1.2.1") == "patch"


@pytest.mark.parametrize(
    ("found", "why"),
    [
        (renovate("update:patch"), None),
        (renovate("update:minor"), None),
        (renovate("update:major"), "major"),
        (renovate(), "major"),
        (renovate("update:patch", "manual-review"), "manual-review"),
        (dependabot("Bump requests from 2.32.3 to 2.32.4"), None),
        (dependabot("Bump requests from 2.32.3 to 3.0.0"), "major"),
    ],
)
def test_the_operator_approves_a_major_and_a_held_bump(found, why):
    assert operator_approves(found) == why
