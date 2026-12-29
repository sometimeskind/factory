"""The postmortem run's one write on GitHub (homelab#4726).

A postmortem run's token may write issues in every repo, and the run reads log lines and pull
request text that are not its own. So the role allows no `gh issue` write: it allows this
script, which files one kind of issue, labelled `incident`, in one repository.

    python3 kit/role/issue.py file --title-file title.txt --file issue.md
        File the postmortem and close it: nothing is left to do. Prints `issue <number> closed`.
    python3 kit/role/issue.py file --title-file title.txt --file issue.md --follow-ups follow-ups.md
        File it with the follow-ups as its last section and leave it open, so that they are
        assessed as any open issue is. Each is a `- [ ]` item. Prints `issue <number> open`.

Whether the issue closes hangs on the follow-ups file alone. So one in the postmortem's own
text, a heading for them or an unticked box, is refused: it would be closed with the issue.

The script ends the issue with a line that names the incident, from the run's own item. No text
is posted that holds one of the unit's credentials (the run's GitHub token, the harness's) or
the run's renewed GitHub token (`kit/github-token`, homelab#3482). An encoded copy is not
caught: this is a tripwire, not the boundary. Standard library only; `gh` is the unit's, with
the run's token.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

ITEM = Path(__file__).resolve().parent.parent / "item.json"
# A run past its first hour has its GitHub token here, renewed (homelab#3482).
RENEWED_TOKEN = ITEM.parent / "github-token"
# The repo whose issues are assessed (factory.toml, the one with issues = true).
ISSUE_REPO = "sometimeskind/homelab"
LABEL = "incident"
SOURCE = "Filed by the factory's postmortem stage for the incident "
# How every stage's script opens the line it writes itself. The reconciler reads the assess
# stage's (dependencies.py: it can hold a repository's bumps), so no text given here may hold
# one, whichever stage it names.
SCRIPT_LINE = "Filed by the factory's "
FOLLOW_UPS = "## Follow-ups"
TITLE_MAX = 200
BODY_MAX = 60_000
FOLLOW_UPS_MAX = 4_000
# An unticked box of a Markdown list, and a heading for follow-ups at any level.
OPEN_BOX = re.compile(r"^\s*(?:[-*+]|[0-9]+[.)])\s+\[ \]\s+\S", re.MULTILINE)
FOLLOW_UPS_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*follow[- ]?ups?\b", re.MULTILINE | re.IGNORECASE)
# Controls (newline and tab among them), format characters, surrogates, line and paragraph
# separators: none belongs in a title.
_REFUSED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class Refused(Exception):
    """What the script will not do, said in a line."""


def _credentials() -> list[str]:
    """What the unit's credential files hold (systemd's LoadCredential=) and the run's renewed
    GitHub token, to keep out of anything posted. One that can't be read is none: this script
    runs as the run's own user."""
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


def _gh(args: list[str]) -> str:
    try:
        done = subprocess.run(["gh", *args], check=False, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise Refused(f"gh {' '.join(args[:2])} gave no answer in 120 seconds: whether it was done is not known") from exc
    if done.returncode != 0:
        raise Refused(f"gh {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return done.stdout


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


def _incident(item: dict) -> str:
    """The incident item the run's own item names."""
    named = (item.get("fields") or {}).get("incident")
    if item.get("kind") != "postmortem" or not isinstance(named, str) or not re.fullmatch(r"[a-z0-9]{8}", named):
        raise Refused("this item is not a postmortem item that names an incident")
    return named


def _follow_ups(path: Path | None) -> str | None:
    if path is None:
        return None
    text = _text(path, FOLLOW_UPS_MAX, "the follow-ups' text").strip()
    if not OPEN_BOX.search(text):
        raise Refused("the follow-ups are a list with a `- [ ]` item for each; with none, leave --follow-ups out")
    return text


def file(item: dict, title_path: Path, path: Path, follow_ups_path: Path | None, gh) -> str:
    incident = _incident(item)
    title = _text(title_path, TITLE_MAX, "the title").strip()
    if any(unicodedata.category(char) in _REFUSED for char in title):
        raise Refused("the title is one line, with no control or format character")
    body = _text(path, BODY_MAX, "the issue's text").rstrip()
    if OPEN_BOX.search(body) or FOLLOW_UPS_HEADING.search(body):
        raise Refused("the issue's text holds a follow-up (a heading for them, or an unticked box): put each in the --follow-ups file")
    follow_ups = _follow_ups(follow_ups_path)
    given = "\n".join([title, body, follow_ups or ""])
    if any(value in given for value in _credentials()):
        raise Refused("the issue holds one of this run's credentials")
    if SCRIPT_LINE.casefold() in given.casefold():
        raise Refused(f"the issue holds a line only the factory's scripts write (\"{SCRIPT_LINE.strip()}\")")
    text = f"{body}\n\n{FOLLOW_UPS}\n\n{follow_ups or 'None.'}\n\n{SOURCE}{incident}.\n"
    url = gh(["issue", "create", "--repo", ISSUE_REPO, "--title", title, "--label", LABEL, "--body", text]).strip()
    found = re.search(r"/issues/([0-9]+)$", url)
    if not found:
        raise Refused("gh printed no issue number: whether an issue was filed is not known")
    number = found.group(1)
    if follow_ups is not None:
        return f"issue {number} open"
    try:
        gh(["issue", "close", number, "--repo", ISSUE_REPO, "--reason", "completed"])
    except Refused as exc:
        raise Refused(f"issue {number} is filed and still open ({exc}): name it in the result, and file no other") from exc
    return f"issue {number} closed"


def main(argv: list[str], gh=_gh, item_path: Path = ITEM) -> int:
    parser = argparse.ArgumentParser(prog="issue.py")
    command = parser.add_subparsers(dest="command", required=True).add_parser("file")
    command.add_argument("--title-file", type=Path, required=True)
    command.add_argument("--file", type=Path, required=True)
    command.add_argument("--follow-ups", type=Path)
    args = parser.parse_args(argv)
    try:
        said = file(json.loads(item_path.read_text()), args.title_file, args.file, args.follow_ups, gh)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
