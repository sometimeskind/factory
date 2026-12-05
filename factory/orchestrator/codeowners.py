"""Which changed paths a repo's CODEOWNERS file owns: the reconciler's "code-owned path" test.

The part of GitHub's CODEOWNERS grammar the eight repos use, and a little more: a leading `/`
anchors a pattern at the root, a trailing `/` makes it a directory, `*` stays inside one path
segment, `**` crosses them, and a pattern with no slash matches at any depth. The last pattern
that matches a path decides, and a pattern with no owner takes the owners away.
"""

import re


def _regex(pattern: str) -> re.Pattern:
    anchored = pattern.startswith("/")
    directory = pattern.endswith("/")
    core = pattern.strip("/")
    out = []
    index = 0
    while index < len(core):
        if core.startswith("**", index):
            out.append(".*")
            index += 2
        elif core[index] == "*":
            out.append("[^/]*")
            index += 1
        elif core[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(core[index]))
            index += 1
    # A pattern with a slash inside is relative to the root even without a leading one.
    start = "" if anchored or "/" in core else "(?:.*/)?"
    # A directory owns what is under it; a file pattern also owns a directory of that name.
    end = "/.*" if directory else "(?:/.*)?"
    return re.compile(f"{start}{''.join(out)}{end}")


def rules(text: str) -> list[tuple[str, re.Pattern, bool]]:
    """(pattern, its regex, whether it names an owner) for each line, in file order."""
    found = []
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words:
            found.append((words[0], _regex(words[0]), len(words) > 1))
    return found


def owned(text: str, paths: tuple[str, ...]) -> list[str]:
    """The patterns that own at least one of the paths, in file order."""
    table = rules(text)
    hit = set()
    for path in paths:
        last = next(((pattern, has_owner) for pattern, regex, has_owner in reversed(table) if regex.fullmatch(path)), None)
        if last is not None and last[1]:
            hit.add(last[0])
    return [pattern for pattern, _, _ in table if pattern in hit]
