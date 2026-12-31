"""A run's GitHub token: an installation token of the App `sometimeskind-pilot`, narrowed to
its stage's permissions and repos (#3001, "Stages: contracts and credentials").

The App's private key stays where it is. `gh-app-token` (ucore/gh-app-token.sh) reads it from
1Password as `core` and signs the JWT, as it does for the token every `core` session uses;
`gh-app-token narrow` takes the token call's body on stdin and prints GitHub's answer,
writing no file. That is the one injected call (`Mint`): everything else here is pure, and
the tests use a fake.

- The body is `repositories` (names, without the owner: one installation, one owner) and
  `permissions`, both always set: GitHub reads a call without them as "everything the App
  has". The stage's `repos` says which: `item` (the item's repo), `item-and-homelab` (and
  the repo with issues = true), `item-homelab-and-carried` (and the repos whose merges a digest
  PR's item names in `carries`, homelab#4787), `all` (every repo in [[github.repos]]). An
  item's repo must be one of those: it is board data, and must not widen a token to a repo the
  factory doesn't know. A carried one that is not is left out.
- `workflows: write` is never among the stage's own permissions: a stage whose `[token]` says
  `workflows = "listed-repos"` gets it for an item whose repo has `workflows = true` in
  [[github.repos]], and for no other (homelab#4109).
- GitHub's answer is checked against the body: a permission or a repo the call did not ask
  for (but `metadata: read`, which every token carries) refuses the token.
- A stage without a `[token]` gets none.
- The token is a `Secret`: no log line, exception message or repr shows it. Errors carry
  `gh-app-token`'s stderr, never its stdout, which holds the token.

An installation token lasts one hour and a `work` run may take 180 minutes, so a live run's
token is renewed before it ends (homelab#3482, `renew`; the runner's `renew_tokens` says when
and how it reaches the run). A renewal asks for the repos and permissions GitHub granted the
run's first token, as the run's record keeps them (`held`), never for the stage's as the
config has them now: a run's reach never grows after its start. The answer is checked as the
first one was.

**A repo the run only reads** (homelab#4306, `mint_read`). An installation token has one set
of permissions for all of its repos, so a `work` run's token, which writes, can't also reach
a repo the run must not write. A stage whose `[token]` says `reads = "issue-repo"` gets a
second token for an item whose issue is in a repo its own token does not reach: that one
repo, `contents: read`, nothing else. It is a credential of its own in the unit, used once,
by the setup's clone (homelab's `ucore/factory/factory-run-unit.sh`), and never renewed: the
clone is whole, so nothing fetches from that repo after the start.
"""

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .config import CARRIED_TOO, Config, Stage
from .secret import Secret

GH_APP_TOKEN = Path.home() / ".local/bin/gh-app-token"
# Signing (op, openssl) and the call: a few seconds, well under the tick's 50.
TIMEOUT_SECONDS = 30
# Every installation token can read the repos' metadata, asked for or not.
IMPLIED = {"metadata": "read"}
# A repo and a permission's level as a run's record may name them for a renewal.
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
LEVELS = ("read", "write", "admin")
# All a read token may do, whatever the stage's own token may.
READ_PERMISSIONS = MappingProxyType({"contents": "read"})

Mint = Callable[[dict[str, Any]], dict[str, Any]]


class TokenError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitHubToken:
    token: Secret
    expires_at: str
    # owner/name, as the token call answered.
    repositories: tuple[str, ...]
    permissions: Mapping[str, str]


def item_repo(item: dict[str, Any]) -> str:
    """The repo an item is about: a PR stage item's `repo`, an assess item's issue or PR."""
    fields = item.get("fields") or {}
    if fields.get("repo"):
        return fields["repo"]
    for key in ("issue", "pr"):
        if fields.get(key):
            return fields[key]["repo"]
    raise TokenError(f"item {item.get('id')} names no repo")


def repos_for(stage: Stage, item: dict[str, Any], cfg: Config) -> list[str]:
    """The repos (owner/name) the stage's token reaches for this item."""
    assert stage.token is not None
    configured = [repo.name for repo in cfg.repos]
    if stage.token.repos == "all":
        return sorted(configured)
    own = item_repo(item)
    if own not in configured:
        raise TokenError(f"item {item.get('id')} is about {own}, which is not in [[github.repos]]")
    if stage.token.repos == "item":
        return [own]
    carried = _carried_repos(item, own, configured) if stage.token.repos == CARRIED_TOO else set()
    return sorted({own, cfg.issue_repo} | carried)


def _carried_repos(item: dict[str, Any], own: str, configured: Sequence[str]) -> set[str]:
    """The repos whose merges a digest PR's item says it carries (`carries`, homelab#4654), of
    those the factory knows with the item's owner. The list is board data, as `read_repo`'s
    issue is: a repo that is not one of them is left out, and the run starts without it."""
    carries = (item.get("fields") or {}).get("carries")
    names = [entry.get("repo") for entry in carries if isinstance(entry, dict)] if isinstance(carries, list) else []
    return {name for name in configured if name in names and name.split("/", 1)[0] == own.split("/", 1)[0]}


def body(stage: Stage, item: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """The token call's body for a run of `stage` on `item`."""
    assert stage.token is not None
    repos = repos_for(stage, item, cfg)
    owners = {repo.split("/", 1)[0] for repo in repos}
    if len(owners) != 1:
        raise TokenError(f"one installation has one owner, and the token would reach {sorted(owners)}")
    permissions = dict(stage.token.permissions)
    listed = {repo.name for repo in cfg.repos if repo.workflows}
    # Every repo the token reaches is listed, not only the item's: the permission is for all.
    if stage.token.workflows == "listed-repos" and set(repos) <= listed:
        permissions["workflows"] = "write"
    return {"repositories": [repo.split("/", 1)[1] for repo in repos], "permissions": permissions}


def read_repo(stage: Stage, item: dict[str, Any], cfg: Config) -> str | None:
    """The repo (owner/name) a run of `stage` on `item` reads with a token of its own, or
    None: the repo of the item's issue, when the stage reads it, the run's own token does
    not reach it and it is one of [[github.repos]] with the item's owner. The issue is board
    data: a repo the factory doesn't know is never read."""
    if stage.token is None or stage.token.reads != "issue-repo":
        return None
    issue = (item.get("fields") or {}).get("issue")
    name = issue.get("repo") if isinstance(issue, dict) else None
    if not isinstance(name, str) or name not in {repo.name for repo in cfg.repos}:
        return None
    reached = repos_for(stage, item, cfg)
    if name in reached or name.split("/", 1)[0] != reached[0].split("/", 1)[0]:
        return None
    return name


def gh_app_token(request: dict[str, Any]) -> dict[str, Any]:
    """`gh-app-token narrow`: GitHub's answer to the token call. Runs as `core`, the only
    user that can read the App's key."""
    done = subprocess.run(
        [str(GH_APP_TOKEN), "narrow"],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    if done.returncode != 0:
        # stderr only: stdout is where the token would be.
        said = (done.stderr.strip().splitlines() or ["no message"])[-1][:200]
        raise TokenError(f"gh-app-token narrow failed: {said}")
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise TokenError("gh-app-token narrow printed no JSON") from None


def _checked(request: dict[str, Any], asked: set[str], answer: Any) -> GitHubToken:
    """GitHub's answer to `request` as a token, refused when it is wider than was asked:
    `asked` is the repos (owner/name) the call named."""
    if not isinstance(answer, dict) or not isinstance(answer.get("token"), str) or not answer["token"]:
        raise TokenError("the token call answered without a token")
    granted = answer.get("permissions")
    repositories = answer.get("repositories")
    if not isinstance(granted, dict) or not isinstance(repositories, list):
        raise TokenError("the token call answered without its permissions and repositories")
    wider = sorted(
        f"{name}:{level}"
        for name, level in granted.items()
        if request["permissions"].get(name) != level and IMPLIED.get(name) != level
    )
    if wider:
        raise TokenError(f"GitHub granted more than was asked: {', '.join(wider)}")
    names = sorted(repo.get("full_name", "") for repo in repositories if isinstance(repo, dict))
    if not names or len(names) != len(repositories) or not set(names) <= asked:
        raise TokenError("GitHub's answer names other repositories than were asked for")
    return GitHubToken(
        token=Secret(answer["token"]),
        expires_at=str(answer.get("expires_at")),
        repositories=tuple(names),
        permissions=MappingProxyType(dict(granted)),
    )


def mint(stage: Stage, item: dict[str, Any], cfg: Config, call: Mint = gh_app_token) -> GitHubToken | None:
    """A token for a run of `stage` on `item`, or None for a stage that gets none."""
    if stage.token is None:
        return None
    request = body(stage, item, cfg)
    return _checked(request, set(repos_for(stage, item, cfg)), call(request))


def mint_read(stage: Stage, item: dict[str, Any], cfg: Config, call: Mint = gh_app_token) -> GitHubToken | None:
    """The token a run of `stage` on `item` clones the repo it only reads with (`read_repo`),
    or None when there is no such repo. Checked as the run's own token is: an answer that
    grants more than `contents: read`, or names another repo, is refused."""
    name = read_repo(stage, item, cfg)
    if name is None:
        return None
    request = {"repositories": [name.split("/", 1)[1]], "permissions": dict(READ_PERMISSIONS)}
    return _checked(request, {name}, call(request))


def held(token: GitHubToken) -> dict[str, Any]:
    """What a run's record keeps of its token, for its renewal: when it ends and what GitHub
    granted it. Never the token."""
    return {
        "expires_at": token.expires_at,
        "repositories": list(token.repositories),
        "permissions": dict(token.permissions),
    }


def renew(repositories: Any, permissions: Any, call: Mint = gh_app_token) -> GitHubToken:
    """A new token for a live run, with the repos (owner/name) and permissions its record
    says its first token had (`held`). The record is a file: anything in it that is not a
    list of repos of one owner and a map of permissions mints nothing, so a damaged record
    can't ask for "everything the App has"."""
    if (
        not isinstance(repositories, Sequence)
        or isinstance(repositories, str)
        or not repositories
        or not all(isinstance(repo, str) and REPO.fullmatch(repo) for repo in repositories)
    ):
        raise TokenError("the run's record names no repositories to renew its token for")
    if (
        not isinstance(permissions, Mapping)
        or not permissions
        or not all(isinstance(name, str) and level in LEVELS for name, level in permissions.items())
    ):
        raise TokenError("the run's record names no permissions to renew its token with")
    owners = {repo.split("/", 1)[0] for repo in repositories}
    if len(owners) != 1:
        raise TokenError(f"one installation has one owner, and the token would reach {sorted(owners)}")
    request = {
        "repositories": sorted(repo.split("/", 1)[1] for repo in repositories),
        "permissions": dict(permissions),
    }
    return _checked(request, set(repositories), call(request))
