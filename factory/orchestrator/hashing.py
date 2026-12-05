"""The staleness hash of an issue (`input_hash` on the board's assess and work items)."""

import hashlib
import json
from collections.abc import Iterable


def input_hash(
    *,
    title: str,
    body: str,
    is_open: bool,
    parked: bool,
    sub_issues: Iterable[str],
    work_docs: Iterable[tuple[str, str]],
) -> str:
    """Issue facts only: items, PRs and comments each have their own trigger.

    `sub_issues` are `owner/repo#number`; `work_docs` are (file name, blob SHA) on the
    default branch. Neither's order matters.
    """
    facts = {
        "v": 1,
        "title": title,
        "body": body,
        "open": is_open,
        "parked": parked,
        "sub_issues": sorted(sub_issues),
        "work_docs": sorted(list(doc) for doc in work_docs),
    }
    text = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()
