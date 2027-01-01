#!/usr/bin/env python3
"""room-brief: what a working room's issue is about, and its open board items, as Markdown.

A homelab room without an issue gets the operator's urgent items instead (homelab#4498); a room for
another repo without one gets nothing.

`room-session brief ROOM` runs it inside the room's container, and the lobby daemon puts the
output in the room's first message. It runs there because the room already has the GitHub login
and the board's session token: the daemon has neither, and needs neither for this.

The daemon's queue of `session` items (homelab#4872) asks two more things, in a pod that is no room
(queue-pod.yaml), through `room-session session-items` and `room-session may-start`:

  room-brief session-items  the open `session` items, newest first, as a JSON list
  room-brief may-start      exit 0 when a session may start now, 4 when the factory is paused or a
                            usage gate holds it, 1 when that can't be read

The text is cut from the issue, never written by a model. A half that can't be read says so, so
a board that is down never looks like a board with nothing open.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HOMELAB = "sometimeskind/homelab"
GH_TIMEOUT = 15
BOARD_TIMEOUT = 20
ABOUT_CHARS = 300
SUMMARY_CHARS = 200
MAX_ITEMS = 10

BOARD_LAUNCHER = "/usr/local/bin/factory-board-mcp"
GRAFANA_URL = "https://grafana.prins.id"
GRAFANA_TIMEOUT = 15
# may-start (homelab#4872): the dispatcher's gates that are about the Claude account, which rooms share.
# Its others are about the factory alone. It reports the first gate that stops it, and `start-limit`
# comes before these, so a usage gate behind that one isn't seen.
USAGE_GATES = ("usage-backoff", "usage-share", "own-share")
# The board keeps showing the last pass of a dispatcher that is down.
MAX_PASS_AGE = 30 * 60
HELD = 4

FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.MULTILINE | re.DOTALL)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
INTENT = re.compile(r"^#+\s*Intent\s*$", re.MULTILINE | re.IGNORECASE)
# A block that isn't prose: a heading, a table, a quote, an image or HTML, a rule.
NOT_PROSE = re.compile(r"#|\||>|!\[|<|-{3,}$|\*{3,}$")


def cut(text, limit):
    """One line of at most `limit` characters, cut after a sentence if one ends late enough."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    head = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", head)]
    if ends and ends[-1] >= limit // 3:
        return head[:ends[-1]]
    return head[:limit - 1].rsplit(" ", 1)[0] + "…"


def about(body):
    """The first paragraph of prose under the issue's Intent heading, or else of its body."""
    body = COMMENT.sub("", FENCE.sub("", (body or "").replace("\r\n", "\n")))
    intent = INTENT.search(body)
    for text in ([body[intent.end():]] if intent else []) + [body]:
        for block in re.split(r"\n\s*\n", text):
            # A heading may sit right on its paragraph.
            lines = [ln for ln in block.strip().splitlines() if not ln.lstrip().startswith("#")]
            prose = "\n".join(lines).strip()
            if prose and not NOT_PROSE.match(prose):
                return cut(prose, ABOUT_CHARS)
    return ""


def read_issue(repo, issue):
    res = subprocess.run(["gh", "issue", "view", str(issue), "--repo", repo,
                          "--json", "title,body,state,url"],
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
                         timeout=GH_TIMEOUT)
    return json.loads(res.stdout)


def issue_text(repo, issue, data):
    closed = "" if data["state"] == "OPEN" else f" ({data['state'].lower()})"
    text = f"**[{repo}#{issue}]({data['url']})**{closed}: {' '.join(data['title'].split())}"
    lead = about(data["body"])
    return f"{text}\n\n{lead}" if lead else text


def read_items(mcp_json, include_deferred=True):
    """The operator's open items, through the room's own board server."""
    server = json.loads(Path(mcp_json).read_text())["mcpServers"]["factory-board"]
    return ask_board(server, include_deferred)


def ask_board(server, include_deferred):
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "room-brief", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {
            "name": "list_items", "arguments": {"include_deferred": include_deferred}}},
    ]
    res = subprocess.run([server["command"], *server.get("args", [])],
                         input="".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n"
                                       for m in messages),
                         env={**os.environ, **server.get("env", {})},
                         capture_output=True, text=True, check=True, timeout=BOARD_TIMEOUT)
    for line in res.stdout.splitlines():
        answer = json.loads(line)
        if answer.get("id") != 2:
            continue
        if "error" in answer or answer["result"].get("isError"):
            raise ValueError("the board refused list_items")
        result = answer["result"]
        data = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        return data["items"]
    raise ValueError("no answer from the board")


def on_issue(item, repo, issue):
    ticket = (item.get("fields") or {}).get("ticket") or {}
    return (str(ticket.get("repo", "")).lower() == repo.lower()
            and ticket.get("number") == issue)


def ticket_name(item):
    """The item's issue: #12 in homelab, factory#12 elsewhere, or nothing."""
    ticket = (item.get("fields") or {}).get("ticket") or {}
    repo, number = str(ticket.get("repo") or ""), ticket.get("number")
    if not repo or not number:
        return ""
    return f"#{number}" if repo.lower() == HOMELAB else f"{repo.split('/')[-1]}#{number}"


def item_lines(items, urgent_list=False):
    """A line per item; in the list of urgent ones each names its issue, not that it is urgent."""
    lines = []
    for item in items[:MAX_ITEMS]:
        marks = [item["kind"]]
        if urgent_list:
            if ticket := ticket_name(item):
                marks.append(ticket)
        elif item.get("urgent"):
            marks.append("urgent")
        if item.get("deferred_until"):
            marks.append(f"deferred to {item['deferred_until'][:10]}")
        if item.get("waiting_on"):
            marks.append("waits on " + ", ".join(f"`{i}`" for i in item["waiting_on"]))
        lines.append(f"- `{item['id']}` ({', '.join(marks)}): "
                     f"{cut(item.get('summary') or '', SUMMARY_CHARS)}")
    if len(items) > MAX_ITEMS:
        lines.append(f"- and {len(items) - MAX_ITEMS} more")
    return lines


def items_text(items):
    if not items:
        return "No open board items."
    return "\n".join([f"Open board items ({len(items)}):", "", *item_lines(items)])


def urgent_text(items):
    urgent = [i for i in items if i.get("urgent")]
    if not urgent:
        return f"No urgent board items ({len(items)} open)."
    return "\n".join([f"Urgent board items ({len(urgent)} of {len(items)} open):", "",
                      *item_lines(urgent, urgent_list=True)])


def urgent_brief(mcp_json):
    try:
        return urgent_text(read_items(mcp_json, include_deferred=False))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        print(f"room-brief: board: {type(e).__name__}", file=sys.stderr)
        return "The board couldn't be read, so your urgent items aren't listed."


def brief(repo, issue, mcp_json):
    parts = []
    try:
        parts.append(issue_text(repo, issue, read_issue(repo, issue)))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        print(f"room-brief: issue: {type(e).__name__}", file=sys.stderr)
        parts.append(f"**{repo}#{issue}**: the issue couldn't be read.")
    try:
        parts.append(items_text([i for i in read_items(mcp_json) if on_issue(i, repo, issue)]))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        print(f"room-brief: board: {type(e).__name__}", file=sys.stderr)
        parts.append("The board couldn't be read, so its open items aren't listed.")
    return "\n\n".join(parts)


def session_items(items):
    """The `session` items a room can be started for, newest first: not deferred, and not waiting
    on another item."""
    ready = [i for i in items if i["kind"] == "session" and not i.get("deferred_until")
             and not i.get("waiting_on")]
    return [{"id": i["id"], "created": i["created_at"], "ticket": i["fields"].get("ticket"),
             "summary": i["summary"], "prompt": i["fields"]["prompt"],
             "closes_on": i.get("closes_on")}
            for i in sorted(ready, key=lambda i: i["created_at"], reverse=True)]


def print_session_items():
    try:
        items = ask_board({"command": BOARD_LAUNCHER}, include_deferred=False)
        text = json.dumps(session_items(items))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        print(f"room-brief: the board couldn't be read ({type(e).__name__})", file=sys.stderr)
        return 1
    print(text)
    return 0


def read_factory():
    """The board's gauges on the factory's pause and its dispatcher's last pass, from Prometheus
    through Grafana: (name, labels, value) each."""
    query = ('{__name__=~"factory_board_(paused|dispatch_decision|tick_status_timestamp_seconds)"}')
    request = urllib.request.Request(
        f"{GRAFANA_URL}/api/datasources/proxy/uid/prometheus/api/v1/query?"
        + urllib.parse.urlencode({"query": query}),
        headers={"Authorization": f"Bearer {os.environ['GRAFANA_SERVICE_ACCOUNT_TOKEN']}"})
    with urllib.request.urlopen(request, timeout=GRAFANA_TIMEOUT) as answer:
        series = json.load(answer)["data"]["result"]
    return [(s["metric"]["__name__"].removeprefix("factory_board_"), s["metric"],
             float(s["value"][1])) for s in series]


def held_by(gauges, now):
    """Why no session may start now, or None. Raises ValueError when the gauges don't say."""
    paused = [v for name, _, v in gauges if name == "paused"]
    passes = [v for name, _, v in gauges if name == "tick_status_timestamp_seconds"]
    gates = [labels.get("gate") for name, labels, v in gauges if name == "dispatch_decision" and v]
    if any(paused):
        return "the factory is paused"
    if not paused or not passes or not gates:
        raise ValueError("a gauge is missing")
    if now - max(passes) > MAX_PASS_AGE:
        raise ValueError("the dispatcher's last pass is too old")
    return next((f"the factory's gate {gate} is closed" for gate in USAGE_GATES if gate in gates),
                None)


def may_start():
    try:
        held = held_by(read_factory(), time.time())
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"room-brief: the factory's state couldn't be read ({type(e).__name__})",
              file=sys.stderr)
        return 1
    if held:
        print(f"room-brief: {held}", file=sys.stderr)
        return HELD
    return 0


def main(argv=()):
    if argv:
        return {"session-items": print_session_items, "may-start": may_start}[argv[0]]()
    issue, repo = os.environ.get("ROOM_ISSUE", ""), os.environ["ROOM_REPO"]
    if not issue and repo.lower() != HOMELAB:
        return 0
    room_dir = Path("/rooms") / os.environ["ROOM_ID"]
    # podman exec gets the pod's environment, not what room-entry exported.
    os.environ["HOME"] = str(room_dir / "home")
    mcp_json = room_dir / "config/mcp.json"
    print(brief(repo, int(issue), mcp_json) if issue else urgent_brief(mcp_json))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
