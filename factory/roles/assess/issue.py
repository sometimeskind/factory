"""The assess run's writes on GitHub (#3001, "Stages: contracts and credentials").

An assess run's token may write issues in every repo, and the run reads text that is not all
its author's. So the role allows no `gh issue` write: it allows this script, which writes
five things and nothing else, each to the one place the run's own item names.

    python3 kit/role/issue.py revise --file revised.txt
        Add `Intent revised <today, UTC>: <the file's one line>` to the end of the item's
        issue body. For an answer of the operator's that changes what the issue asks. The
        file holds the change alone, without the prefix: one it starts with all the same is
        taken off first (homelab#4430). The reconciler takes the line, the App's last edit,
        as no change (#3843).
    python3 kit/role/issue.py close --file comment.md
        Comment on the item's issue with the file, then close it as completed. Prints
        `comment <id>`: the `comment` of the run's result.
    python3 kit/role/issue.py close --not-planned --file comment.md
        The same, closed as not planned, on the operator's word alone (#3643): refused
        unless `kit/issue-items.json` holds a `decision` item on the issue whose options
        include `Close as not planned` and the latest such item was answered with it. The
        comment starts with a line the script writes, which names that item and its answer.
    python3 kit/role/issue.py comment --file comment.md
        Comment on the item's issue with the run's reasoning for a `decision` item
        (#3252), under a first line the script writes: whose text it is, the run, and that
        it is not the operator's answer. Closes nothing. Prints `comment <id>` and, on a
        second line, the comment's URL, which the item's summary names.
    python3 kit/role/issue.py file --title-file title.txt --file issue.md
        For an item about a pull request (a deploy check found the change unhealthy and
        the pull request references no issue): open the issue for it, in the repository
        whose issues are assessed. Prints `issue <number>`. For a merged dependency bump
        the issue's last line also holds the repository's other bumps while it is open
        (#3001): the reconciler reads it, and the label `hold-lifted` lifts it. For an
        alert-born item (a page, #3700) the same, with the alert's name and the page's key
        as where it came from. For a bug seen in passing (`fields.bug_seen`, homelab#3983)
        the same, with the closed item that saw it and the entry's `where`, so a later wake
        on the same pointer finds the open issue.
    python3 kit/role/issue.py file --parent <number> --title-file title.txt --file issue.md
        For an issue's item whose issue is a parent with an Order list (#3481): open a chunk's
        issue in the parent's repository and link it as the parent's sub-issue. `<number>` is
        the item's own issue, and no other is taken. Prints `issue <number>`. When GitHub
        refuses the link, the issue stays filed, unlinked: the script prints `issue <number>`
        all the same, says on stderr that the link was refused and exits 1. The issue's last
        line names the parent, so the link can be made by hand.
    python3 kit/role/issue.py severity <P0|P1|P2|P3>
        Set the item's issue's severity (#3711): add that label and remove any other of the
        four, so the issue carries exactly one. Prints `severity <level> <repo>#<n>, was ...`
        with what it carried before (`none`, `P1,P3`), or `unchanged <repo>#<n> <level>`
        when the issue carries that level alone already. The labels are github/labels.tf's:
        on a repo that lacks them gh refuses, and so does the script.

No text is posted that holds one of the unit's credentials (the run's GitHub token, the
harness's) or the run's renewed GitHub token (`kit/github-token`, homelab#3482): a run that was talked into reading one can't publish it through this script
as it stands. An encoded copy is not caught: this is a tripwire, not the boundary.

The issue is never an argument: it is `fields.issue` of `kit/item.json`, beside this file's
directory, which the unit mounts read-only. Standard library only; `gh` is the unit's, with
the run's token.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

ITEM = Path(__file__).resolve().parent.parent / "item.json"
# A run past its first hour has its GitHub token here, renewed (homelab#3482): beside
# item.json in the kit, where the wrapper writes it. The unit's credential is its first one.
RENEWED_TOKEN = ITEM.parent / "github-token"
# The run's ID is the runner's, in the kit's manifest beside the item.
MANIFEST = "manifest.json"
# The board's items about the issue, as the runner read them at the start (`my_issue_items`),
# beside the item: the operator's answers are read from here alone.
ISSUE_ITEMS = "issue-items.json"
# The option of the "should it be done" decision item that lets the run close as not planned
# (#3643). The board's `answer` closes a decision as `answered`, with the chosen option's
# text as `result.answer`.
NOT_PLANNED = "Close as not planned"
RUN_ID = re.compile(r"assess-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
# Where an issue for a pull request without one is filed: the repo whose issues are assessed
# (factory.toml, [github] issue_repo).
ISSUE_REPO = "sometimeskind/homelab"
# A dependency bot's login, as gh prints it (`app/renovate`, or `renovate[bot]`): a merged
# bump's issue holds the repo's other bumps (#3001). The reconciler reads the sentence
# (factory/orchestrator/dependencies.py, HOLD) and the label that lifts it (HOLD_LIFTED).
DEPENDENCY_BOTS = frozenset({"renovate", "dependabot"})
HOLD_LIFTED = "hold-lifted"
# The line `file` appends is the script's own: no text a run gives it may hold its opening, so
# a run talked into it can't plant a hold on another repo (#3001).
SOURCE = "Filed by the factory's assess stage for "
# The severity scale (#3711): the labels github/labels.tf declares, most severe first. Their
# meaning is in docs/README.md ("Severity"). GitHub matches label names without case.
SEVERITIES = ("P0", "P1", "P2", "P3")
REVISED_MAX = 500
# The prefix `revise` writes, once or repeated, where a run put it in the file itself (homelab#4430).
REVISED_PREFIX = re.compile(r"(?:Intent revised [0-9]{4}-[0-9]{2}-[0-9]{2}:\s*)+")
TITLE_MAX = 200
# A friction entry's `where`, as the board takes it in a result: one line, a pointer.
WHERE_MAX = 200
BODY_MAX = 60_000
# Controls (newline and tab among them), format characters, surrogates, line and paragraph
# separators: none belongs in a line that is appended to an issue's body or in a title.
_REFUSED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class Refused(Exception):
    """What the script will not do, said in a line."""


class Unlinked(Refused):
    """A sub-issue was filed and its link to the parent refused: `said` is what the script
    prints all the same, so the run knows the issue it filed."""

    def __init__(self, said: str, why: str):
        super().__init__(why)
        self.said = said


def _credentials() -> list[str]:
    """What the unit's credential files hold (systemd's LoadCredential=) and the run's renewed
    GitHub token, to keep out of anything posted. The renewed one is looked for in the kit
    whatever the environment says, and where the launcher names it
    (FACTORY_GITHUB_TOKEN_FILE). A file that is not there or can't be read is no credential:
    this script runs as the run's own user, so the run could not have read it either."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    files = sorted(Path(directory).iterdir()) if directory and Path(directory).is_dir() else []
    named = os.environ.get("FACTORY_GITHUB_TOKEN_FILE")
    files += [RENEWED_TOKEN, *([Path(named)] if named else [])]
    found = []
    for path in files:
        try:
            value = path.read_text().strip()
        except (OSError, ValueError):
            continue
        if len(value) >= 16 and value not in found:
            found.append(value)
    return found


def _no_credential(text: str, what: str, credentials: list[str]) -> None:
    if any(value in text for value in credentials):
        raise Refused(f"{what} holds one of this run's credentials")


def _no_source(text: str, what: str) -> None:
    if SOURCE.casefold() in text.casefold():
        raise Refused(f"{what} holds the line the script writes itself (\"{SOURCE.strip()}\")")


def _gh(args: list[str]) -> str:
    done = subprocess.run(["gh", *args], check=False, capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise Refused(f"gh {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def _one_line(path: Path, limit: int, what: str) -> str:
    text = _text(path, limit, what).strip()
    if any(unicodedata.category(char) in _REFUSED for char in text):
        raise Refused(f"{what} is one line, with no control or format character")
    return text


def _text(path: Path, limit: int, what: str) -> str:
    try:
        text = path.read_text()
    except (OSError, ValueError) as exc:
        raise Refused(f"{path.name}: can't be read ({type(exc).__name__})") from exc
    if not text.strip():
        raise Refused(f"{what} is empty")
    if len(text) > limit:
        raise Refused(f"{what} is over {limit} characters")
    return text


def _subject(item: dict, name: str) -> tuple[str, int]:
    """The item's issue or pull request, as (repo, number)."""
    fields = item.get("fields") or {}
    named = fields.get(name)
    if item.get("kind") != "assess" or not isinstance(named, dict):
        wanted = "an issue" if name == "issue" else "a pull request"
        raise Refused(f"this item is not an assess item about {wanted}")
    repo, number = named.get("repo"), named.get("number")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo):
        raise Refused("the item's repo is not a repo")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise Refused("the item's number is not a number")
    return repo, number


def _open_issue(repo: str, number: int, gh) -> dict:
    issue = json.loads(gh(["issue", "view", str(number), "--repo", repo, "--json", "body,state"]))
    if str(issue.get("state") or "").upper() != "OPEN":
        raise Refused(f"{repo}#{number} is not open")
    return issue


def revise(item: dict, path: Path, gh, today: str) -> str:
    repo, number = _subject(item, "issue")
    text = _one_line(path, REVISED_MAX, "the revised intent")
    if prefix := REVISED_PREFIX.match(text):
        text = text[prefix.end() :]
    if not text:
        raise Refused("the revised intent is empty")
    _no_credential(text, "the revised intent", _credentials())
    _no_source(text, "the revised intent")
    body = _open_issue(repo, number, gh).get("body") or ""
    line = f"Intent revised {today}: {text}"
    if line in body.splitlines():
        return f"unchanged {repo}#{number}"
    # After the body as it was, trailing whitespace and all: the reconciler takes this one
    # line off again and hashes what is left, which must be the body the run was claimed on
    # (reconciler.revised_from, #3843).
    gh(["issue", "edit", str(number), "--repo", repo, "--body", f"{body}\n\n{line}\n"])
    return f"revised {repo}#{number}"


def close(item: dict, path: Path, gh) -> str:
    repo, number = _subject(item, "issue")
    _no_credential(_text(path, BODY_MAX, "the comment"), "the comment", _credentials())
    _open_issue(repo, number, gh)
    url = gh(["issue", "comment", str(number), "--repo", repo, "--body-file", str(path)]).strip()
    found = re.search(r"#issuecomment-([0-9]+)$", url)
    if not found:
        raise Refused("the comment was posted, and gh printed no comment ID: the issue is not closed")
    gh(["issue", "close", str(number), "--repo", repo, "--reason", "completed"])
    return f"comment {found.group(1)}"


def _about(entry: dict, repo: str, number: int) -> bool:
    """The board's item is about the issue: its ticket, or its subject, names it."""
    ticket = (entry.get("fields") or {}).get("ticket")
    if isinstance(ticket, dict) and ticket.get("repo") == repo and ticket.get("number") == number:
        return True
    return entry.get("subject") == f"issue {repo}#{number}"


def _not_planned_answer(issue_items_path: Path, repo: str, number: int) -> dict:
    """The decision item on the issue whose answer lets the run close it as not planned.

    Among the closed `decision` items on the issue that offered `Close as not planned`, the
    latest closed is the operator's last word on the question: it must be answered with that
    option. A later one answered otherwise (`Do it as written`, a reply, a rejection) takes the
    earlier answer back."""
    try:
        data = json.loads(issue_items_path.read_text())
    except (OSError, ValueError) as exc:
        raise Refused(f"{issue_items_path.name}: can't be read ({type(exc).__name__})") from exc
    entries = data.get("items") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise Refused(f"{issue_items_path.name} holds no list of items")
    # The board lists the newest items only. A question asked before them and answered after
    # the one found here would be missed, so a cut list closes nothing.
    if data.get("more") is not False:
        raise Refused(f"{issue_items_path.name} leaves older items out: the operator's last answer can't be told")
    asked = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("kind") == "decision"
        and entry.get("open") is False
        and NOT_PLANNED in ((entry.get("fields") or {}).get("options") or ())
        and _about(entry, repo, number)
    ]
    if not asked:
        raise Refused(f"no closed decision item on {repo}#{number} offers {NOT_PLANNED!r}")
    last = max(asked, key=lambda entry: str(entry.get("closed_at") or ""))
    result = last.get("result") if isinstance(last.get("result"), dict) else {}
    if last.get("resolution") != "answered" or result.get("answer") != NOT_PLANNED:
        raise Refused(f"the operator's last answer on {repo}#{number} (item {last.get('id')}) is not {NOT_PLANNED!r}")
    return last


def close_not_planned(item: dict, path: Path, gh, issue_items_path: Path) -> str:
    repo, number = _subject(item, "issue")
    text = _text(path, BODY_MAX, "the comment")
    _no_credential(text, "the comment", _credentials())
    answered = _not_planned_answer(issue_items_path, repo, number)
    _open_issue(repo, number, gh)
    # Written by the script, so the issue always names the operator's answer it was closed on.
    item_id = str(answered.get("id") or "")
    if not re.fullmatch(r"[a-z0-9]{8}", item_id):
        raise Refused("the answered decision item has no board ID")
    first = f"**Closed as not planned on the operator's answer to the board's decision item `{item_id}`: {NOT_PLANNED}.**"
    url = gh(["issue", "comment", str(number), "--repo", repo, "--body", f"{first}\n\n{text.strip()}\n"]).strip()
    found = re.search(r"#issuecomment-([0-9]+)$", url)
    if not found:
        raise Refused("the comment was posted, and gh printed no comment ID: the issue is not closed")
    gh(["issue", "close", str(number), "--repo", repo, "--reason", "not planned"])
    return f"comment {found.group(1)}"


def _run_id(manifest_path: Path) -> str:
    try:
        run_id = json.loads(manifest_path.read_text()).get("run_id")
    except (OSError, ValueError, AttributeError) as exc:
        raise Refused(f"{manifest_path.name}: can't be read ({type(exc).__name__})") from exc
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise Refused("the manifest names no assess run")
    return run_id


def comment(item: dict, path: Path, gh, run_id: str) -> str:
    repo, number = _subject(item, "issue")
    text = _text(path, BODY_MAX, "the comment")
    _no_credential(text, "the comment", _credentials())
    _open_issue(repo, number, gh)
    # Written by the script, so a later run and the operator always see whose text it is.
    first = (
        f"**The assess run `{run_id}`'s reasoning for a decision item.** It is the run's own "
        "reading and not the operator's answer, which is given on the board."
    )
    url = gh(["issue", "comment", str(number), "--repo", repo, "--body", f"{first}\n\n{text.strip()}\n"]).strip()
    found = re.search(r"#issuecomment-([0-9]+)$", url)
    if not found:
        raise Refused("the comment was posted, and gh printed no comment ID")
    return f"comment {found.group(1)}\nhttps://github.com/{repo}/issues/{number}#issuecomment-{found.group(1)}"


def severity(item: dict, level: str, gh) -> str:
    """Leave the item's issue with the one severity label `level`."""
    if level not in SEVERITIES:
        raise Refused(f"{level!r} is not a severity ({', '.join(SEVERITIES)})")
    repo, number = _subject(item, "issue")
    try:
        found = json.loads(gh(["issue", "view", str(number), "--repo", repo, "--json", "labels,state"]))
    except ValueError as exc:
        raise Refused("gh printed no issue") from exc
    if str(found.get("state") or "").upper() != "OPEN":
        raise Refused(f"{repo}#{number} is not open")
    names = [str((label or {}).get("name") or "") for label in found.get("labels") or ()]
    held = [name for name in names if name.upper() in SEVERITIES]
    others = [name for name in held if name.upper() != level]
    if len(held) == 1 and not others:
        return f"unchanged {repo}#{number} {level}"
    args = ["issue", "edit", str(number), "--repo", repo]
    if len(held) == len(others):
        args += ["--add-label", level]
    if others:
        args += ["--remove-label", ",".join(others)]
    gh(args)
    return f"severity {level} {repo}#{number}, was {','.join(held) or 'none'}"


def _merged_bump(repo: str, number: int, gh) -> bool:
    """The pull request is a dependency bot's, and merged."""
    try:
        found = json.loads(gh(["pr", "view", str(number), "--repo", repo, "--json", "author,state"]))
    except ValueError as exc:
        raise Refused("gh printed no pull request") from exc
    login = str(((found.get("author") or {}).get("login")) or "").removeprefix("app/").removesuffix("[bot]")
    return login in DEPENDENCY_BOTS and found.get("state") == "MERGED"


def _page(item: dict) -> str | None:
    """An alert-born item's page (#3700), as the issue names it: `the page <alertname>
    (<key>)`. None for an item with no `fields.alert`."""
    alert = (item.get("fields") or {}).get("alert")
    if item.get("kind") != "assess" or not isinstance(alert, dict):
        return None
    key, name = item.get("key"), (alert.get("labels") or {}).get("alertname")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", key):
        raise Refused("the item's key is not a key")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", name):
        raise Refused("the item's alertname is not an alert's name")
    return f"the page {name} ({key})"


def _bug_seen(item: dict) -> str | None:
    """A bug-seen item's wake (homelab#3983), as the issue names it: `the bug the item <id>
    saw in passing, at <where>`. None for an item with no `fields.bug_seen`."""
    seen = (item.get("fields") or {}).get("bug_seen")
    if item.get("kind") != "assess" or not isinstance(seen, dict):
        return None
    closed, where = seen.get("item"), seen.get("where")
    if not isinstance(closed, str) or not re.fullmatch(r"[a-z0-9]{8}", closed):
        raise Refused("the item's bug_seen names no board item")
    if not isinstance(where, str) or not where.strip() or len(where) > WHERE_MAX:
        raise Refused(f"the item's bug_seen where is not a pointer of at most {WHERE_MAX} characters")
    if any(unicodedata.category(char) in _REFUSED for char in where):
        raise Refused("the item's bug_seen where is not one line")
    _no_credential(where, "the item's bug_seen where", _credentials())
    _no_source(where, "the item's bug_seen where")
    return f"the bug the item {closed} saw in passing, at {where.strip()}"


def _link(repo: str, parent: int, child: int, gh) -> None:
    """Link `child` as a sub-issue of `parent`, both in `repo`: the REST endpoint takes the
    child's ID, not its number."""
    child_id = gh(["api", f"repos/{repo}/issues/{child}", "--jq", ".id"]).strip()
    if not re.fullmatch(r"[1-9][0-9]{0,19}", child_id):
        raise Refused(f"gh printed no ID for {repo}#{child}")
    gh(["api", "--method", "POST", f"repos/{repo}/issues/{parent}/sub_issues", "-F", f"sub_issue_id={child_id}"])


def file_sub_issue(item: dict, parent: int, title_path: Path, path: Path, gh) -> str:
    """File a chunk of the item's issue's Order list as its sub-issue (#3481)."""
    repo, number = _subject(item, "issue")
    if parent != number:
        raise Refused(f"--parent {parent} is not this item's issue ({repo}#{number})")
    title = _one_line(title_path, TITLE_MAX, "the title")
    body = _text(path, BODY_MAX, "the issue's text")
    _no_credential(f"{title}\n{body}", "the issue", _credentials())
    _no_source(f"{title}\n{body}", "the issue")
    _open_issue(repo, number, gh)
    # Written by the script, so the sub-issue always names its parent, linked or not.
    with_source = f"{body.rstrip()}\n\n{SOURCE}{repo}#{number}, as a chunk of its Order list.\n"
    url = gh(["issue", "create", "--repo", repo, "--title", title, "--body", with_source]).strip()
    found = re.search(r"/issues/([0-9]+)$", url)
    if not found:
        raise Refused("gh printed no issue number: whether an issue was filed is not known")
    child = int(found.group(1))
    try:
        _link(repo, number, child, gh)
    except Refused as exc:
        raise Unlinked(f"issue {child}", f"{repo}#{child} is filed, and its link to {repo}#{number} was refused: {exc}") from exc
    return f"issue {child}"


def file(item: dict, title_path: Path, path: Path, gh) -> str:
    wake = _page(item) or _bug_seen(item)
    repo, number = _subject(item, "pr") if wake is None else ("", 0)
    title = _one_line(title_path, TITLE_MAX, "the title")
    body = _text(path, BODY_MAX, "the issue's text")
    _no_credential(f"{title}\n{body}", "the issue", _credentials())
    _no_source(f"{title}\n{body}", "the issue")
    # The pull request, the page or the bug seen is named by the script, so the issue always
    # says where it came from; a merged bump's also holds its repo's other bumps until it closes.
    source = f"{SOURCE}{wake or f'{repo}#{number}'}"
    if wake is None and _merged_bump(repo, number, gh):
        source += (
            f", a dependency bump: the factory starts no other bump in {repo} while this issue is open,"
            f" unless it carries the label `{HOLD_LIFTED}`"
        )
    with_source = f"{body.rstrip()}\n\n{source}.\n"
    url = gh(["issue", "create", "--repo", ISSUE_REPO, "--title", title, "--body", with_source]).strip()
    found = re.search(r"/issues/([0-9]+)$", url)
    if not found:
        raise Refused("gh printed no issue number")
    return f"issue {found.group(1)}"


def main(argv: list[str], gh=_gh, item_path: Path = ITEM, today: str | None = None) -> int:
    parser = argparse.ArgumentParser(prog="issue.py")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("revise", "close", "comment", "file"):
        command = commands.add_parser(name)
        command.add_argument("--file", type=Path, required=True)
        if name == "file":
            command.add_argument("--title-file", type=Path, required=True)
            command.add_argument("--parent", type=int)
        if name == "close":
            command.add_argument("--not-planned", action="store_true")
    commands.add_parser("severity").add_argument("level", choices=SEVERITIES)
    args = parser.parse_args(argv)
    try:
        item = json.loads(item_path.read_text())
        if args.command == "severity":
            said = severity(item, args.level, gh)
        elif args.command == "revise":
            said = revise(item, args.file, gh, today or datetime.now(UTC).strftime("%Y-%m-%d"))
        elif args.command == "close" and args.not_planned:
            said = close_not_planned(item, args.file, gh, item_path.parent / ISSUE_ITEMS)
        elif args.command == "close":
            said = close(item, args.file, gh)
        elif args.command == "comment":
            said = comment(item, args.file, gh, _run_id(item_path.parent / MANIFEST))
        elif args.parent is not None:
            said = file_sub_issue(item, args.parent, args.title_file, args.file, gh)
        else:
            said = file(item, args.title_file, args.file, gh)
    except Refused as exc:
        if isinstance(exc, Unlinked):
            print(exc.said)
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
