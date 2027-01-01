"""Tests for rooms/room-brief.py: a working room's issue and board items in its first message."""

import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "room-brief.py"
spec = importlib.util.spec_from_file_location("room_brief", PATH)
rb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rb)

ISSUE = {"title": "A title", "state": "OPEN", "url": "https://example.test/12",
         "body": "Chunk 1 of #2.\n\n## Intent\n\nThe intent.\n\n## Evidence\n\nMore."}


def item(number=12, repo="o/r", **kw):
    return {"id": "abcd2345", "kind": "manual", "summary": "Do it", "urgent": False,
            "deferred_until": None, "fields": {"ticket": {"repo": repo, "number": number}}, **kw}


@pytest.mark.parametrize(("body", "want"), [
    (ISSUE["body"], "The intent."),
    ("## Intent\nRight below.\n", "Right below."),
    ("No headings,\r\njust prose.\r\n\r\nMore.", "No headings, just prose."),
    ("<!-- a template -->\n\n| a | b |\n\n```\ncode\n\nmore\n```\n\nProse.", "Prose."),
    ("", ""),
    (None, ""),
])
def test_about_is_the_first_prose_of_the_intent(body, want):
    assert rb.about(body) == want


def test_cut_ends_on_a_sentence_or_a_word():
    assert rb.cut("One sentence here. And a second one", 25) == "One sentence here."
    assert rb.cut("no sentence ends in this text", 15) == "no sentence…"


def test_items_match_the_repo_and_the_issue():
    items = [item(), item(13), item(repo="o/other"), item(fields={"ticket": None}),
             item(fields=None), item(repo="O/R")]
    assert [rb.on_issue(i, "o/r", 12) for i in items] == [True, False, False, False, False, True]


def test_items_text_marks_urgent_deferred_and_waiting():
    text = rb.items_text([item(urgent=True, deferred_until="2026-12-30T00:00:00+00:00",
                               waiting_on=["wxyz6789"])])
    assert text.endswith("- `abcd2345` (manual, urgent, deferred to 2026-12-30, "
                         "waits on `wxyz6789`): Do it")
    assert rb.items_text([item()] * 12).endswith("- and 2 more")


def test_brief(monkeypatch):
    monkeypatch.setattr(rb, "read_issue", lambda *a: ISSUE)
    monkeypatch.setattr(rb, "read_items", lambda *a: [item(13)])
    assert rb.brief("o/r", 12, "mcp.json") == (
        "**[o/r#12](https://example.test/12)**: A title\n\nThe intent.\n\nNo open board items.")


def test_urgent_text_lists_only_the_urgent_with_their_issue():
    items = [item(urgent=True, repo=rb.HOMELAB), item(13, urgent=True, repo="o/other"),
             item(urgent=True, fields={"ticket": None}), item(14)]
    assert rb.urgent_text(items) == (
        "Urgent board items (3 of 4 open):\n\n- `abcd2345` (manual, #12): Do it\n"
        "- `abcd2345` (manual, other#13): Do it\n- `abcd2345` (manual): Do it")
    assert rb.urgent_text([item()]) == "No urgent board items (1 open)."


def test_an_unreadable_board_never_looks_like_nothing_urgent(monkeypatch):
    def fail(*a, **kw):
        raise ValueError("no answer from the board")

    monkeypatch.setattr(rb, "read_items", fail)
    text = rb.urgent_brief("mcp.json")
    assert "couldn't be read" in text and "No urgent" not in text


@pytest.mark.parametrize(("repo", "issue", "out"), [
    ("sometimeskind/homelab", "", "No urgent board items (0 open).\n"),
    ("sometimeskind/factory", "", ""),
    ("sometimeskind/homelab", "12", "the issue's\n"),
])
def test_main_picks_the_brief(monkeypatch, capsys, repo, issue, out):
    asked = []

    def read_items(mcp_json, include_deferred=True):
        asked.append(include_deferred)
        return []

    monkeypatch.setattr(rb, "read_items", read_items)
    monkeypatch.setattr(rb, "brief", lambda *a: "the issue's")
    for name, value in (("ROOM_ID", "homelab-1"), ("ROOM_REPO", repo), ("ROOM_ISSUE", issue),
                        ("HOME", "/x")):
        monkeypatch.setenv(name, value)
    assert rb.main() == 0
    assert capsys.readouterr().out == out
    assert asked == ([False] if out.startswith("No urgent") else [])


def test_a_half_that_fails_says_so_and_keeps_the_other(monkeypatch):
    def fail(*a):
        raise subprocess.TimeoutExpired("x", 1)

    monkeypatch.setattr(rb, "read_issue", lambda *a: ISSUE)
    monkeypatch.setattr(rb, "read_items", fail)
    text = rb.brief("o/r", 12, "mcp.json")
    assert "The intent." in text and "The board couldn't be read" in text
    assert "No open board items" not in text
    monkeypatch.setattr(rb, "read_issue", fail)
    monkeypatch.setattr(rb, "read_items", lambda *a: [item()])
    text = rb.brief("o/r", 12, "mcp.json")
    assert "the issue couldn't be read" in text and "`abcd2345`" in text


@pytest.mark.parametrize(("answer", "ok"), [
    ({"result": {"structuredContent": {"items": []}}}, True),
    ({"result": {"content": [{"type": "text", "text": '{"items": []}'}]}}, True),
    ({"result": {"isError": True, "content": [{"type": "text", "text": "no"}]}}, False),
    ({"error": {"code": -32000, "message": "HTTP 502"}}, False),
])
def test_read_items_speaks_to_the_rooms_board_server(tmp_path, answer, ok):
    # A server that needs its env from mcp.json, and answers every request.
    server = tmp_path / "board"
    reply = json.dumps({"jsonrpc": "2.0", "id": 2, **answer})
    server.write_text(f"#!/bin/sh\ntest -n \"$ROOM_X\" || exit 1\ncat > {tmp_path}/in\n"
                      f"cat <<'E'\n{reply}\nE\n")
    server.chmod(0o755)
    mcp = tmp_path / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"factory-board": {
        "command": str(server), "args": [], "env": {"ROOM_X": "1"}}}}))
    if ok:
        assert rb.read_items(mcp) == []
    else:
        with pytest.raises(ValueError, match="board refused"):
            rb.read_items(mcp)
    sent = [json.loads(line) for line in (tmp_path / "in").read_text().splitlines()]
    assert [m["method"] for m in sent] == ["initialize", "notifications/initialized", "tools/call"]
    assert sent[2]["params"]["arguments"] == {"include_deferred": True}


# --- the queue of session items (homelab#4872) ---------------------------------------------------------


def session(item_id, created, **kw):
    return item(**{"id": item_id, "kind": "session", "created_at": created, "summary": "Do it",
                   "fields": {"ticket": None, "prompt": f"prompt {item_id}"}, **kw})


def test_session_items_are_the_ready_ones_newest_first():
    got = rb.session_items([
        session("old", "2026-12-01T00:00:00+00:00"),
        session("new", "2026-12-31T00:00:00+00:00", closes_on={"type": "comment-done"}),
        session("waiting", "2026-12-30T00:00:00+00:00", waiting_on=["old"]),
        session("deferred", "2026-12-30T00:00:00+00:00", deferred_until="2027-02-01T00:00:00+00:00"),
        # What it waited on is done: `after` stays, `waiting_on` is gone.
        session("released", "2026-12-15T00:00:00+00:00", after=["gone"]),
        item(),
    ])
    assert [i["id"] for i in got] == ["new", "released", "old"]
    assert got[0] == {"id": "new", "created": "2026-12-31T00:00:00+00:00", "ticket": None,
                      "summary": "Do it", "prompt": "prompt new",
                      "closes_on": {"type": "comment-done"}}


def test_session_items_prints_json_or_fails(monkeypatch, capsys):
    monkeypatch.setattr(rb, "ask_board", lambda server, include_deferred: [session("a", "t")])
    assert rb.main(["session-items"]) == 0
    assert [i["id"] for i in json.loads(capsys.readouterr().out)] == ["a"]

    def fail(*a, **kw):
        raise ValueError("zebra")

    monkeypatch.setattr(rb, "ask_board", fail)
    assert rb.main(["session-items"]) == 1
    out, err = capsys.readouterr()
    # An empty list would read as an empty queue.
    assert out == "" and err == "room-brief: the board couldn't be read (ValueError)\n"


NOW = 1_800_000_000


def gauges(paused=0, gate="", age=60, action="none"):
    return [("paused", {}, paused), ("tick_status_timestamp_seconds", {}, NOW - age),
            ("dispatch_decision", {"action": action, **({"gate": gate} if gate else {})}, 1)]


@pytest.mark.parametrize(("state", "code", "said"), [
    (gauges(action="start"), 0, ""),
    (gauges(gate="start-limit"), 0, ""),
    (gauges(gate="seat"), 0, ""),
    (gauges(gate="usage-share"), 4, "gate usage-share is closed"),
    (gauges(gate="own-share"), 4, "gate own-share is closed"),
    (gauges(gate="usage-backoff"), 4, "gate usage-backoff is closed"),
    (gauges(paused=1), 4, "the factory is paused"),
    # A pause holds whatever else is unknown.
    (gauges(paused=1, age=10**6), 4, "the factory is paused"),
    (gauges(age=31 * 60), 1, "couldn't be read"),
    (gauges()[:2], 1, "couldn't be read"),
    (gauges()[1:], 1, "couldn't be read"),
    ([], 1, "couldn't be read"),
])
def test_may_start(monkeypatch, capsys, state, code, said):
    monkeypatch.setattr(rb, "read_factory", lambda: state)
    monkeypatch.setattr(rb.time, "time", lambda: NOW)
    assert rb.main(["may-start"]) == code
    out, err = capsys.readouterr()
    assert out == "" and said in err and bool(err) == bool(code)


def test_may_start_reads_prometheus_through_grafana(monkeypatch):
    asked = []

    def urlopen(request, timeout):
        asked.append(request)
        return io.BytesIO(json.dumps({"data": {"result": [
            {"metric": {"__name__": "factory_board_paused"}, "value": [1, "0"]}]}}).encode())

    monkeypatch.setenv("GRAFANA_SERVICE_ACCOUNT_TOKEN", "t")
    monkeypatch.setattr(rb.urllib.request, "urlopen", urlopen)
    assert rb.read_factory() == [("paused", {"__name__": "factory_board_paused"}, 0.0)]
    assert asked[0].full_url.startswith(f"{rb.GRAFANA_URL}/api/datasources/proxy/uid/prometheus/")
    assert asked[0].get_header("Authorization") == "Bearer t"


def test_may_start_without_grafana_starts_nothing(monkeypatch, capsys):
    def urlopen(request, timeout):
        raise OSError("zebra")

    monkeypatch.setenv("GRAFANA_SERVICE_ACCOUNT_TOKEN", "t")
    monkeypatch.setattr(rb.urllib.request, "urlopen", urlopen)
    assert rb.main(["may-start"]) == 1
    assert "zebra" not in capsys.readouterr().err
