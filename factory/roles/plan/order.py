"""The plan run's one write on GitHub (homelab#4078, chunk 3 of homelab#4039).

A plan run's token may write issues in every repo, and the run reads text that is not all its
author's. So the role allows no `gh issue` write: it allows this script, which appends an
`## Order` list to the run's own issue and does nothing else.

    python3 kit/role/order.py append --issue <number> --file order.md
        Append the chunks in `order.md`, one a line, to the Order list of the item's issue:
        the `## Order` (or `### Order`) section the assess stage reads (its role's "A parent
        with an Order list"). `<number>` must be the item's own issue; no other is taken.

        The script numbers the lines: an issue without an Order list gets one at the end of
        its body, numbered from 1; an issue with one gets the new lines after its last line,
        numbered on from the highest number in it (a struck line keeps its number). Nothing
        that is in the body is changed or removed, but for the one line `--replaces` names:
        the body after is the body before with the lines put in.

        A line is one sentence of intent, at most 300 characters, with no control or format
        character, and may end with the chunks it waits for when that is not the one before
        it: `(after 2)` or `(after 2, 3)`, each an earlier chunk's number. A line that starts
        as Markdown structure would (a number, `#`, `-`, `*`, `+`, `>`, `|`, `~~` or a code
        fence) is refused: the script writes the numbers itself.

        Prints `appended <first>-<last> to <repo>#<number>`, or `unchanged <repo>#<number>`
        when the list already ends with these lines (a run that runs it again after gh said
        nothing).

    python3 kit/role/order.py append --issue <number> --replaces <n> --file order.md
        The same, for lines that replace chunk `<n>` of the list (homelab#4825): its line is
        struck and names the first and last new numbers and the day (UTC), as in
        `5. ~~The sentence.~~ Split into 15 to 17, 2026-12-31.` `<n>` must be one line of the
        list that is not struck, and no new line may wait for it. Prints
        `appended <first>-<last> to <repo>#<number> in place of <n>`.

No text is posted that holds one of the unit's credentials (the run's GitHub token, the
harness's), the run's renewed GitHub token (`kit/github-token`, homelab#3482) or that has a credential's shape (a GitHub, Anthropic, AWS or Slack token, a
private key): a run talked into reading one can't publish it through this script as it
stands. An encoded copy is not caught: this is a tripwire, not the boundary.

The issue's repository is never an argument: it is `fields.issue` of `kit/item.json`, beside
this file's directory, which the unit mounts read-only. Standard library only; `gh` is the
unit's, with the run's token.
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
# A chunk's line, and how many one call takes.
LINE_MAX = 300
LINES_MAX = 20
# GitHub's limit on an issue's body is 65536 characters; this leaves room for an edit by hand.
BODY_MAX = 60_000
# The Order section's heading, as the assess role reads it.
HEADING = re.compile(r"(#{2,3})[ \t]+Order[ \t]*")
# A heading that ends a section of level n: one of level n or higher (fewer #).
ANY_HEADING = re.compile(r"(#{1,6})[ \t]+\S.*")
# A line of the list: its number, after any strike-through or indentation.
NUMBERED = re.compile(r"[ \t]*(?:~~[ \t]*)?([0-9]{1,4})[.)][ \t]+(.*?)(?:[ \t]*~~)?[ \t]*")
# The chunks a line waits for, at its end.
AFTER = re.compile(r"\(after ([0-9]{1,4}(?:, [0-9]{1,4})*)\)")
# What `_split_mark` writes, at the end of a replaced line: the first and last new numbers, and
# the day of the split, whichever it was.
SPLIT_MARK = re.compile(r"~~ Split into ([0-9]{1,4}) to ([0-9]{1,4}), [0-9]{4}-[0-9]{2}-[0-9]{2}\.[ \t]*\Z")
# The start of a line that is Markdown structure, not a sentence: the script numbers lines.
STRUCTURE = re.compile(r"(?:[0-9]+[.)]|#|-|\*|\+|>|\||~~|```)")
# Credential shapes (the tripwire): GitHub's tokens, Anthropic's API keys, an AWS access key,
# a Slack token, a private key's armour.
CREDENTIAL_SHAPES = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[abpr]-[A-Za-z0-9-]{10,})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
# Controls (tab among them), format characters, surrogates, line and paragraph separators.
_REFUSED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class Refused(Exception):
    """What the script will not do, said in a line."""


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


def _no_credential(text: str) -> None:
    if any(value in text for value in _credentials()):
        raise Refused("the list holds one of this run's credentials")
    if CREDENTIAL_SHAPES.search(text):
        raise Refused("the list holds a string with a credential's shape")


def _gh(args: list[str]) -> str:
    done = subprocess.run(["gh", *args], check=False, capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise Refused(f"gh {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def _issue(item: dict) -> tuple[str, int]:
    """The plan item's issue, as (repo, number)."""
    named = (item.get("fields") or {}).get("issue")
    if item.get("kind") != "plan" or not isinstance(named, dict):
        raise Refused("this item is not a plan item about an issue")
    repo, number = named.get("repo"), named.get("number")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo):
        raise Refused("the item's repo is not a repo")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise Refused("the item's number is not a number")
    return repo, number


def chunks(text: str) -> list[tuple[str, tuple[int, ...]]]:
    """The lines of `order.md`, each with the chunks it waits for, or Refused for the first
    line that is not a chunk's."""
    lines = text.rstrip("\r\n").split("\n")
    if not text.strip():
        raise Refused("the list is empty")
    if len(lines) > LINES_MAX:
        raise Refused(f"the list is over {LINES_MAX} lines: append the rest in a second call")
    out = []
    for at, raw in enumerate(lines, 1):
        line = raw.removesuffix("\r").strip(" ")
        if not line:
            raise Refused(f"line {at} is empty: one chunk a line, with no blank line between")
        if len(line) > LINE_MAX:
            raise Refused(f"line {at} is over {LINE_MAX} characters")
        if any(unicodedata.category(char) in _REFUSED for char in line):
            raise Refused(f"line {at} holds a control or format character")
        if STRUCTURE.match(line):
            raise Refused(f"line {at} starts as Markdown structure: write the sentence alone, the script numbers it")
        after = AFTER.search(line)
        if after is not None and after.end() != len(line):
            raise Refused(f"line {at}: `(after …)` goes at the end of the line")
        if after is None and "(after" in line:
            raise Refused(f"line {at}: write what it waits for as `(after 2)` or `(after 2, 3)`")
        waits = tuple(int(n) for n in after.group(1).split(", ")) if after else ()
        out.append((line, waits))
    return out


def _section(lines: list[str]) -> tuple[int, int, int] | None:
    """The Order section of a body's lines: (its heading's index, the index after its last
    line, the highest number in it), or None when the body has none."""
    found = [index for index, line in enumerate(lines) if HEADING.fullmatch(line.rstrip("\r\n"))]
    if not found:
        return None
    if len(found) > 1:
        raise Refused("the issue has two Order sections: which one the list goes on can't be told")
    start = found[0]
    level = len(HEADING.fullmatch(lines[start].rstrip("\r\n")).group(1))
    end = len(lines)
    for index in range(start + 1, len(lines)):
        heading = ANY_HEADING.fullmatch(lines[index].rstrip("\r\n"))
        if heading and len(heading.group(1)) <= level:
            end = index
            break
    # The section's last line that is not blank: the new lines go after it.
    last = start
    for index in range(start + 1, end):
        if lines[index].strip():
            last = index
    numbers = [int(match.group(1)) for line in lines[start + 1:end] if (match := NUMBERED.fullmatch(line.rstrip("\r\n")))]
    return start, last + 1, max(numbers, default=0)


def _listed(lines: list[str], start: int, stop: int) -> list[tuple[int, re.Match]]:
    """The section's numbered lines in order, each as its index and its match (its number and
    its text are the groups)."""
    return [(index, match) for index in range(start + 1, stop) if (match := NUMBERED.fullmatch(lines[index].rstrip("\r\n")))]


def _split_mark(first: int, last: int, today: str) -> str:
    """What follows the struck text of a line that chunks `first` to `last` replace, in the form
    a list marked by hand has. `SPLIT_MARK` reads it back."""
    return f" Split into {first} to {last}, {today}."


def appended(
    body: str, given: list[tuple[str, tuple[int, ...]]], today: str, replaces: int | None = None,
) -> tuple[str, int, int] | None:
    """The body with the lines put in, and line `replaces` marked as split into them `today`
    when it is given, and the first and last numbers they took; None when that is done
    already, on whatever day."""
    newline = "\r\n" if "\r\n" in body else "\n"
    lines = body.splitlines(keepends=True)
    section = _section(lines)
    highest = 0 if section is None else section[2]
    listed = [] if section is None else _listed(lines, section[0], section[1])
    replaced = [(index, match) for index, match in listed if int(match.group(1)) == replaces]
    if replaces is not None and len(replaced) != 1:
        raise Refused(f"the Order list has {'more than one' if replaced else 'no'} line {replaces}")
    tail = [match for _, match in listed[-len(given):]]
    if [match.group(2) for match in tail] == [text for text, _ in given]:
        mark = SPLIT_MARK.search(replaced[0][1].string) if replaced else None
        if replaced and (mark is None or mark.groups() != (tail[0].group(1), tail[-1].group(1))):
            raise Refused(f"the list ends with these lines already, and line {replaces} is not marked as replaced by them")
        return None
    if replaced and ("~~" in replaced[0][1].string or not replaced[0][1].group(2)):
        raise Refused(f"line {replaces} is struck, in whole or in part, or empty: only an unstruck chunk is replaced")
    first = highest + 1
    for offset, (_, waits) in enumerate(given):
        own = first + offset
        for wait in waits:
            if not 1 <= wait < own:
                raise Refused(f"chunk {own} waits for {wait}, which is not an earlier chunk")
            if wait == replaces:
                raise Refused(f"chunk {own} waits for {wait}, which these lines replace")
    last = first + len(given) - 1
    text = "".join(f"{first + offset}. {line}{newline}" for offset, (line, _) in enumerate(given))
    if section is None:
        lead = body if not body or body.endswith(("\n", "\r\n")) else body + newline
        after = f"{lead}{newline}## Order{newline}{newline}{text}"
        cut = len(body)
    else:
        cut = sum(len(line) for line in lines[: section[1]])
        before = body[:cut]
        if not before.endswith(("\n", "\r\n")):
            text = newline + text
        after = body[:cut] + text + body[cut:]
    # Append-only, whatever the parsing above did: the body before, with text put in at one place.
    if not (after.startswith(body[:cut]) and after.endswith(body[cut:]) and len(after) > len(body)):
        raise Refused("the list would change what the issue holds: nothing was written")
    if replaced:
        # The one change to a line that is there. It is above the new lines, so where it is in
        # the body before is where it is in the body after.
        index, match = replaced[0]
        at = sum(len(line) for line in lines[:index])
        start, end = at + match.start(2), at + match.end(2)
        after = f"{after[:start]}~~{after[start:end]}~~{_split_mark(first, last, today)}{after[end:]}"
    if len(after) > BODY_MAX:
        raise Refused(f"the issue's body would be over {BODY_MAX} characters")
    return after, first, last


def append(item: dict, number: int, path: Path, gh, today: str, replaces: int | None = None) -> str:
    repo, own = _issue(item)
    if number != own:
        raise Refused(f"--issue {number} is not this item's issue ({repo}#{own})")
    try:
        text = path.read_text()
    except (OSError, ValueError) as exc:
        raise Refused(f"{path.name}: can't be read ({type(exc).__name__})") from exc
    _no_credential(text)
    given = chunks(text)
    try:
        issue = json.loads(gh(["issue", "view", str(own), "--repo", repo, "--json", "body,state"]))
    except ValueError as exc:
        raise Refused("gh printed no issue") from exc
    if str(issue.get("state") or "").upper() != "OPEN":
        raise Refused(f"{repo}#{own} is not open")
    done = appended(issue.get("body") or "", given, today, replaces)
    if done is None:
        return f"unchanged {repo}#{own}"
    body, first, last = done
    gh(["issue", "edit", str(own), "--repo", repo, "--body", body])
    return f"appended {first}-{last} to {repo}#{own}" + ("" if replaces is None else f" in place of {replaces}")


def main(argv: list[str], gh=_gh, item_path: Path = ITEM, today: str | None = None) -> int:
    parser = argparse.ArgumentParser(prog="order.py")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("append")
    command.add_argument("--issue", type=int, required=True)
    command.add_argument("--replaces", type=int)
    command.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        item = json.loads(item_path.read_text())
        said = append(item, args.issue, args.file, gh, today or datetime.now(UTC).strftime("%Y-%m-%d"), args.replaces)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
