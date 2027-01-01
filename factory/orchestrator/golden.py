"""The golden set of the assess stage (homelab#3107): its cases, read and checked.

A case is a directory `factory/golden/assess/<name>/` with a `case.toml` and, when the issue
is about code, the files a run finds in its clones under `repos/<repository>/`. The format is
in `factory/golden/assess/README.md`. This module turns one into what a replay needs: the
item and the board's items as the kit holds them, the issues and pull requests `gh` answers
from, and the label the run's result is scored against. It starts no run and scores none.

A time in a case is written relative to the replay (`{{-2d}}`), so that a soak that ends in
five days still does whenever the case is replayed.

Everything a case gets wrong is a `CaseError` that says so: a label no result could match
would score every variant as wrong, and nobody would see why.
"""

import copy
import re
import tomllib
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1] / "golden" / "assess"
CASE_FILE = "case.toml"
ISSUE_REPO = "sometimeskind/homelab"
# Issues and pull requests of a case are made up. Real numbers are far below this.
FIRST_NUMBER = 9000
OUTCOMES = ("work", "operator", "wait", "close", "plan", "none")
PLAN_WHYS = ("repositories", "size", "more-chunks")
FACTS = ("issue-closed", "pr-merged", "pr-live", "item-closed", "chunk-closed")
ITEM_KINDS = ("decision", "manual", "session")
# The writes of roles/assess/issue.py a label names. `severity` is not among them: the role
# sets it on every open issue that is not parked, so it follows from the case.
WRITES = ("revise", "close", "close-not-planned", "comment", "file", "file-parent")

_TIME = re.compile(r"\{\{([+-])([0-9]{1,3})([dhm])(\|date)?\}\}")
_UNITS = {"d": "days", "h": "hours", "m": "minutes"}
_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_ITEM_ID = re.compile(r"[a-z0-9]{8}")

_TOP = {"held_out", "why", "item", "expect", "issues", "prs", "board"}
_ITEM = {"reasons", "issue", "pr", "bug_seen", "note", "waits_on", "woken_by"}
_ISSUE = {
    "repo", "number", "title", "body", "state", "state_reason", "labels", "author",
    "created_at", "closed_at", "parent", "comments",
}  # fmt: skip
_PR = {
    "repo", "number", "title", "body", "state", "draft", "labels", "author", "branch",
    "created_at", "merged_at", "files", "diff", "comments",
}  # fmt: skip
_COMMENT = {"author", "body", "created_at"}
_BOARD = {
    "id", "kind", "assignee", "created_by", "open", "created_at", "closed_at", "resolution",
    "result", "fields", "replies",
}  # fmt: skip
_BUG_SEEN = ("item", "stage", "subject", "kind", "where", "cost", "why")
_EXPECT = {"outcome", "items", "options", "plan", "files", "wait_on", "wait_between", "writes"}


class CaseError(Exception):
    """What is wrong with a case, said in a line."""


@dataclass(frozen=True)
class Expected:
    """A case's label: what a right result holds. The replay scores it, not this module."""

    outcome: str
    # The kinds of the items the run writes for the operator, sorted.
    items: tuple[str, ...]
    # The decision's options, when the role fixes their wording; else None.
    options: tuple[str, ...] | None
    # The `why` of the close's `plan` field; None when the close has no such field.
    plan: str | None
    # Files the `work` object must name, among others.
    files: tuple[str, ...]
    wait_on: tuple[str, ...]
    wait_between: tuple[datetime, datetime] | None
    # The issue script's writes, sorted, one entry a call.
    writes: tuple[str, ...]


@dataclass(frozen=True)
class Case:
    name: str
    held_out: bool
    why: str
    # `kit/item.json` and `kit/issue-items.json`.
    item: dict[str, Any]
    issue_items: dict[str, Any]
    issues: tuple[dict[str, Any], ...]
    prs: tuple[dict[str, Any], ...]
    # A directory per clone, or None for a case without files.
    repos: Path | None
    expected: Expected


def at(text: str, now: datetime) -> str:
    """The text with each relative time written out: `{{-2d}}` as an ISO time in UTC,
    `{{-2d|date}}` as its date."""

    def written(found: re.Match[str]) -> str:
        delta = timedelta(**{_UNITS[found[3]]: int(found[2])})
        moment = (now + delta if found[1] == "+" else now - delta).astimezone(UTC)
        return moment.strftime("%Y-%m-%d" if found[4] else "%Y-%m-%dT%H:%M:%SZ")

    done = _TIME.sub(written, text)
    if "{{" in done:
        raise CaseError("holds a {{…}} that is no relative time")
    return done


def _need(condition: Any, message: str) -> None:
    if not condition:
        raise CaseError(message)


def _keys(table: Any, allowed: set[str], needed: tuple[str, ...], what: str) -> None:
    _need(isinstance(table, dict), f"{what} is not a table")
    if unknown := sorted(set(table) - allowed):
        raise CaseError(f"{what} has unknown keys: {', '.join(unknown)}")
    if missing := [key for key in needed if key not in table]:
        raise CaseError(f"{what} lacks {', '.join(missing)}")


def _moment(value: Any, what: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise CaseError(f"{what} is not a time") from exc
    _need(moment.tzinfo, f"{what} has no UTC offset")
    return moment


def _number(value: Any, what: str) -> int:
    _need(type(value) is int and value >= FIRST_NUMBER, f"{what} is not a made-up number ({FIRST_NUMBER} or more)")
    return value


def _comments(table: dict[str, Any], what: str) -> None:
    table.setdefault("comments", [])
    for comment in table["comments"]:
        _keys(comment, _COMMENT, ("author", "body", "created_at"), f"a comment of {what}")
        _moment(comment["created_at"], f"created_at of a comment of {what}")


def _issue(table: dict[str, Any]) -> dict[str, Any]:
    _keys(table, _ISSUE, ("number", "title", "body", "created_at"), "an issue")
    what = f"issue #{_number(table['number'], 'an issue')}"
    table = {"repo": ISSUE_REPO, "state": "open", "labels": [], "author": "app/sometimeskind-pilot"} | table
    _need(table["state"] in ("open", "closed"), f"{what} is neither open nor closed")
    _moment(table["created_at"], f"created_at of {what}")
    if table["state"] == "closed":
        _moment(table.get("closed_at"), f"closed_at of {what}")
        _need(table.get("state_reason") in ("completed", "not_planned"), f"{what} is closed with no state_reason")
    else:
        _need(not {"closed_at", "state_reason"} & set(table), f"{what} is open and says how it closed")
    _comments(table, what)
    return table


def _pr(table: dict[str, Any]) -> dict[str, Any]:
    _keys(table, _PR, ("number", "title", "body", "state", "branch", "created_at", "files"), "a pull request")
    what = f"pull request #{_number(table['number'], 'a pull request')}"
    table = {"repo": ISSUE_REPO, "draft": False, "labels": [], "author": "app/sometimeskind-pilot"} | table
    _need(table["state"] in ("open", "merged", "closed"), f"{what} has no known state")
    _moment(table["created_at"], f"created_at of {what}")
    if table["state"] == "merged":
        _moment(table.get("merged_at"), f"merged_at of {what}")
    else:
        _need("merged_at" not in table, f"{what} is not merged and has a merged_at")
    _comments(table, what)
    return table


def _entry(table: dict[str, Any], subject: str) -> dict[str, Any]:
    """One of the board's items on the issue, as `my_issue_items` shows it."""
    _keys(table, _BOARD, ("id", "kind", "open", "created_at", "fields"), "a board item")
    what = f"board item {table['id']}"
    _need(_ITEM_ID.fullmatch(str(table["id"])), f"{what} has no board ID")
    operator, fields = table["kind"] in ITEM_KINDS, table["fields"]
    if "number" in fields:  # a review or a deploy check: about a pull request
        subject = f"pr {fields.get('repo')}#{fields['number']}"
    defaults = {
        "assignee": "operator" if operator else table["kind"],
        "created_by": "process:reconciler",
        "subject": subject,
        "closed_at": None,
        "resolution": None,
        "result": None,
        "replies": [],
    }
    table = defaults | table
    table["fields"] = {"kind": table["kind"]} | table["fields"]
    _moment(table["created_at"], f"created_at of {what}")
    if table["open"]:
        _need(not (table["closed_at"] or table["resolution"] or table["result"]), f"{what} is open and says how it closed")
    else:
        _moment(table["closed_at"], f"closed_at of {what}")
        _need(table["resolution"], f"{what} is closed with no resolution")
    return table


def _item(table: dict[str, Any], issues: list[dict[str, Any]], prs: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """`kit/item.json`, from the case's `[item]`."""
    _keys(table, _ITEM, ("reasons",), "[item]")
    about = [key for key in ("issue", "pr", "bug_seen") if key in table]
    _need(len(about) == 1, "[item] is about one of issue, pr and bug_seen")
    _need(table["reasons"] and isinstance(table["reasons"], list), "[item] has no reasons")
    fields: dict[str, Any] = {"kind": "assess"}
    if about == ["bug_seen"]:
        _keys(table["bug_seen"], set(_BUG_SEEN), _BUG_SEEN, "bug_seen")
        fields["bug_seen"], subject = table["bug_seen"], f"bug seen by {table['bug_seen']['item']}"
    else:
        known = issues if about == ["issue"] else prs
        found = [entry for entry in known if entry["number"] == table[about[0]]]
        _need(len(found) == 1, f"[item] names {about[0]} {table[about[0]]}, which the case holds {len(found)} times")
        fields[about[0]] = {"repo": found[0]["repo"], "number": found[0]["number"]}
        subject = f"{about[0]} {found[0]['repo']}#{found[0]['number']}"
    fields |= {key: table[key] for key in ("note", "waits_on", "woken_by") if key in table}
    return {
        "id": "golden00",
        "assignee": "assess",
        "kind": "assess",
        "subject": subject,
        "urgent": False,
        "open": True,
        "created_by": "process:reconciler",
        "created_at": at("{{-10m}}", now),
        "reasons": table["reasons"],
        "fields": fields,
    }


def _expected(table: dict[str, Any], repos: Path | None) -> Expected:
    _keys(table, _EXPECT, ("outcome",), "[expect]")
    outcome, items = table["outcome"], tuple(sorted(table.get("items", [])))
    options, plan = table.get("options"), table.get("plan")
    files, wait_on = tuple(table.get("files", [])), tuple(sorted(table.get("wait_on", [])))
    between, writes = table.get("wait_between"), tuple(sorted(table.get("writes", [])))
    _need(outcome in OUTCOMES, f"no outcome {outcome!r}")
    for given, known, what in ((items, ITEM_KINDS, "item"), (wait_on, FACTS, "fact"), (writes, WRITES, "write")):
        if wrong := sorted(set(given) - set(known)):
            raise CaseError(f"[expect] names no known {what}: {', '.join(wrong)}")
    # What the role ties to each outcome, so a label can't ask for a result the board refuses.
    _need("decision" not in items or outcome == "operator", "a decision goes with the outcome operator")
    _need(outcome != "operator" or bool({"decision", "manual"} & set(items)), "the outcome operator has a decision or a step by hand")
    _need(plan is None or (outcome == "plan" and plan in PLAN_WHYS), "plan is a why of the outcome plan")
    _need(("session" in items) != (plan is not None) if outcome == "plan" else True, "plan has either a session item or its field")
    _need(not items or outcome in ("operator", "plan"), f"{outcome} creates no item")
    _need(options is None or "decision" in items, "options are a decision's")
    _need(bool(files) == (outcome == "work"), "files go with the outcome work, which needs them")
    _need(("comment" in writes) == ("decision" in items), "a decision comes with its reasoning comment")
    _need(bool({"close", "close-not-planned"} & set(writes)) == (outcome == "close"), "close goes with its write")
    _need((between is not None) == (outcome == "wait"), "wait_between goes with the outcome wait, which needs it")
    _need(not wait_on or outcome == "wait", "wait_on goes with the outcome wait")
    if between is not None:
        _need(isinstance(between, list) and len(between) == 2, "wait_between is two times")
        between = (_moment(between[0], "wait_between"), _moment(between[1], "wait_between"))
        _need(between[0] < between[1], "wait_between is empty")
    for name in files:
        # A file the fix creates is named by its directory being there.
        _need(repos and any((clone / name).parent.is_dir() for clone in repos.iterdir()), f"no clone has a place for {name}")
    return Expected(outcome, items, tuple(options) if options else None, plan, files, wait_on, between, writes)


def _clones(directory: Path) -> Path | None:
    repos = directory / "repos"
    if not repos.is_dir():
        return None
    for path in sorted(repos.rglob("*")):
        _need(not path.is_symlink(), f"{path.relative_to(directory)} is a symbolic link")
        if path.is_file():
            _need(path.parent != repos, f"{path.relative_to(directory)} is in no clone")
    _need(not (repos / "factory").exists(), "repos/factory is the replay's own checkout, not the case's")
    return repos


def load(directory: Path, now: datetime) -> Case:
    """The case in `directory`, as a replay started at `now` sees it."""
    try:
        _need(_NAME.fullmatch(directory.name), "its name is not lower-case words joined by hyphens")
        try:
            table = tomllib.loads(at((directory / CASE_FILE).read_text(), now))
        except (OSError, ValueError) as exc:
            raise CaseError(f"{CASE_FILE} can't be read: {exc}") from exc
        _keys(table, _TOP, ("held_out", "why", "item", "expect"), CASE_FILE)
        _need(type(table["held_out"]) is bool, "held_out is true or false")
        _need(str(table["why"]).strip(), "why is empty")
        issues = [_issue(entry) for entry in copy.deepcopy(table.get("issues", []))]
        prs = [_pr(entry) for entry in copy.deepcopy(table.get("prs", []))]
        # GitHub counts issues and pull requests of a repository together.
        numbers = Counter((entry["repo"], entry["number"]) for entry in issues + prs)
        _need(all(count == 1 for count in numbers.values()), "a number is used twice")
        for issue in issues:
            _need("parent" not in issue or (issue["repo"], issue["parent"]) in numbers, f"issue #{issue['number']} has no such parent")
        item = _item(table["item"], issues, prs, now)
        board = sorted((_entry(entry, item["subject"]) for entry in table.get("board", [])), key=lambda e: e["created_at"])
        _need(len({entry["id"] for entry in board}) == len(board), "a board ID is used twice")
        repos = _clones(directory)
        return Case(
            name=directory.name,
            held_out=table["held_out"],
            why=table["why"].strip(),
            item=item,
            issue_items={"items": board, "more": False},
            issues=tuple(issues),
            prs=tuple(prs),
            repos=repos,
            expected=_expected(table["expect"], repos),
        )
    except CaseError as exc:
        raise CaseError(f"{directory.name}: {exc}") from exc


def load_all(now: datetime, root: Path = ROOT) -> list[Case]:
    """Every case of the set, by name. A directory without a `case.toml` is an error, not a
    case left out: a set that shrinks unseen makes two scores incomparable."""
    return [load(path, now) for path in sorted(root.iterdir()) if path.is_dir()]
