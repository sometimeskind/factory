"""The incident run's one write on GitHub (homelab#4070).

An incident run's token may write issues in every repo, and the run reads log lines and pull
request text that are not its own. So the role allows no `gh issue` write: it allows this
script, which opens one kind of issue in one repository.

    python3 kit/role/issue.py file --title-file title.txt --file issue.md
        Open an issue for what the page needs changed, in the repository whose issues are
        assessed. The script ends it with a line that names the page: the alert's name and the
        page's key, from the run's own item. Prints `issue <number>`.

No text is posted that holds one of the unit's credentials (the run's GitHub token, the
harness's) or the run's renewed GitHub token (`kit/github-token`, homelab#3482). An encoded
copy is not caught: this is a tripwire, not the boundary. Standard library only; `gh` is the
unit's, with the run's token.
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
SOURCE = "Filed by the factory's incident stage for "
# How every stage's script opens the line it writes itself. The reconciler reads the assess
# stage's (dependencies.py: it can hold a repository's bumps), so no text given here may hold
# one, whichever stage it names.
SCRIPT_LINE = "Filed by the factory's "
TITLE_MAX = 200
BODY_MAX = 60_000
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
    done = subprocess.run(["gh", *args], check=False, capture_output=True, text=True, timeout=120)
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


def _page(item: dict) -> str:
    """The run's page, as the issue names it: `the page <alertname> (<key>)`."""
    alert = (item.get("fields") or {}).get("alert")
    if item.get("kind") != "incident" or not isinstance(alert, dict):
        raise Refused("this item is not an incident item about a page")
    key, name = item.get("key"), (alert.get("labels") or {}).get("alertname")
    if not isinstance(key, str) or not re.fullmatch(r"alert:[0-9a-f]{16}", key):
        raise Refused("the item's key is not a page's key")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", name):
        raise Refused("the item's alertname is not an alert's name")
    return f"the page {name} ({key})"


def file(item: dict, title_path: Path, path: Path, gh) -> str:
    page = _page(item)
    title = _text(title_path, TITLE_MAX, "the title").strip()
    if any(unicodedata.category(char) in _REFUSED for char in title):
        raise Refused("the title is one line, with no control or format character")
    body = _text(path, BODY_MAX, "the issue's text")
    if any(value in f"{title}\n{body}" for value in _credentials()):
        raise Refused("the issue holds one of this run's credentials")
    if SCRIPT_LINE.casefold() in f"{title}\n{body}".casefold():
        raise Refused(f"the issue holds a line only the factory's scripts write (\"{SCRIPT_LINE.strip()}\")")
    url = gh(["issue", "create", "--repo", ISSUE_REPO, "--title", title, "--body", f"{body.rstrip()}\n\n{SOURCE}{page}.\n"]).strip()
    found = re.search(r"/issues/([0-9]+)$", url)
    if not found:
        raise Refused("gh printed no issue number: whether an issue was filed is not known")
    return f"issue {found.group(1)}"


def main(argv: list[str], gh=_gh, item_path: Path = ITEM) -> int:
    parser = argparse.ArgumentParser(prog="issue.py")
    command = parser.add_subparsers(dest="command", required=True).add_parser("file")
    command.add_argument("--title-file", type=Path, required=True)
    command.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        said = file(json.loads(item_path.read_text()), args.title_file, args.file, gh)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
