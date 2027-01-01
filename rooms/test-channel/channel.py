#!/usr/bin/env python3
"""A test channel for a working room's session (homelab#3998): files in, files out.

It stands in for agent-matrix's channel (homelab#3997) until that ships, and stays as the smoke test's
fixture. Claude Code starts it over stdio. A message is a file dropped into the inbox
(`room-session send` does that through `podman exec`): its text is pushed into the session as a
channel notification and the file is removed. The session's `reply` tool appends a JSON line to
the outbox, which `room-session replies` prints.

It speaks the handshake-era MCP (2025-11-25) by hand, with no SDK: homelab#3251's spike found that a
channel negotiated onto the 2026-07-28 revision is never registered
(homelab's docs/pilot/notes/channel-spike-live-session.md). It has no permission relay: it authenticates no
sender, and the channels reference asks for the relay only where the sender is authenticated.
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(os.environ["ROOM_CHANNEL_DIR"])
INBOX = ROOT / "inbox"
OUTBOX = ROOT / "outbox.jsonl"
PROTOCOL = "2025-11-25"
INSTRUCTIONS = (
    'Messages from the operator arrive as <channel source="roomtest" chat_id="...">. '
    "Answer each one with the reply tool, passing the chat_id from the tag."
)
REPLY_TOOL = {
    "name": "reply",
    "description": "Send a message back to the operator over this channel",
    "inputSchema": {
        "type": "object",
        "properties": {"chat_id": {"type": "string"}, "text": {"type": "string"}},
        "required": ["chat_id", "text"],
    },
}

_out = threading.Lock()


def send(obj):
    with _out:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def result(rid, res):
    send({"jsonrpc": "2.0", "id": rid, "result": res})


def error(rid, code, message):
    send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})


def watch_inbox():
    """Push each inbox file as a channel message, oldest first."""
    INBOX.mkdir(parents=True, exist_ok=True)
    while True:
        for path in sorted(INBOX.glob("*.msg")):
            text = path.read_text()
            path.unlink()
            send({
                "jsonrpc": "2.0",
                "method": "notifications/claude/channel",
                "params": {"content": text, "meta": {"chat_id": path.stem}},
            })
        time.sleep(0.5)


def handle(msg):
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return  # a notification from the client: nothing to answer
    if method == "initialize":
        result(rid, {
            "protocolVersion": PROTOCOL,
            "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
            "serverInfo": {"name": "roomtest", "version": "0"},
            "instructions": INSTRUCTIONS,
        })
    elif method == "tools/list":
        result(rid, {"tools": [REPLY_TOOL]})
    elif method == "tools/call" and msg["params"].get("name") == "reply":
        args = msg["params"].get("arguments") or {}
        line = {"at": time.time(), "chat_id": args.get("chat_id"), "text": args.get("text")}
        with OUTBOX.open("a") as f:
            f.write(json.dumps(line) + "\n")
        result(rid, {"content": [{"type": "text", "text": "sent"}]})
    elif method == "ping":
        result(rid, {})
    else:
        # server/discover included: the client then falls back to the initialize handshake.
        error(rid, -32601, f"method not found: {method}")


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=watch_inbox, daemon=True).start()
    for raw in sys.stdin:
        raw = raw.strip()
        if raw:
            handle(json.loads(raw))


if __name__ == "__main__":
    main()
