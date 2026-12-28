"""The self-stop's match (#3475, #3697): a page in a namespace soon after the factory merged
a change that deploys there is recorded on the page as a lead, for the run working it. A page
never pauses the factory: the operator can't be counted on to answer one at any hour, and a
pause that waits for them can do more harm than the alert. The run decides, after diagnosis,
whether the merge caused the page (work/3696-incident-stage.md, Decisions, 2026-12-09), and an
incident run that names it as the cause has the runner pause the factory (homelab#4678).

`decide` is pure, like the reconciler's other halves: the read's PRs, the board's items and
the routes from the checkout's manifests in, actions out. The rule:

- **A page** is an alert-born `assess` or `incident` item (homelab#4070: the board's setting
  picks the stage; the board's Alertmanager hook, #3472: subject
  type `alert`, `fields.alert.labels` with `alertname`, `namespace` and `severity`), as the
  board lists it. Its time is the item's `created_at`. One without a `namespace` label is in
  no namespace and matches nothing. Only an open page takes a lead: the board leaves a closed
  item as it is.
- **A factory merge** is a merged PR of the issue repo (homelab, the repo whose manifests are
  read) with a `merge` item on its last head that was not superseded: open, or closed as
  done. The reconciler writes that item only for a PR the merge script may merge, and closes
  it as done when GitHub shows the merge. A PR the operator merged by hand while its item
  was open counts too: the board can't tell the two apart.
- **Where it deploys**: each changed path under `kubernetes/` goes to the destination
  namespace of the Argo CD Application it belongs to (`routes`): an Application's own
  manifest file, or the directory one of its homelab sources reads (the ApplicationSet's
  list elements included), the longest that matches. The root Application reads all of
  `kubernetes/`, so a path no other one claims is its namespace's. A Markdown file deploys
  nothing. The manifests are the checkout's, the tick's own trunk, not the PR's.
- A page **within `WINDOW` (two hours) after the merge**, in one of those namespaces, gets
  the merge as a lead: the board's `record_lead` (factory-board, homelab#3697) appends the
  PR, its merge time and the namespace to the item, which the run reads under `leads`. Once
  per page and PR: while the item lists a lead on the PR, nothing is written again. A page
  may get more than one lead, one per matching merge.
- **An apply** (homelab#4571): a PR under one of the issue repo's `cluster_applied` prefixes
  goes live by the operator's hand, maybe days after its merge. Its `terraform-apply` item
  (`fields.pr`, `fields.module`), closed as done within `WINDOW` before the page, makes the PR
  a lead, whoever merged it. An open, rejected or superseded one doesn't, and neither does
  one of a `hand_applied` module, which deploys into no namespace. A path under `talos/` is a
  lead on every page with a namespace, one under `helm/` in its chart's (`HELM_NAMESPACES`),
  one under `kubernetes/` as above; a Markdown file counts for nothing.

The lead's time, its `merged_at`, is GitHub's merge time, not a go-live time (the operator,
2026-12-05), except for a lead by an apply: there it is the item's close. When both rules
match one page, the PR is listed once, with the apply's time. A page written after the
apply but before the operator marks the item done gets no lead by it.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Config
from .github import PullRequest
from .reconciler import Action

# How long after a factory merge, or an apply's Done, a page in its namespace has it as a lead.
WINDOW = timedelta(hours=2)
# The machine config: a change to it can reach every namespace.
TALOS = "talos/"
# The values talos/ renders into inline manifests, each file with the namespace homelab's
# talos/locals.tf renders its chart into. A values file that isn't here is no lead: a new
# chart's is added with it.
HELM_NAMESPACES = {"helm/argocd-values.yaml": "argocd", "helm/cilium-values.yaml": "kube-system"}


def homelab_checkout(environ: Mapping[str, str]) -> Path:
    """The homelab checkout whose manifests say where a merged path deploys. The tick
    (homelab's ucore/factory/factory-tick.sh) keeps one on homelab's trunk and names it in
    FACTORY_HOMELAB_CHECKOUT, since the program runs from its own repo (homelab#3254);
    without it, the tree this program sits in, which in homelab is homelab itself."""
    return Path(environ.get("FACTORY_HOMELAB_CHECKOUT") or Path(__file__).resolve().parents[2])


CHECKOUT = homelab_checkout(os.environ)
# The directory whose paths deploy through Argo CD, and the repo its Applications read.
MANIFESTS = "kubernetes"
HOMELAB_URL = re.compile(r"(?:git@github\.com:|https://github\.com/)sometimeskind/homelab(?:\.git)?/?")
# An ApplicationSet template's placeholder, `{{.name}}` (goTemplate) or `{{name}}`.
PLACEHOLDER = re.compile(r"\{\{\s*\.?([A-Za-z0-9_-]+)\s*\}\}")


@dataclass(frozen=True)
class Route:
    """A changed path at `prefix` deploys to `namespace`. A prefix that ends in `/` is a
    directory; any other is one file's path."""

    prefix: str
    namespace: str


# --- the manifests ---


class _Unreadable(Exception):
    """A manifest this reader does not follow: its file is left out of the routes."""


def _documents(text: str) -> list[list[tuple[int, str]]]:
    """Each YAML document as its lines: (indent, content), with blank and comment lines left
    out. A block scalar's own lines are kept: `_Reader` skips them by their indent."""
    documents: list[list[tuple[int, str]]] = [[]]
    for raw in text.splitlines():
        if raw.rstrip() in ("---", "...") or raw.startswith("--- "):
            documents.append([])
            continue
        content = raw.strip()
        if not content or content.startswith("#"):
            continue
        documents[-1].append((len(raw) - len(raw.lstrip(" ")), content))
    return [lines for lines in documents if lines]


def _is_item(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def _entry(content: str) -> tuple[str, str] | None:
    """`key: value` split at its colon, or None when the line is no mapping entry."""
    if content[0] in "{[":
        return None
    if content[0] in "\"'":
        close = content.find(content[0], 1)
        if close < 0:
            return None
        tail = content[close + 1 :]
        if tail == ":" or tail.startswith(": "):
            return content[1:close], tail[1:].strip()
        return None
    for index, char in enumerate(content):
        if char == ":" and (index + 1 == len(content) or content[index + 1] == " "):
            return content[:index].rstrip(), content[index + 1 :].strip()
        if char == "#" and index > 0 and content[index - 1] == " ":
            return None
    return None


def _scalar(text: str) -> str:
    """A plain or quoted scalar as a string; a plain one's trailing comment is cut."""
    if text[0] == "'":
        found, index = [], 1
        while index < len(text):
            if text[index] == "'":
                if text[index + 1 : index + 2] == "'":
                    found.append("'")
                    index += 2
                    continue
                return "".join(found)
            found.append(text[index])
            index += 1
        return text
    if text[0] == '"':
        found, index = [], 1
        while index < len(text):
            if text[index] == "\\" and index + 1 < len(text):
                found.append(text[index + 1])
                index += 2
                continue
            if text[index] == '"':
                return "".join(found)
            found.append(text[index])
            index += 1
        return text
    cut = text.find(" #")
    return text[:cut].rstrip() if cut >= 0 else text


class _Reader:
    """Block mappings, block sequences and scalars: what an Argo CD manifest uses. A block
    scalar (`|`, `>`) is read as an empty string, so a Helm `values: |` hides nothing in it.
    Anything else it doesn't follow raises `_Unreadable`."""

    def __init__(self, lines: list[tuple[int, str]]):
        self.lines, self.i = list(lines), 0

    def document(self) -> Any:
        found = self.node(0)
        if self.i != len(self.lines):
            raise _Unreadable("lines left over")
        return found

    def node(self, indent: int) -> Any:
        if self.i >= len(self.lines) or self.lines[self.i][0] < indent:
            return None
        at, content = self.lines[self.i]
        if _is_item(content):
            return self.sequence(at)
        if _entry(content) is None:
            self.i += 1
            return self.value(content, at)
        return self.mapping(at)

    def mapping(self, indent: int) -> dict[str, Any]:
        found: dict[str, Any] = {}
        while self.i < len(self.lines):
            at, content = self.lines[self.i]
            if at > indent:
                raise _Unreadable("an entry indented deeper than its mapping")
            if at < indent or _is_item(content):
                break
            entry = _entry(content)
            if entry is None:
                raise _Unreadable("a line in a mapping that is no entry")
            key, text = entry
            self.i += 1
            found[key] = self.value(text, indent, same_indent_sequence=True)
        return found

    def sequence(self, indent: int) -> list[Any]:
        found: list[Any] = []
        while self.i < len(self.lines):
            at, content = self.lines[self.i]
            if at > indent:
                raise _Unreadable("an item indented deeper than its sequence")
            if at < indent or not _is_item(content):
                break
            rest = content[1:].lstrip(" ")
            column = at + len(content) - len(rest)
            if rest and (_is_item(rest) or _entry(rest) is not None):
                # `- key: value` or `- - item`: a node whose lines sit at the column of `rest`.
                self.lines[self.i] = (column, rest)
                found.append(self.node(column))
            else:
                self.i += 1
                found.append(self.value(rest, indent))
        return found

    def value(self, text: str, indent: int, *, same_indent_sequence: bool = False) -> Any:
        """The value of an entry or an item on a line at `indent`, `text` being what follows its
        colon or dash. A mapping's value may be a sequence at the mapping's own indent."""
        if text == "":
            if self.i < len(self.lines):
                at, content = self.lines[self.i]
                if at > indent:
                    return self.node(at)
                if same_indent_sequence and at == indent and _is_item(content):
                    return self.sequence(at)
            return None
        # A block scalar's lines, or a plain scalar's continuation lines, are deeper.
        while self.i < len(self.lines) and self.lines[self.i][0] > indent:
            self.i += 1
        if text[0] in "|>":
            return ""
        return _scalar(text)


def _get(node: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _sources(spec: Any) -> list[dict[str, Any]]:
    """An Application spec's sources: `source`, and each of `sources`."""
    found = [_get(spec, "source")]
    many = _get(spec, "sources")
    if isinstance(many, list):
        found += many
    return [source for source in found if isinstance(source, dict)]


def _homelab_dirs(spec: Any) -> list[str]:
    """The checkout's directories an Application spec's sources read, as `path` writes them."""
    return [
        source["path"]
        for source in _sources(spec)
        if isinstance(source.get("path"), str) and isinstance(source.get("repoURL"), str) and HOMELAB_URL.fullmatch(source["repoURL"])
    ]


def _fill(text: str, element: dict[str, Any]) -> str | None:
    """An ApplicationSet template's string with a list element's values in; None when the
    element lacks one."""
    missing = [name for name in PLACEHOLDER.findall(text) if not isinstance(element.get(name), str)]
    if missing:
        return None
    return PLACEHOLDER.sub(lambda match: element[match.group(1)], text)


def _dir_route(path: str, namespace: Any) -> Route | None:
    if not isinstance(namespace, str) or not namespace or "{{" in namespace or "{{" in path:
        return None
    return Route(path.strip("/") + "/", namespace)


def _document_routes(document: Any, where: str) -> list[Route]:
    """The routes one manifest document gives, `where` being its file's path in the checkout."""
    kind = _get(document, "kind")
    spec = _get(document, "spec")
    found: list[Route | None] = []
    if kind == "Application":
        namespace = _get(spec, "destination", "namespace")
        if isinstance(namespace, str) and namespace:
            # The Application's own manifest: a change to it deploys to its destination.
            found.append(Route(where, namespace))
        found += [_dir_route(path, namespace) for path in _homelab_dirs(spec)]
    elif kind == "ApplicationSet":
        template = _get(spec, "template", "spec")
        namespace = _get(template, "destination", "namespace")
        generators = _get(spec, "generators")
        for generator in generators if isinstance(generators, list) else []:
            elements = _get(generator, "list", "elements")
            for element in elements if isinstance(elements, list) else []:
                if not isinstance(element, dict) or not isinstance(namespace, str):
                    continue
                for path in _homelab_dirs(template):
                    filled, there = _fill(path, element), _fill(namespace, element)
                    if filled is not None and there is not None:
                        found.append(_dir_route(filled, there))
    return [route for route in found if route is not None]


def routes(checkout: Path = CHECKOUT) -> tuple[Route, ...]:
    """Every route the checkout's Argo CD manifests under `kubernetes/` give. A file this
    reader doesn't follow is left out, and a checkout without the directory gives none."""
    base = checkout / MANIFESTS
    if not base.is_dir():
        return ()
    found: list[Route] = []
    for path in sorted([*base.rglob("*.yaml"), *base.rglob("*.yml")]):
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        if "argoproj.io" not in text:
            continue
        where = path.relative_to(checkout).as_posix()
        for lines in _documents(text):
            try:
                document = _Reader(lines).document()
            except (_Unreadable, IndexError, RecursionError):
                # A manifest this reader gets wrong must not fail the tick: it is left out.
                continue
            found += _document_routes(document, where)
    return tuple(found)


def namespaces_of(path: str, known: tuple[Route, ...]) -> frozenset[str]:
    """The namespaces a changed path deploys to: those of the longest routes that match it
    (one file may hold more than one Application). Empty for a path outside `kubernetes/`, a
    Markdown file, or one no route claims."""
    if not path.startswith(MANIFESTS + "/") or path.endswith(".md"):
        return frozenset()
    hits = [route for route in known if path == route.prefix or (route.prefix.endswith("/") and path.startswith(route.prefix))]
    longest = max((len(route.prefix) for route in hits), default=0)
    return frozenset(route.namespace for route in hits if len(route.prefix) == longest)


# --- the decision ---


def _time(text: Any) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        found = datetime.fromisoformat(text)
    except ValueError:
        return None
    # GitHub's times are UTC with their offset; one without is read as UTC too.
    return found if found.tzinfo is not None else found.replace(tzinfo=UTC)


def pages(pipeline_items: list[dict[str, Any]]) -> list[tuple[datetime, str, dict[str, Any]]]:
    """The alert-born items with a namespace, of either stage that works a page, as (written at, namespace, item), the
    earliest first."""
    found = []
    for item in pipeline_items:
        fields = item.get("fields") or {}
        alert = fields.get("alert")
        if item.get("kind") not in ("assess", "incident") or not isinstance(alert, dict):
            continue
        labels = alert.get("labels") or {}
        namespace = labels.get("namespace") if isinstance(labels, dict) else None
        written = _time(item.get("created_at"))
        if isinstance(namespace, str) and namespace and written is not None:
            found.append((written, namespace, item))
    return sorted(found, key=lambda page: page[0])


def factory_merged(pr: PullRequest, pipeline_items: list[dict[str, Any]]) -> bool:
    """The PR merged with a `merge` item on its last head that was not superseded."""
    if pr.state != "merged" or pr.merged_at is None:
        return False
    for item in pipeline_items:
        fields = item.get("fields") or {}
        if (
            item.get("kind") == "merge"
            and (fields.get("repo"), fields.get("number"), fields.get("head_sha")) == (pr.repo, pr.number, pr.head_sha)
            and (item.get("open") or item.get("resolution") == "done")
        ):
            return True
    return False


def _leads(item: dict[str, Any]) -> set[tuple[Any, Any]]:
    """The PRs the board lists as the item's leads, as (repo, number)."""
    leads = item.get("leads")
    return {(lead.get("repo"), lead.get("number")) for lead in leads if isinstance(lead, dict)} if isinstance(leads, list) else set()


def _open_pages(pipeline_items: list[dict[str, Any]]) -> list[tuple[datetime, str, dict[str, Any]]]:
    return [page for page in pages(pipeline_items) if page[2].get("open")]


def _applies(pipeline_items: list[dict[str, Any]], cfg: Config) -> dict[tuple[str, int], list[datetime]]:
    """When each PR of the issue repo was applied: the closes of its `terraform-apply` items
    that closed as done, for the modules whose change the cluster shows (`cluster_applied`)."""
    modules = {module for repo in cfg.repos if repo.name == cfg.issue_repo for _, module in repo.cluster_applied}
    found: dict[tuple[str, int], list[datetime]] = {}
    for item in pipeline_items:
        fields = item.get("fields") or {}
        if item.get("kind") != "terraform-apply" or item.get("open") or item.get("resolution") != "done" or fields.get("module") not in modules:
            continue
        named, closed = fields.get("pr"), _time(item.get("closed_at"))
        if closed is not None and isinstance(named, dict) and named.get("repo") == cfg.issue_repo and type(named.get("number")) is int:
            found.setdefault((named["repo"], named["number"]), []).append(closed)
    return found


def _live(times: list[datetime], written: datetime) -> datetime | None:
    """The latest of `times` that a page written at `written` came within `WINDOW` after."""
    return max((at for at in times if at <= written <= at + WINDOW), default=None)


def to_read(prs: list[PullRequest], pipeline_items: list[dict[str, Any]], cfg: Config) -> list[tuple[str, int]]:
    """The PRs whose apply may be a lead on an open page and that the pass's read lacks, each
    once: a PR may be applied after it left the read's window (`closed_lookback`). A page that
    lists the PR already asks for nothing."""
    have = {(pr.repo, pr.number) for pr in prs}
    applies = _applies(pipeline_items, cfg)
    wanted = {
        ref
        for written, _, item in _open_pages(pipeline_items)
        for ref, times in applies.items()
        if ref not in _leads(item) and _live(times, written) is not None
    }
    return sorted(wanted - have)


def decide(
    prs: list[PullRequest],
    pipeline_items: list[dict[str, Any]],
    known_routes: tuple[Route, ...],
    cfg: Config,
) -> list[Action]:
    """A `lead` action for each open page and each PR that went live in its namespace within
    `WINDOW` before it, by a factory merge or by the operator's apply, unless the page lists
    that PR already."""
    open_pages = _open_pages(pipeline_items)
    if not open_pages:
        return []
    applies = _applies(pipeline_items, cfg)
    changes = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        if pr.repo != cfg.issue_repo or pr.state != "merged":
            continue
        merges = [pr.merged_at] if pr.merged_at is not None and factory_merged(pr, pipeline_items) else []
        applied = applies.get((pr.repo, pr.number), [])
        if not merges and not applied:
            continue
        synced = frozenset().union(*(namespaces_of(path, known_routes) for path in pr.files))
        charts = {HELM_NAMESPACES[path] for path in pr.files if path in HELM_NAMESPACES}
        everywhere = any(path.startswith(TALOS) and not path.endswith(".md") for path in pr.files)
        changes.append((pr, merges, applied, synced, charts, everywhere))
    actions = []
    for written, namespace, alert_item in open_pages:
        known = _leads(alert_item)
        group = alert_item.get("key") or alert_item.get("id") or "-"
        for pr, merges, applied, synced, charts, everywhere in changes:
            if (pr.repo, pr.number) in known:
                continue
            # The apply first: it is the later of the two, and the PR is listed once.
            why = "paged-after-apply"
            live = _live(applied, written) if everywhere or namespace in charts or namespace in synced else None
            if live is None:
                why = "paged-after-merge"
                live = _live(merges, written) if namespace in synced else None
            if live is None:
                continue
            # The board's lead has one time, `merged_at`: an apply's close goes there too.
            lead = {"repo": pr.repo, "number": pr.number, "merged_at": live.isoformat(), "namespaces": [namespace]}
            actions.append(
                Action("lead", pr.repo, pr.number, (why, group), subject="pr", head=pr.head_sha, item_id=alert_item["id"], item=lead)
            )
    return actions
