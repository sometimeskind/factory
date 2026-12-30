"""`gh` in a replayed run (homelab#3107): answers from the golden case, and from nothing else.

`replay.py` copies this file to the run's `bin/gh`, first on its PATH, with `state.json` beside
it: the case's issues and pull requests. It reaches no network and holds no token. It covers
what the assess role allows, and what `roles/assess/issue.py` calls to write: a write changes
`state.json`, so a later read shows it.

Every call is a line of `calls.jsonl` beside it. A call this script can't answer fails and is
logged as `gap`: a run that was refused a read real `gh` would have answered was judged on less
than the case holds, and the report counts those.

Standard library only: it runs alone, as a program.
"""

import fcntl
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
# Flags that take a value, by their long name; short names are per command, as gh's are.
VALUED = {
    "repo", "json", "jq", "search", "state", "limit", "label", "author", "body", "body-file", "title",
    "reason", "add-label", "remove-label", "head", "base", "method", "field", "commit", "branch",
    "workflow", "status", "job",
}  # fmt: skip
PLAIN = {"comments", "name-only", "patch", "log", "log-failed", "verbose", "exit-status"}
SHORT = {"R": "repo", "q": "jq", "S": "search", "s": "state", "L": "limit", "l": "label", "A": "author", "X": "method"}
SHORT_FOR = {
    ("issue", "view"): {"c": "comments"},
    ("pr", "view"): {"c": "comments"},
    ("run", "list"): {"c": "commit", "b": "branch", "w": "workflow"},
    ("api",): {"F": "field", "f": "field"},
}


class Gap(Exception):
    """A call the replay can't answer."""


class Failed(Exception):
    """A call real gh would have refused as well."""


def parse(words: list[str], command: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
    short, given, flags = SHORT | SHORT_FOR.get(command, {}), [], {}
    words = list(words)
    while words:
        word = words.pop(0)
        if not word.startswith("-") or word == "-":
            given.append(word)
            continue
        name, eq, value = word.lstrip("-").partition("=")
        if not word.startswith("--"):
            name, attached = short.get(word[1], word[1:]), word[2:].removeprefix("=")
            eq, value = bool(attached), attached
        if name in VALUED:
            if not eq:
                if not words:
                    raise Failed(f"flag needs an argument: {word}")
                value = words.pop(0)
            flags[name] = value
        elif name in PLAIN:
            flags[name] = "true"
        else:
            raise Gap(f"no flag {word} here")
    return given, flags


def _login(name: str) -> dict[str, Any]:
    return {"login": name, "is_bot": name.startswith("app/")}


def _comments(entry: dict[str, Any], url: str) -> list[dict[str, Any]]:
    return [
        {"author": _login(c["author"]), "authorAssociation": "NONE", "body": c["body"], "createdAt": c["created_at"], "url": f"{url}#issuecomment-{c['id']}"}
        for c in entry["comments"]
    ]


def _brief(entry: dict[str, Any]) -> dict[str, Any]:
    return {"number": entry["number"], "title": entry["title"], "state": entry["state"].upper(), "url": _url(entry, "issues")}


def _url(entry: dict[str, Any], kind: str) -> str:
    return f"https://github.com/{entry['repo']}/{kind}/{entry['number']}"


def _updated(entry: dict[str, Any]) -> str:
    times = [entry["created_at"], entry.get("closed_at"), entry.get("merged_at"), *(c["created_at"] for c in entry["comments"])]
    return max(time for time in times if time)


def issue_json(entry: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    near = [other for other in state["issues"] if other["repo"] == entry["repo"]]
    children = [_brief(other) for other in near if other.get("parent") == entry["number"]]
    parent = next((_brief(other) for other in near if other["number"] == entry.get("parent")), None)
    return {
        "number": entry["number"], "title": entry["title"], "body": entry["body"], "url": _url(entry, "issues"),
        "state": entry["state"].upper(), "closed": entry["state"] == "closed",
        "stateReason": (entry.get("state_reason") or "").upper(),
        "labels": [{"name": name} for name in entry["labels"]], "author": _login(entry["author"]),
        "createdAt": entry["created_at"], "closedAt": entry.get("closed_at"), "updatedAt": _updated(entry),
        "comments": _comments(entry, _url(entry, "issues")), "assignees": [], "milestone": None, "projectItems": [],
        "parent": parent, "subIssues": {"nodes": children, "totalCount": len(children)},
        "subIssuesSummary": {"total": len(children), "completed": sum(child["state"] == "CLOSED" for child in children)},
        "closedByPullRequestsReferences": [],
    }  # fmt: skip


def pr_json(entry: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    merged, head = entry["state"] == "merged", state["heads"].get(entry["repo"], "")
    return {
        "number": entry["number"], "title": entry["title"], "body": entry["body"], "url": _url(entry, "pull"),
        "state": entry["state"].upper(), "isDraft": entry["draft"], "closed": entry["state"] != "open",
        "labels": [{"name": name} for name in entry["labels"]], "author": _login(entry["author"]),
        "createdAt": entry["created_at"], "mergedAt": entry.get("merged_at"), "closedAt": entry.get("merged_at"),
        "updatedAt": _updated(entry), "comments": _comments(entry, _url(entry, "pull")),
        "headRefName": entry["branch"], "headRefOid": entry["head"], "baseRefName": "trunk",
        # The clone's one commit holds every merged change.
        "mergeCommit": {"oid": head} if merged else None, "mergeable": "UNKNOWN" if merged else "MERGEABLE",
        "files": [{"path": path} for path in entry["files"]], "changedFiles": len(entry["files"]), "commits": [],
        "reviews": [], "latestReviews": [], "reviewRequests": [], "reviewDecision": "", "statusCheckRollup": [],
        "assignees": [], "closingIssuesReferences": [],
    }  # fmt: skip


SHAPES = {"issue": issue_json, "pr": pr_json}


def jq(value: Any, program: str) -> str:
    done = subprocess.run(["jq", "-r", program], input=json.dumps(value), capture_output=True, text=True, check=False)
    if done.returncode:
        raise Failed(f"failed to parse jq expression: {done.stderr.strip()[:300]}")
    return done.stdout.rstrip("\n")


def as_json(shown: Any, flags: dict[str, str]) -> str:
    """The `--json` fields of one entry or of a list, through `--jq` when it is given."""
    fields = [name for name in flags["json"].split(",") if name]

    def picked(entry: dict[str, Any]) -> dict[str, Any]:
        if unknown := [name for name in fields if name not in entry]:
            raise Gap(f"no JSON field {', '.join(unknown)} here; there are: {', '.join(sorted(entry))}")
        return {name: entry[name] for name in fields}

    value = [picked(entry) for entry in shown] if isinstance(shown, list) else picked(shown)
    return jq(value, flags["jq"]) if "jq" in flags else json.dumps(value)


def find(state: dict[str, Any], kind: str, given: list[str], flags: dict[str, str]) -> dict[str, Any]:
    if len(given) != 1:
        raise Failed("accepts 1 arg")
    url = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/([0-9]+)(?:#.*)?", given[0])
    repo, number = (url[1], url[2]) if url else (flags.get("repo"), given[0].lstrip("#"))
    if not repo:
        raise Failed("not a git repository: name one with --repo")
    entries = state["issues"] + state["prs"] if kind == "issue" else state["prs"]
    for entry in entries:
        if entry["repo"] == repo and str(entry["number"]) == number:
            return entry
    raise Failed(f"Could not resolve to an issue or pull request with the number of {number}. (repository.{kind})")


def view(state: dict[str, Any], kind: str, given: list[str], flags: dict[str, str]) -> str:
    entry = find(state, kind, given, flags)
    # `gh issue view` of a pull request shows it, as GitHub counts it among the issues.
    shown = SHAPES["pr" if "branch" in entry else "issue"](entry, state)
    if "json" in flags:
        return as_json(shown, flags)
    if "comments" in flags:
        # Not on a terminal, gh prints the comments alone.
        parts = [f"author:\t{c['author']['login']}\nassociation:\tnone\nedited:\tfalse\nstatus:\tnone\n--\n{c['body']}\n--" for c in shown["comments"]]
        return "\n".join(parts)
    rows = [
        ("title", shown["title"]), ("state", shown["state"]), ("author", shown["author"]["login"]),
        ("labels", ", ".join(label["name"] for label in shown["labels"])), ("comments", len(shown["comments"])),
        ("assignees", ""), ("projects", ""), ("milestone", ""), ("number", shown["number"]),
    ]  # fmt: skip
    if kind == "issue" and "parent" in shown:
        rows += [("parent", shown["parent"]["number"] if shown["parent"] else ""), ("sub-issues", shown["subIssues"]["totalCount"])]
    return "\n".join(f"{name}:\t{value}" for name, value in rows) + f"\n--\n{shown['body']}"


def matches(entry: dict[str, Any], query: str) -> bool:
    """GitHub's search, as far as the role uses it: words and quoted phrases, all of which the
    title, body or comments hold, and the qualifiers of state and place."""
    if re.search(r"\b(OR|NOT)\b|[()]", re.sub(r'"[^"]*"', "", query)):
        raise Gap("no OR, NOT or brackets in a search here")
    places, words, states = set(), [], set()
    for term in re.findall(r'-?[a-z-]+:"[^"]*"|"[^"]*"|\S+', query):
        name, colon, value = term.partition(":")
        value = value.strip('"')
        if term.startswith('"') or not colon or not re.fullmatch(r"-?[a-z-]+", name):
            words.append(term.strip('"').casefold())
        elif name == "in":
            places |= set(value.split(","))
        elif name in ("is", "state") and value in ("open", "closed", "merged"):
            states.add(value)
        elif name in ("is", "type") and value in ("issue", "pr"):
            continue
        elif name == "repo":
            if entry["repo"] != value:
                return False
        elif name == "label":
            if value not in entry["labels"]:
                return False
        elif name == "no" and value == "parent-issue":
            if entry.get("parent"):
                return False
        else:
            raise Gap(f"no search qualifier {name}: here")
    now = {entry["state"], "closed" if entry["state"] == "merged" else entry["state"]}
    if states and not states & now:
        return False
    texts = {"title": entry["title"], "body": entry["body"], "comments": "\n".join(c["body"] for c in entry["comments"])}
    text = "\n".join(value for name, value in texts.items() if not places or name in places).casefold()
    return all(re.search(rf"(?<!\w){re.escape(word.strip('#.,'))}(?!\w)", text) for word in words if word.strip("#.,") and word != "and")


def listed(state: dict[str, Any], kind: str, given: list[str], flags: dict[str, str]) -> str:
    if given:
        raise Failed(f"unknown argument {given[0]!r}")
    if "repo" not in flags:
        raise Failed("not a git repository: name one with --repo")
    wanted, query = flags.get("state", "open").lower(), flags.get("search", "")
    if re.search(r"\b(is|state):(open|closed|merged)\b", query) and "state" not in flags:
        wanted = "all"
    found = []
    for entry in sorted(state["issues" if kind == "issue" else "prs"], key=lambda e: e["created_at"], reverse=True):
        inside = wanted == "all" or entry["state"] == wanted or (wanted == "closed" and entry["state"] == "merged")
        if entry["repo"] != flags["repo"] or not inside or not matches(entry, query):
            continue
        if flags.get("head", entry.get("branch")) != entry.get("branch") or flags.get("author", entry["author"]) != entry["author"]:
            continue
        if "label" in flags and not set(flags["label"].split(",")) <= set(entry["labels"]):
            continue
        found.append(SHAPES[kind](entry, state))
    found = found[: int(flags.get("limit", "30"))]
    if "json" in flags:
        return as_json(found, flags)
    if kind == "issue":
        return "\n".join(f"{e['number']}\t{e['state']}\t{e['title']}\t{', '.join(l['name'] for l in e['labels'])}\t{e['updatedAt']}" for e in found)
    return "\n".join(f"{e['number']}\t{e['title']}\t{e['headRefName']}\t{'DRAFT' if e['isDraft'] else e['state']}\t{e['createdAt']}" for e in found)


def diff(state: dict[str, Any], given: list[str], flags: dict[str, str]) -> str:
    entry = find(state, "pr", given, flags)
    if "name-only" in flags:
        return "\n".join(entry["files"])
    if not entry.get("diff"):
        raise Failed(f"the diff of #{entry['number']} is not available; it changed {', '.join(entry['files'])}")
    return entry["diff"].strip("\n")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(flags: dict[str, str]) -> str:
    return Path(flags["body-file"]).read_text() if "body-file" in flags else flags.get("body", "")


def edit(state: dict[str, Any], given: list[str], flags: dict[str, str]) -> tuple[str, str]:
    entry = find(state, "issue", given, flags)
    if "body" in flags or "body-file" in flags:
        entry["body"] = _text(flags)
        return "revise", _url(entry, "issues")
    gone = set(flags.get("remove-label", "").split(","))
    added = [name for name in flags.get("add-label", "").split(",") if name and name not in entry["labels"]]
    entry["labels"] = [name for name in entry["labels"] if name not in gone] + added
    return "label", _url(entry, "issues")


def comment(state: dict[str, Any], given: list[str], flags: dict[str, str]) -> tuple[str, str]:
    entry = find(state, "issue", given, flags)
    state["last_id"] += 1
    entry["comments"].append({"id": state["last_id"], "author": "app/sometimeskind-pilot", "body": _text(flags), "created_at": _now()})
    return "comment", f"{_url(entry, 'issues')}#issuecomment-{state['last_id']}"


def close(state: dict[str, Any], given: list[str], flags: dict[str, str]) -> tuple[str, str]:
    entry = find(state, "issue", given, flags)
    reason = flags.get("reason", "completed").replace(" ", "_")
    entry.update(state="closed", state_reason=reason, closed_at=_now())
    return "close" if reason == "completed" else "close-not-planned", ""


def create(state: dict[str, Any], given: list[str], flags: dict[str, str]) -> tuple[str, str]:
    number = max(entry["number"] for entry in state["issues"] + state["prs"]) + 1
    entry = {
        "repo": flags["repo"], "number": number, "title": flags["title"], "body": _text(flags), "state": "open",
        "labels": [], "author": "app/sometimeskind-pilot", "created_at": _now(), "comments": [],
    }  # fmt: skip
    state["issues"].append(entry)
    return "file", _url(entry, "issues")


def api(state: dict[str, Any], given: list[str], flags: dict[str, str]) -> tuple[str, str]:
    """The two calls that link a sub-issue. An issue's ID here is its number."""
    path = given[0] if len(given) == 1 else ""
    read = re.fullmatch(r"repos/([^/]+/[^/]+)/issues/([0-9]+)", path)
    link = re.fullmatch(r"repos/([^/]+/[^/]+)/issues/([0-9]+)/sub_issues", path)
    if read and "method" not in flags and flags.get("jq") == ".id":
        return "", str(find(state, "issue", [read[2]], {"repo": read[1]})["number"])
    child = re.fullmatch(r"sub_issue_id=([0-9]+)", flags.get("field", ""))
    if link and flags.get("method") == "POST" and child:
        find(state, "issue", [child[1]], {"repo": link[1]})["parent"] = int(link[2])
        return "link", "{}"
    raise Gap("no such API call here")


WRITES = {("issue", "edit"): edit, ("issue", "comment"): comment, ("issue", "close"): close, ("issue", "create"): create}


def answer(argv: list[str], state: dict[str, Any]) -> tuple[str, str]:
    """What the call did ("" for a read) and what it prints. A write changes `state`."""
    command = tuple(argv[:2])
    if argv[:1] == ["api"]:
        return api(state, *parse(argv[1:], ("api",)))
    given, flags = parse(argv[2:], command)
    if command in WRITES:
        return WRITES[command](state, given, flags)
    if command in (("issue", "view"), ("pr", "view")):
        return "", view(state, command[0], given, flags)
    if command in (("issue", "list"), ("pr", "list")):
        return "", listed(state, command[0], given, flags)
    if command == ("pr", "diff"):
        return "", diff(state, given, flags)
    if command == ("run", "list"):
        # A case holds no CI run.
        return "", as_json([], flags) if "json" in flags else ""
    raise Gap(f"no `gh {' '.join(command)}` here")


def main(argv: list[str], here: Path = HERE) -> int:
    with (here / "calls.jsonl").open("a") as log:
        # Calls can come in parallel: one at a time from here to the end.
        fcntl.flock(log, fcntl.LOCK_EX)
        state = json.loads((here / "state.json").read_text())
        call: dict[str, Any] = {"argv": argv, "did": "", "gap": False, "failed": False}
        try:
            call["did"], said = answer(argv, state)
            (here / "state.json").write_text(json.dumps(state))
            print(said)
        except (Gap, Failed, KeyError, ValueError, OSError) as exc:
            call["gap"], call["failed"], call["why"] = not isinstance(exc, Failed), True, str(exc)[:300]
            print(exc, file=sys.stderr)
        log.write(json.dumps(call) + "\n")
    return 1 if call["failed"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
