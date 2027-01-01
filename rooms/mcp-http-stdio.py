#!/usr/bin/env python3
"""Stdlib-only stdio <-> Streamable HTTP MCP bridge (#3626).

Lets any MCP client that speaks stdio (Claude Code, Antigravity CLI/agy, Codex,
etc.) connect to a remote Streamable HTTP MCP server without relying on
client-specific `headersHelper` extensions and without writing tokens to disk or
binding a localhost port (which would cross the core/factory user boundary).

Configuration comes through environment variables only (never argv/ps):
  MCP_HTTP_URL           Required target Streamable HTTP endpoint URL.
  MCP_HTTP_HEADERS_JSON  Optional JSON object of extra HTTP headers (e.g.
                         Authorization, X-Factory-Board-Session).
  MCP_HTTP_TIMEOUT       Per-request timeout in seconds (default: 120).

Protocol (MCP Streamable HTTP 2025-03-26 / 2025-06-18):
  - Reads one JSON-RPC message per line from stdin and processes requests
    sequentially (one in-flight HTTP call at a time: parallel tool calls queue
    behind the active call, and `notifications/cancelled` cannot preempt an
    in-flight request until it returns or hits MCP_HTTP_TIMEOUT).
  - POSTs to MCP_HTTP_URL with Accept: application/json, text/event-stream,
    Mcp-Session-Id once assigned, and MCP-Protocol-Version after initialize.
  - Emits JSON responses or SSE `data:` payloads as single-line JSON on stdout.
  - HTTP 202 / empty responses (notifications) emit nothing.
  - Session recovery: caches the client's `initialize` request; if a stateful
    server restarts and answers HTTP 404 to a request carrying an expired
    Mcp-Session-Id, clears the session ID, replays `initialize` +
    `notifications/initialized` (discarding their responses), and retries the
    original request once.
  - On stdin EOF, sends a best-effort HTTP DELETE to close the server session.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import urllib.error
import urllib.request
from typing import BinaryIO, TextIO


def parse_headers(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError("MCP_HTTP_HEADERS_JSON must be a JSON object")
    out: dict[str, str] = {}
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise TypeError("MCP_HTTP_HEADERS_JSON keys and values must be strings")
        out[k] = v
    return out


def emit_json_line(payload: str, stdout: TextIO) -> None:
    stripped = payload.strip()
    if not stripped:
        return
    try:
        obj = json.loads(stripped)
        line = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    except ValueError:
        line = stripped.replace("\r", "").replace("\n", " ")
    stdout.write(line + "\n")
    stdout.flush()


def read_sse(body: BinaryIO, stdout: TextIO | None = None) -> list[str]:
    messages: list[str] = []
    data_lines: list[str] = []

    def flush_event() -> None:
        if data_lines:
            payload = "\n".join(data_lines).strip()
            if payload:
                messages.append(payload)
                if stdout is not None:
                    emit_json_line(payload, stdout)
            data_lines.clear()

    while True:
        raw_line = body.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            flush_event()
        elif line.startswith(":"):
            continue
        elif line.startswith("data:"):
            data_lines.append(line[5:].removeprefix(" "))
    flush_event()
    return messages


def extract_protocol_version(messages: list[str]) -> str | None:
    for raw in messages:
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            result = obj.get("result")
            if isinstance(result, dict):
                ver = result.get("protocolVersion")
                if isinstance(ver, str) and ver:
                    return ver
    return None


class HttpMcpBridge:
    def __init__(
        self,
        url: str,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.url = url
        self.extra_headers = dict(extra_headers or {})
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self._init_raw: str | None = None
        self._init_req_version: str | None = None

    def _headers(self, *, content_type: bool = True, include_protocol: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            **self.extra_headers,
        }
        if content_type:
            headers["Content-Type"] = "application/json"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if include_protocol and self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _post(
        self,
        payload: str,
        *,
        stdout: TextIO | None,
        include_protocol: bool = True,
    ) -> list[str]:
        req = urllib.request.Request(
            self.url,
            data=payload.encode("utf-8"),
            headers=self._headers(content_type=True, include_protocol=include_protocol),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            if resp.status == 202:
                return []
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                return read_sse(resp, stdout)
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return []
            if stdout is not None:
                emit_json_line(raw, stdout)
            return [raw]

    def _reinitialize(self, stderr: TextIO) -> bool:
        if not self._init_raw:
            return False
        stderr.write("mcp-http-stdio: session expired (HTTP 404); re-initializing\n")
        stderr.flush()
        self.session_id = None
        try:
            messages = self._post(self._init_raw, stdout=None, include_protocol=False)
            ver = extract_protocol_version(messages) or self._init_req_version
            if ver:
                self.protocol_version = ver
            self._post(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                stdout=None,
                include_protocol=True,
            )
        except (urllib.error.URLError, OSError) as exc:
            stderr.write(f"mcp-http-stdio: re-initialize failed: {exc}\n")
            stderr.flush()
            return False
        return True

    def send_message(self, raw_line: str, stdout: TextIO, stderr: TextIO) -> None:
        stripped = raw_line.strip()
        if not stripped:
            return
        try:
            msg = json.loads(stripped)
        except ValueError as exc:
            stderr.write(f"mcp-http-stdio: ignoring malformed JSON on stdin: {exc}\n")
            stderr.flush()
            return

        is_dict = isinstance(msg, dict)
        method = msg.get("method") if is_dict else None
        is_initialize = method == "initialize"
        if is_initialize:
            self._init_raw = stripped
            params = msg.get("params")
            if isinstance(params, dict):
                ver = params.get("protocolVersion")
                if isinstance(ver, str) and ver:
                    self._init_req_version = ver

        req_id = msg.get("id") if is_dict else None
        has_id = is_dict and "id" in msg and req_id is not None

        for attempt in range(2):
            had_session = self.session_id is not None
            try:
                messages = self._post(
                    stripped,
                    stdout=stdout,
                    include_protocol=not is_initialize,
                )
                if is_initialize:
                    ver = extract_protocol_version(messages) or self._init_req_version
                    if ver:
                        self.protocol_version = ver
                return
            except urllib.error.HTTPError as exc:
                if (
                    exc.code == 404
                    and attempt == 0
                    and had_session
                    and not is_initialize
                    and self._reinitialize(stderr)
                ):
                    continue
                detail = f"HTTP {exc.code}: {exc.reason}"
                with contextlib.suppress(OSError):
                    err_body = exc.read().decode("utf-8", errors="replace").strip()
                    if err_body:
                        detail = f"{detail} ({err_body[:200]})"
                stderr.write(f"mcp-http-stdio: {detail}\n")
                stderr.flush()
                if has_id:
                    emit_json_line(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32000, "message": detail},
                            }
                        ),
                        stdout,
                    )
                return
            except (urllib.error.URLError, OSError) as exc:
                detail = str(exc)
                stderr.write(f"mcp-http-stdio: request failed: {detail}\n")
                stderr.flush()
                if has_id:
                    emit_json_line(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32000, "message": detail},
                            }
                        ),
                        stdout,
                    )
                return

    def close_session(self) -> None:
        if not self.session_id:
            return
        req = urllib.request.Request(
            self.url,
            headers=self._headers(content_type=False),
            method="DELETE",
        )
        with contextlib.suppress(urllib.error.URLError, OSError), urllib.request.urlopen(req, timeout=2.0):
            pass

    def run(self, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
        try:
            for line in stdin:
                self.send_message(line, stdout, stderr)
        finally:
            self.close_session()
        return 0


def main() -> int:
    url = os.environ.get("MCP_HTTP_URL", "").strip()
    if not url:
        sys.stderr.write("mcp-http-stdio: MCP_HTTP_URL is required\n")
        return 2
    try:
        extra_headers = parse_headers(os.environ.get("MCP_HTTP_HEADERS_JSON"))
    except (ValueError, TypeError) as exc:
        sys.stderr.write(f"mcp-http-stdio: {exc}\n")
        return 2
    try:
        timeout = float(os.environ.get("MCP_HTTP_TIMEOUT", "120"))
    except ValueError:
        sys.stderr.write("mcp-http-stdio: invalid MCP_HTTP_TIMEOUT\n")
        return 2

    bridge = HttpMcpBridge(url=url, extra_headers=extra_headers, timeout=timeout)
    return bridge.run(sys.stdin, sys.stdout, sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
