"""What a run may write out (#3275): no copied log line, no personal-data shape.

A run reads log lines (`kubectl logs`, and Loki through the Grafana gate) and writes text
that leaves pilot: its result (to the board, and so claude.ai), issue and PR text, commit
messages and code (to GitHub, some of it public). The rule is the role's (AGENTS.md: point
at the evidence, never quote it), and this module is its check, in three places:

- `record`, a PostToolUse hook in each role's settings: after a Bash call that runs kubectl
  anywhere on its line (logs, and the messages in events and descriptions), or
  `grafana_execute`, the hashes of every eight-word run of the output go into the run's
  `egress/` directory (`critical.bin` for a read in a critical namespace, or one whose
  namespace this can't tell; `other.bin` for the rest). The hashes, never the text.
- `check`, a PreToolUse hook on the file tools and Bash: a file as it would be after the
  write, and a command line that runs `gh` or `git_work.py` (its inline text, and every
  file it sends with `--body-file`, `--file`, …), are refused when they hold an eight-word
  run the run read, or an email address, an IBAN or a share key. Code under `repos/` is
  checked only against the critical reads, only on the runs the write adds (not those the
  file held before it, #3833), and not for shapes: code holds addresses, and a run may fix
  a log message in the code it read. What it can't read (an unknown file tool,
  an open quote, stdin, a command substitution on a writing line) it refuses. A line that
  is one `git_read.py` command and nothing else sends nothing, whatever it searches for:
  only its own text is checked (homelab#4373). A request to the tool gateway
  (`request_action`, homelab#4526) is prose too: the board keeps its target and its
  justification. So is a page the gateway is told to fetch (`web-fetch`, homelab#4576): the
  URL goes out to its host. Both are read as written and percent-decoded, so an encoded
  address or copy is refused as a plain one is. Only a role that allows the tools has them
  in its hook's matcher.
- `check_result`, from the runner, as `core`, on the collected `result.json` and record,
  so a result is checked by something the run can't change.

A word is a run of letters and digits, and an image reference with its digest is one word, in
what is recorded and in what is checked, so a run can name the image it saw (homelab#4523).

Paraphrase is not caught: a run that retells a line in its own words passes. The hooks are
the role's (`kit/role/settings.json`, read-only in the unit) and run on every call of the
tools they match. Standard library only: it runs in the unit as `kit/check/egress.py`.
"""

import hashlib
import json
import re
import shlex
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

WINDOW = 8
HASH_BYTES = 8
# The record's size, per file: what the wrapper's collect hands back (factory-run.sh).
RECORD_MAX_BYTES = 512 * 1024
RECORD_DIR = "egress"
CRITICAL, OTHER = "critical.bin", "other.bin"
FULL = "full"
# What the runner packs beside this file: the critical namespaces (the Grafana gate's).
CONFIG = "egress.json"

# The files a role writes whose text leaves pilot as prose.
GRAFANA_TOOL = "mcp__grafana__grafana_execute"
# A run's request for an action, whose text the tool gateway hands to the board.
REQUEST_TOOL = "mcp__gateway__request_action"
# A page the tool gateway fetches for a run under a grant (homelab#4576): its URL leaves the network.
FETCH_TOOL = "mcp__gateway__web-fetch"
# The gateway's tools whose every text is checked as prose, and what a refusal calls the call.
GATEWAY_PROSE = {REQUEST_TOOL: "request", FETCH_TOOL: "fetch"}
# How many times over a text of theirs is percent-decoded. One encoded deeper is refused.
DECODE_MAX = 5

# An image reference that carries a digest, `repository[:tag]@sha256:<64 hex>`, is one word
# (homelab#4523): split up it is eight or more, so naming an image the run saw would be a copy.
# It starts after `//` (`docker-pullable://…`) or where no path is under way: trying again at
# each part of a long path would take quadratic time.
_IMAGE = (
    r"(?:(?<=//)|(?<![\w./-]))"
    r"[a-z0-9]+(?:[._-]+[a-z0-9]+)*(?::[0-9]+(?=/))?"  # the host with its port, or the first part
    r"(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"@sha256:[0-9a-f]{64}(?!\w)"
)
_WORD = re.compile(rf"{_IMAGE}|[^\W_]+")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
# Addresses that are no one's: the commit trailer's, GitHub's noreply, and documentation's.
_EMAIL_OK = re.compile(r"(?i)^(noreply@anthropic\.com|[^@]+@users\.noreply\.github\.com|[^@]+@example\.(com|org|net))$")
_IBAN = re.compile(r"\b([A-Z]{2}[0-9]{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?)\b")
# An Immich share link's key (Immich Public Proxy, #2780).
_SHARE_KEY = re.compile(r"(?:/share/|[?&]key=)[A-Za-z0-9_-]{16,}")
_NAMESPACE_FLAG = re.compile(r"^(?:-n|--namespace)$")


def _words(text: str) -> list[str]:
    return [word.lower() for word in _WORD.findall(text)]


def shingles(text: str) -> set[bytes]:
    """The hashes of every run of WINDOW words, line by line: a run that crosses a line
    break is no line's."""
    out: set[bytes] = set()
    for line in text.splitlines():
        words = _words(line)
        for i in range(len(words) - WINDOW + 1):
            out.add(hashlib.sha256(" ".join(words[i : i + WINDOW]).encode()).digest()[:HASH_BYTES])
    return out


def _text_shingles(text: str) -> list[tuple[bytes, str]]:
    """Each run of the text's words with the run itself, for the refusal's message."""
    out = []
    for line in text.splitlines():
        words = _words(line)
        for i in range(len(words) - WINDOW + 1):
            run = " ".join(words[i : i + WINDOW])
            out.append((hashlib.sha256(run.encode()).digest()[:HASH_BYTES], run))
    return out


def _iban_valid(candidate: str) -> bool:
    text = candidate.replace(" ", "")
    if not 15 <= len(text) <= 34:
        return False
    moved = text[4:] + text[:4]
    digits = "".join(str(int(c, 36)) for c in moved)
    return int(digits) % 97 == 1


def shapes(text: str) -> list[str]:
    """The kinds of personal-data shape in the text: an email, an IBAN, a share key."""
    found = []
    if any(not _EMAIL_OK.match(m.group(0)) for m in _EMAIL.finditer(text)):
        found.append("an email address")
    if any(_iban_valid(m.group(1)) for m in _IBAN.finditer(text)):
        found.append("an IBAN")
    if _SHARE_KEY.search(text):
        found.append("a share key")
    return found


def load_record(path: Path) -> set[bytes]:
    data = path.read_bytes() if path.exists() else b""
    return {data[i : i + HASH_BYTES] for i in range(0, len(data) - HASH_BYTES + 1, HASH_BYTES)}


def copied(text: str, record: set[bytes]) -> str | None:
    """The first run of the text's words that is in the record, or None."""
    for digest, run in _text_shingles(text):
        if digest in record:
            return run
    return None


def verdict(text: str, critical: set[bytes], other: set[bytes], prose: bool) -> str | None:
    """Why the text may not go out, or None. Never quotes what it found in full."""
    run = copied(text, critical | other if prose else critical)
    if run is not None:
        words = run.split()
        return f"it copies a log line the run read (eight words in a row, starting \"{' '.join(words[:3])} …\")"
    if prose:
        found = shapes(text)
        if found:
            return f"it holds {' and '.join(found)}"
    return None


def readings(text: str) -> list[str] | None:
    """The text as a URL or a query may be read: as written, then percent-decoded until nothing
    changes, each also with `+` as the space a query writes it for, and on one line, since an
    encoded line break ends no line of a URL. None when it is encoded more than DECODE_MAX
    times over."""
    found = [text]
    for _ in range(DECODE_MAX + 1):
        found += [" ".join(text.split()), " ".join(text.replace("+", " ").split())]
        decoded = unquote(text)
        if decoded == text:
            return found
        text = decoded
    return None


def sent_verdict(texts: Iterable[str], critical: set[bytes], other: set[bytes]) -> str | None:
    """Why a call to the tool gateway with these texts may not go out, or None."""
    for text in texts:
        found = readings(text)
        if found is None:
            return f"it is percent-encoded more than {DECODE_MAX} times over, so it can't be read"
        for reading in found:
            why = verdict(reading, critical, other, prose=True)
            if why is not None:
                return why
    return None


# --- Which namespace a read was in ------------------------------------------------------------


def _critical_namespaces(kit: Path) -> frozenset[str]:
    try:
        return frozenset(json.loads((kit / "check" / CONFIG).read_text())["critical_namespaces"])
    except (OSError, ValueError, KeyError, TypeError):
        # Without the list every read counts as critical: the stricter check.
        return frozenset()


# Where a shell command line is cut into commands: shell operators outside quotes, newlines
# included. A line that can't be read is None, and the callers then fail closed.
_OPERATOR_CHARS = "();<>|&\n"
# Options of the commands a run writes out with (gh, git_work.py) that name a file to send.
_FILE_FLAGS = frozenset({"--body-file", "--file", "--title-file"})
_ALL_NAMESPACES = frozenset({"-A", "--all-namespaces"})
_NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
# A line that writes out is read only in the one shape the roles use: a single command,
# `gh …` or `python3 kit/role/git_work.py …`, with no word the shell would expand. Anything
# else on such a line (a second command, a cd, a wrapper, a glob) is refused, not judged.
# The gh commands that only read, as `gh <noun> <verb>`. Any other gh command on a line,
# gh named where it isn't a command, or a read with a field or input option (`-f`, `-F`,
# `--field`, `--input`, which send text), makes it a line that writes out.
_GH_READS = frozenset({("pr", "view"), ("pr", "diff"), ("pr", "list"), ("pr", "checks"), ("issue", "view"),
                       ("issue", "list"), ("run", "list"), ("run", "view"), ("run", "watch")})
_GH_SENDS = ("-f", "-F", "--field", "--raw-field", "--input")
_EXPANDS = re.compile(r"[$`{}*?\[\]~\\]")
# A file a writing line sends is named plainly: no glob, brace, tilde or variable for the
# shell to expand into a file this check would not read.
_PLAIN_PATH = re.compile(r"[A-Za-z0-9._/-]+")


def _has_comment(command: str) -> bool:
    """Whether bash would read a comment in the line: an unquoted, unescaped `#` at a word's
    start. The tokenizer reads none (`a#b` is a word to bash too), so this is where the two
    part, and a line with one is read as one that can't be read."""
    quote, prev, i = "", " ", 0
    while i < len(command):
        char = command[i]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif quote == '"':
            if char == "\\":
                i += 1
            elif char == '"':
                quote = ""
        elif char == "\\":
            i += 1
        elif char in "'\"":
            quote = char
        elif char == "#" and prev in " \t\n;&|()<>":
            return True
        prev, i = char, i + 1
    return False


def _tokens(command: str) -> list[str] | None:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_OPERATOR_CHARS)
    # No comments: bash starts one only at a word's start, shlex anywhere (`a#b` would read
    # as `a`). Reading on past one sees more of the line than bash runs, never less.
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        return list(lexer)
    except ValueError:
        return None


def _operator(token: str) -> bool:
    return bool(token) and all(char in _OPERATOR_CHARS for char in token)


def _pieces(command: str) -> list[list[str]] | None:
    """The line's commands, each as its words, or None when the line can't be read."""
    tokens = _tokens(command)
    if tokens is None:
        return None
    pieces: list[list[str]] = [[]]
    for token in tokens:
        if _operator(token):
            pieces.append([])
        else:
            pieces[-1].append(token)
    return [words for words in pieces if words]


def _names(command: str) -> set[str]:
    """Every word-like token of the line, quoted or not: what it might run, read crudely."""
    return {Path(token).name for token in re.findall(r"[\w./-]+", command)}


def kubectl_namespaces(command: str) -> set[str] | None:
    """The namespaces the line's kubectl commands read, or None when it runs no kubectl. ""
    (the context's default, every namespace, or a line that can't be read) means one it
    can't tell. kubectl takes the last of several flags, so every one counts, wherever it is
    (a global flag goes before the verb)."""
    if "kubectl" not in _names(command):
        return None
    pieces = _pieces(command)
    # A comment, or a quote across lines, is where this and bash could read the line apart.
    if pieces is None or _has_comment(command) or any("\n" in word for words in pieces for word in words):
        return {""}
    # A substitution makes a word this can't read; so does any namespace that isn't a plain
    # name (`$NS`, `mu$'s'ic`), which is counted as one it can't tell below.
    # Counting a read as critical refuses nothing; it only holds later writes to the stricter
    # check, so any shell expansion on the line (a brace can add a second -n) counts so.
    if any(mark in command for mark in ("`", "$(", "$'", '$"')) or _EXPANDS.search(command):
        return {""}
    found: set[str] = set()
    for words in pieces:
        if "kubectl" not in {Path(word).name for word in words}:
            continue
        named: set[str] = set()
        for i, arg in enumerate(words):
            if _NAMESPACE_FLAG.match(arg) or arg.startswith(("--namespace=", "-n=")) or (arg.startswith("-n") and len(arg) > 2):
                before = words[i - 1] if i else ""
                if before.startswith("-") and "=" not in before and not _NAMESPACE_FLAG.match(before):
                    # Maybe the value of the flag before it, so maybe no namespace at all.
                    named.add("")
            if _NAMESPACE_FLAG.match(arg):
                named.add(words[i + 1] if i + 1 < len(words) else "")
            elif arg.startswith(("--namespace=", "-n=")):
                named.add(arg.split("=", 1)[1])
            elif arg.startswith("-n") and len(arg) > 2 and not arg.startswith("--"):
                named.add(arg[2:])
            elif arg in _ALL_NAMESPACES or arg.startswith("--all-namespaces="):
                named.add("")
            elif arg.startswith("-") and not arg.startswith("--") and "n" in arg[2:]:
                # -n bundled after another short flag (-pn x): pflag reads it, this doesn't.
                named.add("")
        found |= {ns if _NAMESPACE.fullmatch(ns) else "" for ns in named} or {""}
    # kubectl is on the line but in no command this can read as one (inside a quoted word):
    # it can't tell, so critical.
    return found or {""}


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


# --- The hooks --------------------------------------------------------------------------------


def _append(path: Path, digests: set[bytes]) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    have = load_record(path)
    new = sorted(digests - have)
    room = (RECORD_MAX_BYTES - (path.stat().st_size if path.exists() else 0)) // HASH_BYTES
    if len(new) > room:
        (path.parent / FULL).write_text("the record reached its size; later reads are not all in it\n")
        new = new[: max(room, 0)]
    with path.open("ab") as out:
        out.write(b"".join(new))


def record(event: dict[str, Any], run_dir: Path, kit: Path) -> None:
    tool = event.get("tool_name")
    tool_input = event.get("tool_input") or {}
    if tool == "Bash":
        # Every kubectl output is recorded (logs, and the messages in events and describe),
        # wherever kubectl is on the line; other commands read the repository or GitHub.
        command = tool_input.get("command", "")
        namespaces = kubectl_namespaces(command) if isinstance(command, str) else {""}
        if namespaces is None:
            return
        listed = _critical_namespaces(kit)
        # Critical unless it names only namespaces the list leaves out: one it can't tell
        # (none named, all of them, or no list) counts as critical.
        critical = "" in namespaces or not listed or bool(namespaces & listed)
    elif tool == GRAFANA_TOOL:
        # Every line from Grafana counts as critical: which namespace a LogQL query reads is
        # the gate's to judge, and a second reading here could be fooled where the gate's is not.
        critical = True
    else:
        return
    digests: set[bytes] = set()
    for text in _strings(event.get("tool_response")):
        digests |= shingles(text)
    if digests:
        _append(run_dir / RECORD_DIR / (CRITICAL if critical else OTHER), digests)


def _edited(current: str, edit: Any) -> str | None:
    if not isinstance(edit, dict):
        return None
    old, new = edit.get("old_string", ""), edit.get("new_string", "")
    if not isinstance(old, str) or not isinstance(new, str):
        return None
    return current.replace(old, new) if edit.get("replace_all") else current.replace(old, new, 1)


def _after(path: Path, tool: str, tool_input: dict[str, Any]) -> str | None:
    """The file as it would be after the call, or None when the call can't be read."""
    if tool == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else None
    try:
        text: str | None = path.read_text()
    except OSError:
        text = ""
    edits = [tool_input] if tool == "Edit" else tool_input.get("edits")
    if not isinstance(edits, list) or not edits:
        return None
    for edit in edits:
        text = _edited(text, edit) if text is not None else None
    return text


def _before(path: Path) -> str:
    """The file as it is before the call: empty when there is none, or it can't be read as
    text, so that all of the file after the write counts as added."""
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def _substitutes(command: str) -> bool:
    """Whether bash might run a command from inside a word of the line: a backquote, `$(`,
    `${` (bash 5.3 runs `${ …; }`) or `$[` (whose single quotes quote nothing) anywhere but
    in single quotes, where all of them are literal. `$'` and `$"` count too: they start
    quotes this doesn't follow."""
    quote, i = "", 0
    while i < len(command):
        char, after = command[i], command[i + 1 : i + 2]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            i += 1
        elif char == "`" or (char == "$" and (after in ("(", "{", "[") or (not quote and after in ("'", '"')))):
            return True
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        i += 1
    return False


def _only_git_read(command: str) -> bool:
    """Whether the line is one git_read.py command and nothing else: no second command, pipe,
    redirect, substitution or comment. The script reads a clone and runs nothing but git, so
    what its arguments name (a search for `gh`) is text, not a command."""
    pieces = _pieces(command)
    if pieces is None or len(pieces) != 1 or _operator_in(command) or _has_comment(command) or _substitutes(command):
        return False
    return pieces[0][:2] == ["python3", "kit/check/git_read.py"]


def _writes(command: str) -> str | None:
    """The word that makes the line one that may write out, or None: the commit script, or gh
    in anything but a known read. What this can't read counts as a write; a git_read.py
    command on its own never does."""
    names = _names(command)
    if not names & _WRITERS or _only_git_read(command):
        return None
    if "git_work.py" in names:
        return "git_work.py"
    # A command substitution runs a command this reads as a word.
    pieces = _pieces(command)
    if pieces is None or _has_comment(command) or any(mark in command for mark in ("`", "$(", "$'")):
        return "gh"
    gh = [words for words in pieces if words[0] == "gh"]
    # Counted on the raw line: gh quoted, or inside another word, is gh this can't place.
    named = sum(Path(token).name == "gh" for token in re.findall(r"[\w./-]+", command))
    if not gh or named != len(gh):
        return "gh"
    if any(tuple(words[1:3]) not in _GH_READS or any(word.startswith(_GH_SENDS) for word in words) for words in gh):
        return "gh"
    return None


def _sent_files(command: str, run_dir: Path) -> list[Path] | None:
    """The files a writing line sends (`--body-file`, `--file`, …), or None when the line is
    not in the one shape this reads."""
    pieces = _pieces(command)
    # The raw line too: quoting, which shlex has undone in the words, is where bash and it
    # could part (`$'…'`, a backslash).
    if pieces is None or len(pieces) != 1 or _operator_in(command) or _EXPANDS.search(command) or _has_comment(command):
        return None
    (words,) = pieces
    script = words[:2] == ["python3", "kit/role/git_work.py"]
    if not (words[0] == "gh" or script) or any(_EXPANDS.search(word) for word in words):
        return None
    files = []
    for i, word in enumerate(words):
        value = _file_value(word, words[i + 1] if i + 1 < len(words) else None)
        if value is None:
            continue
        if not _PLAIN_PATH.fullmatch(value) or value == "-":
            return None
        files.append(Path(value) if Path(value).is_absolute() else run_dir / value)
    return files


def _operator_in(command: str) -> bool:
    tokens = _tokens(command)
    return tokens is None or any(_operator(token) for token in tokens)


def _file_value(word: str, after: str | None) -> str | None:
    """The file a word names with one of _FILE_FLAGS, as gh's flag parser (pflag) reads it,
    or None when it names none: `--body-file x`, `--body-file=x`, `-F x`, `-Fx`, `-F=x`,
    and `-F` last in a bundle of short flags (`-wF x`). "" means it names one this can't
    read (the value is missing)."""
    if word.startswith("--"):
        name, eq, value = word.partition("=")
        if name not in _FILE_FLAGS:
            return None
        return value if eq else (after or "")
    if word.startswith("-") and len(word) > 1 and "F" in word[1:]:
        rest = word[word.index("F", 1) + 1 :]
        return rest.removeprefix("=") if rest else (after or "")
    return None


# The commands that write out: gh (whatever its verb, which a check could misread) and the
# work role's commit script.
_WRITERS = frozenset({"gh", "git_work.py"})
# The tools that change a file: Edit's rules cover all of them, so each is checked here, and
# one this script can't read is refused.
_FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


_COMMAND_WORD = re.compile(r"[A-Za-z0-9._/-]+")


def _first_words(run_dir: Path) -> frozenset[str]:
    """The words the role's Bash allow rules start with (`Bash(gh pr view *)`: gh): what a
    command on a line may start with."""
    settings = json.loads((run_dir / "kit" / "role" / "settings.json").read_text())
    rules = settings["permissions"]["allow"]
    return frozenset(rule[5:-1].split()[0] for rule in rules if isinstance(rule, str) and rule.startswith("Bash(") and rule.endswith(")"))


def _unplain(command: str, run_dir: Path) -> str | None:
    """Why a Bash line can't be read the way bash will run it, or None. Every command on it
    starts with a plain word the role allows a command to start with, so no name is built
    by an expansion and no wrapper runs one this can't see; and no quote spans lines, where
    a `#` comment to bash is a quoted word here."""
    pieces = _pieces(command)
    if pieces is None:
        return "this command can't be read (an open quote), so it is refused"
    if any("\n" in word for words in pieces for word in words):
        return "a quoted word across lines can't be read the way the shell runs it, so it is refused"
    allowed = _first_words(run_dir)
    for words in pieces:
        if not _COMMAND_WORD.fullmatch(words[0]) or words[0] not in allowed:
            return f"a command on this line starts with a word the role doesn't allow ({words[0][:40]!r}), so it is refused"
    return None


def check(event: dict[str, Any], run_dir: Path) -> str | None:
    """Why the call may not go ahead, or None."""
    tool = event.get("tool_name")
    tool_input = event.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return "the call's input can't be read"
    critical = load_record(run_dir / RECORD_DIR / CRITICAL)
    other = load_record(run_dir / RECORD_DIR / OTHER)
    if tool in _FILE_TOOLS:
        raw = tool_input.get("file_path")
        if tool == "NotebookEdit" or not isinstance(raw, str):
            return f"a {tool} call is not checked, so it is refused"
        path = Path(raw) if Path(raw).is_absolute() else run_dir / raw
        try:
            name = str(path.resolve().relative_to(run_dir.resolve()))
        except ValueError:
            # Outside the run's directory: nothing a run writes there is code, so prose.
            name = str(path)
        text = _after(path, tool, tool_input)
        if text is None:
            return f"{name}: this {tool} can't be read, so it is refused"
        code = name.startswith("repos/")
        if code:
            # Code is checked on what the write adds (#3833): text the clone already holds came
            # from GitHub or from a write that passed, and keeping it sends nothing new.
            critical = critical - shingles(_before(path))
        why = verdict(text, critical, other, prose=not code)
        return None if why is None else f"{name} can't be written: {why}"
    if tool in GATEWAY_PROSE:
        # Every text of the call, whatever its field is called.
        why = sent_verdict(_strings(tool_input), critical, other)
        return None if why is None else f"this {GATEWAY_PROSE[tool]} can't be sent: {why}"
    if tool == "Bash":
        command = tool_input.get("command", "")
        if not isinstance(command, str):
            return "the command can't be read"
        why = _unplain(command, run_dir)
        if why is not None:
            return why
        if not _names(command) & _WRITERS:
            return None
        why = verdict(command, critical, other, prose=True)
        if why is not None:
            return f"this command can't go out: {why}"
        word = _writes(command)
        if word is None:
            return None
        files = _sent_files(command, run_dir)
        if files is None:
            return (f"this line counts as writing out because it names {word}, and a line that writes"
                    " out is read in one shape only, so this one is refused: run the"
                    " gh (or git_work.py) command on its own, with no other command, no $, `, {, }, *,"
                    " ?, [, ], ~ or backslash in it, and send the text as a file you wrote with"
                    " --body-file <plain path>")
        for path in files:
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                return f"{path.name} can't be read, so it can't be sent"
            why = verdict(text, critical, other, prose=True)
            if why is not None:
                return f"{path.name} can't be sent: {why}"
    return None


def check_result(result: bytes, record_dir: dict[str, bytes]) -> str | None:
    """The runner's check of a collected result.json against the collected record."""
    def digests(name: str) -> set[bytes]:
        data = record_dir.get(name, b"")
        return {data[i : i + HASH_BYTES] for i in range(0, len(data) - HASH_BYTES + 1, HASH_BYTES)}

    try:
        data = json.loads(result)
    except ValueError:
        return None
    text = "\n".join(_strings(data))
    return verdict(text, digests(CRITICAL), digests(OTHER), prose=True)


GUIDANCE = (
    " Point at the evidence instead (the command, the pod, the query, the time) and say what"
    " you found in your own words, without the line itself or anything personal."
)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("record", "check"):
        print("usage: egress.py record|check (a hook: the event on stdin)", file=sys.stderr)
        return 2
    # Claude Code goes ahead with a call when its PreToolUse hook exits with anything but 2,
    # so the check fails closed: an event it can't read, or an error, refuses the call.
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise TypeError("the event is not an object")
        run_dir = Path(event.get("cwd") or ".")
        kit = Path(__file__).resolve().parent.parent
        if argv[1] == "record":
            record(event, run_dir, kit)
            return 0
        why = check(event, run_dir)
    except Exception as exc:  # noqa: BLE001 - any failure is a refusal, said as such
        if argv[1] == "record":
            print(f"egress record failed: {type(exc).__name__}", file=sys.stderr)
            return 1
        print(f"the egress check failed ({type(exc).__name__}), so this call is refused", file=sys.stderr)
        return 2
    if why is None:
        return 0
    print(why + "." + GUIDANCE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
