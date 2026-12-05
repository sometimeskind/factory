"""The assess run's writes on GitHub (#3001, "Stages: contracts and credentials").

An assess run's token may write issues in every repo, and the run reads text that is not all
its author's. So the role allows no `gh issue` write: it allows this script, which writes
four things and nothing else, each to the one place the run's own item names.

    python3 kit/role/issue.py revise --file revised.txt
        Add `Intent revised <today, UTC>: <the file's one line>` to the end of the item's
        issue body. For an answer of the operator's that changes what the issue asks.
    python3 kit/role/issue.py close --file comment.md
        Comment on the item's issue with the file, then close it as completed. Prints
        `comment <id>`: the `comment` of the run's result.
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
        (#3001): the reconciler reads it, and the label `hold-lifted` lifts it.

No text is posted that holds one of the unit's credentials (the run's GitHub token, the
harness's): a run that was talked into reading one can't publish it through this script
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
# The run's ID is the runner's, in the kit's manifest beside the item.
MANIFEST = "manifest.json"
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
REVISED_MAX = 500
TITLE_MAX = 200
BODY_MAX = 60_000
# Controls (newline and tab among them), format characters, surrogates, line and paragraph
# separators: none belongs in a line that is appended to an issue's body or in a title.
_REFUSED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class Refused(Exception):
    """What the script will not do, said in a line."""


def _credentials() -> list[str]:
    """What the unit's credential files hold (systemd's LoadCredential=), to keep out of
    anything posted."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    found = []
    for path in sorted(Path(directory).iterdir()) if directory and Path(directory).is_dir() else ():
        try:
            value = path.read_text().strip()
        except (OSError, ValueError):
            continue
        if len(value) >= 16:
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
    _no_credential(text, "the revised intent", _credentials())
    _no_source(text, "the revised intent")
    body = _open_issue(repo, number, gh).get("body") or ""
    line = f"Intent revised {today}: {text}"
    if line in body.splitlines():
        return f"unchanged {repo}#{number}"
    gh(["issue", "edit", str(number), "--repo", repo, "--body", f"{body.rstrip()}\n\n{line}\n"])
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


def _merged_bump(repo: str, number: int, gh) -> bool:
    """The pull request is a dependency bot's, and merged."""
    try:
        found = json.loads(gh(["pr", "view", str(number), "--repo", repo, "--json", "author,state"]))
    except ValueError as exc:
        raise Refused("gh printed no pull request") from exc
    login = str(((found.get("author") or {}).get("login")) or "").removeprefix("app/").removesuffix("[bot]")
    return login in DEPENDENCY_BOTS and found.get("state") == "MERGED"


def file(item: dict, title_path: Path, path: Path, gh) -> str:
    repo, number = _subject(item, "pr")
    title = _one_line(title_path, TITLE_MAX, "the title")
    body = _text(path, BODY_MAX, "the issue's text")
    _no_credential(f"{title}\n{body}", "the issue", _credentials())
    _no_source(f"{title}\n{body}", "the issue")
    # The pull request is named by the script, so the issue always says where it came from;
    # a merged bump's also holds its repo's other bumps until it closes.
    source = f"{SOURCE}{repo}#{number}"
    if _merged_bump(repo, number, gh):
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
    args = parser.parse_args(argv)
    try:
        item = json.loads(item_path.read_text())
        if args.command == "revise":
            said = revise(item, args.file, gh, today or datetime.now(UTC).strftime("%Y-%m-%d"))
        elif args.command == "close":
            said = close(item, args.file, gh)
        elif args.command == "comment":
            said = comment(item, args.file, gh, _run_id(item_path.parent / MANIFEST))
        else:
            said = file(item, args.title_file, args.file, gh)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
