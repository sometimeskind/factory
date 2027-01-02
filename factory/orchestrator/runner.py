"""The runner (#3001, build step 4, phase A): a run starts as a system transient unit of the
user `factory`, and its result is submitted by `core` once the agent has finished.

What the dispatcher hands a runner is a `Run`; `SystemdRunner` is the one runner. A stage whose
`stage.toml` has `runs_on = "silhouette"` has its runs as pods there instead ("A run on
silhouette", below); no stage has it yet. The runner knows no
harness: what only Claude Code understands is in its adapters, `claude_code.py` (`claude -p`)
and `claude_bg.py` (`claude --bg`, #3242); a stage names its own in `stage.toml` (`harness`),
and the run's record keeps the one it started with, which its end is read by.

**The start** (`start`, in the tick that claimed the item, as `core`):

1. Read the item with the run's token (`my_item`). The agent never sees the board: the item
   reaches it as a file.
2. Keep the run's board token in `core`'s runtime directory
   (`/run/user/<uid>/factory/runs/<run>/board-token`, tmpfs, mode 600). It never reaches the
   unit. The GitHub token goes beside it as `github-token` for the unit's `LoadCredential=`:
   PID 1 reads it as the unit starts and puts it in the unit's credentials directory,
   readable by `factory` only, where git and gh read it on demand (it is never in the
   agent's environment), and the file is deleted once the start returns. Not
   `--setenv`/`Environment=` or `SetCredential=`: unit properties are world-readable
   (`systemctl show`, D-Bus).
3. Read the stage's result schema from the running board, with the dispatcher's token
   (`result_schemas`, homelab#4166): what the run's result may hold. A board that can't be
   reached or refuses the call fails the start, as a failed claim does: the run doesn't start.
   Write the run's record, `~/.local/state/factory/runs/<run>.json`: the manifest (run, item,
   stage, seat, start, cap, session) and that schema (`result_schema`), which the check before
   the submit reads, so the run is checked against the copy it was given and nothing is
   fetched again.
4. Pack the kit (the manifest, the item, the harness's command line, the role, the system
   prompt, the result check and the schema of step 3, for a review run the text of the issues its
   PR references with their trusted comments, read here with `core`'s `gh`, and for a deploy check why its release is
   refused, from the merged PR as `gh` reads it, #3657; for an assess run the probes of its
   issue's latest closed `work` item with its PR's merge time, #3680; for a health run the
   pre-step's files of its item's day, homelab#4674; for a postmortem run the incident item it
   looks back at, read in step 1 with the run's token, homelab#4726) and hand it on stdin to
   `sudo -n /usr/local/libexec/factory/factory-run start <run> <cap> <yes|no>`, the one
   command `core` may run as root without a password (`ucore/factory/factory-run.sh`). The
   wrapper checks every argument, unpacks the kit as `factory` into
   `/var/home/factory/runs/<run>/kit/` and starts the unit `factory-run-<run>.service`,
   whose `ExecStartPre` makes the clones and checks the kubeconfig before the agent exists.
   A setup that fails fails the start (`start` raises, and the dispatcher releases the claim
   as `start-failed`): no file the agent could write says so.

**A lost start** (`release_lost`, in every tick, after `list_claimable` and before the
dispatcher decides): a tick killed between the claim and step 3 leaves a claim that no record
and no unit will ever end (#3424). A running claim of a stage with a stage.toml whose run has
no record and no `factory-run-<run>` unit, older than two minutes by its run ID (past any tick
that could still be starting it) and younger than its stage's cap, is released as
`start-failed` and logged as `event=run … outcome=released released=start-lost`. A run that
hit its cap is left to expire and count: its claim is past the cap in every tick after the one
that collected it, and that one skips the runs its own `finish` removed.

**The token's renewal** (`renew_tokens`, in every tick, before anything else of the
dispatcher's and whatever the board says; homelab#3482): an installation token lasts an hour
and a run may last longer. The run's record keeps what its token is, never the token
(`github_token`: when it ends, and the repos and permissions GitHub granted). For each record
whose token ends within `RENEW_WITHIN` and whose unit is running, a new token is minted for
those repos and permissions (`tokens.renew`) and handed on stdin to
`sudo -n factory-run token <run>`, which writes it as `factory` to `kit/github-token` of the
run's directory, whole or not at all; the run's `gh` and git read that file on every call,
before the unit's own credential (homelab's `ucore/factory/factory-gh.sh`). The wrapper
refuses a run whose unit is not running, so a finished, stopped or unknown run gets none, and
it finds the directory from the unit, so a token can reach no other run's. One
`event=token run=… outcome=renewed expires=…` line per renewal. One that fails (the token
call, a wrapper from before the verb, a unit that ended meanwhile) is one
`event=token … outcome=failed` line, changes nothing for the run, and is tried again
`RENEW_RETRY` later: not in the very next tick, since each try signs with the App's key, a
1Password read. A record from before the field (a run an older tick started) is left alone.

**The end** (`finish`, in every tick, as `core`): the unit is started with
`RemainAfterExit=yes`, so a finished run stays `active (exited)` or `failed` with its result
until the runner collects it, and nothing has to watch it in between: a tick is a oneshot,
and a run lasts up to its stage's cap. Each tick, for each record whose unit no longer runs:
`systemctl show` says how it ended (no sudo: unit state is world-readable, and the agent
can't change it), `factory-run collect` hands back `result.json` and the tail of the
harness's output, and then:

| How the run ended | What the runner does |
|---|---|
| The unit is gone (stopped by the operator or a shutdown) | Releases as `stopped` |
| The unit hit `RuntimeMaxSec` (the stage's cap) | Nothing: the claim expires, and counts |
| The run left a collected name that is not a regular file within the wrapper's size cap, or the collect is not a tar | Releases as `result-refused` and logs why |
| The harness hit the usage limit | Writes the `usage-limit` flag (the dispatcher's back-off); releases as `usage-limit` when there is no result. Believed once a day per item and four times a day in all (below); an end not believed is released as `usage-limit-repeat`, which counts |
| A result file that checks | Creates its items, then closes or releases with the run's token |
| A result file that does not check, or that the board refuses | Releases as `result-refused`, which the board counts like an expiry, and logs why |
| A deploy check's release the role forbids (`release_refused`, #3657) | Releases as `result-refused` without submitting it, logged as `outcome=release-refused` |
| A health run's result with anything beside its close, in a dry run (`[health] dry_run`, homelab#4674) | Releases as `result-refused` without submitting it, logged as `outcome=dry-run-refused` |
| Every call of one tool failed, DEAD_TOOL_CALLS or more of them (a hollow run, homelab#3483; a request to the tool gateway or a web fetch is never that tool, homelab#4576) | Submits nothing, whatever result it left, and releases as `result-refused`, logged as `outcome=hollow` with the tools in `dead_tools` |
| No result file | Releases as `result-refused`: it counts the same, and the seat is free in this tick, not when the claim runs out |
| The run's board token is gone (a reboot empties `/run/user`) | Releases as `stopped` |

Everything the run left is the agent's to write, the harness's output included: it can
print or write anything there. So the runner believes only the unit's state from
`systemctl show`, checks the result like any input, and reads the harness's end only for
the log and the usage limit. A faked usage-limit end closes the `usage-backoff` gate for
every stage for `usage_backoff_minutes`. So an end is believed only if its item has had no
believed end in the last day and fewer than four were believed in it in all; otherwise it
writes nothing and is released as `usage-limit-repeat`, which the board counts toward the
item's decision like an expiry and names in its own words (homelab#3272). Neither one item
nor a few can hold the factory paused.

Then `factory-run remove` deletes the run's directory and unit, and the runner its record and
token files. The record says what was done before the cleanup, so a cleanup that fails is
tried again without submitting twice. Every line names the run, the item and the session,
never a token or the item's text.

**The record** (homelab#3979): each run collected, and each lost start the board released,
is reported to the board with the dispatcher's token (`report_run`): the values its
`event=run` line shows, by the board's names (`run_record`), names and counts only. A refused
or failed call is an `event=error` line and changes nothing else: the run is closed or
released and its line written all the same. The record is kept in the run's record until the
board takes it, so a tick that collects the run again (a cleanup that failed) sends the same
one, which the board answers `already-recorded`.

**A run on silhouette** (homelab#4677, `pods.py` over `pod_runner.py`) has the same kit, record,
tokens, checks and submit as a unit. The record says where the run is (`runs_on`), so a stage that
moves back still has its last runs collected. What differs:

- **Its Grafana server** (homelab#4629), in the kit of a stage that has one, is the run image's bridge
  to silhouette's own gate, in place of `socat` to pilot's socket.
- **Its credentials** are handed over as Secrets of the pod's namespace, and never written to a file
  here. The board token stays in `core`'s runtime directory, as for a unit.
- **The record is what finds its pod and Secrets again**, since nothing can list the Secrets. It is
  written before the start and dropped only once `remove` has returned. A start that failed and could
  not be cleaned up keeps it, marked as handled, and each later tick calls `remove` again. One that
  still says `starting` is a start whose tick was killed: a run that never got its kit is released as
  `start-failed` and removed.
- **Its setup can outlast its start** (homelab#4683). The record then says `in_setup`, and the item's
  start back-off waits for a later tick: a setup that failed counts as one failed start, under the
  hash the claim carried, and a run that got past it clears the count. A start whose tick was killed
  counts as neither, as a lost start.
- **The cap** is the tick's to keep, since nothing there stops the run: each tick stops one whose
  container has run for the cap, its setup included, and a later tick collects it, as a unit that
  hit its cap.
- **A run whose container ended with nothing to collect** is released as `result-refused`, as a run
  that left no result.
- **It is always removed, never parked.** A pod takes the run's directory with it, so a ticket's run
  there starts with a new session and the ticket's handoff note. The directory that an earlier run of
  the ticket parked on pilot is kept until the issue closes.

**A review in an `agy` pool** (homelab#4814; the dispatcher picks the pool, and the config lists
none yet) is a run like any other: the item's claim and seat, the stage's cap and result schema, the
same checks and submit. Its record says its `pool`, and that says what differs:

- **The harness is `agy`** (agy.py), whatever the stage names, on the pool's model, with the role's
  `agy-settings.json`. It gets no Grafana gate, no tool gateway, no cluster and no resumed session.
- **It writes nothing to GitHub.** `agy` runs none of the role's egress hooks, so its token only
  reads (`__main__.py` narrows it) and its prompt says to leave the comment in `comment.md`. Once the
  result checks, the runner checks that comment as the hooks would (`egress.verdict`), posts it with
  `core`'s `gh`, and puts its ID in the close. A comment that is missing or fails the check is
  released as `result-refused`, logged as `outcome=comment-refused`, and one GitHub does not take as
  `outcome=comment-failed`. Nothing is submitted in either case.
- **Its usage limit is its pool's.** The pool backs off until the limit resets (`_pool_limit`), and
  the next start goes to the stage's next pool. The factory's flag and the models' back-off are left
  alone. The end is believed as any other, once a day per item, for how the claim is released.
- **No reading of the Claude windows** is taken for it, and nothing goes in the factory's ledger.
"""

import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from . import (
    agy,
    bg_end,
    claude_bg,
    claude_code,
    egress,
    git_read,
    health,
    incidents,
    postmortems,
    result_check,
    ticket_caps,
    tickets,
    tokens,
)
from . import usage as usage_module
from .board import DispatcherBoard, RunBoard
from .config import CLAUDE_POOL, SILHOUETTE, Config, Repo, Seat
from .dispatcher import (
    START_FAILURES_FILE,
    USAGE_LIMIT_FLAG,
    clear_start_failures,
    record_start_failure,
)
from .github import DEPENDENCY_AUTHORS, GitHubError, Merge
from .secret import Secret
from .tokens import GitHubToken, Mint

# The run ID as new_run_id makes it; the wrapper checks the same shape.
RUN_ID = re.compile(r"(assess|work|review|deploy-check|plan|incident|approver|postmortem|retro|health|digest)-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
WRAPPER = Path("/usr/local/libexec/factory/factory-run")
# Where a run's directory is, as the unit sees it (the wrapper's RUNS).
FACTORY_RUNS = "/var/home/factory/runs"
# The board's release reasons the runner gives (factory-board kinds.py, ReleaseReason).
STOPPED, USAGE_LIMIT = "stopped", "usage-limit"
# The dispatcher's, when a claimed run could not be started: a failed start, and a lost one.
START_FAILED = "start-failed"
# A claim with no record and no unit is a lost start once its run ID is this old (#3424): the
# tick that claimed it (a oneshot of at most 50 s, `factory-tick.service`) writes the record
# a few seconds after the claim, so no tick can still be starting it.
START_LOST_AFTER = timedelta(minutes=2)
# A result the run can't have submitted (there is none, the local check fails, the board
# refuses it, or collect refuses what the run left). The board counts it like an expiry toward the item's
# decision item. A board without the reason refuses the release, so factory-board's change
# must be live before `mode = "run"`.
REFUSED = "result-refused"
# A usage-limit end that is not believed (below): counted like REFUSED, under its own words in
# the board's decision (factory-board 0018, homelab#3272). Left to expire it held its seat
# until the claim ran out, and the decision said the run "ran out of time".
USAGE_LIMIT_REPEAT_REASON = "usage-limit-repeat"
SUDO_TIMEOUT_SECONDS = 60
# A seat's counts for the board's status (`progress`, homelab#4121): a view the tick never
# waits on for long, so a wrapper that hangs costs a tick this much a seat, not a minute.
PROGRESS_TIMEOUT_SECONDS = 10
# A start waits for the unit's setup, which its TimeoutStartSec (4 minutes) bounds.
START_TIMEOUT_SECONDS = 300
# The wrapper's exit when the run left a collected name it won't hand back (its REFUSED).
COLLECT_REFUSED_EXIT = 3
# The kit and what collect hands back are small; these bound what is read.
KIT_MAX_BYTES = 8 * 1024 * 1024
COLLECT_MAX_BYTES = 4 * 1024 * 1024
# The run's record of what it read (egress.py), checked against its result here.
EGRESS_COLLECTED = {f"{egress.RECORD_DIR}/{name}" for name in (egress.CRITICAL, egress.OTHER, egress.FULL)}
COLLECTED = {"result.json", "harness.tail", "stopped.json"} | EGRESS_COLLECTED
# The Grafana gate's counts of a run's calls (ucore/factory/grafana-gate.py), for the run line.
GRAFANA_COUNTS = Path("/run/factory-grafana")
# A stage with `grafana = true` gets this as an MCP server (#3275): the gate's socket.
GRAFANA_SOCKET = "/run/factory-grafana-mcp.sock"
GRAFANA_MCP = {"mcpServers": {"grafana": {"type": "stdio", "command": "/usr/bin/socat",
                                          "args": ["STDIO", f"UNIX-CONNECT:{GRAFANA_SOCKET}"]}}}
# The same server for a run that is a pod on silhouette (homelab#4629): the run image's bridge to
# silhouette's own gate, by its Service's fixed address (deploy/silhouette/grafana-gate/service.yaml).
# The gate knows its caller by the source address, so the call may not go through the stage's proxy.
# The bridge is Python's urllib, which takes `no_proxy` over `NO_PROXY`, and either over any proxy.
GRAFANA_GATE = "10.96.0.64"
GRAFANA_MCP_POD = {"mcpServers": {"grafana": {"type": "stdio", "command": "/usr/local/libexec/factory/mcp-http-stdio", "args": [],
                                              "env": {"MCP_HTTP_URL": f"http://{GRAFANA_GATE}:8080/mcp", "no_proxy": GRAFANA_GATE}}}}
# A stage with `gateway = true` gets the tool gateway beside it (homelab#3991): a stdio
# bridge the bootstrap installs root-owned, which reads the run's gateway token from the
# unit's credentials and knows the endpoint itself. Neither is in the kit.
GATEWAY_MCP = {"gateway": {"type": "stdio", "command": "/usr/local/libexec/factory/bin/gateway-mcp", "args": []}}
# The critical namespaces, for the egress hooks in the kit: the gate's installed policy
# (homelab's ucore/factory/, installed by its bootstrap), the one the gate itself reads, so the
# two can't diverge and the program needs no homelab checkout beside it (#3254).
GRAFANA_POLICY = Path("/usr/local/libexec/factory/grafana-gate-policy.toml")
# A usage-limit end is the agent's text, so it is believed at most once in this long for one
# item, and at most USAGE_LIMIT_DAILY_MAX times in it across all items: past that, many
# injected items can't hold the factory paused, and a real limit past that shows as
# `usage-limit-repeat` releases, which count. The believed ends are kept in USAGE_LIMIT_ENDS,
# item ID to time.
USAGE_LIMIT_REPEAT = timedelta(days=1)
USAGE_LIMIT_DAILY_MAX = 4
USAGE_LIMIT_ENDS = "usage-limit-ends.json"
# A stage with a fallback model (#3235): a believed usage-limit end on the role's own model
# starts that stage's runs on the fallback until the limit resets, and stops nothing else.
# Kept in MODEL_BACKOFF_FILE, model to the time it may be tried again. The reset is the
# stream's word (`resetsAt`), held to MODEL_BACKOFF_MAX; with none, MODEL_BACKOFF. Waiting
# too long costs only runs on the fallback; trying too soon costs a failed run each time.
MODEL_BACKOFF_FILE = "model-backoff.json"
MODEL_BACKOFF = timedelta(hours=6)
MODEL_BACKOFF_MAX = timedelta(days=8)
# The same for an `agy` pool whose limit ended a run (homelab#4814), when neither the end nor the
# pool's last reading says when it resets: its shorter window.
POOL_BACKOFF = timedelta(hours=5)
# The comment an `agy` run leaves for the runner to post, and the most of one that is posted:
# GitHub's limit in characters, here in bytes, which also keeps it one argument of `gh`.
COMMENT_FILE = "comment.md"
COMMENT_MAX_BYTES = 65_536
ROLE_FILES = ("AGENTS.md", claude_code.ROLE_SETTINGS)
# The stages whose kit has `issue-items.json` (the board's `my_issue_items`): assess, and plan,
# which reads what was done about its issue before it writes the issue's Order list (homelab#4078).
READS_ISSUE_ITEMS = frozenset({"assess", "plan"})
# An assess run's probes (#3680): what the kit carries for the launcher's probe step, which
# factory-run.sh looks for by this name. The stages whose kit may carry it: the one whose role
# has the probe step's script (`role/probes.py`).
PROBES_FILE = "probes.json"
PROBED = frozenset({"assess"})
# A ticket's handoff note in the kit of its next run that starts a new session (homelab#3693).
HANDOFF_FILE = "handoff.md"
# A tool is dead in a run when every call of it failed, and there were at least this many
# (homelab#3483, the operator's rule): one or two failed calls are a session's ordinary course.
DEAD_TOOL_CALLS = 3
# The tools a run may ask the tool gateway with and get only refusals or no answer (homelab#4576):
# its role says to go on without them, so a gateway that refuses or is down costs no result.
ASKS = frozenset({egress.REQUEST_TOOL, egress.FETCH_TOOL})
# How much of the board's refusal of a result the log keeps (_refusal).
REFUSAL_CHARS = 1000
# A deploy check is never released this long after its merge: the role's step 4 closes it,
# as stuck when it is not live (#3657).
RELEASE_UNTIL = timedelta(hours=24)


# A live run's GitHub token is renewed once it ends within this (homelab#3482), and a failed
# renewal is tried again this much later: three tries before the token ends, each a 1Password
# read and a token call.
RENEW_WITHIN = timedelta(minutes=15)
RENEW_RETRY = timedelta(minutes=5)
# How long an installation token lasts, for a record whose `expires_at` can't be read.
TOKEN_LIFETIME = timedelta(hours=1)


class RunnerError(RuntimeError):
    pass


class CollectRefused(RunnerError):
    """What the run left can't be taken: the run's outcome, not a failure to retry."""


class NotRemoved(RunnerError):
    """Something of a run on silhouette is still there: `remove` has to be called again."""


@dataclass(frozen=True)
class Run:
    """One run, claimed and ready to start."""

    # The item as `list_claimable` listed it.
    item: dict[str, Any]
    # The board holds the item as run:<run_id>.
    run_id: str
    # The run's board token, answered once by `claim`.
    run_token: Secret
    seat: Seat
    # None for a stage whose stage.toml has no [token].
    github_token: GitHubToken | None
    # The stage's cap. The board ends the claim ten minutes after it; the unit's
    # RuntimeMaxSec is the cap itself.
    cap_minutes: int
    # The usage windows as the tick read them before this start (#3240), or None.
    usage: usage_module.Reading | None = None
    # For a dependency PR's deploy check: the repo's bumps merged before it whose own check
    # is still open (`pull_requests.alongside`, #3413), as `item.json`'s `alongside`.
    alongside: tuple[dict[str, Any], ...] = ()
    # For a deploy check that waited on the operator: when each item was marked Done whose Done
    # made a part of the merge live (`pull_requests.operator_dones`, homelab#4833), as
    # `item.json`'s `operator_done`.
    operator_done: tuple[dict[str, str], ...] = ()
    # For a review after the operator answered the decision its head's escalate block wrote:
    # that decision (`pull_requests.answered_decision`, #3746), as `item.json`'s `decision`.
    decision: dict[str, Any] | None = None
    # The token the setup clones a repo the run only reads with (`tokens.mint_read`,
    # homelab#4306), or None: the run has no such repo.
    read_token: GitHubToken | None = None
    # The run's token for the tool gateway, answered once by `claim` beside the board's
    # (homelab#3991). None from a board that mints none: the run then starts without the
    # gateway, whatever its stage says.
    gateway_token: Secret | None = None
    # The hash the claim carried, which the item's failed starts are counted under (homelab#4154).
    input_hash: str | None = None
    # The usage pool it starts in (homelab#4814): one of the config's AGY_POOLS runs on `agy`.
    pool: str = CLAUDE_POOL


class Runner(Protocol):
    async def start(self, run: Run) -> bool:
        """Start the run and return once its unit has started; raise if it could not be
        started. When this raises, the dispatcher releases the claim as `start-failed`. Whether the
        run is past its setup: when it is not, `finish` counts how the setup ended (homelab#4683)."""
        ...

    async def finish(self, board: DispatcherBoard) -> int:
        """Submit or release every run that has ended, and clean up after it. Returns 1
        when something failed; it is tried again in the next tick."""
        ...

    def has_runs(self) -> bool:
        """Whether a run was started and not cleaned up yet."""
        ...

    async def renew_tokens(self, mint: Mint, now: datetime) -> None:
        """Renew the GitHub token of every live run whose token is about to end. Never
        raises: a renewal that fails is logged and tried again."""
        ...

    async def release_lost(self, board: DispatcherBoard, running: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        """Release, as `start-failed`, every running claim whose run was never started (a
        tick killed between the claim and the start). Returns the claims still held."""
        ...


@dataclass(frozen=True)
class UnitState:
    load: str
    active: str
    sub: str = ""
    result: str = ""
    exec_status: str = ""
    # Why a run on silhouette failed, for the log. systemd says nothing here.
    detail: str = ""

    @property
    def busy(self) -> bool:
        """Still running, or between two states: nothing is collected yet."""
        if self.active in ("activating", "deactivating", "reloading", "refreshing"):
            return True
        return self.active == "active" and self.sub != "exited"

    @property
    def gone(self) -> bool:
        """Stopped, so unloaded by systemd: by the operator, by a shutdown, or never started."""
        return self.load == "not-found" or self.active == "inactive"

    @property
    def past_setup(self) -> bool:
        """Its harness is known to have started: it runs, or it ended by itself."""
        return self.active == "active" or self.result == "exit-code"


# A unit's result at its cap (`RuntimeMaxSec`), which a run on silhouette stopped at its cap has too.
TIMEOUT = "timeout"
# The result of a run on silhouette whose container ended with nothing to collect.
POD_FAILED = "pod-failed"


class Pods(Protocol):
    """The runs on silhouette (pods.py). Every call blocks."""

    def start(self, run_id: str, cap_minutes: int, image: str, kit: bytes, credentials: Mapping[str, Secret]) -> bool:
        """Start the run and wait for its setup, but not for ever: whether the run is known to be past
        it. When this raises, nothing of the run is left, unless it raises NotRemoved."""
        ...

    def look(self, record: dict[str, Any], now: datetime) -> UnitState:
        """Where the run is, in a unit's words, once its cap is kept. Changes the record, also when
        it raises."""
        ...

    def renew(self, run_id: str, token: Secret) -> None: ...

    def collect(self, run_id: str) -> dict[str, bytes]:
        """The files of COLLECTED the run left, within their sizes. Raises CollectRefused."""
        ...

    def out(self, run_id: str, name: str) -> bytes: ...

    def remove(self, run_id: str) -> None:
        """Remove the run's pod and Secrets. Raises NotRemoved while one is still there."""
        ...


def on_silhouette(record: dict[str, Any]) -> bool:
    """Whether the record's run is a pod there. The record says so, not the stage's config, which can
    have changed since the start."""
    return record.get("runs_on") == SILHOUETTE


def _pool(record: dict[str, Any]) -> str:
    """The usage pool the record's run is in. A record from before homelab#4814 names none."""
    return record.get("pool") or CLAUDE_POOL


# The wrapper's call: its arguments and stdin in, its stdout out.
Sudo = Callable[[list[str], bytes | None], bytes]
Show = Callable[[str], UnitState]
OpenRunBoard = Callable[[Secret], RunBoard]
# A stage's result schema as the running board serves it (the dispatcher's `result_schemas`,
# homelab#4166). The tick's own connection: called only while it is open, at a start.
ResultSchemas = Callable[[str], Awaitable[dict[str, Any]]]
# The board's pipeline items, open and closed since a time, over the same connection: the other
# pages an incident run is shown (incidents.py, homelab#4070).
PipelineItems = Callable[[str], Awaitable[list[dict[str, Any]]]]
# The issue files for an item's kit (a review item's PR), or None for a stage that gets none.
IssueFiles = Callable[[dict[str, Any]], dict[str, bytes] | None]
# Whether an issue is closed, read as `core`: True, False, or None when GitHub did not say.
IssueClosed = Callable[[str, int], bool | None]
# The head branch of a pull request, read as `core`, or None when GitHub did not say.
PrBranch = Callable[[str, int], str | None]
# A PR's author as `gh` names it (`app/renovate` for an App), or None when GitHub did not say.
PrAuthor = Callable[[str, int], str | None]
# A PR's changed lines (additions + deletions), or None when GitHub did not say.
PrLines = Callable[[str, int], int | None]
# A merged PR's merge time and paths (github.pr_merge), or None when GitHub did not say.
PrMerge = Callable[[str, int], Merge | None]
# Posts a comment on a PR as `core` (github.post_comment), and answers its ID. Raises when GitHub
# did not take it.
PostComment = Callable[[str, int, str], int]
# Told of a review whose close the board took: its record (with the item it reviewed) and its
# run line's fields (shadow.py queues the PR for the shadow arms, #3410).
OnReview = Callable[[dict[str, Any], dict[str, Any]], None]
# A parked ticket's issue is looked at this often: its directory goes when the issue closes.
TICKET_CHECK = timedelta(hours=1)


def _run_time(run_id: str) -> datetime:
    """The time in a run ID (RUN_ID): the tick that claimed it. Raises ValueError for none."""
    return datetime.strptime(run_id.rsplit("-", 2)[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def unit_name(run_id: str) -> str:
    return f"factory-run-{run_id}.service"


def sudo_wrapper(args: list[str], stdin: bytes | None) -> bytes:
    """`sudo -n factory-run <args>`. No token is ever an argument, so none is in its stderr,
    whose last line is the error."""
    done = subprocess.run(
        ["sudo", "-n", str(WRAPPER), *args],
        input=stdin or b"",
        capture_output=True,
        timeout={"start": START_TIMEOUT_SECONDS, "progress": PROGRESS_TIMEOUT_SECONDS}.get(args[0], SUDO_TIMEOUT_SECONDS),
        check=False,
    )
    if done.returncode != 0:
        said = (done.stderr.decode("utf-8", "replace").strip().splitlines() or ["no message"])[-1][:200]
        refused = args[0] == "collect" and done.returncode == COLLECT_REFUSED_EXIT
        raise (CollectRefused if refused else RunnerError)(f"factory-run {args[0]} failed ({done.returncode}): {said}")
    return done.stdout


def show_unit(run_id: str) -> UnitState:
    """The unit's state, which any local user may read."""
    done = subprocess.run(
        ["systemctl", "show", unit_name(run_id), "--property=LoadState,ActiveState,SubState,Result,ExecMainStatus"],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    values = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    return UnitState(
        values.get("LoadState", ""),
        values.get("ActiveState", ""),
        values.get("SubState", ""),
        values.get("Result", ""),
        values.get("ExecMainStatus", ""),
    )


def work_rows(close: dict[str, Any]) -> list[dict[str, Any]]:
    """The close's done-when rows as the work item carries them (#3639): each item and how
    it is verified, not where it stands. The run writes them once, in its close."""
    return [{name: row[name] for name in ("item", "kind", "probe") if name in row} for row in close.get("done_when") or []]


def latest_probes(issue_items: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The probes of the issue's latest closed `work` item (#3680), each with its done-when
    item, and that item's pull request (`{"repo", "number"}` from its close), or None. The
    latest is the one closed last; an item with no probe row has none, and an older item's
    are not taken instead."""
    items = issue_items.get("items") if isinstance(issue_items, dict) else None
    closed = [
        (index, item) for index, item in enumerate(items if isinstance(items, list) else [])
        if isinstance(item, dict) and item.get("kind") == "work" and item.get("open") is False
    ]
    if not closed:
        return [], None

    def when(entry: tuple[int, dict[str, Any]]) -> tuple[datetime, int]:
        try:
            at = datetime.fromisoformat(entry[1]["closed_at"])
            at = at if at.tzinfo else at.replace(tzinfo=UTC)
        except (KeyError, TypeError, ValueError):
            at = datetime.min.replace(tzinfo=UTC)
        return at, entry[0]

    _, latest = max(closed, key=when)
    rows = (latest.get("fields") or {}).get("done_when") or []
    probes = [
        {"item": row.get("item"), "probe": row["probe"]}
        for row in rows if isinstance(row, dict) and row.get("kind") == "probe" and isinstance(row.get("probe"), dict)
    ]
    pr = (latest.get("result") or {}).get("pr")
    if not (isinstance(pr, dict) and isinstance(pr.get("repo"), str) and type(pr.get("number")) is int):
        pr = None
    return probes, None if pr is None else {"repo": pr["repo"], "number": pr["number"]}


def page_key(item: dict[str, Any]) -> str | None:
    """The key a run on an item with no issue keys its operator items from. On an alert-born
    item (#3700), the page's: the alert group's `alert:<hash>`, which the Alertmanager hook
    wrote. On a bug-seen item (`fields.bug_seen`, homelab#3983), the item's own key, or
    `bug-seen:<the closed item's ID>` when it has none, so a later wake on the same entry
    gets the open operator item back. None on any other item."""
    key = item.get("key")
    fields = item.get("fields") or {}
    if isinstance(fields.get("alert"), dict):
        return key if isinstance(key, str) else None
    seen = fields.get("bug_seen")
    if not isinstance(seen, dict):
        return None
    if isinstance(key, str):
        return key
    closed = seen.get("item")
    return f"bug-seen:{closed}" if isinstance(closed, str) and re.fullmatch(r"[a-z0-9]{8}", closed) else None


def keyed_on_page(creates: list[dict[str, Any]], page: str | None) -> list[dict[str, Any]]:
    """The result's creates with a key on each operator item an alert-born (#3700) or a
    bug-seen (homelab#3983) run wrote with neither ticket nor key. The board needs one or the
    other, and the item has no issue. The page's own key won't do: the board keeps one open
    item per key, and the item the run holds is open under it, so the create would answer with that item. So the n-th
    such item is `<page>:operator` (then `-2`, …): a later run on the same page that writes
    it again gets the open one back."""
    if page is None:
        return creates
    out, n = [], 0
    for entry in creates:
        item = entry.get("item") or {}
        if item.get("ticket") is None and entry.get("key") in (None, page):
            n += 1
            entry = {**entry, "key": f"{page}:operator" + (f"-{n}" if n > 1 else "")}
        out.append(entry)
    return out


def _line(**fields: object) -> None:
    print(" ".join(f"{key}={value}" for key, value in fields.items()), flush=True)


def count_start(path: Path, item_id: str, *, failed: bool, input_hash: str | None, now: datetime) -> None:
    """The item's count of failed starts in a row, for its start back-off (homelab#4154), in
    start-failures.json (`path`): one more after a start that failed, none after one that succeeded.
    The back-off is a guard: a file that can't be written is logged, and the start's outcome
    stands."""
    try:
        if failed:
            record_start_failure(path, item_id, input_hash, now)
        else:
            clear_start_failures(path, item_id)
    except OSError as exc:
        _line(event="error", error=json.dumps(f"dispatcher: {START_FAILURES_FILE} not written: {str(exc)[:120]}"))


def _refusal(said: str, branch: str | None) -> str:
    """What the log keeps of the board's refusal of a result. The board checks a close
    against the union of every stage's result, and pydantic lists the errors branch by
    branch, `DeployCheckResult` first, whatever the run's stage (#3396). So the message's
    first line is kept with the errors of the run's own branch (`branch`, the title of the
    stage's close: `ReviewResult` for a review): each starts at an unindented line that
    names its location, and its indented lines follow. A message with no such line is kept
    from its start. Either is cut at REFUSAL_CHARS."""
    lines = said.splitlines()
    if branch and lines:
        named = re.compile(rf"\b{re.escape(branch)}\b")
        kept: list[str] = []
        keep = False
        for line in lines[1:]:
            if not line[:1].isspace():
                keep = bool(named.search(line))
            if keep:
                kept.append(line)
        if kept:
            return "\n".join([lines[0], *kept])[:REFUSAL_CHARS]
    return said[:REFUSAL_CHARS]


def _word(text: str, limit: int = 40) -> str:
    """Text the agent could have written, made one word for a log line: no space or newline
    can start a field or a line of its own."""
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", text)[:limit]


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def _write_whole(path: Path, data: dict[str, Any]) -> None:
    """Written and renamed, so a tick never reads half a record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(partial, path)


def _wanted(data: dict[str, Any]) -> str:
    """What a run's close says it did not have (`wanted`, on every stage's result), for its
    `event=run` line: `<capability>:<effect>` each, so a day's lines can be counted. The
    result passed its schema, so both are words off the board's lists; the `why` stays on
    the board, in the item's result."""
    close = data.get("close")
    wants = close.get("wanted", []) if isinstance(close, dict) else []
    return ",".join(f"{want['capability']}:{want['effect']}" for want in wants)


def dead_tools(tools: dict[str, list[int]] | None) -> list[str]:
    """The tools of which every call failed, DEAD_TOOL_CALLS or more: what makes a run hollow.
    None (the calls could not be counted) names none, and a tool of ASKS is never one."""
    return sorted(
        name for name, (calls, failed) in (tools or {}).items()
        if name not in ASKS and calls >= DEAD_TOOL_CALLS and failed >= calls
    )


def _friction(data: dict[str, Any]) -> str:
    """What a run's close says cost it (`friction`, on every stage's result, homelab#3907),
    for its `event=run` line: `<kind>:<cost>` each, like `_wanted`. Both are words off the
    board's lists; `where` and `why` are free text and the line is unquoted, so they stay on
    the board, in the item's result."""
    close = data.get("close")
    costs = close.get("friction", []) if isinstance(close, dict) else []
    return ",".join(f"{cost['kind']}:{cost['cost']}" for cost in costs)


# The board's patterns and bounds for a run's record (factory-board's `RunRecord` in kinds.py,
# migrations 0025, 0026 and 0056): a value outside them is left out of the record (homelab#3979).
RECORD_STATE = re.compile(r"[a-z][a-z0-9-]{0,39}")
RECORD_HARNESS_END = re.compile(r"[a-z][a-z0-9_-]{0,39}")
RECORD_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}(\[[a-z0-9]{1,8}\])?")
RECORD_ROLE_SHA = re.compile(r"[0-9a-f]{12}")
RECORD_MAX_POINTS = 1000
RECORD_MAX_MINUTES = 2880
RECORD_MAX_COST_USD = 1000
RECORD_MAX_COUNT = 1_000_000
RECORD_MAX_WANTS = 5
RECORD_MAX_WHY = 300
# The run line's window fields, sent as they are.
RECORD_WINDOWS = ("w5_start", "w5_end", "w7_start", "w7_end")
# The Grafana gate's counts in the order the run line shows them (`_grafana_line`).
RECORD_GRAFANA = ("calls", "gated", "refused")


def _record_state(value: Any, pattern: re.Pattern[str]) -> str | None:
    """A state name off the run line in the board's spelling: a `:` (`released:<reason>`,
    `error:<detail>`) becomes `-`. None when it still does not fit the board's pattern."""
    if not isinstance(value, str):
        return None
    value = value.replace(":", "-")
    return value if pattern.fullmatch(value) else None


def _record_number(value: Any, limit: int, whole: bool) -> int | float | None:
    """A number off the run line within the board's bound, or None."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value) if whole else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # A NaN is neither above 0 nor below the limit.
    return number if 0 <= number <= limit else None


def _record_grafana(value: Any) -> dict[str, int] | None:
    """The run line's `calls/gated/refused` as counts by name; None for `-` (no call)."""
    parts = value.split("/") if isinstance(value, str) else []
    counts = [_record_number(part, RECORD_MAX_COUNT, whole=True) for part in parts]
    if len(counts) != len(RECORD_GRAFANA) or any(count is None for count in counts):
        return None
    return dict(zip(RECORD_GRAFANA, counts, strict=True))


def _record_wanted(wants: Any) -> list[dict[str, str]] | None:
    """The close's `wanted` as the board's record takes it: each want's capability, effect and
    why, the three fields the board's `Want` requires. The result passed its schema and was
    closed with them; a list that is not that shape any more is left out whole."""
    if not isinstance(wants, list) or not 0 < len(wants) <= RECORD_MAX_WANTS:
        return None
    out = []
    for want in wants:
        fields = [want.get(name) for name in ("capability", "effect", "why")] if isinstance(want, dict) else []
        if len(fields) != 3 or not all(isinstance(field, str) and field for field in fields):
            return None
        if len(fields[2]) > RECORD_MAX_WHY:
            return None
        out.append({"capability": fields[0], "effect": fields[1], "why": fields[2]})
    return out if len({want["capability"] for want in out}) == len(out) else None


def run_record(run_id: str, fields: dict[str, Any], wanted: Any = None) -> dict[str, Any] | None:
    """The record of a collected run for the board's `report_run` (homelab#3979): the values
    its `event=run` line shows (`fields`), by the board's names: `outcome`, `minutes`,
    `cost_usd`, the four window points, `model`, `harness_end` (the line's `harness`),
    `grafana` (its `calls/gated/refused` as counts), `egress` (`ok` or `full` as a count of
    `full`) and `wanted` (the close's own list, `wanted`, when the line names it). Nothing
    else of the line or the result: no text from the run's stream, no error text.

    A field the line lacks, or whose value is outside the board's patterns and bounds, is
    left out and the rest is sent. Without an outcome and minutes, which the board requires,
    there is no record (None)."""
    outcome = _record_state(fields.get("outcome"), RECORD_STATE)
    minutes = _record_number(fields.get("minutes"), RECORD_MAX_MINUTES, whole=True)
    if outcome is None or minutes is None:
        return None
    record: dict[str, Any] = {"run": run_id, "outcome": outcome, "minutes": minutes}
    cost = _record_number(fields.get("cost_usd"), RECORD_MAX_COST_USD, whole=False)
    if cost is not None:
        record["cost_usd"] = cost
    for name in RECORD_WINDOWS:
        points = _record_number(fields.get(name), RECORD_MAX_POINTS, whole=True)
        if points is not None:
            record[name] = points
    model = fields.get("model")
    if isinstance(model, str) and RECORD_MODEL.fullmatch(model):
        record["model"] = model
    # The rest of the variant (homelab#3107). The line's `harness` is how the run ended, so the
    # harness's own name has another field there.
    for name, field, pattern in (("effort", "effort", RECORD_STATE), ("harness", "harness_name", RECORD_STATE), ("role_sha", "role_sha", RECORD_ROLE_SHA)):
        value = fields.get(field)
        if isinstance(value, str) and pattern.fullmatch(value):
            record[name] = value
    harness = _record_state(fields.get("harness"), RECORD_HARNESS_END)
    if harness is not None:
        record["harness_end"] = harness
    grafana = _record_grafana(fields.get("grafana"))
    if grafana is not None:
        record["grafana"] = grafana
    egress = fields.get("egress")
    if egress in ("ok", "full"):
        record["egress"] = {"full": int(egress == "full")}
    wants = _record_wanted(wanted) if fields.get("wanted") else None
    if wants is not None:
        record["wanted"] = wants
    return record


def release_refused(fields: dict[str, Any], merge: Merge | None, repo: Repo | None, now: datetime) -> list[str]:
    """Why a deploy check's run may not release (#3657), as the role's step 4 says, each line
    saying what to do instead; empty when it may. Worked out at the run's start, so the run's
    own check (`check/release.json`) and the one before the submit agree.

    - Every changed path of the PR that deploys (under the repo's `deploy_paths`, or one pilot
      installs) is under a `hand_applied` prefix whose module the item names, or is one pilot
      runs from an installed copy (`Repo.installs`, homelab#4818; no field of the item says so):
      the operator's apply or bootstrap run made it live.
    - The merge is RELEASE_UNTIL old or more.

    Nothing is refused when GitHub did not answer (`merge` is None), and the first rule
    holds only when the read has every path: a path past the first 100 may be the cluster's,
    which is still released for."""
    if merge is None:
        return []
    refused = []
    modules = fields.get("hand_applied")
    named = set(modules) if isinstance(modules, list) else set()
    if repo is not None and merge.files_complete:
        prefixes = tuple(prefix for prefix, module in repo.hand_applied if module in named)
        installed = [path for path in merge.files if repo.installs(path)]
        deploying = [path for path in merge.files if path.startswith(repo.deploy_paths)]
        if (deploying or installed) and all(path.startswith(prefixes) for path in deploying):
            by_hand = []
            if deploying:
                by_hand.append(f"under the hand_applied module(s) {', '.join(sorted(named))}")
            if installed:
                by_hand.append("a file pilot runs from an installed copy")
            refused.append(
                f"every changed path that deploys is {' or '.join(by_hand)},"
                " live by the operator's Done: close it healthy or unhealthy on what home sees of it, never release (role step 4)"
            )
    if now - merge.merged_at >= RELEASE_UNTIL:
        refused.append(
            f"the merge ({merge.merged_at.isoformat(timespec='minutes')}) is 24 hours or more before this run started:"
            " close it, as stuck with a decision item when it is not live, never release (role step 4)"
        )
    return refused


def prompt(manifest: dict[str, Any]) -> str:
    """The agent's prompt: the run's contract, the same for every harness. The role's own
    instructions are its system prompt."""
    # A run with no GitHub token has no clone (an approver's, homelab#4574).
    clones = "this run has no repository" if manifest.get("clone") == [] else "the repositories are under repos/"
    return (
        f"You are run {manifest['run_id']} of the factory's {manifest['stage']} stage, in the seat"
        f" {manifest['seat']}. Your item is kit/item.json; {clones}."
        " When your work is done, write your result to result.json in this directory, in the"
        " format kit/check/result.schema.json describes (its `format` line), and check it with"
        " `python3 kit/check/result_check.py kit/check/result.schema.json result.json` until it"
        " prints ok. Then stop: you have no board, and the runner submits result.json once you"
        " have finished."
        + (
            f" This session ran before, as {manifest['resumes']}, in this same directory: this is a new"
            " run with a new item. kit/ was replaced and result.json is gone, so read kit/item.json"
            " again before anything else."
            if manifest.get("resumes") and manifest.get("resume", True)
            else ""
        )
        + (
            # A ticket whose last run named no session (#3242: a `--bg` run that hit its cap),
            # or one in the `handoff` arm (homelab#3693).
            f" An earlier run of this ticket, {manifest['resumes']}, worked in this same directory:"
            " its clones and branches are as it left them, but its conversation is not yours. This"
            " is a new run with a new item; read kit/item.json first."
            if manifest.get("resumes") and not manifest.get("resume", True)
            else ""
        )
        + (
            # The ticket's handoff note (homelab#3693), in the kit when the session is new.
            f" The ticket's earlier run {manifest['handoff_run']} left a handoff note for you in"
            " kit/handoff.md: read it after kit/item.json. It says what was so when that run"
            " ended; the branch, the pull request and your item say what is so now."
            if manifest.get("handoff_run")
            else ""
        )
        + (
            f" This is a shadow run (the {manifest['shadow']} arm, #3410): a second review of the"
            " same PR, kept only to compare reviewers. Write nothing to GitHub: no `gh pr comment`,"
            " no review and no status, whatever your role says about the comment. Write comment.md as"
            " your role says and do not post it; your result's `comment` is 1, since none was"
            " posted. Check result.json, and stop."
            if manifest.get("shadow")
            else ""
        )
        + (
            # A review in an `agy` pool (homelab#4814): agy has no egress hooks, so the runner
            # checks the comment and posts it (`_comment`).
            " Your GitHub token only reads, so do not post the comment, whatever your role says:"
            " write comment.md as your role says and leave it there. The runner posts it for you"
            " once your result checks, and fills in its number: your result's `comment` is 1."
            if manifest.get("harness") == agy.NAME and not manifest.get("shadow")
            else ""
        )
        + (
            # #3410: in agy a command that is neither allowed nor denied falls through to Ask,
            # and Ask ends the turn at once, so the run must not reach for one.
            " Read files with read_file. The only other commands you may"
            " run are the ones your role names: any other command ends your run at once, with"
            " nothing reviewed."
            if manifest.get("harness") == "agy"
            else ""
        )
    )


# The heading of the run's limits in its system prompt (#3859); a role that refers to its cap
# names it.
LIMITS_HEADING = "## This run's limits"


def limits(manifest: dict[str, Any]) -> str:
    """The limits the run works under, as plain facts for the end of its system prompt
    (#3859): when it started (UTC) and its time cap, and for a `work` run of a ticket the
    ticket's points cap and the points its earlier runs used toward it (`ticket_points_cap`,
    `ticket_points_used`). Read from the manifest, so the two can't disagree. A fact the
    manifest does not hold is left out, and with no start and cap there is no block ("")."""
    started, cap = manifest.get("started_at"), manifest.get("cap_minutes")
    try:
        at = datetime.fromisoformat(started) if isinstance(started, str) else None
    except ValueError:
        at = None
    if at is None or type(cap) is not int:
        return ""
    # The unit's cap counts from the end of its setup, a little after the manifest's start.
    stops = (at + timedelta(minutes=cap)).isoformat(timespec="seconds")
    lines = [
        LIMITS_HEADING,
        "",
        "Written by the runner when it started this run. `date -u` gives the time now.",
        "",
        f"- Started: {started}",
        f"- Time cap: {cap} minutes. The run is stopped at {stops} at the earliest, and a run stopped at its cap submits no result.",
    ]
    points_cap, used = manifest.get("ticket_points_cap"), manifest.get("ticket_points_used")
    if type(points_cap) is int and type(used) is int:
        lines += [
            (
                f"- Ticket points cap: {points_cap} points of the 5-hour usage window, for all of this ticket's runs."
                " Once they are used, no run of the ticket starts until the operator lets it go on."
            ),
            f"- Ticket points used: {used}, by this ticket's earlier runs. This run's own are added when it ends.",
        ]
    return "\n".join(lines) + "\n"


def system_prompt(role_text: bytes, manifest: dict[str, Any]) -> bytes:
    """The role's AGENTS.md with the run's limits (`limits`) after it; the stage's notes join
    it here once they exist (phase B)."""
    block = limits(manifest)
    return role_text if not block else role_text.rstrip(b"\n") + b"\n\n" + block.encode()


def _add(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), 0o600
    archive.addfile(info, io.BytesIO(data))


def _add_dir(archive: tarfile.TarFile, name: str) -> None:
    info = tarfile.TarInfo(name)
    info.type, info.mode = tarfile.DIRTYPE, 0o700
    archive.addfile(info)


# The issues a review or work run reads, and their parents, as `issues/<number>.md`
# (github.issue_files, github.kit_issue_files).
ISSUE_FILE = re.compile(r"issues/[0-9]{1,9}\.md")


def kit(
    manifest: dict[str, Any],
    item: dict[str, Any],
    agent: dict[str, Any],
    role: Path,
    schema: dict[str, Any],
    issues: dict[str, bytes] | None = None,
    issue_items: dict[str, Any] | None = None,
    mcp: dict[str, Any] | None = None,
    critical_namespaces: list[str] | None = None,
    refused: list[str] | None = None,
    probes: dict[str, Any] | None = None,
    handoff: str | None = None,
    pages: dict[str, Any] | None = None,
    prestep: dict[str, bytes] | None = None,
    incident: dict[str, Any] | None = None,
) -> bytes:
    """The files a run starts from, as a tar for the wrapper's stdin. They are unpacked into
    the run's `kit/`, which the unit mounts read-only, so the agent can't change its own
    role, settings or check. `schema` is the stage's result schema as the board served it, as
    `check/result.schema.json`. `issues` is for a stage that reads the issue's text (review):
    its `issues/` directory is there even when it is empty, so "no issue" is not a guess.
    `issue_items` is for an assess or a plan run: the board's `my_issue_items` as
    `issue-items.json`.
    `mcp` is the run's `--mcp-config`, as `mcp.json` (a stage with Grafana). `refused` is for
    a deploy check: why its release is refused (`release_refused`), as `check/release.json`,
    which its result check reads. `probes` is for an assess run whose issue's latest closed
    `work` item carries probes (#3680): as `probes.json`, which the launcher's probe step
    (`role/probes.py`) runs before the model starts, writing `probe-results.json` beside it.
    `handoff` is for a `work` run of a ticket that does not resume the session before it
    (homelab#3693): the ticket's latest handoff note, as `handoff.md`. `pages` is for an incident run:
    the other pages, as `incidents.json` (incidents.py). `prestep` is for a health run: the
    pre-step's files of its item's day, by name, under `prestep/`, which is there even when it
    is empty (health.py). `incident` is for a postmortem run: the incident item it looks back
    at, as the board answered it, as `incident.json` (postmortems.py). A manifest that says
    whether the run is a dry run (`dry_run`) has it in `check/dry-run.json` too, which the
    result check reads. Every kit has the egress hooks' script and the critical namespaces they
    read (none: every read counts as critical)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        _add(archive, "manifest.json", json.dumps(manifest, indent=1).encode())
        _add(archive, "item.json", json.dumps(item, indent=1).encode())
        _add(archive, "agent.json", json.dumps(agent, indent=1).encode())
        # The role's AGENTS.md and the run's limits (#3859), for every harness and every stage.
        _add(archive, "system-prompt.md", system_prompt((role / "AGENTS.md").read_bytes(), manifest))
        _add_dir(archive, "role")
        for path in sorted(role.rglob("*")):
            name = f"role/{path.relative_to(role)}"
            # Regular files and directories only: a symlink in a role would reach outside it.
            if path.is_symlink():
                raise RunnerError(f"{name} is a symlink")
            if path.is_dir():
                _add_dir(archive, name)
            else:
                _add(archive, name, path.read_bytes())
        _add_dir(archive, "check")
        _add(archive, "check/result_check.py", Path(result_check.__file__).read_bytes())
        # A run's only way to git: the roles allow this script and deny `git` (#3229).
        _add(archive, "check/git_read.py", Path(git_read.__file__).read_bytes())
        _add(archive, "check/result.schema.json", (json.dumps(schema, indent=2, sort_keys=True) + "\n").encode())
        if refused is not None:
            _add(archive, f"check/{result_check.RELEASE_FILE}", json.dumps({"refused": refused}, indent=1).encode())
        if "dry_run" in manifest:
            _add(archive, f"check/{result_check.DRY_RUN_FILE}", json.dumps({"dry_run": manifest["dry_run"]}).encode())
        # The role's hooks: what the run read, and what it may write out (#3275).
        _add(archive, "check/egress.py", Path(egress.__file__).read_bytes())
        _add(archive, f"check/{egress.CONFIG}", json.dumps({"critical_namespaces": critical_namespaces or []}).encode())
        if agent.get("harness") == claude_bg.NAME:
            # The launcher's summary of a background session's end (#3242).
            _add(archive, "check/bg_end.py", Path(bg_end.__file__).read_bytes())
        if mcp is not None:
            _add(archive, "mcp.json", json.dumps(mcp, indent=1).encode())
        if issue_items is not None:
            _add(archive, "issue-items.json", json.dumps(issue_items, indent=1).encode())
        if probes is not None:
            _add(archive, PROBES_FILE, json.dumps(probes, indent=1).encode())
        if handoff is not None:
            _add(archive, HANDOFF_FILE, handoff.encode())
        if pages is not None:
            _add(archive, incidents.KIT_FILE, json.dumps(pages, indent=1).encode())
        if prestep is not None:
            _add_dir(archive, health.KIT_DIR)
            for name in sorted(prestep):
                _add(archive, f"{health.KIT_DIR}/{name}", prestep[name])
        if incident is not None:
            _add(archive, postmortems.KIT_FILE, json.dumps(incident, indent=1).encode())
        if issues is not None:
            _add_dir(archive, "issues")
            for name in sorted(issues):
                if not ISSUE_FILE.fullmatch(name):
                    raise RunnerError(f"{name} is not an issue's file")
                _add(archive, name, issues[name])
    data = buffer.getvalue()
    if len(data) > KIT_MAX_BYTES:
        raise RunnerError(f"the kit is {len(data)} bytes, over {KIT_MAX_BYTES}")
    return data


def _role_setting(role: Path, name: str) -> str:
    """A setting of a role's, or "" when its settings name none (Claude Code's default)."""
    try:
        value = json.loads((role / claude_code.ROLE_SETTINGS).read_text()).get(name)
    except (OSError, ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) else ""


def role_sha(role: Path) -> str:
    """A hash of a role's text and scripts, without the settings, which name the model and the
    effort: with those and the harness it says which variant a run was (homelab#3107). A real
    run and a replayed one of the same role have the same."""
    found = hashlib.sha256()
    for path in sorted(role.rglob("*")):
        if path.is_file() and path.name != claude_code.ROLE_SETTINGS and "__pycache__" not in path.parts:
            found.update(f"{path.relative_to(role)}\0".encode() + path.read_bytes() + b"\0")
    return found.hexdigest()[:12]


def _collected(data: bytes) -> dict[str, bytes]:
    """The files `factory-run collect` sent: the expected names, regular files only."""
    if len(data) > COLLECT_MAX_BYTES:
        raise CollectRefused("collect sent more than it may")
    files = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive.getmembers():
                name = member.name.removeprefix("./")
                if member.isfile() and name in COLLECTED:
                    handle = archive.extractfile(member)
                    files[name] = handle.read() if handle else b""
    except tarfile.TarError as exc:
        raise CollectRefused(f"collect sent no tar: {exc}") from None
    return files


def _json(data: bytes | None) -> Any:
    if data is None:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


class SystemdRunner:
    def __init__(
        self,
        cfg: Config,
        *,
        state_dir: Path,
        runtime_dir: Path,
        definition_dir: Path,
        open_board: OpenRunBoard,
        sudo: Sudo = sudo_wrapper,
        show: Show = show_unit,
        harness: Any = claude_code,
        sha: str = "unknown",
        issue_files: IssueFiles = lambda item: None,
        issue_closed: IssueClosed = lambda repo, number: None,
        pr_branch: PrBranch = lambda repo, number: None,
        pr_author: PrAuthor = lambda repo, number: None,
        pr_lines: PrLines = lambda repo, number: None,
        pr_merge: PrMerge = lambda repo, number: None,
        post_comment: PostComment | None = None,
        usage_probe: usage_module.Probe | None = None,
        on_review: OnReview | None = None,
        grafana_counts: Path = GRAFANA_COUNTS,
        grafana_policy: Path = GRAFANA_POLICY,
        result_schemas: ResultSchemas | None = None,
        pipeline_items: PipelineItems | None = None,
        pods: Pods | None = None,
    ) -> None:
        # The runs on silhouette (homelab#4677). None starts none there, and finishes none.
        self._pods = pods
        # The other pages for an incident run's kit (homelab#4070). None shows it none.
        self._pipeline_items = pipeline_items
        # The stage's result schema from the running board, at a start (homelab#4166). None
        # starts nothing: no run is given a schema the board did not serve.
        self._result_schemas = result_schemas
        self._grafana_counts = grafana_counts
        self._grafana_policy = grafana_policy
        # Told of every review the board took the close of (shadow.py, #3410).
        self._on_review = on_review
        # How the usage windows are read when a run is collected. None reads nothing.
        self._usage_probe = usage_probe
        self._issue_files = issue_files
        self._issue_closed = issue_closed
        self._pr_branch = pr_branch
        self._pr_author = pr_author
        self._pr_lines = pr_lines
        self._pr_merge = pr_merge
        # How an `agy` run's comment is posted. None posts none, and such a run is refused.
        self._post_comment = post_comment
        self._cfg = cfg
        self._state_dir = state_dir
        self._records = state_dir / "runs"
        self._tickets = state_dir / tickets.DIR
        self._secrets = runtime_dir / "runs"
        self._definition = definition_dir
        self._open_board = open_board
        self._sudo = sudo
        self._show = show
        self._harness = harness
        # By the name a stage's `harness` and a run's record give: `harness` is the `claude -p`
        # one (the tests pass another), `claude-bg` the background session (#3242). No stage names
        # `agy`: a run is on it by its pool (homelab#4814).
        self._harnesses = {claude_code.NAME: harness, claude_bg.NAME: claude_bg, agy.NAME: agy}
        self._sha = sha
        # The runs `finish` removed in this tick (a tick is one process): `release_lost`
        # leaves their claims alone, as a capped run's is listed until it expires.
        self._removed: set[str] = set()

    def critical_namespaces(self) -> list[str]:
        """The Grafana gate's critical namespaces, from its installed policy. None found is an
        empty list, under which the hooks count every read as critical."""
        try:
            policy = tomllib.loads(self._grafana_policy.read_text())
            return sorted(str(ns) for ns in policy["critical_namespaces"])
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _grafana_line(self, run_id: str) -> str:
        """The gate's counts for the run: calls/gated/refused, or `-` when it made none."""
        try:
            counts = json.loads((self._grafana_counts / f"{run_id}.json").read_text())
            return f"{int(counts['calls'])}/{int(counts['gated'])}/{int(counts['refused'])}"
        except (OSError, ValueError, KeyError, TypeError):
            return "-"

    def _stage_harness(self, stage: str, pool: str = CLAUDE_POOL) -> Any:
        """The harness a run of the stage starts on: the stage's own, or `agy` in its pools."""
        return self._harnesses[self._cfg.stages[stage].harness if pool == CLAUDE_POOL else agy.NAME]

    def _record_harness(self, record: dict[str, Any]) -> Any:
        """The harness a run started with: its end is that harness's to read, whatever its
        stage names now. A record from before #3242 names `claude`."""
        return self._harnesses.get(record.get("harness") or claude_code.NAME, self._harness)

    def _role_problem(self, stage: str, role: Path, pool: str = CLAUDE_POOL) -> None:
        """Refuse a role its stage's harness can't run (#3242: `--bg` needs the role to keep its
        edits in its clones). At the start only: a role changed since does not hold up a
        collect."""
        harness = self._stage_harness(stage, pool)
        check = getattr(harness, "role_problem", None)
        if check is None:
            return
        try:
            settings = json.loads((role / harness.ROLE_SETTINGS).read_text())
        except (OSError, ValueError) as exc:
            raise RunnerError(f"the {stage} role's {harness.ROLE_SETTINGS} can't be read: {exc}") from None
        problem = check(settings)
        if problem:
            raise RunnerError(f"the {stage} role can't run on {harness.NAME}: {problem}")

    def _role(self, stage: str, pool: str = CLAUDE_POOL) -> Path:
        """The stage's role directory (factory/roles/<stage>: one role per stage until
        stage.toml names one)."""
        role = self._definition / "roles" / stage
        needed = ("AGENTS.md", self._stage_harness(stage, pool).ROLE_SETTINGS)
        missing = [str(path) for path in (role / name for name in needed) if not path.is_file()]
        if missing:
            raise RunnerError(f"the {stage} stage has no {', '.join(missing)}")
        return role

    async def _result_schema(self, stage: str) -> dict[str, Any]:
        """The stage's result schema as the running board serves it now (homelab#4166),
        checked as the run's own check reads it. Raises when there is no board to ask, the
        board refuses or can't be reached, or its answer is not the stage's schema: the run
        is then not started. An incident run's has its `work` from the assess stage's
        (incidents.schema)."""
        if self._result_schemas is None:
            raise RunnerError(f"no board to read the {stage} stage's result schema from")
        served = result_check.parse_schema(await self._result_schemas(stage), "the board's result_schemas", stage)
        if stage != incidents.STAGE:
            return served
        assess = result_check.parse_schema(await self._result_schemas("assess"), "the board's result_schemas", "assess")
        return result_check.parse_schema(incidents.schema(served, assess), "the incident stage's schema", stage)

    async def _pages(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """The other pages for an incident run's kit, from the board as it is now."""
        if self._pipeline_items is None:
            return None
        since = (datetime.now(UTC) - self._cfg.item_lookback).isoformat()
        return incidents.others(await self._pipeline_items(since), item)

    async def _incident(self, board: RunBoard, item: dict[str, Any]) -> dict[str, Any]:
        """The incident item a postmortem run's own item names, read with the run's token
        (homelab#4726). Raises when the item names none or the board answers another: the run is
        then not started, since it would audit nothing."""
        named = postmortems.incident_of(item)
        if named is None:
            raise RunnerError(f"item {item.get('id')} names no incident to look back at")
        found = await board.get_item(named)
        if found.get("id") != named:
            raise RunnerError(f"get_item answered {found.get('id')}, not {named}")
        return found

    async def start(self, run: Run) -> bool:
        stage = run.item["kind"]
        if not RUN_ID.fullmatch(run.run_id) or not run.run_id.startswith(f"{stage}-"):
            raise RunnerError(f"{run.run_id} is not a run ID of the {stage} stage")
        role = self._role(stage, run.pool)
        self._role_problem(stage, role, run.pool)
        async with self._open_board(run.run_token) as board:
            item = await board.my_item()
            # An assess or a plan run reads what was done about its issue, and never sees the board.
            # An item with no subject (a bug seen in passing) has nothing to read: the board
            # refuses my_issue_items for it, and its kit has no `issue-items.json` (homelab#4143).
            reads = stage in READS_ISSUE_ITEMS and run.item.get("subject") is not None
            issue_items = await board.my_issue_items() if reads else None
            incident = await self._incident(board, item) if stage == postmortems.STAGE else None
        if item.get("id") != run.item["id"]:
            raise RunnerError(f"my_item answered {item.get('id')}, not {run.item['id']}")
        ticket = tickets.of(self._tickets, run.item)
        if ticket is not None and ticket_caps.capped(ticket, self._cfg.ticket_points):
            # The reconciler supersedes the ticket's items and asks the operator; one listed
            # before it did is released, as a failed start, and goes no further.
            raise RunnerError(f"the ticket on {ticket['issue']['repo']}#{ticket['issue']['number']} is at its cap")
        # What the run's result may hold, from the running board (homelab#4166): in the kit,
        # and in the record for the check before the submit.
        schema = await self._result_schema(stage)
        if ticket is not None and self._cfg.stages[stage].runs_on == SILHOUETTE:
            # A pod can't go on in a directory parked on pilot (homelab#4677). The ticket keeps
            # its own copy of both, so the sweep still finds the directory.
            ticket = {key: value for key, value in ticket.items() if key not in ("home", "session_id")}
        # A ticket with a parked directory starts there: with its session, or with a new one
        # when its last run named none (#3242) or the ticket is in the `handoff` arm
        # (homelab#3693).
        if ticket is not None and ticket.get("home"):
            try:
                return await self._start_in(run, item, issue_items, role, schema, ticket, incident)
            except RunnerError as exc:
                # The parked directory is gone or held (a rebuilt pilot, a start that died):
                # the ticket begins again, and its branch comes from the remote.
                _line(event="error", error=json.dumps(f"run {run.run_id}: not resumed, started fresh: {self._scrub(str(exc), run.run_id)[:200]}"))
                ticket = {key: value for key, value in ticket.items() if key not in ("home", "session_id")}
                tickets.keep(self._tickets, ticket)
        return await self._start_in(run, item, issue_items, role, schema, None if ticket is None else ticket, incident)

    async def _start_in(
        self, run: Run, item: dict[str, Any], issue_items: Any, role: Path, schema: dict[str, Any], ticket: dict[str, Any] | None,
        incident: dict[str, Any] | None,
    ) -> bool:
        """Start the run: in its ticket's parked directory when the ticket has one, with the
        ticket's session when it has one and the ticket's arm is `resume` (homelab#3693), else
        with a new one; or in a directory of its own with a new session. Whether it is past its
        setup, as `start` answers."""
        stage = run.item["kind"]
        harness = self._stage_harness(stage, run.pool)
        # What a run on `agy` never gets, whatever its stage has (homelab#4814).
        in_agy = harness.NAME == agy.NAME
        home = ticket.get("home") if ticket else None
        # A continuation's arm, for the run line: the config's, or by the issue under `split`.
        arm = tickets.arm(self._cfg.continuation, ticket) if home and ticket else None
        resume = bool(home and ticket and ticket.get("session_id")) and arm == "resume"
        if resume:
            session_id = ticket["session_id"]
        elif getattr(harness, "SESSION_FROM_END", False):
            # Claude Code picks it, and the end names it.
            session_id = None
        else:
            session_id = str(uuid.uuid4())
        run_dir = f"{FACTORY_RUNS}/{home or run.run_id}"
        role_model = _role_setting(role, "model")
        model = self._model(run.item, role_model, run.pool)
        manifest = {
            "run_id": run.run_id,
            "item_id": run.item["id"],
            "stage": stage,
            "seat": run.seat.name,
            "seat_type": run.seat.type,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "cap_minutes": run.cap_minutes,
            "session_id": session_id,
            "harness": harness.NAME,
            # The usage pool it spends (homelab#4814), which its end is handled by.
            "pool": run.pool,
            "definition": self._sha,
            "clone": [] if run.github_token is None else list(run.github_token.repositories),
            "kubectl": self._cfg.stages[stage].kubectl and not in_agy,
            # The model the run starts on: the role's (or, for a dependency PR's review, the
            # stage's dependency model; for another review of a PR of at most small_lines, its
            # small model), or the stage's fallback while that one is past its limit; in an
            # `agy` pool the pool's. The run line and the usage-limit end read it.
            "model": model,
            # With `model` and `harness`, the variant the run is of (homelab#3107). agy's model
            # names say the effort themselves.
            "effort": "" if in_agy else _role_setting(role, "effortLevel"),
            "role_sha": role_sha(role),
        }
        if run.read_token is not None:
            # The repo the run only reads (homelab#4306): the setup clones it whole, with the
            # read token. Not in a manifest without one, which is as it was.
            manifest["clone_read"] = list(run.read_token.repositories)
        if run.github_token is not None and run.github_token.permissions.get("workflows") == "write":
            # The run may change .github/workflows/ (homelab#4109): what GitHub granted, not what
            # the config asks for. The work role's git_work.py withholds the path without it.
            manifest["workflows"] = True
        if home:
            manifest["resumes"] = home
            # Whether the session goes on, or a new one starts in the parked directory.
            manifest["resume"] = resume
            # The arm the ticket is in (homelab#3693): the run line says which ran.
            manifest["continuation"] = arm
        # The ticket's latest handoff note (homelab#3693), for a run of the ticket that does not
        # go on in the session that wrote it: in the kit as `handoff.md`, and the prompt names
        # the run that wrote it. A resumed run has the conversation itself.
        handoff = ticket.get("handoff") if ticket is not None and not resume else None
        if isinstance(handoff, str):
            # Under a key of its own: the manifest is the run's record, whose `handoff` is only
            # ever the run's own note (homelab#4082).
            manifest["handoff_run"] = str(ticket.get("handoff_run") or "-")
        else:
            handoff = None
        if ticket is not None:
            # The ticket's cap and what its runs used toward it, for the run's limits (#3859):
            # the ticket's own count, so a resumed run is told its earlier runs' points.
            manifest["ticket_points_cap"] = self._cfg.ticket_points
            manifest["ticket_points_used"] = ticket_caps.used(ticket)
        grafana = self._cfg.stages[stage].grafana and not in_agy
        manifest["grafana"] = grafana
        # The tool gateway, for a stage that has it and a claim that came with its token.
        gateway = self._cfg.stages[stage].gateway and run.gateway_token is not None and not in_agy
        manifest["gateway"] = gateway
        in_pod = self._cfg.stages[stage].runs_on == SILHOUETTE
        grafana_mcp = GRAFANA_MCP_POD if in_pod else GRAFANA_MCP
        servers = (grafana_mcp["mcpServers"] if grafana else {}) | (GATEWAY_MCP if gateway else {})
        mcp = {"mcpServers": servers} if servers else None
        job = claude_code.AgentJob(
            run_dir=run_dir,
            role_dir=f"{run_dir}/kit/role",
            system_prompt_file=f"{run_dir}/kit/system-prompt.md",
            prompt=prompt(manifest),
            session_id=session_id or "",
            resume=resume,
            # agy reads no model from the role: it is always told its own.
            model=None if model == role_model and not in_agy else model,
            mcp_config=f"{run_dir}/kit/mcp.json" if mcp else None,
            tools=self._cfg.stages[stage].tools,
            static_system_prompt=self._cfg.stages[stage].static_system_prompt,
        )
        try:
            agent = {"harness": harness.NAME, "argv": harness.argv(job)}
        except ValueError as exc:
            # A ticket's session that is not one (claude_bg.SESSION_ID): the start begins again.
            raise RunnerError(str(exc)) from None
        # Read as `core`, with the App's token: a run's own token reads no issues, but for the
        # review's, in its PR's repo and homelab (a done-when fact, homelab#3952). From the
        # item as the dispatcher listed it, not the board's fresh answer: the same fields.
        issues = await asyncio.to_thread(self._issue_files, run.item)
        if stage == "deploy-check" and run.alongside:
            # The bumps not judged yet whose change is live in this one's window: the run
            # names them beside its own PR (#3413). The board's item is left as it answered.
            item = {**item, "alongside": list(run.alongside)}
        if stage == "deploy-check" and run.operator_done:
            # What the run dates the parts from that the operator made live (homelab#4833).
            item = {**item, "operator_done": list(run.operator_done)}
        if stage == "review" and run.decision is not None:
            # The operator's answer the review follows (#3746): what the earlier review asked,
            # and what was picked. The board's item is left as it answered.
            item = {**item, "decision": run.decision}
        # A deploy check's releases the role forbids, read as `core` (#3657): in the kit for
        # the run's own check, and in the record for the check before the submit.
        refused = await asyncio.to_thread(self._release_refused, item) if stage == "deploy-check" else None
        # The probes of the issue's latest closed work item, run before the model (#3680): an
        # assess run's only, whose role has the probe step's script. A plan run reads the same
        # items and runs no probe (homelab#4078).
        probes = await asyncio.to_thread(self._probes, issue_items) if issue_items is not None and stage in PROBED else None
        # The other pages, for a run that works one (homelab#4070).
        pages = await self._pages(item) if stage == incidents.STAGE else None
        prestep = None
        if stage == health.STAGE:
            # What the pre-step wrote on the item's day, and in the manifest, so in the record
            # too, what became of each file and whether this is a dry run (homelab#4674).
            prestep, manifest["prestep"] = await asyncio.to_thread(
                health.prestep, self._state_dir / health.PRESTEP_DIR, health.day(item)
            )
            manifest["dry_run"] = self._cfg.health_dry_run
        packed = kit(
            manifest, item, agent, role, schema, issues, issue_items,
            mcp, self.critical_namespaces(), refused, probes, handoff, pages, prestep, incident,
        )
        secrets = self._secrets / run.run_id
        # The run's credentials by the name each has in the run, a unit's and a pod's alike. The
        # board token is none of them.
        credentials: dict[str, Secret] = {}
        if run.github_token is not None:
            credentials["github-token"] = run.github_token.token
        if run.read_token is not None:
            credentials["github-read-token"] = run.read_token.token
        if gateway and run.gateway_token is not None:
            # Only the gateway's bridge reads it.
            credentials["gateway-token"] = run.gateway_token
        try:
            if run.read_token is not None and run.github_token is None:
                raise RunnerError("a read token goes with a run's own token, and this run has none")
            _write_private(secrets / "board-token", run.run_token.reveal())
            if not in_pod:
                # For the unit's LoadCredential=: the wrapper loads each whose file is there.
                for name, value in credentials.items():
                    _write_private(secrets / name, value.reveal())
            # The record only: the kit's manifest is what the launcher and the run read.
            start = {} if run.usage is None else {"usage_start": usage_module.as_json(run.usage)}
            # The ticket's issue, so the run's end knows whose it is.
            whose = {} if ticket is None else {"ticket": ticket["issue"]}
            # The item a review read, for its shadow runs (#3410): they start from it once the
            # review is closed, and the board item is closed by then. And for a run on agy, whose
            # comment the runner posts on the item's PR (homelab#4814).
            reviewed = {"item": item} if self._cfg.stages[stage].shadows or in_agy else {}
            release = {} if refused is None else {"release_refused": refused}
            # An alert-born or a bug-seen item's key, for the keys of the operator items it
            # writes (#3700, homelab#3983).
            page = {} if page_key(item) is None else {"page_key": page_key(item)}
            # The schema the kit has, for the check before the submit (homelab#4166).
            checked = {"result_schema": schema}
            # What the run's GitHub token is, never the token, for its renewal (homelab#3482).
            github_held = {} if run.github_token is None else {"github_token": tokens.held(run.github_token)}
            record = manifest | start | whose | reviewed | release | page | checked | github_held
            if in_pod:
                return await self._start_pod(run, record, packed, credentials)
            self._keep_record(record)
            has_token = "yes" if run.github_token is not None else "no"
            if run.read_token is not None:
                # A wrapper from before the flag refuses it, and the start fails (homelab#4306).
                has_token = "yes+read"
            parked = [home] if home else []
            await asyncio.to_thread(self._sudo, ["start", run.run_id, str(run.cap_minutes), has_token, *parked], packed)
            # The wrapper's start waits for the whole setup, and fails with it.
            return True
        except NotRemoved:
            # Something of the run is still on silhouette, and its record is what `finish` goes by.
            raise
        except Exception:
            # Nothing was started (the wrapper removes what it made): the dispatcher releases.
            self._forget(run.run_id)
            raise
        finally:
            # PID 1 has read them by the time the start returns (Type=exec).
            for name in credentials:
                (secrets / name).unlink(missing_ok=True)

    async def _start_pod(self, run: Run, record: dict[str, Any], packed: bytes, credentials: Mapping[str, Secret]) -> bool:
        """Start the run as a pod on silhouette (homelab#4677). Its record is kept first, as a start
        that is going on: a tick killed from here on leaves what `finish` removes the run by. It is
        kept too when the start failed and left something there, as a run with nothing to handle:
        the dispatcher releases the claim, and `finish` only removes it. Whether the run is past its
        setup. Until it is known to be, the record says `in_setup`, with the claim's hash for the
        item's start back-off (homelab#4683)."""
        pods, image = self._silhouette(), self._cfg.run_image
        if image is None:
            raise RunnerError("a run on silhouette needs [runner] run_image")
        record |= {"runs_on": SILHOUETTE, "starting": True, "in_setup": True, "input_hash": run.input_hash}
        self._keep_record(record)
        try:
            past_setup = await asyncio.to_thread(pods.start, run.run_id, run.cap_minutes, image, packed, credentials)
        except NotRemoved:
            # The record that is there already does too, when this one can't be written.
            with contextlib.suppress(OSError):
                self._keep_record(record | {"handled": START_FAILED})
            raise
        del record["starting"]
        if past_setup:
            del record["in_setup"]
        # The run goes on, so nothing may fail the start now. With `starting` left in the record,
        # `finish` finds a run that has its kit and takes it off.
        with contextlib.suppress(OSError):
            self._keep_record(record)
        return past_setup

    def _count_setup(self, record: dict[str, Any], *, failed: bool) -> None:
        """Count how the setup of a run on silhouette ended, when that was seen only after its start
        had returned, in its item's start back-off (homelab#4683)."""
        path = self._state_dir / START_FAILURES_FILE
        count_start(path, record["item_id"], failed=failed, input_hash=record.get("input_hash"), now=datetime.now(UTC))

    def _keep_record(self, record: dict[str, Any]) -> None:
        _write_whole(self._records / f"{record['run_id']}.json", record)

    def _silhouette(self) -> Pods:
        if self._pods is None:
            raise RunnerError("this runner has no calls for a run on silhouette")
        return self._pods

    async def _state(self, record: dict[str, Any]) -> UnitState:
        """Where the record's run is. One on silhouette also has its cap kept, and what was learned of
        it is kept in its record, also when it could not be stopped."""
        if not on_silhouette(record):
            return await asyncio.to_thread(self._show, record["run_id"])
        before = dict(record)
        try:
            return await asyncio.to_thread(self._silhouette().look, record, datetime.now(UTC))
        finally:
            if record != before:
                self._keep_record(record)

    async def _files(self, record: dict[str, Any]) -> dict[str, bytes]:
        """What an ended run left, by the names of COLLECTED. Raises CollectRefused for anything else
        under them."""
        run_id = record["run_id"]
        if on_silhouette(record):
            return await asyncio.to_thread(self._silhouette().collect, run_id)
        return _collected(await asyncio.to_thread(self._sudo, ["collect", run_id], None))

    async def _clean(self, record: dict[str, Any], state: UnitState | None) -> None:
        """Remove an ended run, or park it for its ticket. A pod is always removed: it takes the
        run's directory with it."""
        run_id = record["run_id"]
        if on_silhouette(record):
            await asyncio.to_thread(self._silhouette().remove, run_id)
        elif record.get("ticket") is None:
            await asyncio.to_thread(self._sudo, ["remove", run_id], None)
        elif state is not None and state.gone:
            # A unit that is gone (a stop, a reboot) left its directory kitted: it is parked by its
            # home, the run the directory is named after, since the launcher finds a gone unit's
            # directory by that name (homelab#4118).
            await asyncio.to_thread(self._sudo, ["park", record.get("resumes") or run_id], None)
        else:
            await asyncio.to_thread(self._sudo, ["park", run_id], None)

    def is_on_silhouette(self, run_id: str) -> bool:
        """Whether this is a run there, by its record: pilot's wrapper knows nothing of it."""
        try:
            record = _json((self._records / f"{run_id}.json").read_bytes())
        except OSError:
            return False
        return isinstance(record, dict) and on_silhouette(record)

    def _renewal_due(self, record: dict[str, Any], now: datetime) -> bool:
        """Whether the record's token ends within RENEW_WITHIN (or has ended: the run may
        still be going) and no try was made in the last RENEW_RETRY."""
        held = record.get("github_token")
        if not isinstance(held, dict) or "handled" in record:
            return False
        try:
            expires = datetime.fromisoformat(str(held.get("expires_at")))
            if expires.tzinfo is None:
                raise ValueError
        except ValueError:
            # GitHub's answer had no time the record could keep: an hour from the start.
            try:
                expires = datetime.fromisoformat(str(record.get("started_at"))) + TOKEN_LIFETIME
            except (ValueError, TypeError):
                return False
        try:
            tried = datetime.fromisoformat(str(held.get("tried_at")))
        except ValueError:
            tried = None
        try:
            return expires - now <= RENEW_WITHIN and (tried is None or now - tried >= RENEW_RETRY)
        except TypeError:
            return False

    async def renew_tokens(self, mint: Mint, now: datetime) -> None:
        """Renew the GitHub token of every live run whose token ends within RENEW_WITHIN
        (homelab#3482, the module's "The token's renewal"). The new token goes from the token
        call to the wrapper's stdin (or, for a run on silhouette, into the Secret its pod mounts)
        and nowhere else: no file of `core`'s, no argument, no log line."""
        for record in self.records():
            if not self._renewal_due(record, now):
                continue
            run_id = record["run_id"]
            held = record["github_token"]
            new: GitHubToken | None = None
            try:
                state = await self._state(record)
                if not (state.active == "active" and state.sub == "running") or record.get("stopped"):
                    # Not started yet, or over: `finish` has it from here.
                    continue
                # Kept before the try, so a tick killed in it is not tried again at once.
                held["tried_at"] = now.isoformat(timespec="seconds")
                self._keep_record(record)
                new = await asyncio.to_thread(tokens.renew, held.get("repositories"), held.get("permissions"), mint)
                if on_silhouette(record):
                    await asyncio.to_thread(self._silhouette().renew, run_id, new.token)
                else:
                    await asyncio.to_thread(self._sudo, ["token", run_id], new.token.reveal().encode())
                record["github_token"] = tokens.held(new)
                self._keep_record(record)
                _line(event="token", run=run_id, outcome="renewed", expires=_word(new.expires_at))
            except Exception as exc:  # noqa: BLE001 - logged and tried again; the run goes on
                said = f"{type(exc).__name__}: {exc}"
                if new is not None:
                    said = said.replace(new.token.reveal(), "***")
                _line(event="token", run=run_id, outcome="failed", error=json.dumps(said[:200]))

    def _release_refused(self, item: dict[str, Any]) -> list[str]:
        """Why this deploy check's run may not release (`release_refused`), from the PR as
        GitHub has it now and the repo's `hand_applied` and `installed_paths` in the config."""
        fields = item.get("fields") or {}
        name, number = fields.get("repo"), fields.get("number")
        if not isinstance(name, str) or type(number) is not int:
            return []
        repo = next((repo for repo in self._cfg.repos if repo.name == name), None)
        return release_refused(fields, self._pr_merge(name, number), repo, datetime.now(UTC))

    def _probes(self, issue_items: Any) -> dict[str, Any] | None:
        """`probes.json` for an assess run (#3680): the probes of the issue's latest closed
        `work` item, its pull request and that pull request's merge time, read as `core`
        (None when GitHub did not say, or it is not merged: the probe step then runs no Loki
        probe). None, and no file, when that item has no probe."""
        probes, pr = latest_probes(issue_items)
        if not probes:
            return None
        try:
            merge = self._pr_merge(pr["repo"], pr["number"]) if pr is not None else None
        except (OSError, subprocess.SubprocessError):
            merge = None
        merged_at = merge.merged_at.isoformat(timespec="seconds") if merge is not None else None
        return {"pr": pr, "merged_at": merged_at, "probes": probes}

    def _model(self, item: dict[str, Any], role_model: str, pool: str) -> str:
        """The model a run on the item starts on: in an `agy` pool the pool's (homelab#4814),
        else the role's own, or what stands in for it."""
        if pool != CLAUDE_POOL:
            model = self._cfg.pools[pool].model
            if model is None:
                raise RunnerError(f"the {pool} pool has no model")
            return model
        stage = self._cfg.stages[item["kind"]]
        own = role_model
        if self._dependency_pr(item):
            # A dependency PR's review needs far less than the role's model (#3411): the
            # dependency model stands in for it, the fallback included.
            own = stage.dependency_model
        elif self._small_pr(item):
            # A code review of a small PR (#3429): the small model stands in for the role's,
            # the fallback included. The review stage sets none since #3701: its role's own
            # model is the one its small model was.
            own = stage.small_model
        fallback = stage.fallback_model
        swapped = fallback is not None and fallback != own and own in self.models_backing_off(datetime.now(UTC))
        return fallback if swapped else own

    def model_for(self, item: dict[str, Any], pool: str) -> str:
        """The model a start on the item would have now, for the dispatcher's line: what `start`
        works out again. "" when the role names none."""
        return self._model(item, _role_setting(self._definition / "roles" / item["kind"], "model"), pool)

    def _dependency_pr(self, item: dict[str, Any]) -> bool:
        """Whether the item is a review of a Renovate or Dependabot PR, in a stage that names a
        model for those. A PR whose author GitHub did not give is not one: the role's model,
        the stronger reviewer, takes it."""
        if item["kind"] != "review" or self._cfg.stages[item["kind"]].dependency_model is None:
            return False
        fields = item.get("fields") or {}
        return self._pr_author(fields["repo"], fields["number"]) in DEPENDENCY_AUTHORS

    def _small_pr(self, item: dict[str, Any]) -> bool:
        """Whether the item is a review of a PR of at most the stage's `small_lines` changed
        lines (additions + deletions), in a stage that names a model for those. A PR whose size
        GitHub did not give is not one: the role's model, the stronger reviewer, takes it."""
        if item["kind"] != "review":
            return False
        stage = self._cfg.stages[item["kind"]]
        if stage.small_model is None or stage.small_lines is None:
            return False
        fields = item.get("fields") or {}
        lines = self._pr_lines(fields["repo"], fields["number"])
        return lines is not None and lines <= stage.small_lines

    def _forget(self, run_id: str) -> None:
        (self._records / f"{run_id}.json").unlink(missing_ok=True)
        shutil.rmtree(self._secrets / run_id, ignore_errors=True)

    def has_runs(self) -> bool:
        return self._records.is_dir() and any(self._records.glob("*.json"))

    def _lost_start(self, run_id: str, now: datetime) -> str | None:
        """The stage of a running claim's run when the claim may be a start that never
        happened: a run of a stage this runner starts (`digest` has no
        stage.toml and runs from its own timer), older than START_LOST_AFTER and younger
        than its stage's cap, with no record, and not removed by `finish` in this tick. Else
        None. A capped run's claim is left to expire, and the board counts it when it runs
        out: `finish` removed the run with its record, in this tick or an earlier one. The
        unit's cap counts from the end of its setup, after the run ID's time, so the tick
        that collects it may have started just under the cap by the run ID; any later tick
        starts past it."""
        if not RUN_ID.fullmatch(run_id) or run_id in self._removed:
            return None
        stage = run_id.rsplit("-", 2)[0]
        if stage not in self._cfg.stages or (self._records / f"{run_id}.json").exists():
            return None
        try:
            age = now - _run_time(run_id)
        except ValueError:
            return None
        return stage if START_LOST_AFTER < age < timedelta(minutes=self._cfg.stages[stage].cap_minutes) else None

    async def release_lost(self, board: DispatcherBoard, running: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        """Give back every running claim whose run was never started (#3424): a tick killed
        after the claim and before the record. With no record and no unit, nothing would ever
        end it but the board's expiry, the cap and ten minutes, while it holds its seat. It is
        released as a failed start is (`start-failed`). Returns the claims still held, so a
        seat freed here is free for this tick's decision."""
        held = []
        for claim in running:
            run_id = str(claim.get("run") or "").removeprefix("run:")
            stage = self._lost_start(run_id, now)
            try:
                lost = stage is not None and (await asyncio.to_thread(self._show, run_id)).gone
            except Exception as exc:  # noqa: BLE001 - the claim is kept, and looked at again next tick
                _line(event="error", error=json.dumps(f"runner {run_id}: unit state unknown: {type(exc).__name__}: {str(exc)[:200]}"))
                lost = False
            if not lost:
                held.append(claim)
                continue
            released = await self._release(board, str(claim.get("item")), START_FAILED)
            if released == "no":
                held.append(claim)
            fields = {
                "outcome": "start-lost" if released == "no" else "released",
                "released": "no" if released == "no" else "start-lost",
                # How long the claim held its seat, from the claim's tick (its run ID's time).
                "minutes": str(max(round((now - _run_time(run_id)).total_seconds() / 60), 0)),
            }
            _line(event="run", run=run_id, item=claim.get("item"), stage=stage, seat=claim.get("seat") or "-", **fields)
            # A claim the board did not release is looked at again next tick: it is recorded
            # once it is released, so a later tick's minutes can't make a second record.
            report = run_record(run_id, fields) if released != "no" else None
            if report is not None:
                await self._send_report(board, report)
        return held

    def records(self) -> list[dict[str, Any]]:
        """The runs started and not cleaned up yet."""
        found = []
        for path in sorted(self._records.glob("*.json")) if self._records.is_dir() else []:
            record = _json(path.read_bytes())
            if isinstance(record, dict) and RUN_ID.fullmatch(str(record.get("run_id"))):
                found.append(record)
            else:
                _line(event="error", error=json.dumps(f"runner: {path.name} is not a run's record"))
        return found

    async def _windows(self, record: dict[str, Any]) -> dict[str, str]:
        """The usage windows before the run's start and now that it has ended, in whole
        points (#3240): `w5_start`, `w5_end`, `w7_start`, `w7_end`. The tick's probe answers
        once (`usage.once`): two runs collected in one tick have the same end, and a start
        in this tick the same reading. The operator's sessions move the windows too: the
        difference is the run's only when nothing else ran. With both readings the run's
        points go to the factory's own ledger (#3753, `usage.spend`), which `own-share` reads;
        the end's alone still lowers a ledger above it (homelab#4281, `usage.capped`). A run in
        an `agy` pool spent none of them (homelab#4814): nothing is read, and nothing counted."""
        said: dict[str, str] = {}
        if _pool(record) != CLAUDE_POOL:
            return said
        start: usage_module.Reading | None = None
        try:
            start = usage_module.from_json(record["usage_start"])
            said |= {f"{name}_start": value for name, value in usage_module.points(start).items()}
        except (KeyError, ValueError, TypeError):
            pass
        if self._usage_probe is None:
            return said
        end = await asyncio.to_thread(self._usage_probe, datetime.now(UTC))
        if end is not None:
            said |= {f"{name}_end": value for name, value in usage_module.points(end).items()}
            try:
                usage_module.store(self._state_dir / usage_module.READING_FILE, end)
            except OSError as exc:
                # The result is submitted already: a reading that can't be kept never leaves
                # the run unhandled, to be submitted again.
                _line(event="error", error=json.dumps(f"runner: usage.json not written: {str(exc)[:120]}"))
            said |= self._spent(start, end)
        return said

    def _spent(self, start: usage_module.Reading | None, end: usage_module.Reading) -> dict[str, str]:
        """Add a run's points to the factory's own ledger, and say on the run line where the
        ledger stands after it. Without a reading before the start no points are known, and
        the ledger is only lowered to the end's (homelab#4281). A ledger that can't be read is
        not written over, since that would lift the gate; that one, and one that can't be
        written, is an `event=error` line and never leaves the run unhandled."""
        path = self._state_dir / usage_module.OWN_FILE
        try:
            before = usage_module.load_own(path)
            own = usage_module.capped(before, end) if start is None else usage_module.spend(before, start, end)
            if own != before:
                usage_module.store_own(path, own)
        except (OSError, usage_module.Unreadable) as exc:
            said = "can't be read" if isinstance(exc, usage_module.Unreadable) else str(exc)[:120]
            _line(event="error", error=json.dumps(f"runner: {usage_module.OWN_FILE} not written: {said}"))
            return {}
        return usage_module.own_points(own, end.at)

    async def sweep(self, now: datetime) -> None:
        """Remove the parked directory of every ticket whose issue is closed (the operator,
        2026-11-29: "when the issue closes is simplest, let's see if it works"). Nothing
        else removes one: no age, no size. A ticket with a run going is left alone."""
        busy = {json.dumps(record.get("ticket"), sort_keys=True) for record in self.records()}
        for ticket in tickets.every(self._tickets):
            issue = ticket["issue"]
            try:
                checked = datetime.fromisoformat(ticket.get("checked", ""))
            except ValueError:
                checked = None
            if json.dumps(issue, sort_keys=True) in busy or (checked is not None and now - checked < TICKET_CHECK):
                continue
            closed = await asyncio.to_thread(self._issue_closed, issue["repo"], issue["number"])
            if not closed:
                tickets.keep(self._tickets, ticket | {"checked": now.isoformat(timespec="seconds")})
                continue
            try:
                if ticket.get("home"):
                    await asyncio.to_thread(self._sudo, ["remove", ticket["home"]], None)
            except RunnerError as exc:
                # Gone already, or root refused: said once, and the ticket is dropped all the
                # same, since its issue is closed and nothing will take the directory again.
                _line(event="error", error=json.dumps(f"ticket {issue['repo']}#{issue['number']}: {str(exc)[:200]}"))
            tickets.drop(self._tickets, ticket)
            _line(
                event="ticket",
                ticket=f"{issue['repo']}#{issue['number']}",
                does="removed",
                runs=ticket.get("runs", 0),
                points=ticket.get("points", 0),
                cost_usd=f"{float(ticket.get('cost_usd', 0.0)):.2f}",
                pull_requests=len(ticket.get("pull_requests", [])),
            )

    async def finish(self, board: DispatcherBoard) -> int:
        status = 0
        try:
            await self.sweep(datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 - a sweep that fails never keeps a result from being submitted
            _line(event="error", error=json.dumps(f"runner: the ticket sweep failed: {type(exc).__name__}: {str(exc)[:200]}"))
            status = 1
        for record in self.records():
            run_id = record["run_id"]
            try:
                # One on silhouette that was handled is only to be removed, wherever it is.
                state = None if on_silhouette(record) and "handled" in record else await self._state(record)
                if state is not None and state.past_setup and record.get("in_setup"):
                    self._count_setup(record, failed=False)
                    del record["in_setup"]
                    self._keep_record(record)
                if state is not None and state.busy:
                    continue
                if state is not None and "handled" not in record:
                    fields = await self._handle(record, state, board)
                    # The close's own `wanted`, for the board's record: `_ticket_after` takes
                    # `closed_with` off the record.
                    closed = record.get("closed_with")
                    if self._on_review is not None and record["stage"] == "review" and fields.get("outcome") == "closed":
                        try:
                            self._on_review(record, fields)
                        except Exception as exc:  # noqa: BLE001 - a shadow is never in the way of a result
                            _line(event="error", error=json.dumps(f"runner {run_id}: not queued for shadows: {type(exc).__name__}: {str(exc)[:200]}"))
                    if fields["outcome"] != START_FAILED:
                        # A run that never started used nothing: as a failed start of a unit's, it
                        # counts on no ticket and in no window.
                        fields |= await self._windows(record)
                        fields |= self._ticket_after(record, fields)
                    try:
                        # How long the run held its seat, for the time cap's signal (#3259).
                        took = datetime.now(UTC) - datetime.fromisoformat(record["started_at"])
                        fields["minutes"] = str(max(round(took.total_seconds() / 60), 0))
                    except (KeyError, ValueError, TypeError):
                        pass
                    record["handled"] = fields["outcome"]
                    # Kept with the record, so a tick that collects the run again after a
                    # failed call sends the same one (homelab#3979).
                    report = run_record(run_id, fields, closed.get("wanted") if isinstance(closed, dict) else None)
                    if report is not None:
                        record["report"] = report
                    else:
                        _line(event="error", error=json.dumps(f"report_run {run_id}: no record sent: the run line has no outcome or minutes the board takes"))
                    _write_whole(self._records / f"{run_id}.json", record)
                    _line(event="run", run=run_id, item=record["item_id"], stage=record["stage"], seat=record["seat"], **fields)
                if "report" in record:
                    await self._report(board, record)
                # A ticket's run is parked for the ticket's next run; any other is removed.
                await self._clean(record, state)
                self._forget(run_id)
                self._removed.add(run_id)
            except Exception as exc:  # noqa: BLE001 - logged, and tried again next tick
                said = self._scrub(f"{type(exc).__name__}: {exc}", run_id)
                _line(event="error", error=json.dumps(f"runner {run_id}: {said[:300]}"))
                status = 1
        return status

    def _its_own(self, issue: dict[str, Any], close: Any) -> Any:
        """The close, when the pull request it names is this ticket's. The pull request in a
        close is the run's own word, and a ticket that took another's would be given that
        one's continuation items, in the wrong directory and session. A ticket's pull
        requests are on its one branch, `fix/loop-<issue>`, which `git_work.py` is the only
        way to push; any other branch, and no answer from GitHub, is not recorded."""
        named = close.get("pr") if isinstance(close, dict) else None
        if not isinstance(named, dict) or not isinstance(named.get("repo"), str) or not isinstance(named.get("number"), int):
            return None
        return close if self._pr_branch(named["repo"], named["number"]) == f"fix/loop-{issue['number']}" else None

    def _ticket_after(self, record: dict[str, Any], fields: dict[str, Any]) -> dict[str, str]:
        """Count a ticket's run that ended on its ticket, and say on the run line whose it was
        and what the ticket has used so far: the tuning register's signal for a cap."""
        issue = record.get("ticket")
        if issue is None:
            return {}
        ticket = tickets.of(self._tickets, {"kind": "work", "fields": {"issue": issue}})
        assert ticket is not None
        try:
            cost = float(fields["cost_usd"])
        except (KeyError, ValueError):
            cost = None
        counts: dict[str, int | None] = {}
        for name in claude_code.TOKENS:
            try:
                counts[name] = int(fields[name])
            except (KeyError, ValueError):
                counts[name] = None
        in_pod = on_silhouette(record)
        after = tickets.ended(
            ticket,
            # A pod parks nothing, and its session went with it (homelab#4677).
            None if in_pod else record.get("resumes") or record["run_id"],
            None if in_pod else record["session_id"],
            self._its_own(issue, record.pop("closed_with", None)),
            tickets.window_points(fields),
            cost,
            counts,
            # Off the record once the ticket has it: the ticket file is where it is kept.
            (record["run_id"], record.pop("handoff")) if isinstance(record.get("handoff"), str) else None,
        )
        tickets.keep(self._tickets, after)
        # A run that started in the ticket's parked directory says which arm it ran in
        # (homelab#3693); a ticket's first run, and one started fresh, has none.
        arm = record.get("continuation")
        return {
            **({"continuation": arm} if arm in ("resume", "handoff") else {}),
            "ticket": f"{issue['repo']}#{issue['number']}",
            "ticket_runs": str(after["runs"]),
            "ticket_points": str(after["points"]),
            "ticket_cost_usd": f"{after['cost_usd']:.2f}",
            **{f"ticket_{name}": str(after[name]) for name in claude_code.TOKENS},
        }

    def _token(self, run_id: str) -> Secret | None:
        try:
            return Secret((self._secrets / run_id / "board-token").read_text().strip())
        except (OSError, ValueError):
            return None

    def _scrub(self, text: str, run_id: str) -> str:
        token = self._token(run_id)
        return text if token is None else text.replace(token.reveal(), "***")

    async def _report(self, board: DispatcherBoard, record: dict[str, Any]) -> None:
        """Send the run's record to the board (`report_run`, homelab#3979), as it was kept
        when the run was collected. A refused or failed call never fails the collect: it is
        an `event=error` line, and the record stays for a tick that collects the run again
        (a cleanup that failed), which sends the same one. `already-recorded` is no error."""
        sent = await self._send_report(board, record["report"])
        if sent:
            record.pop("report")
            _write_whole(self._records / f"{record['run_id']}.json", record)

    async def _send_report(self, board: DispatcherBoard, report: dict[str, Any]) -> bool:
        """The dispatcher's `report_run`. Whether the board took it."""
        try:
            await board.report_run(report)
            return True
        except Exception as exc:  # noqa: BLE001 - the board's message is the record
            _line(event="error", error=json.dumps(f"report_run {report['run']}: {type(exc).__name__}: {str(exc)[:200]}"))
            return False

    async def _release(self, board: DispatcherBoard, item_id: str, reason: str) -> str:
        """The dispatcher's release. One the board refuses (the claim ran out, the item was
        closed) is logged, and the claim is left as it is."""
        try:
            await board.release(item_id, reason)
            return reason
        except Exception as exc:  # noqa: BLE001 - the board's message is the record
            _line(event="error", error=json.dumps(f"release {item_id}: {str(exc)[:200]}"))
            return "no"

    def _usage_ends(self, now: datetime) -> dict[str, str]:
        """The believed usage-limit ends of the last USAGE_LIMIT_REPEAT, item ID to time. A
        missing or unreadable file reads as none."""
        try:
            ends = json.loads((self._state_dir / USAGE_LIMIT_ENDS).read_text())
            return {
                item: at
                for item, at in ends.items()
                if isinstance(at, str) and now - datetime.fromisoformat(at) < USAGE_LIMIT_REPEAT
            }
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def models_backing_off(self, now: datetime) -> dict[str, datetime]:
        """The models past their usage limit, each with the time it may be tried again. A
        missing or unreadable file reads as none: every run starts on its role's model."""
        try:
            data = json.loads((self._state_dir / MODEL_BACKOFF_FILE).read_text())
            until = {model: datetime.fromisoformat(at) for model, at in data.items() if isinstance(at, str)}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}
        return {model: at for model, at in until.items() if at > now}

    def _model_backoff(self, model: str, now: datetime, resets_at: datetime | None) -> datetime:
        until = resets_at if resets_at is not None and now < resets_at <= now + MODEL_BACKOFF_MAX else now + MODEL_BACKOFF
        backing = self.models_backing_off(now)
        backing[model] = until
        _write_whole(self._state_dir / MODEL_BACKOFF_FILE, {name: at.isoformat(timespec="seconds") for name, at in backing.items()})
        return until

    def _usage_limit(self, item_id: str, model: str = "", fallback: str | None = None, resets_at: datetime | None = None) -> bool:
        """Believe a usage-limit end and write the dispatcher's back-off flag, unless this item
        had a believed end within USAGE_LIMIT_REPEAT, or USAGE_LIMIT_DAILY_MAX were believed
        in it: the end is the agent's text, which it can fake. Answers whether it was
        believed. The gate reads only the flag's time."""
        now = datetime.now(UTC)
        ends = self._usage_ends(now)
        # Counted per model (#3235): a limit on the role's model and one on its fallback are
        # two limits. A key is "<model> <item>"; a bare item ID is from before the fallback.
        key = f"{model} {item_id}" if model else item_id
        same_model = sum((name.rpartition(" ")[0]) == model for name in ends)
        if key in ends or same_model >= USAGE_LIMIT_DAILY_MAX:
            return False
        ends[key] = now.isoformat(timespec="seconds")
        _write_whole(self._state_dir / USAGE_LIMIT_ENDS, ends)
        if fallback is not None and model != fallback:
            # The stage goes on with its fallback; no other stage waits.
            until = self._model_backoff(model, now, resets_at)
            _line(event="model-backoff", model=model, fallback=fallback, until=until.isoformat(timespec="seconds"), item=item_id)
        else:
            _write_whole(self._state_dir / USAGE_LIMIT_FLAG, {"item_id": item_id})
        return True

    def _pool_limit(self, pool: str, item_id: str, resets_at: datetime | None) -> bool:
        """Back an `agy` pool off after a run in it ended on the usage limit (homelab#4814): until
        the reset the end named, else the one its last reading has for the window that is used the
        most, else for POOL_BACKOFF. A faked end only sends reviews to the stage's next pool, so
        the pool backs off every time. Answers whether the end is believed, as `_usage_limit`
        does and counted beside its ends: that decides how the claim is released."""
        now = datetime.now(UTC)
        if resets_at is None:
            reading = usage_module.load_pool(self._state_dir, pool)
            resets_at = None if reading is None else reading.fuller_resets()
        until = resets_at if resets_at is not None and now < resets_at <= now + MODEL_BACKOFF_MAX else now + POOL_BACKOFF
        usage_module.back_off(self._state_dir, pool, until, now)
        _line(event="pool-backoff", pool=pool, until=until.isoformat(timespec="seconds"), item=item_id)
        ends = self._usage_ends(now)
        key = f"{pool} {item_id}"
        if key in ends or sum(name.rpartition(" ")[0] == pool for name in ends) >= USAGE_LIMIT_DAILY_MAX:
            return False
        ends[key] = now.isoformat(timespec="seconds")
        _write_whole(self._state_dir / USAGE_LIMIT_ENDS, ends)
        return True

    async def _comment(self, record: dict[str, Any]) -> tuple[int | None, str]:
        """Post the comment an `agy` run left (homelab#4814), on the PR of the item the board
        gave it: its ID, or None with the outcome that says why there is none. What the role's
        hooks check before a Claude run's comment goes out is checked here. The ID is kept in the
        record first, so a run that is handled again posts no second one."""
        run_id = record["run_id"]
        posted = record.get("comment_posted")
        if type(posted) is int:
            return posted, ""

        def refused(outcome: str, why: str) -> tuple[None, str]:
            _line(event="error", error=json.dumps(f"run {run_id}: {outcome}: {self._scrub(why, run_id)[:200]}"))
            return None, outcome

        fields = (record.get("item") or {}).get("fields") or {}
        repo, number = fields.get("repo"), fields.get("number")
        if not isinstance(repo, str) or type(number) is not int:
            return refused("comment-refused", "its item names no pull request")
        if self._post_comment is None:
            return refused("comment-failed", "this runner has no call that posts one")
        try:
            left = await asyncio.to_thread(self._sudo, ["out", run_id, COMMENT_FILE], None)
        except RunnerError as exc:
            return refused("comment-refused", str(exc))
        text = left.decode("utf-8", "replace").strip()
        if not text:
            return refused("comment-refused", f"it left no {COMMENT_FILE}")
        if len(left) > COMMENT_MAX_BYTES or "\0" in text:
            return refused("comment-refused", f"{COMMENT_FILE} is over {COMMENT_MAX_BYTES} bytes, or no text")
        # Nothing it read is recorded, since agy has no hooks: it can read no log line either.
        why = egress.verdict(text, set(), set(), prose=True)
        if why is not None:
            return refused("comment-refused", why)
        try:
            posted = await asyncio.to_thread(self._post_comment, repo, number, text)
        except (GitHubError, OSError, subprocess.SubprocessError) as exc:
            # The command line of a call that timed out has the comment in it: the kind is enough.
            return refused("comment-failed", str(exc) if isinstance(exc, GitHubError) else type(exc).__name__)
        record["comment_posted"] = posted
        self._keep_record(record)
        return posted, ""

    async def _session_from(self, harness: Any, record: dict[str, Any], fields: dict[str, Any]) -> None:
        """Read the session a capped run's harness named, if it named one. Best effort: a
        collect that fails leaves the session the run started with."""
        try:
            files = await self._files(record)
        except Exception as exc:  # noqa: BLE001 - the cap is the outcome either way
            _line(event="error", error=json.dumps(f"run {record['run_id']}: its session not read at the cap: {type(exc).__name__}"))
            return
        session = harness.ending(files.get("harness.tail", b"")).session_id
        if session:
            record["session_id"] = fields["session"] = _word(session)

    async def _tools(self, record: dict[str, Any], harness: Any, end: claude_code.AgentEnd) -> dict[str, list[int]] | None:
        """The run's answered tool calls by tool, `[calls, failed]`: from its end, or for a
        harness whose end does not say (`tools_in`) from its whole stream, which the wrapper's
        `out` hands back (its last 16 MiB), or the pod's. None when neither tells: the run is
        then judged without them, as every run was before."""
        run_id = record["run_id"]
        tools_in = getattr(harness, "tools_in", None)
        if end.tools is not None or tools_in is None:
            return end.tools
        try:
            if on_silhouette(record):
                return tools_in(await asyncio.to_thread(self._silhouette().out, run_id, "harness.out"))
            return tools_in(await asyncio.to_thread(self._sudo, ["out", run_id, "harness.out"], None))
        except Exception as exc:  # noqa: BLE001 - a run whose calls can't be counted is still collected
            _line(event="error", error=json.dumps(f"run {run_id}: its tool calls not counted: {type(exc).__name__}: {str(exc)[:200]}"))
            return None

    async def _handle(self, record: dict[str, Any], state: UnitState, board: DispatcherBoard) -> dict[str, Any]:
        run_id, item_id = record["run_id"], record["item_id"]
        harness = self._record_harness(record)
        fields: dict[str, Any] = {"session": record.get("session_id") or "-", "unit": state.result or state.active}
        # The variant the run started as (homelab#3107), however it ended.
        for field, key in (("model", "model"), ("effort", "effort"), ("harness_name", "harness"), ("role_sha", "role_sha")):
            fields[field] = record.get(key) or "-"
        fields["pool"] = pool = _pool(record)
        # The unit's state first: systemd's, which nothing the run left can change.
        if state.gone:
            fields["outcome"] = "stopped"
            fields["released"] = await self._release(board, item_id, STOPPED)
            return fields
        if state.result in (START_FAILED, POD_FAILED):
            # On silhouette only: nothing is there to collect. A setup that failed after its start
            # returned, or a start that was never finished, is a failed start; anything else is a
            # run with no result, which counts.
            failed_start = state.result == START_FAILED
            _line(event="error", error=json.dumps(f"run {run_id}: {state.result}: {state.detail or 'no reason given'}"[:300]))
            fields["outcome"] = START_FAILED if failed_start else "no-result"
            fields["released"] = await self._release(board, item_id, START_FAILED if failed_start else REFUSED)
            if failed_start and "starting" not in record:
                # A start that was never finished says nothing about the item, as a lost start's
                # claim: its pod may never have got its kit.
                self._count_setup(record, failed=True)
            return fields
        if state.result == TIMEOUT:
            # The stage's cap: an expiry the board counts, as it counts a crash.
            fields["outcome"], fields["released"] = "cap", "no"
            if getattr(harness, "SESSION_FROM_END", False):
                # The session the launcher named before the kill, for the ticket's next run.
                await self._session_from(harness, record, fields)
            return fields
        try:
            files = await self._files(record)
        except CollectRefused as exc:
            # As a result that does not check: released, and the run is still removed.
            _line(event="error", error=json.dumps(f"run {run_id}: {str(exc)[:300]}"))
            fields["outcome"] = "collect-refused"
            fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        end = harness.ending(files.get("harness.tail", b""))
        if getattr(harness, "SESSION_FROM_END", False) and end.session_id:
            record["session_id"] = fields["session"] = _word(end.session_id)
        fields["harness"] = _word(end.outcome + (f":{end.detail}" if end.detail else ""))
        if end.cost_usd is not None:
            fields["cost_usd"] = f"{end.cost_usd:.2f}"
        # The token split (#3692): `-` when the harness did not say.
        for name in claude_code.TOKENS:
            count = getattr(end, name)
            fields[name] = "-" if count is None else str(count)
        if self._cfg.stages[record["stage"]].grafana and pool == CLAUDE_POOL:
            # calls/gated/refused through the Grafana gate, or `-` when the run made none.
            fields["grafana"] = self._grafana_line(run_id)
        tools = await self._tools(record, harness, end)
        # `-` when they could not be counted (homelab#3483).
        fields["tool_calls"] = "-" if tools is None else str(sum(calls for calls, _ in tools.values()))
        fields["tool_errors"] = "-" if tools is None else str(sum(failed for _, failed in tools.values()))
        if pool == CLAUDE_POOL:
            believed = end.outcome == "usage-limit" and self._usage_limit(
                item_id, record.get("model") or "", self._cfg.stages[record["stage"]].fallback_model, end.resets_at
            )
        else:
            believed = end.outcome == "usage-limit" and self._pool_limit(pool, item_id, end.resets_at)
        dead = dead_tools(tools)
        if dead and ("result.json" in files or end.outcome != "usage-limit"):
            # A run that worked blind: its result is not to be trusted, however it reads, so the
            # item is run again. Counted by the board as a refused result, which
            # FactoryRunsFailing and the item's decision item see. A run the usage limit ended
            # with no result is that, below.
            _line(event="error", error=json.dumps(f"run {run_id}: result not submitted: every call failed of {', '.join(dead)}"[:300]))
            fields["outcome"] = "hollow"
            fields["dead_tools"] = ",".join(dead)
            fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        if "result.json" not in files:
            if believed:
                fields["outcome"] = "usage-limit"
                fields["released"] = await self._release(board, item_id, USAGE_LIMIT)
            elif end.outcome == "usage-limit":
                # Not believed: released at once as a failed run, which counts toward the
                # board's decision item, so the seat is free in this tick.
                fields["outcome"] = "usage-limit-repeat"
                fields["released"] = await self._release(board, item_id, USAGE_LIMIT_REPEAT_REASON)
            else:
                # Finished with nothing to submit (2026-11-27: three refused commands, and the
                # run gave up). Left to expire it held its seat for the cap and ten minutes;
                # released it counts the same toward the board's decision item.
                fields["outcome"] = "no-result"
                fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        data = _json(files["result.json"])
        # The schema the run's kit was given, from its record, never the board's answer now
        # (homelab#4166): a record without one is a bad record, and raises.
        schema = result_check.parse_schema(record.get("result_schema"), f"the result schema of {run_id}", record["stage"])
        problems = ["result.json: not JSON"] if data is None else result_check.check(data, schema)
        if problems:
            _line(event="error", error=json.dumps(f"run {run_id}: result refused here: {'; '.join(problems)[:300]}"))
            fields["outcome"] = "invalid"
            fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        # A release the role forbids (#3657), as the run's own check told it at the start. A
        # record from before has no refusals.
        refusals = result_check.refused_release(data, record.get("release_refused") or [])
        if refusals:
            _line(event="error", error=json.dumps(f"run {run_id}: result refused here: {'; '.join(refusals)[:300]}"))
            fields["outcome"] = "release-refused"
            fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        # A dry run's close is all it may write (homelab#4674), whatever the board's schema for
        # the stage allows. The record says what the run was told at its start.
        writes = result_check.refused_in_dry_run(data, record.get("dry_run") is True)
        if writes:
            _line(event="error", error=json.dumps(f"run {run_id}: result refused here: {'; '.join(writes)[:300]}"))
            fields["outcome"] = "dry-run-refused"
            fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        record_files ={name.removeprefix(f"{egress.RECORD_DIR}/"): data for name, data in files.items() if name in EGRESS_COLLECTED}
        fields["egress"] = "full" if egress.FULL in record_files else "ok"
        why = egress.check_result(files["result.json"], record_files)
        if why is not None:
            # Never the text itself: the line says what kind of thing it held.
            _line(event="error", error=json.dumps(f"run {run_id}: result refused here: {why}"))
            fields["outcome"] = "egress"
            fields["released"] = await self._release(board, item_id, REFUSED)
            return fields
        if isinstance(data, dict) and isinstance(data.get("handoff"), str):
            # The run's note for the ticket's next run (homelab#3693), checked with the rest
            # of the result: `_ticket_after` hands it to the ticket. It never goes to the board.
            record["handoff"] = data["handoff"]
        close = data.get("close") if isinstance(data, dict) else None
        alerts = close.get("alerts") if isinstance(close, dict) else None
        if record["stage"] == "deploy-check" and isinstance(close, dict) and close.get("outcome") != "stuck":
            fields["alerts"] = alerts.get("state", "-") if isinstance(alerts, dict) else "-"
        if self._token(run_id) is None:
            # Not the result's fault: released as an interruption, which does not count.
            _line(event="error", error=json.dumps(f"run {run_id}: the run's board token is gone (a reboot empties /run/user)"))
            fields["outcome"] = "token-gone"
            fields["released"] = await self._release(board, item_id, STOPPED)
            return fields
        if pool != CLAUDE_POOL and isinstance(close, dict):
            # The run could not post its comment itself: its close says where the runner did.
            posted, why_not = await self._comment(record)
            if posted is None:
                fields["outcome"] = why_not
                fields["released"] = await self._release(board, item_id, REFUSED)
                return fields
            data = {**data, "close": {**close, "comment": posted}}
        created: list[str] = []
        try:
            fields["outcome"] = await self._submit(run_id, data, created, schema, record.get("page_key"))
            fields["released"] = "no"
            wanted = _wanted(data)
            if wanted:
                fields["wanted"] = wanted
            friction = _friction(data)
            if friction:
                fields["friction"] = friction
            # What a ticket remembers of the close: the pull request it named.
            record["closed_with"] = data.get("close")
        except Exception as exc:  # noqa: BLE001 - the board's refusal is the record
            said = _refusal(self._scrub(f"{type(exc).__name__}: {exc}", run_id), (schema.get("close") or {}).get("title"))
            _line(event="error", error=json.dumps(f"run {run_id}: the board refused the result: {said}"))
            fields["outcome"] = "refused"
            fields["released"] = await self._release(board, item_id, REFUSED)
        if created:
            # Named, so an item created before a refused close is not lost.
            fields["created"] = ",".join(created)
        return fields

    async def _pause_for_cause(self, board: RunBoard, run_id: str, cause: dict[str, Any]) -> None:
        """Pause the factory for the incident whose run blames the merge `cause` names
        (homelab#4678), and log the board's answer in one line. Each answer lets the submit go
        on, `already-paused` too: that pause is the operator's or the reconciler's and stays
        theirs. So does a failed or refused call, one `event=error` line and a timeline note:
        the fix is still written, as urgent work with no incident's pause."""
        merge = f"{cause['repo']}#{cause['number']}"
        try:
            status = (await board.pause_for_incident(cause["repo"], cause["number"], cause["why"]))["status"]
            if status not in incidents.PAUSE_ANSWERS:
                raise RuntimeError(f"answered {status!r}")
        except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
            said = self._scrub(f"{type(exc).__name__}: {exc}", run_id)[:200]
            _line(event="error", error=json.dumps(f"run {run_id}: pause_for_incident: {said}"))
            await board.add_timeline_entry(f"The board did not confirm a pause of the factory for {merge}, the merge this run blames.", "note")
            return
        _line(event="incident-pause", does=status, run=run_id, merge=merge)

    async def _submit(
        self, run_id: str, data: dict[str, Any], created: list[str], schema: dict[str, Any], page: str | None = None
    ) -> str:
        """Write the result's work item, create its items, then close or release, with the
        run's token. A close that names a created item (a stuck deploy-check's decision, an
        assess close's `items`) gets its ID, and a close with a `work` item gets that one's,
        an issue's (`work`) or a pull request's (`continuation`, homelab#3662).
        The work item takes the close's done-when rows (`work_rows`). On an alert-born or a
        bug-seen item (`page`, its `page_key`), an item with no ticket gets a key from it
        (`keyed_on_page`). An incident run's timeline entries and folds go first
        (homelab#4070): they are the page's record, kept whatever the board says to the rest.
        Then, when it names a `cause`, the incident's pause (`_pause_for_cause`)."""
        token = self._token(run_id)
        if token is None:
            raise RunnerError("the run's board token is gone (a reboot empties /run/user)")
        close = dict(data["close"]) if "close" in data else None
        lists = result_check.list_fields(schema)
        # A close with no `work` field (an incident's) takes no ID, and a work item another run
        # left open on the issue is no contradiction of it.
        names_work = "work" in ((schema.get("close") or {}).get("properties") or {})
        async with self._open_board(token) as board:
            for entry in data.get("timeline", []):
                await board.add_timeline_entry(entry["text"], entry["kind"])
            for page_key in data.get("folds", []):
                try:
                    await board.fold_page(page_key)
                except Exception as exc:  # noqa: BLE001 - the page may have closed since the run read it
                    # Not the end of the run: the page keeps its own item, or needs none.
                    _line(event="error", error=json.dumps(f"run {run_id}: {page_key} not folded: {self._scrub(str(exc), run_id)[:200]}"))
                    await board.add_timeline_entry(f"The board did not fold {page_key} into this incident.", "note")
            if "cause" in data:
                await self._pause_for_cause(board, run_id, data["cause"])
            if "continuation" in data and close is not None:
                # As below, and about a pull request: it has no done-when rows of its own.
                answer = await board.write_continuation_item(data["continuation"])
                made = str((answer.get("item") or {}).get("id"))
                if answer.get("note"):
                    raise RunnerError(f"work item {made} is open for the pull request already, and is not this run's")
                created.append(made)
                close["work"] = made
            if "work" in data and close is not None:
                # First: when the board refuses it (a fourth fix forward), or another run's
                # work item is open already, nothing was written for the operator yet.
                answer = await board.write_work_item({**data["work"], "done_when": work_rows(close)})
                made = str((answer.get("item") or {}).get("id"))
                if answer.get("note") and names_work:
                    raise RunnerError(f"work item {made} is open for the issue already, and is not this run's")
                if answer.get("note"):
                    await board.add_timeline_entry(f"Work item {made} was open for the issue already: no new one was written.", "note")
                else:
                    created.append(made)
                if names_work:
                    close["work"] = made
            ids: list[str] = []  # of `create` alone: `created` has the work item too
            for entry in keyed_on_page(data.get("create", []), page):
                after = [ids[n] for n in entry.get("after", [])]
                answer = await board.create_item(entry["item"], entry.get("key"), after, entry.get("closes_on"))
                made = str((answer.get("item") or {}).get("id"))
                ids.append(made)
                created.append(made)
                if close is not None and "as" in entry:
                    if entry["as"] in lists:
                        close[entry["as"]] = [*close.get(entry["as"], []), made]
                    else:
                        close[entry["as"]] = made
            if close is not None:
                await board.close_my_item(close)
                return "closed"
            release = data["release"]
            await board.release_my_item(release["reason"], release.get("not_before"))
            return f"released:{release['reason']}"
