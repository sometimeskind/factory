"""The operator's items that close on a fact on GitHub (homelab#3605, homelab#4104, homelab#4506).

An item a person holds may name, in `closes_on`, the one fact that shows its step is done; the
board writes it on a session's `pr-approve` item itself. The board refuses to close such an item
on anything else (`close_for_fact`, factory-board's migrations 0022, 0024 and 0043), and this is
the only place that asks it to. pull_requests.py closes the items the reconciler holds and leaves
these alone.

| Fact | Holds when | Cause |
|---|---|---|
| `pr-approved` | the operator approved the PR at the item's head, or the PR merged | `approved`, `merged` |
| `pr-merged` | the PR is merged | `merged` |
| `pr-ready` | a PR from the branch is open and out of draft, or merged | `ready` |
| `comment-done` | a comment on the item's ticket says the item is done | `commented` |

`applied` is homelab#3565's, and a type this module does not know closes nothing.

`pr-merged` and `pr-ready` are a writer's word, so two guards stand before the close: the PR
references the item's ticket, when it has one, and the fact came about after the item was
written. A closed item can't be reopened: a fact that holds and fails a guard leaves the item
open and is a mismatch, which the tick logs. `pr-approved` has neither: the board writes it
from the PR the item itself is about.

`comment-done` names no repo and no number: the item's own ticket is where the comment stands
(`decide_comments`). The comment says it with a line of its own, `Board item <id>: done`, outside
code blocks and quotes (`says_done`), is by an account in `trusted_authors`, and was written after
the item. Any other comment is just a comment, so there is no mismatch to log. The close sends
the comment's link, which the board needs for this cause and refuses for every other. Known
limit (homelab#4443): the factory's sessions and runs share their GitHub logins, so the author
says that one of ours wrote it, not which. Each ticket costs a read of its comments a pass while such an
item is open on it.

Never asked for, since the board refuses it and a refused close fails the pass: an item that
waits on another (it closes on the pass after the other did) and a `decision`, which only the
operator's answer closes.

Each pass that reads the board leaves a report in the state directory (`write_report`,
homelab#4586), for a reader that has no board token: `closes-on.json`, replaced whole, with

- `at`: the time of the pass;
- `closes`: the items closed on their fact in the last 7 days, each with its `item` (the ID), its
  `subject` and its `fact` as the board lists them, the `cause` and the time (`at`). One the board
  refused is not there;
- `mismatches`: the ones standing in this pass, with `item`, `subject`, `fact` and the `guard`.
"""

import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Config
from .github import Comment, PullRequest
from .reconciler import Action, _aware

PR_APPROVED, PR_MERGED, PR_READY = "pr-approved", "pr-merged", "pr-ready"
COMMENT_DONE = "comment-done"
# A branch that names its issue, as homelab#3605 settled it.
ISSUE_BRANCH = re.compile(r"(?:feat|fix|chore)/(\d+)-")
# No mismatch: GitHub or the board gave no time, and a later read may.
TIME_UNKNOWN = "time-unknown"
# The report in the state directory, and how long a close stays in it (homelab#4586).
REPORT_FILE = "closes-on.json"
REPORT_KEEP = timedelta(days=7)
# A PR as a fact names it, or an item's ticket: (repo, number).
Ref = tuple[str, int]
# The start of a Markdown line that may open a block inside list items.
_NEST = r" *(?:(?:[-*+]|[0-9]+[.)]) +)*"
# What opens a fenced code block (one in backticks has none after them), and a quote.
_FENCE = re.compile(_NEST + r"(`{3,}(?!.*`)|~{3,})")
_QUOTE = re.compile(_NEST + ">")


def _closable(operator_items: Sequence[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The open items a person holds that the board would close on a fact, with their fact."""
    found = []
    for item in operator_items:
        fact = item.get("closes_on")
        if item.get("kind") == "decision" or item.get("waiting_on"):
            continue
        if not item.get("open", True) or not str(item.get("held_by")).startswith("human:"):
            continue
        if isinstance(fact, dict):
            found.append((item, fact))
    return found


def _watched(operator_items: Sequence[dict[str, Any]], cfg: Config) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Those whose fact is about a PR or a branch of a repo the reconciler reads."""
    repos = {repo.name for repo in cfg.repos}
    return [(item, fact) for item, fact in _closable(operator_items) if fact.get("repo") in repos]


def _commented(operator_items: Sequence[dict[str, Any]]) -> list[tuple[dict[str, Any], Ref]]:
    """Those that close on a comment (`comment-done`), with their ticket."""
    found = []
    for item, fact in _closable(operator_items):
        ticket = (item.get("fields") or {}).get("ticket") or {}
        if fact.get("type") == COMMENT_DONE and ticket.get("repo") and type(ticket.get("number")) is int:
            found.append((item, (ticket["repo"], ticket["number"])))
    return found


def to_read(prs: Sequence[PullRequest], operator_items: Sequence[dict[str, Any]], cfg: Config) -> list[Ref]:
    """The PRs a fact names by number that the pass's read lacks, each once: every open PR is
    in it, so these merged or closed before its window. `read` asks GitHub for them. A
    `pr-ready` fact names a branch: only the pass's read settles it."""
    have = {(pr.repo, pr.number) for pr in prs}
    named = {
        (fact["repo"], fact["number"]) for _, fact in _watched(operator_items, cfg)
        if fact.get("type") in (PR_APPROVED, PR_MERGED) and type(fact.get("number")) is int
    }
    return sorted(named - have)


def read(github: Any, refs: Sequence[Ref], issue_repo: str) -> list[PullRequest]:
    """Each PR as GitHub has it now, one request a PR. One it did not answer for closes nothing
    and fails nothing: the next pass asks again."""
    found: dict[Ref, PullRequest | None] = {}
    for repo, number in refs:
        try:
            found[(repo, number)] = github.pull_request(repo, number, issue_repo)
        except Exception:  # noqa: BLE001 - an unread fact waits for the next pass
            found[(repo, number)] = None
    return [pr for pr in found.values() if pr is not None]


def _guard(pr: PullRequest, item: dict[str, Any], since: datetime | None, cfg: Config) -> str | None:
    """Why the fact on this PR, true `since`, does not close the item, or None when it does."""
    ticket = (item.get("fields") or {}).get("ticket")
    if ticket:
        branch = ISSUE_BRANCH.match(pr.head_ref)
        named = set(pr.issues) | ({int(branch.group(1))} if branch else set())
        if ticket.get("repo") != cfg.issue_repo or ticket.get("number") not in named:
            return "other-issue"
    written = _aware(item.get("created_at"))
    if since is None or written is None:
        return TIME_UNKNOWN
    return None if since > written else "before-the-item"


def decide(
    prs: Sequence[PullRequest], operator_items: Sequence[dict[str, Any]], cfg: Config
) -> tuple[list[Action], list[Action]]:
    """The closes (`done`), and the mismatches: facts that hold and fail a guard, as actions
    the tick only logs. `prs`: the pass's read and `read`'s."""
    by_ref = {(pr.repo, pr.number): pr for pr in prs}
    closes, mismatches = [], []
    for item, fact in _watched(operator_items, cfg):
        kind, pr = fact.get("type"), by_ref.get((fact["repo"], fact.get("number")))

        def act(pr: PullRequest, *why: str, kind: str = "done", item: dict[str, Any] = item) -> Action:
            return Action(kind, pr.repo, pr.number, why, item_id=item["id"], subject="pr", head=pr.head_sha)

        if kind == PR_APPROVED and pr is not None and item.get("kind") == "pr-approve":
            if pr.state == "merged":
                closes.append(act(pr, "merged"))
            elif pr.state == "open" and cfg.operator in pr.approved_by and (item.get("fields") or {}).get("head_sha") == pr.head_sha:
                closes.append(act(pr, "approved"))
            continue
        if kind == PR_MERGED:
            cause, holding = "merged", [(pr, pr.merged_at)] if pr is not None and pr.state == "merged" else []
        elif kind == PR_READY:
            # A fork's branch of the same name is someone else's.
            cause = "ready"
            holding = [
                (one, one.created_at) for one in prs
                if one.repo == fact["repo"] and one.head_ref == fact.get("branch") and not one.from_fork
                and (one.state == "merged" or (one.state == "open" and not one.is_draft))
            ]
        else:
            continue
        guarded = [(one, _guard(one, item, since, cfg)) for one, since in holding]
        passed = next((one for one, why in guarded if why is None), None)
        if passed is not None:
            closes.append(act(passed, cause))
        else:
            mismatches += [act(one, item["id"], cause, str(why), kind="mismatch") for one, why in guarded if why not in (None, TIME_UNKNOWN)]
    return closes, mismatches


def tickets_to_read(operator_items: Sequence[dict[str, Any]]) -> list[Ref]:
    """The tickets whose comments may close an item, each once: `read_comments` asks for them."""
    return sorted({ticket for _, ticket in _commented(operator_items)})


def read_comments(github: Any, tickets: Sequence[Ref]) -> dict[Ref, list[Comment]]:
    """Each ticket's comments as GitHub has them now. A ticket it did not answer for has none
    here, which closes nothing and fails nothing: the next pass asks again."""
    found: dict[Ref, list[Comment]] = {}
    for repo, number in tickets:
        try:
            found[(repo, number)] = github.issue_comments(repo, number)
        except Exception:  # noqa: BLE001 - an unread fact waits for the next pass
            found[(repo, number)] = []
    return found


def says_done(body: str, item_id: str) -> bool:
    """Whether the comment has the line `Board item <id>: done`: from the line's first column,
    with nothing else on it, and outside code blocks and quotes. It reads as much of Markdown as
    that takes, and where a line may be either it is taken as code or a quote: an item left open
    can still be closed, a closed one can't be reopened. An indented code block needs no rule,
    since its lines don't start at the first column."""
    wanted = f"Board item {item_id}: done"
    fence: re.Match[str] | None = None
    quoted = False
    for raw in re.split(r"\r\n|\r|\n", body):
        line = raw.expandtabs(4).rstrip()
        if fence is not None:
            mark, column = fence.group(1), fence.start(1)
            bare = line.lstrip(" ")
            indent = len(line) - len(bare)
            if not line or indent >= column:
                if len(bare) >= len(mark) and not bare.strip(mark[0]) and indent <= column + 3:
                    fence = None
                continue
            # A line left of the fence ends the code block when a list item holds the two, and
            # is code when none does. Only a list marker, or an indent too deep for a fence of
            # its own, says that one does; without either, the rest can't be told apart.
            in_list = column > 3 or bool(fence.string[:column].strip())
            if indent or not in_list:
                return False
            fence = None
        opened = _FENCE.match(line)
        if opened is not None:
            fence, quoted = opened, False
        elif not line:
            quoted = False
        elif _QUOTE.match(line):
            quoted = True
        elif line == wanted and not quoted:
            # `quoted` holds until a blank line: GitHub shows a line right under a quote in it.
            return True
    return False


def decide_comments(comments: Mapping[Ref, Sequence[Comment]], operator_items: Sequence[dict[str, Any]], cfg: Config) -> list[Action]:
    """The closes (`done`) of the `comment-done` items, each with the link of the first comment
    that says so. `comments`: `read_comments`'s."""
    closes = []
    for item, ticket in _commented(operator_items):
        written = _aware(item.get("created_at"))
        for comment in comments.get(ticket, ()):
            at = _aware(comment.created_at)
            if comment.author not in cfg.trusted_authors or written is None or at is None or at <= written:
                continue
            if comment.url and says_done(comment.body, item["id"]):
                closes.append(Action("done", *ticket, ("commented",), item_id=item["id"], comment=comment.url))
                break
    return closes


def _reported(path: Path, now: datetime) -> list[dict[str, Any]]:
    """The closes the last report has that are still inside `REPORT_KEEP`. None from a report
    that is missing or can't be read: the next one starts again."""
    try:
        report = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    closes = report.get("closes") if isinstance(report, dict) else None
    return [
        close for close in (closes if isinstance(closes, list) else [])
        if isinstance(close, dict) and (at := _aware(close.get("at"))) is not None and now - at < REPORT_KEEP
    ]


def write_report(
    path: Path, operator_items: Sequence[dict[str, Any]], closed: Sequence[Action], mismatches: Sequence[Action], now: datetime
) -> None:
    """Replace the report with this pass's (the module's docstring has its shape). `closed`: the
    closes of `decide` and `decide_comments` that the board took; `mismatches`: `decide`'s.
    Raises OSError when it can't be written."""
    items = {item["id"]: item for item in operator_items}

    def about(action: Action) -> dict[str, Any]:
        item = items[str(action.item_id)]
        return {"item": item["id"], "subject": item.get("subject"), "fact": item["closes_on"]}

    closes = _reported(path, now) + [about(action) | {"cause": action.why[0], "at": now.isoformat()} for action in closed]
    standing: list[dict[str, Any]] = []
    for action in mismatches:
        entry = about(action) | {"guard": action.why[2]}
        # Two PRs from one branch may fail the same guard: one mismatch of the item's.
        if entry not in standing:
            standing.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps({"at": now.isoformat(), "closes": closes, "mismatches": standing}, indent=1) + "\n")
    os.replace(partial, path)
