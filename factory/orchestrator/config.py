"""Reads factory/factory.toml and each stage's factory/stages/<stage>/stage.toml. An unknown
key is an error: a typo must not become a default."""

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time, timedelta
from pathlib import Path
from types import MappingProxyType

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "factory.toml"
MODES = ("github-only", "log-only", "write")
# The dispatcher: off; the whole decision logged with nothing claimed; or `run`: claim, mint
# the run's GitHub token and start the run's unit (runner.py). With no stage switched on,
# `run` starts nothing.
RUN_MODE = "run"
DISPATCHER_MODES = ("off", "dry-run", RUN_MODE)
# The merge script (merge.py): off; what it would merge logged, with the PR read again and
# nothing merged; or `run`: it merges. It runs after the dispatcher's read of the pause, so it
# needs a dispatcher that is not off.
MERGE_MODES = ("off", "dry-run", RUN_MODE)
# How a `work` ticket's next run goes on in its parked directory (homelab#3693): `resume` the
# ticket's session; `handoff`, a new session, with what the earlier run left for it; or
# `split` by the ticket's issue number, so the two arms run side by side (tickets.arm).
CONTINUATIONS = ("resume", "handoff", "split")
# Where a stage's runs run (homelab#4677): as units of the user `factory` on pilot, or as pods
# on silhouette (pod_runner.py), which start from the run image, `[runner] run_image`.
PILOT, SILHOUETTE = "pilot", "silhouette"
RUNS_ON = (PILOT, SILHOUETTE)
# The run image, by digest: a tag could be another image for the next run.
RUN_IMAGE = re.compile(r"ghcr\.io/sometimeskind/factory-run(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}")
# The usage pools a run may spend (homelab#4814): the Claude subscription's, which every run of
# Claude Code is in, and the two of the Google account `agy` signs in to, its Claude models' and
# its Gemini models'.
CLAUDE_POOL = "claude"
AGY_CLAUDE, AGY_GEMINI = "agy-claude", "agy-gemini"
AGY_POOLS = (AGY_CLAUDE, AGY_GEMINI)
# The one stage that may run in an `agy` pool: its role has `agy` settings, and it works without
# the Grafana gate, an MCP server and a resumed session, which no `agy` run gets.
AGY_STAGE = "review"
# The stages a stage.toml may define: the board's stage kinds but `merge`, which is a script
# in the tick and takes no seat. A misspelt directory must not leave a stage unread. `plan`
# (homelab#4078, the board's since factory-board#63) writes an issue's `## Order` list.
# `incident` (homelab#4070) works a page. `approver` (homelab#4574, the board's since
# factory-board#101) judges one request that is pending at the tool gateway. `postmortem`
# (homelab#4726, the board's since factory-board#115) looks back at an incident a run closed.
APPROVER = "approver"
STAGE_NAMES = ("assess", "work", "review", "deploy-check", "plan", "incident", APPROVER, "postmortem", "retro", "health", "digest")
# A seat's types. The third is the approver stage's, and that stage has no other (the board's
# rule too): the run that asked holds a normal or an urgent seat while it waits for the verdict.
APPROVER_SEAT = "approver"
SEAT_TYPES = ("normal", "urgent", APPROVER_SEAT)
# The board's rule for a seat's name (factory-board, kinds.py `Seat`).
SEAT_NAME = re.compile(r"[a-z]+(-[a-z]+)*")
SEAT_NAME_MAX = 40
# The board's limit on a claim's time cap (claim_item).
CAP_MAX_MINUTES = 1440
# Which repos a stage's GitHub token reaches: the item's own; the item's and homelab (the
# repo with issues = true, which every repo deploys through); those two and the repos whose
# merges a digest PR's item carries (`carries`), to read only (homelab#4787); every repo in
# [[github.repos]].
CARRIED_TOO = "item-homelab-and-carried"
TOKEN_REPOS = ("item", "item-and-homelab", CARRIED_TOO, "all")
# A repo a run reads beside those, with a second token that is `contents: read` on it alone
# (homelab#4306): the repo of the item's issue, when the item's token does not reach it.
TOKEN_READS = ("issue-repo",)
# Where a stage's token may also push under .github/workflows/ (homelab#4109): only when the
# item's repo has `workflows = true` in [[github.repos]].
TOKEN_WORKFLOWS = ("listed-repos",)
# The repository permissions GitHub accepts on an installation token, with their levels (the
# `app-permissions` schema of GitHub's REST API description, read 2026-11-26). Organization
# and account permissions are refused too: no stage needs one.
TOKEN_PERMISSIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        name: ("read", "write")
        for name in (
            "actions", "administration", "artifact_metadata", "attestations", "checks",
            "code_quality", "codespaces", "contents", "dependabot_secrets", "deployments",
            "discussions", "environments", "issues", "merge_queues", "metadata", "packages",
            "pages", "pull_requests", "repository_custom_properties", "repository_hooks",
            "secret_scanning_alerts", "secrets", "security_events", "single_file", "statuses",
            "vulnerability_alerts",
        )
    }
    | {"repository_projects": ("read", "write", "admin"), "workflows": ("write",)}
)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Repo:
    name: str
    issues: bool = False
    work_docs: str | None = None
    # Path prefixes whose change deploys something. A merged PR that touches none of them
    # gets its deploy-check written closed, as "nothing to deploy".
    deploy_paths: tuple[str, ...] = ()
    # A satellite's merge deploys nothing by itself: its image goes live through a PR in
    # this repo, so its deploy-check is written closed, as "deploys through homelab".
    deploys_through: str | None = None
    # The factory may merge this repo's PRs: the reconciler writes a `merge` item for a PR
    # that meets every condition, and the merge script merges it. Without it nothing here
    # is merged by the factory.
    merge: bool = False
    # Path prefixes, each with its Terraform root module, whose change only the operator
    # applies and nothing at home shows. A merged PR that touches one gets a terraform-apply
    # item per module, and its deploy-check waits on them (#3312).
    hand_applied: tuple[tuple[str, str], ...] = ()
    # Path prefixes a dependency bump there takes an infra window or the workstation to roll
    # out (the `dependency-upgrades` skill's types B to E): a dependency PR that touches one
    # is merged by the operator's interactive session, never by the factory.
    session_paths: tuple[str, ...] = ()
    # Every PR in this repo merges only with the operator's approval of its head, whatever
    # its CODEOWNERS says, as `[merge] approve_every_pr` does for all repos. For the repos
    # whose code authenticates or runs the factory (factory-board), so the gate does not
    # rest on a file in that repo (homelab#3254).
    approve_every_pr: bool = False
    # Path prefixes, each with its Terraform root module, whose change only the operator
    # applies and the cluster then shows (talos/ and what it reads). A merged PR that touches one gets a
    # terraform-apply item per module, as `hand_applied` does, and its deploy-check waits on
    # them, but does not name them: the run still looks for the change (#3857).
    cluster_applied: tuple[tuple[str, str], ...] = ()
    # A run whose stage says `workflows = "listed-repos"` may change .github/workflows/ here.
    # Such a change runs on its branch before any review, with the repo's Actions secrets, so
    # those are checked before this is set (homelab#4109,
    # docs/notes/work-pushes-workflows-in-listed-repos.md).
    workflows: bool = False
    # Path prefixes pilot runs from installed copies: a change there is live only once the
    # operator pulls the checkout and runs the bootstrap again. A merged PR that touches one
    # gets a `manual` item for that, and its deploy-check waits on it (homelab#4818).
    installed_paths: tuple[str, ...] = ()
    # The paths under them that are never an installed copy (tests, what is read from a checkout).
    not_installed: tuple[str, ...] = ()

    def installs(self, path: str) -> bool:
        """Pilot runs this path from an installed copy. A Markdown file is never one."""
        return path.startswith(self.installed_paths) and not path.endswith(".md") and not path.startswith(self.not_installed)


# The Terraform root modules the board's terraform-apply item takes: homelab's, and silhouette,
# this repo's infra/silhouette/ (homelab#4355).
TERRAFORM_MODULES = frozenset({"talos", "backblaze", "desec", "cloudflare", "tailscale", "hetzner", "uptimerobot", "silhouette"})

# The satellite chain's registry: ghcr.io and the owner the images are under. The revision
# label is read with ghcr's anonymous pull token (chain.py), so no other registry is taken.
CHAIN_REGISTRY = re.compile(r"ghcr\.io/[a-z0-9][a-z0-9-]{0,38}")
# An image's name under the registry's owner, as a repository name in it may be.
WORKFLOW_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.ya?ml")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
IMAGE_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
# How long the chain may wait for a digest PR, at most: a day, as a deploy check's release.
DIGEST_WAIT_MAX_HOURS = 24


@dataclass(frozen=True)
class ChainImage:
    """One image of ours the cluster pins by digest, and the merge that builds it (#3477)."""

    # Its name under the registry: `<registry>/<name>`.
    name: str
    # The repo whose merge builds it: a satellite, or a repo with deploy_paths (homelab,
    # for an image it builds itself).
    repo: str
    # The Actions workflow, by its name, whose run on the merge commit builds and pushes it.
    workflow: str
    # In a repo with deploy_paths only: the path prefix whose change builds the image. A
    # satellite's every merge is chained: one that ran no workflow built nothing.
    path: str | None = None
    # That workflow's file under .github/workflows/, whose attestation a digest needs
    # (attestations.py, homelab#3152). None only for an image in `unattested`.
    workflow_file: str | None = None
    # The branch its attestation has to come from: its repo's default.
    branch: str = "main"


@dataclass(frozen=True)
class Chain:
    """The satellite chain (#3477): a merge that builds one of these images goes live through
    Renovate's digest PR in the issue repo, the one that pins a digest whose revision label is
    the merge or a later commit. That PR's deploy check is the real one."""

    registry: str = "ghcr.io/sometimeskind"
    images: tuple[ChainImage, ...] = ()
    # Images of ours the chain leaves out: a merge that builds only one of them keeps the
    # deploy check it had before the chain.
    outside: tuple[str, ...] = ()
    # Images of ours that no homelab manifest pins (homelab#4864): a digest PR that pins one needs
    # its attestation as any other does, but no digest PR of homelab's ever carries a merge that
    # builds one, so such a merge isn't chained and keeps the deploy check it had.
    attest_only: tuple[ChainImage, ...] = ()
    # Images of ours whose digest PRs merge without a verified attestation (homelab#3152).
    unattested: frozenset[str] = frozenset()
    # A merge whose image built and that no digest PR carries after this long gets a
    # `decision` item: the build pushed nothing, or Renovate has not run.
    digest_wait: timedelta = timedelta(hours=3)

    def of(self, repo: str) -> tuple[ChainImage, ...]:
        """The images a merge in this repo may build."""
        return tuple(image for image in self.images if image.repo == repo)


@dataclass(frozen=True)
class Seat:
    # A capital city's name, unique across the factory: the board shows it on the claim.
    name: str
    # "normal" takes any item but an approver's, "urgent" an urgent one only, "approver" an
    # approver's only.
    type: str


@dataclass(frozen=True)
class TokenSpec:
    """What a run's GitHub token is narrowed to."""

    # One of TOKEN_REPOS.
    repos: str
    permissions: Mapping[str, str]
    # One of TOKEN_READS, or None: the run reads no repo but its token's.
    reads: str | None = None
    # One of TOKEN_WORKFLOWS, or None: the token never has `workflows: write`.
    workflows: str | None = None


@dataclass(frozen=True)
class Stage:
    name: str
    # Minutes a run may take. The board ends the claim ten minutes after it.
    cap_minutes: int
    seats: tuple[Seat, ...]
    # None: the run gets no GitHub token.
    token: TokenSpec | None = None
    # The run reads the cluster: its unit checks factory's kubeconfig before the agent starts.
    kubectl: bool = False
    # The model a run starts on while the role's own is past its usage limit (#3235). None:
    # the stage has no fallback, and a usage limit stops every stage, as before.
    fallback_model: str | None = None
    # The run gets the Grafana gate as an MCP server (#3275): Prometheus, alert state
    # and Loki, through /run/factory-grafana-mcp.sock (docs/README.md, "Grafana in a run").
    grafana: bool = False
    # The review stage only (#3411): the model a review of a Renovate or Dependabot PR starts
    # on, in place of the role's own. None: every review starts on the role's model.
    dependency_model: str | None = None
    # The review stage only (#3429): the model a review of a PR of at most `small_lines` changed
    # lines (additions + deletions) starts on, in place of the role's own. A dependency PR keeps
    # `dependency_model`. None: every other review starts on the role's model.
    small_model: str | None = None
    small_lines: int | None = None
    # The review stage only (#3410): the shadow arms, `[[shadows]]` in stage.toml. Each closed
    # review is reviewed again by every arm, in shadow (shadow.py): no claim, no verdict,
    # nothing written to the PR. Empty: no shadow run.
    shadows: tuple["ShadowArm", ...] = ()
    # How the stage's Claude runs start (#3242): "claude" is `claude -p` (claude_code.py),
    # "claude-bg" a background session, `claude --bg` (claude_bg.py). A harness module's NAME.
    harness: str = "claude"
    # The run gets the tool gateway as an MCP server (homelab#3991): it signs in there with
    # the gateway token its claim came with, which the unit holds as a credential
    # (docs/pilot/README.md in homelab, "Run identity at the tool gateway"). A shadow arm
    # has no claim and so never gets it.
    gateway: bool = False
    # The built-in tools the stage's runs have at all, by name (homelab#3890: a leaner fixed
    # prompt). Empty: Claude Code's default set. The role's allow and deny rules still hold.
    tools: tuple[str, ...] = ()
    # The per-machine sections of Claude Code's system prompt go into the first message
    # (homelab#3890), so the system prompt is the same in every run of the stage.
    static_system_prompt: bool = False
    # One of RUNS_ON. A shadow arm's runs are units on pilot whatever this says.
    runs_on: str = PILOT


@dataclass(frozen=True)
class ShadowArm:
    """One shadow reviewer (#3410): a harness and a model, beside the review stage's own."""

    # Lower-case letters: the arm's directory under each PR's results, and its log lines.
    name: str
    # A harness module's NAME: SHADOW_HARNESSES.
    harness: str
    model: str
    # The Grafana gate as the arm's one MCP server, as the review stage has it. Never for agy
    # (AGENTS.md, "Exception (#3410)").
    grafana: bool = False


@dataclass(frozen=True)
class Pool:
    """One of AGY_POOLS (homelab#4814): `[dispatcher.pools.<name>]`."""

    # No run starts in the pool while this share of its 5-hour window, or that share of its
    # weekly one, is used.
    five_hour_share: float
    seven_day_share: float
    # The model a run in the pool starts on, as `agy` names it. None: no stage may list the pool.
    model: str | None = None


@dataclass(frozen=True)
class Config:
    board_url: str
    reconciler_token: str
    dispatcher_token: str
    trusted_authors: frozenset[str]
    # Dependency bots: their PRs get nothing in build step 3's dry run.
    ignored_authors: frozenset[str]
    # The login whose approval on a PR's head counts.
    operator: str
    parked_label: str
    repos: tuple[Repo, ...]
    mode: str
    quiet_period: timedelta
    closed_lookback: timedelta
    full_read: timedelta
    item_lookback: timedelta
    deploy_check_delay: timedelta
    continuation_limit: int
    # Of those, how many may be for a `fixable` review block (#3001: two rounds a PR).
    fixable_rounds: int
    # A `work` ticket's cap: points of the 5-hour window its runs may use before the operator
    # is asked (ticket_caps.py). The operator, 2026-11-29: in usage, not dollars.
    ticket_points: int
    orphan_sweep: bool
    orphan_limit: int
    pr_orphan_after: timedelta
    dispatcher_mode: str
    # The stages a run may be started for. A defined stage that is not listed starts nothing.
    switched_on: frozenset[str]
    # Pilot's limit: at most this many seats of each of SEAT_TYPES occupied at once, across
    # every stage.
    pilot_seats: Mapping[str, int]
    memory_floor_mb: int
    # Starts in any hour, across every stage but deploy-check: a guard against runaway starts.
    starts_per_hour: int
    # Deploy-check starts in any hour, counted apart (#3414): a burst of these short runs no
    # longer holds the other stages, and a deploy check retried in a loop is still capped.
    deploy_check_starts_per_hour: int
    usage_backoff: timedelta
    # No run starts while this share of the 5-hour window, or that share of the weekly one,
    # is used (#3240). A run that is going finishes.
    five_hour_share: float
    seven_day_share: float
    # How long a stored reading of the windows is believed while the gate is closed.
    usage_reading: timedelta
    # factory/stages/<stage>/stage.toml, by stage. A stage without one is never started.
    stages: Mapping[str, Stage]
    # One of MERGE_MODES. Which repos it merges in is each repo's `merge`.
    merge_mode: str = "off"
    # Every PR merges only with the operator's approval of its head, code-owned or not
    # (2026-11-29: until the stages can read alert state and Loki).
    approve_every_pr: bool = False
    # An urgent item starts while the 5-hour window is under this share, past
    # `five_hour_share` (#3453); the weekly share holds it as any other. None: an urgent item
    # is held at `five_hour_share` like any other.
    urgent_five_hour_share: float | None = None
    # No run starts while the factory's own runs have used this share of the current 5-hour
    # window, or that share of the current week, whatever the operator's sessions used
    # (#3753, `own-share`). An urgent item is held by the weekly one only. None: that half of
    # the gate is off.
    own_five_hour_share: float | None = None
    own_seven_day_share: float | None = None
    # The satellite chain's table (#3477). Empty: every merge's deploy check is as before.
    chain: Chain = Chain()
    # One of CONTINUATIONS: `[runner] continuation`. "resume" is how a ticket went on before
    # homelab#3693.
    continuation: str = "resume"
    # `[runner] run_image` (RUN_IMAGE): what a run on silhouette starts from. None only while no
    # stage runs there.
    run_image: str | None = None
    # The day's items (homelab#3975): from when each day, in UTC, the `health` item is written,
    # and the `digest` item although `health` is still open. The committed definition needs
    # both; None, which only a Config built by hand has, writes neither item.
    health_at: time | None = None
    digest_at: time | None = None
    # `[health] dry_run` (homelab#4674): while it holds, a health run files no issue and writes
    # no operator item. A definition that does not say is dry.
    health_dry_run: bool = True
    # The `agy` pools, by name (homelab#4814). The `claude` pool's shares are the ones above.
    pools: Mapping[str, Pool] = field(default_factory=dict)
    # The pools a stage's runs may start in, in the order they are tried (`pools_of`).
    stage_pools: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def issue_repo(self) -> str:
        """The repo whose issues PRs reference: the first with issues = true."""
        return next(repo.name for repo in self.repos if repo.issues)

    def pools_of(self, stage: str) -> tuple[str, ...]:
        """The pools a run of the stage may start in, in order: `claude` alone unless
        `[dispatcher.stage_pools]` names the stage."""
        return self.stage_pools.get(stage, (CLAUDE_POOL,))


def _take(table: dict, name: str, keys: dict[str, type], optional: frozenset[str] = frozenset()) -> dict:
    unknown = sorted(set(table) - set(keys))
    if unknown:
        raise ConfigError(f"[{name}] has unknown key(s): {', '.join(unknown)}")
    for key, kind in keys.items():
        if key not in table:
            if key in optional:
                continue
            raise ConfigError(f"[{name}] needs {key}")
        # bool is an int in Python; a number where a flag belongs (or the reverse) is a mistake.
        if type(table[key]) is not kind:
            raise ConfigError(f"[{name}] {key} must be a {kind.__name__}")
    return table


# An hour of the day as factory.toml writes it: 05:30, never 5:30 or 24:00.
HOUR_OF_DAY = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _hour(table: dict, name: str, key: str) -> time:
    if not HOUR_OF_DAY.fullmatch(table[key]):
        raise ConfigError(f"[{name}] {key} {table[key]!r} is not a time of day: HH:MM, from 00:00 to 23:59")
    return time.fromisoformat(table[key])


def _token(where: str, table: dict) -> TokenSpec:
    _take(
        table,
        f"{where} token",
        {"repos": str, "permissions": dict, "reads": str, "workflows": str},
        optional=frozenset({"reads", "workflows"}),
    )
    if table["repos"] not in TOKEN_REPOS:
        raise ConfigError(f"[{where} token] repos must be one of: {', '.join(TOKEN_REPOS)}")
    if "reads" in table and table["reads"] not in TOKEN_READS:
        raise ConfigError(f"[{where} token] reads must be one of: {', '.join(TOKEN_READS)}")
    if "workflows" in table and table["workflows"] not in TOKEN_WORKFLOWS:
        raise ConfigError(f"[{where} token] workflows must be one of: {', '.join(TOKEN_WORKFLOWS)}")
    # A token has one set of permissions for all its repos: one that reaches a second repo
    # would carry the listed repo's grant there.
    if "workflows" in table and table["repos"] != "item":
        raise ConfigError(f"[{where} token] workflows needs repos = \"item\"")
    # GitHub reads a token call without permissions as "all the App has": never that.
    if not table["permissions"]:
        raise ConfigError(f"[{where} token.permissions] names no permission")
    for permission, level in table["permissions"].items():
        if permission == "workflows":
            raise ConfigError(f"[{where} token.permissions] workflows is granted per repo: [{where} token] workflows")
        if permission not in TOKEN_PERMISSIONS:
            raise ConfigError(f"[{where} token.permissions] {permission} is not a repository permission GitHub knows")
        if level not in TOKEN_PERMISSIONS[permission]:
            allowed = ", ".join(TOKEN_PERMISSIONS[permission])
            raise ConfigError(f"[{where} token.permissions] {permission} is {allowed}, not {level!r}")
    # A token has one set of permissions for all its repos, and the carried ones are board data.
    if table["repos"] == CARRIED_TOO and set(table["permissions"].values()) != {"read"}:
        raise ConfigError(f"[{where} token] repos = \"{CARRIED_TOO}\" needs every permission to be read")
    return TokenSpec(
        table["repos"], MappingProxyType(dict(table["permissions"])), table.get("reads"), table.get("workflows")
    )


# A model ID as the harness takes it on its command line: never an option.
MODEL = re.compile(r"claude-[a-z0-9]+(?:-[a-z0-9]+){0,6}")
# A shadow arm's harness and the shape of the model it takes (#3410): Claude Code's model IDs,
# and agy's, which carry the effort in the name (gemini-4-neon-high).
# A stage's harness (#3242), by the NAME of its module.
RUN_HARNESSES = ("claude", "claude-bg")
# A built-in tool's name, for a stage's `tools`: never a rule (`Bash(git *)`) or `default`.
TOOL = re.compile(r"[A-Z][A-Za-z]+")
SHADOW_HARNESSES = {"claude": MODEL, "agy": re.compile(r"gemini-[a-z0-9]+(?:-[a-z0-9]+){0,6}")}
SHADOW_NAME = re.compile(r"[a-z]{1,20}")
# The model IDs an `agy` pool's runs may start on. AGY_CLAUDE has none yet: how `agy` names its
# Claude models has to be read from `agy` itself first (homelab#4814), and until it is here the
# pool takes no model, so no stage can list it.
POOL_MODELS: Mapping[str, re.Pattern[str]] = MappingProxyType({AGY_GEMINI: SHADOW_HARNESSES["agy"]})


def _shadows(where: str, entries: object) -> tuple[ShadowArm, ...]:
    if type(entries) is not list or not entries:
        raise ConfigError(f"[[{where} shadows]] must be a list of tables, with one arm at least")
    arms = []
    for entry in entries:
        if type(entry) is not dict:
            raise ConfigError(f"[[{where} shadows]] must be tables")
        _take(entry, f"{where} shadows", {"name": str, "harness": str, "model": str, "grafana": bool}, optional=frozenset({"grafana"}))
        name, harness = entry["name"], entry["harness"]
        if not SHADOW_NAME.fullmatch(name) or name == "review":
            raise ConfigError(f"[[{where} shadows]] {name!r} is not an arm's name: lower-case letters, and not review")
        if harness not in SHADOW_HARNESSES:
            raise ConfigError(f"[[{where} shadows]] {name}: harness is one of {', '.join(SHADOW_HARNESSES)}, not {harness!r}")
        if not SHADOW_HARNESSES[harness].fullmatch(entry["model"]):
            raise ConfigError(f"[[{where} shadows]] {name}: {entry['model']!r} is not a model ID of {harness}")
        if harness == "agy" and entry.get("grafana", False):
            raise ConfigError(f"[[{where} shadows]] {name}: an agy run gets no Grafana (AGENTS.md, Exception (#3410))")
        arms.append(ShadowArm(name, harness, entry["model"], entry.get("grafana", False)))
    names = [arm.name for arm in arms]
    if len(set(names)) != len(names):
        raise ConfigError(f"[[{where} shadows]] names an arm twice")
    return tuple(arms)


def _stage(name: str, table: dict) -> Stage:
    where = f"stages/{name}"
    if name not in STAGE_NAMES:
        raise ConfigError(f"[{where}] is not a stage: {', '.join(STAGE_NAMES)}")
    _take(
        table,
        where,
        {
            "cap_minutes": int, "seats": list, "token": dict, "kubectl": bool, "fallback_model": str, "grafana": bool,
            "dependency_model": str, "small_model": str, "small_lines": int, "shadows": list, "harness": str,
            "gateway": bool, "tools": list, "static_system_prompt": bool, "runs_on": str,
        },
        optional=frozenset({
            "token", "kubectl", "fallback_model", "grafana", "dependency_model", "small_model", "small_lines", "shadows",
            "harness", "gateway", "tools", "static_system_prompt", "runs_on",
        }),
    )
    if table.get("runs_on", PILOT) not in RUNS_ON:
        raise ConfigError(f"[{where}] runs_on is one of {', '.join(RUNS_ON)}, not {table['runs_on']!r}")
    if table.get("harness", "claude") not in RUN_HARNESSES:
        raise ConfigError(f"[{where}] harness is one of {', '.join(RUN_HARNESSES)}, not {table['harness']!r}")
    if "tools" in table and not table["tools"]:
        raise ConfigError(f"[{where}] tools names no tool: leave it out for Claude Code's default set")
    for tool in table.get("tools", []):
        if type(tool) is not str or not TOOL.fullmatch(tool):
            raise ConfigError(f"[{where}] tools: {tool!r} is not a built-in tool's name, like Bash")
    for key in ("tools", "static_system_prompt"):
        if key in table and table.get("harness", "claude") != "claude":
            raise ConfigError(f"[{where}] {key}: only the claude harness passes it on (claude_code.py)")
    if "shadows" in table and name != "review":
        raise ConfigError(f"[{where}] shadows are the review stage's: no other stage's run is shadowed")
    if "shadows" in table and "token" not in table:
        raise ConfigError(f"[{where}] a shadow run reads the PR with a read-only copy of the stage's token: the stage needs one")
    for key in ("fallback_model", "dependency_model", "small_model"):
        if key in table and not MODEL.fullmatch(table[key]):
            raise ConfigError(f"[{where}] {key} {table[key]!r} is not a model ID: claude-<name>")
    if "dependency_model" in table and name != "review":
        raise ConfigError(f"[{where}] dependency_model is the review stage's: no other stage's item is a PR to review")
    for key in ("small_model", "small_lines"):
        if key in table and name != "review":
            raise ConfigError(f"[{where}] {key} is the review stage's: no other stage's item is a PR to review")
    if ("small_model" in table) != ("small_lines" in table):
        raise ConfigError(f"[{where}] small_model and small_lines go together: one without the other names no small PR")
    if "small_lines" in table and table["small_lines"] < 1:
        raise ConfigError(f"[{where}] small_lines must be 1 or more")
    if not 1 <= table["cap_minutes"] <= CAP_MAX_MINUTES:
        raise ConfigError(f"[{where}] cap_minutes must be 1 to {CAP_MAX_MINUTES}")
    if not table["seats"]:
        raise ConfigError(f"[{where}] has no seat: no run could start")
    seats = []
    for entry in table["seats"]:
        if type(entry) is not dict:
            raise ConfigError(f"[[{where} seats]] must be tables")
        _take(entry, f"{where} seats", {"name": str, "type": str})
        if len(entry["name"]) > SEAT_NAME_MAX or not SEAT_NAME.fullmatch(entry["name"]):
            raise ConfigError(
                f"[[{where} seats]] {entry['name']!r} is not a seat's name: lower-case letters and"
                f" single hyphens, at most {SEAT_NAME_MAX}"
            )
        types = [kind for kind in SEAT_TYPES if (kind == APPROVER_SEAT) == (name == APPROVER)]
        if entry["type"] not in types:
            raise ConfigError(f"[[{where} seats]] {entry['name']} is {' or '.join(types)}, not {entry['type']!r}")
        seats.append(Seat(entry["name"], entry["type"]))
    token = _token(where, table["token"]) if "token" in table else None
    return Stage(
        name, table["cap_minutes"], tuple(seats), token, table.get("kubectl", False), table.get("fallback_model"),
        table.get("grafana", False), table.get("dependency_model"), table.get("small_model"),
        table.get("small_lines"), _shadows(where, table["shadows"]) if "shadows" in table else (),
        table.get("harness", "claude"), table.get("gateway", False),
        tuple(table.get("tools", ())), table.get("static_system_prompt", False), table.get("runs_on", PILOT),
    )


def _pools(table: dict) -> dict[str, Pool]:
    """[dispatcher.pools.<pool>]: the shares and the model of each `agy` pool."""
    pools = {}
    for name, entry in table.items():
        where = f"dispatcher.pools.{name}"
        if name not in AGY_POOLS:
            raise ConfigError(f"[{where}] is not a pool with shares of its own: {', '.join(AGY_POOLS)}")
        if type(entry) is not dict:
            raise ConfigError(f"[{where}] must be a table")
        _take(entry, where, {"five_hour_share": float, "seven_day_share": float, "model": str}, optional=frozenset({"model"}))
        for share in ("five_hour_share", "seven_day_share"):
            if not 0 < entry[share] <= 1:
                raise ConfigError(f"[{where}] {share} is a share of the window, above 0 and at most 1.0")
        if "model" in entry:
            if name not in POOL_MODELS:
                raise ConfigError(f"[{where}] takes no model yet: its model IDs in agy are not checked (homelab#4814)")
            if not POOL_MODELS[name].fullmatch(entry["model"]):
                raise ConfigError(f"[{where}] {entry['model']!r} is not a model ID of the pool")
        pools[name] = Pool(entry["five_hour_share"], entry["seven_day_share"], entry.get("model"))
    return pools


def _stage_pools(table: dict, pools: Mapping[str, Pool], stages: Mapping[str, Stage]) -> dict[str, tuple[str, ...]]:
    """[dispatcher.stage_pools]: the pools of a stage's runs, in the order they are tried. The
    last is `claude`, under the gates every other stage has: a stage never waits on `agy`."""
    found = {}
    for name, listed in table.items():
        where = f"[dispatcher.stage_pools] {name}"
        if name not in stages:
            raise ConfigError(f"{where} has no stages/{name}/stage.toml")
        known = (*AGY_POOLS, CLAUDE_POOL)
        if type(listed) is not list or not all(isinstance(pool, str) and pool in known for pool in listed):
            raise ConfigError(f"{where} must be a list of pools: {', '.join(known)}")
        if len(set(listed)) != len(listed):
            raise ConfigError(f"{where} names a pool twice")
        if not listed or listed[-1] != CLAUDE_POOL:
            raise ConfigError(f"{where} must end with {CLAUDE_POOL}, which a run falls back to")
        agy = listed[:-1]
        if agy and name != AGY_STAGE:
            raise ConfigError(f"{where} names {agy[0]}: only the {AGY_STAGE} stage runs in an agy pool")
        for pool in agy:
            if pool not in pools or pools[pool].model is None:
                raise ConfigError(f"{where} names {pool}, which has no [dispatcher.pools.{pool}] with a model")
        if agy and stages[name].runs_on != PILOT:
            raise ConfigError(f"{where} names {agy[0]}: an agy run is a unit on {PILOT} only")
        if agy and stages[name].token is None:
            raise ConfigError(f"{where} names {agy[0]}: an agy run reads GitHub with a read-only copy of the stage's token, and it has none")
        found[name] = tuple(listed)
    return found


def _chain(table: dict, repos: list[Repo]) -> Chain:
    """[chain] and its [[chain.images]]: each image named once, in the table or outside it,
    built by a listed repo that deploys through another (a satellite) or by one with
    deploy_paths under a path prefix none of those cover (an image homelab builds itself)."""
    _take(table, "chain", {"registry": str, "digest_wait_hours": int, "outside": list, "unattested": list, "images": list, "attest_only": list}, optional=frozenset({"attest_only"}))
    if not CHAIN_REGISTRY.fullmatch(table["registry"]):
        raise ConfigError("[chain] registry is ghcr.io/<owner>: the revision label is read with ghcr's anonymous token")
    if not 1 <= table["digest_wait_hours"] <= DIGEST_WAIT_MAX_HOURS:
        raise ConfigError(f"[chain] digest_wait_hours must be 1 to {DIGEST_WAIT_MAX_HOURS}")
    by_name = {repo.name: repo for repo in repos}
    seen: set[str] = set()

    def name(value: object, where: str) -> str:
        if not isinstance(value, str) or not IMAGE_NAME.fullmatch(value):
            raise ConfigError(f"[{where}] {value!r} is not an image's name")
        if value in seen:
            raise ConfigError(f"[{where}] names the image {value} twice")
        seen.add(value)
        return value

    def branch(where: str, entry: dict) -> str:
        value = entry.get("branch", ChainImage.branch)
        if not BRANCH.fullmatch(value):
            raise ConfigError(f"[[{where}]] {entry['name']}: {value!r} is not a branch's name")
        return value

    outside = tuple(name(value, "chain outside") for value in table["outside"])
    images = []
    for entry in table["images"]:
        if type(entry) is not dict:
            raise ConfigError("[[chain.images]] must be tables")
        keys = {"name": str, "repo": str, "workflow": str, "path": str, "workflow_file": str, "branch": str}
        _take(entry, "chain.images", keys, optional=frozenset({"path", "workflow_file", "branch"}))
        image = name(entry["name"], "chain.images")
        repo = by_name.get(entry["repo"])
        if repo is None:
            raise ConfigError(f"[[chain.images]] {image} is built in {entry['repo']}, which is not listed")
        if not entry["workflow"].strip():
            raise ConfigError(f"[[chain.images]] {image} names no workflow")
        path = entry.get("path")
        if repo.deploys_through is not None:
            if path is not None:
                raise ConfigError(f"[[chain.images]] {image}: every merge in {repo.name} runs its workflow, so it takes no path")
        elif not repo.deploy_paths:
            raise ConfigError(f"[[chain.images]] {image}: {repo.name} neither deploys through another repo nor has deploy_paths")
        elif path is None or not path.endswith("/") or path.startswith(repo.deploy_paths):
            # Under a deploy path a merge deploys itself: it needs no chain.
            raise ConfigError(f"[[chain.images]] {image} needs a path: a prefix ending in /, under none of {repo.name}'s deploy_paths")
        workflow_file = entry.get("workflow_file")
        if workflow_file is not None and not WORKFLOW_FILE.fullmatch(workflow_file):
            raise ConfigError(f"[[chain.images]] {image}: {workflow_file!r} is not a workflow's file name")
        images.append(ChainImage(image, repo.name, entry["workflow"], path, workflow_file, branch("chain.images", entry)))
    attest_only = []
    for entry in table.get("attest_only", []):
        if type(entry) is not dict:
            raise ConfigError("[[chain.attest_only]] must be tables")
        keys = {"name": str, "repo": str, "workflow": str, "workflow_file": str, "branch": str}
        _take(entry, "chain.attest_only", keys, optional=frozenset({"branch"}))
        image = name(entry["name"], "chain.attest_only")
        if entry["repo"] not in by_name:
            raise ConfigError(f"[[chain.attest_only]] {image} is built in {entry['repo']}, which is not listed")
        if not entry["workflow"].strip() or not WORKFLOW_FILE.fullmatch(entry["workflow_file"]):
            raise ConfigError(f"[[chain.attest_only]] {image} names no workflow, or {entry['workflow_file']!r} is not a workflow's file name")
        attest_only.append(ChainImage(image, entry["repo"], entry["workflow"], None, entry["workflow_file"], branch("chain.attest_only", entry)))
    attestable = {image.name for image in attest_only}
    unattested = frozenset(value for value in table["unattested"] if isinstance(value, str))
    if len(unattested) != len(table["unattested"]) or not unattested <= seen - attestable:
        raise ConfigError("[chain] unattested names images of [[chain.images]] or outside, each once")
    # An image that is neither exempt nor verifiable would hold its digest PRs for good.
    lost = seen - attestable - unattested - {image.name for image in images if image.workflow_file is not None}
    if lost:
        raise ConfigError(f"[chain] {', '.join(sorted(lost))}: neither in unattested nor with a workflow_file to verify against")
    return Chain(table["registry"], tuple(images), outside, tuple(attest_only), unattested, timedelta(hours=table["digest_wait_hours"]))


def parse(data: dict, stages: dict[str, dict]) -> Config:
    """`data` is factory.toml, `stages` each stage.toml by its directory's name."""
    unknown = sorted(set(data) - {"board", "github", "reconciler", "dispatcher", "merge", "chain", "runner", "health"})
    if unknown:
        raise ConfigError(f"unknown section(s): {', '.join(unknown)}")
    board = _take(data.get("board", {}), "board", {"url": str, "reconciler_token": str, "dispatcher_token": str})
    github = _take(
        data.get("github", {}),
        "github",
        {"trusted_authors": list, "ignored_authors": list, "operator": str, "parked_label": str, "repos": list},
    )
    rec = _take(
        data.get("reconciler", {}),
        "reconciler",
        {
            "mode": str,
            "quiet_period_minutes": int,
            "closed_lookback_hours": int,
            "full_read_minutes": int,
            "item_lookback_days": int,
            "deploy_check_delay_minutes": int,
            "continuation_limit": int,
            "fixable_rounds": int,
            "ticket_points": int,
            "orphan_sweep": bool,
            "orphan_limit": int,
            "pr_orphan_after_hours": int,
            "health_at_utc": str,
            "digest_at_utc": str,
        },
    )
    if rec["mode"] not in MODES:
        raise ConfigError(f"[reconciler] mode must be one of: {', '.join(MODES)}")
    health_at, digest_at = (_hour(rec, "reconciler", key) for key in ("health_at_utc", "digest_at_utc"))
    if digest_at <= health_at:
        raise ConfigError("[reconciler] digest_at_utc must be after health_at_utc: the digest waits for the health item until then")
    disp = _take(
        data.get("dispatcher", {}),
        "dispatcher",
        {
            "mode": str,
            "switched_on": list,
            "memory_floor_mb": int,
            "starts_per_hour": int,
            "deploy_check_starts_per_hour": int,
            "usage_backoff_minutes": int,
            "five_hour_share": float,
            "seven_day_share": float,
            "urgent_five_hour_share": float,
            "own_five_hour_share": float,
            "own_seven_day_share": float,
            "usage_reading_minutes": int,
            "pilot_seats": dict,
            "pools": dict,
            "stage_pools": dict,
        },
        optional=frozenset({"urgent_five_hour_share", "own_five_hour_share", "own_seven_day_share", "pools", "stage_pools"}),
    )
    if disp["mode"] not in DISPATCHER_MODES:
        raise ConfigError(f"[dispatcher] mode must be one of: {', '.join(DISPATCHER_MODES)}")
    pilot = _take(disp["pilot_seats"], "dispatcher.pilot_seats", {kind: int for kind in SEAT_TYPES})
    if any(count < 0 for count in pilot.values()):
        raise ConfigError("[dispatcher.pilot_seats] a count can't be negative")

    merge = _take(data.get("merge", {}), "merge", {"mode": str, "approve_every_pr": bool}, optional=frozenset({"approve_every_pr"}))
    if merge["mode"] not in MERGE_MODES:
        raise ConfigError(f"[merge] mode must be one of: {', '.join(MERGE_MODES)}")
    if merge["mode"] != "off" and disp["mode"] == "off":
        raise ConfigError("[merge] needs a dispatcher that is not off: only its read shows the pause")
    runner = _take(
        data.get("runner", {}), "runner", {"continuation": str, "run_image": str}, optional=frozenset({"continuation", "run_image"})
    )
    if runner.get("continuation", "resume") not in CONTINUATIONS:
        raise ConfigError(f"[runner] continuation must be one of: {', '.join(CONTINUATIONS)}")
    if "run_image" in runner and not RUN_IMAGE.fullmatch(runner["run_image"]):
        raise ConfigError("[runner] run_image is ghcr.io/sometimeskind/factory-run by its digest: …@sha256:<64 hex digits>")
    health = _take(data.get("health", {}), "health", {"dry_run": bool}, optional=frozenset({"dry_run"}))

    defined = {name: _stage(name, table) for name, table in sorted(stages.items())}
    seen: dict[str, str] = {}
    for stage in defined.values():
        if stage.runs_on == SILHOUETTE and "run_image" not in runner:
            raise ConfigError(f"[stages/{stage.name}] runs_on = \"{SILHOUETTE}\" needs [runner] run_image, the run image by its digest")
        for seat in stage.seats:
            if seat.name in seen:
                raise ConfigError(f"seat {seat.name} is at {seen[seat.name]} and at {stage.name}: a seat's name is unique")
            seen[seat.name] = stage.name
    for name in disp["switched_on"]:
        if name not in defined:
            raise ConfigError(f"[dispatcher] switched_on names {name!r}, which has no stages/{name}/stage.toml")
    if len(set(disp["switched_on"])) != len(disp["switched_on"]):
        raise ConfigError("[dispatcher] switched_on names a stage twice")
    pools = _pools(disp.get("pools", {}))
    stage_pools = _stage_pools(disp.get("stage_pools", {}), pools, defined)

    repos = []
    for entry in github["repos"]:
        keys = {
            "name", "issues", "work_docs", "deploy_paths", "deploys_through", "merge", "hand_applied", "session_paths",
            "approve_every_pr", "cluster_applied", "workflows", "installed_paths", "not_installed",
        }
        extra = sorted(set(entry) - keys)
        if extra or "name" not in entry:
            raise ConfigError(f"[[github.repos]] needs name and has unknown key(s): {extra}")
        if "deploy_paths" in entry and "deploys_through" in entry:
            raise ConfigError(f"[[github.repos]] {entry['name']} has both deploy_paths and deploys_through")
        for flag in ("merge", "approve_every_pr", "workflows"):
            if type(entry.get(flag, False)) is not bool:
                raise ConfigError(f"[[github.repos]] {entry['name']} {flag} must be a bool")
        deploy_paths = tuple(entry.get("deploy_paths", ()))
        tables = {}
        for key in ("hand_applied", "cluster_applied"):
            table = entry.get(key, {})
            if not isinstance(table, dict):
                raise ConfigError(f"[[github.repos]] {entry['name']} {key} must be a table of prefix = module")
            for prefix, module in table.items():
                if module not in TERRAFORM_MODULES:
                    raise ConfigError(f"[[github.repos]] {entry['name']} {key} names {module!r}, not a module")
                if not prefix.startswith(deploy_paths) or not deploy_paths:
                    raise ConfigError(f"[[github.repos]] {entry['name']} {key} {prefix!r} is under none of its deploy_paths")
            tables[key] = table
        hand_applied, cluster_applied = tables["hand_applied"], tables["cluster_applied"]
        # A module the cluster shows is never one nothing at home shows: the deploy check
        # names only the latter, so one prefix or module in both would be read two ways.
        if set(hand_applied) & set(cluster_applied) or set(hand_applied.values()) & set(cluster_applied.values()):
            raise ConfigError(f"[[github.repos]] {entry['name']} cluster_applied names a prefix or module that hand_applied has")
        session_paths = entry.get("session_paths", [])
        if not isinstance(session_paths, list) or not all(isinstance(path, str) and path for path in session_paths):
            raise ConfigError(f"[[github.repos]] {entry['name']} session_paths must be a list of path prefixes")
        for prefix in session_paths:
            if not deploy_paths or not prefix.startswith(deploy_paths):
                raise ConfigError(f"[[github.repos]] {entry['name']} session_paths {prefix!r} is under none of its deploy_paths")
        installed_paths, not_installed = entry.get("installed_paths", []), entry.get("not_installed", [])
        for key, paths in (("installed_paths", installed_paths), ("not_installed", not_installed)):
            if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
                raise ConfigError(f"[[github.repos]] {entry['name']} {key} must be a list of path prefixes")
        for prefix in installed_paths:
            # A path in both would be checked on the cluster and taken as live by the operator's Done.
            if prefix.startswith(deploy_paths) or any(path.startswith(prefix) for path in deploy_paths):
                raise ConfigError(f"[[github.repos]] {entry['name']} installed_paths {prefix!r} overlaps its deploy_paths")
        for prefix in not_installed:
            if not prefix.startswith(tuple(installed_paths)):
                raise ConfigError(f"[[github.repos]] {entry['name']} not_installed {prefix!r} is under none of its installed_paths")
        repos.append(
            Repo(
                entry["name"],
                bool(entry.get("issues", False)),
                entry.get("work_docs"),
                deploy_paths,
                entry.get("deploys_through"),
                entry.get("merge", False),
                tuple(sorted(hand_applied.items())),
                tuple(session_paths),
                entry.get("approve_every_pr", False),
                tuple(sorted(cluster_applied.items())),
                entry.get("workflows", False),
                tuple(installed_paths),
                tuple(not_installed),
            )
        )
    if len({repo.name for repo in repos}) != len(repos):
        raise ConfigError("[[github.repos]] names a repo twice")
    if not any(repo.issues for repo in repos):
        raise ConfigError("[[github.repos]] has no repo with issues = true")
    names = {repo.name for repo in repos}
    for repo in repos:
        if repo.deploys_through is not None and repo.deploys_through not in names:
            raise ConfigError(f"[[github.repos]] {repo.name} deploys through a repo that is not listed")
    for share in ("five_hour_share", "seven_day_share"):
        if not 0 < disp[share] <= 1:
            raise ConfigError(f"[dispatcher] {share} is a share of the window, above 0 and at most 1.0")
    urgent_share = disp.get("urgent_five_hour_share")
    if urgent_share is not None and not disp["five_hour_share"] <= urgent_share <= 1:
        raise ConfigError("[dispatcher] urgent_five_hour_share is a share of the window, from five_hour_share to 1.0")
    for share in ("own_five_hour_share", "own_seven_day_share"):
        if share in disp and not 0 < disp[share] <= 1:
            raise ConfigError(f"[dispatcher] {share} is a share of the window, above 0 and at most 1.0")
    if disp["usage_reading_minutes"] < 1:
        raise ConfigError("[dispatcher] usage_reading_minutes must be at least 1")
    return Config(
        board_url=board["url"],
        reconciler_token=board["reconciler_token"],
        dispatcher_token=board["dispatcher_token"],
        trusted_authors=frozenset(github["trusted_authors"]),
        ignored_authors=frozenset(github["ignored_authors"]),
        operator=github["operator"],
        parked_label=github["parked_label"],
        repos=tuple(repos),
        mode=rec["mode"],
        quiet_period=timedelta(minutes=rec["quiet_period_minutes"]),
        closed_lookback=timedelta(hours=rec["closed_lookback_hours"]),
        full_read=timedelta(minutes=rec["full_read_minutes"]),
        item_lookback=timedelta(days=rec["item_lookback_days"]),
        deploy_check_delay=timedelta(minutes=rec["deploy_check_delay_minutes"]),
        continuation_limit=rec["continuation_limit"],
        fixable_rounds=rec["fixable_rounds"],
        ticket_points=rec["ticket_points"],
        orphan_sweep=rec["orphan_sweep"],
        orphan_limit=rec["orphan_limit"],
        pr_orphan_after=timedelta(hours=rec["pr_orphan_after_hours"]),
        dispatcher_mode=disp["mode"],
        switched_on=frozenset(disp["switched_on"]),
        pilot_seats=MappingProxyType(dict(pilot)),
        memory_floor_mb=disp["memory_floor_mb"],
        starts_per_hour=disp["starts_per_hour"],
        deploy_check_starts_per_hour=disp["deploy_check_starts_per_hour"],
        usage_backoff=timedelta(minutes=disp["usage_backoff_minutes"]),
        five_hour_share=disp["five_hour_share"],
        seven_day_share=disp["seven_day_share"],
        usage_reading=timedelta(minutes=disp["usage_reading_minutes"]),
        stages=MappingProxyType(defined),
        merge_mode=merge["mode"],
        approve_every_pr=merge.get("approve_every_pr", False),
        urgent_five_hour_share=urgent_share,
        own_five_hour_share=disp.get("own_five_hour_share"),
        own_seven_day_share=disp.get("own_seven_day_share"),
        chain=_chain(data.get("chain", {}), repos),
        continuation=runner.get("continuation", "resume"),
        run_image=runner.get("run_image"),
        health_at=health_at,
        digest_at=digest_at,
        health_dry_run=health.get("dry_run", True),
        pools=MappingProxyType(pools),
        stage_pools=MappingProxyType(stage_pools),
    )


def read_stages(stages_dir: Path) -> dict[str, dict]:
    """Each stages/<stage>/stage.toml, by the directory's name. A directory without a
    stage.toml is an error: it is a stage that would silently never start."""
    found = {}
    for directory in sorted(path for path in stages_dir.iterdir() if path.is_dir()):
        path = directory / "stage.toml"
        if not path.is_file():
            raise ConfigError(f"stages/{directory.name} has no stage.toml")
        with path.open("rb") as handle:
            found[directory.name] = tomllib.load(handle)
    return found


def load(path: Path = DEFAULT_PATH) -> Config:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    stages_dir = path.parent / "stages"
    return parse(data, read_stages(stages_dir) if stages_dir.is_dir() else {})
