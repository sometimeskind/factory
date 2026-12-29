"""The assess run's probe step (factory/roles/assess/probes.py, #3680): each source's read,
each `expect` form's `met`, `unmet` and `error`, Loki's window, and that no log line reaches
`probe-results.json`. Against a fake gate and a fake kubectl: nothing here reaches Grafana or
a cluster."""

import importlib.util
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_factory_run_image import IMAGE, Pod
from test_factory_run_image import kit as a_kit

from factory.orchestrator import runner

SCRIPT = Path(__file__).resolve().parents[2] / "roles" / "assess" / "probes.py"
spec = importlib.util.spec_from_file_location("assess_probes", SCRIPT)
probes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probes)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
# What a log line could hold: it must never be written anywhere.
LINE = "LEAKED-LOG-LINE user@example.org paid 12.34 to someone"


def prom_answer(*values):
    return json.dumps({"data": [{"metric": {"pod": f"p{i}"}, "value": [1796877759.9, str(v)]} for i, v in enumerate(values)]})


def loki_answer(lines, truncated=False):
    values = [[str(1796877759000000000 + i), LINE] for i in range(lines)]
    result = [{"stream": {"namespace": "widgets"}, "values": values}] if lines else []
    return json.dumps({"status": "success", "data": {"resultType": "streams", "result": result},
                       "metadata": {"linesReturned": lines, "resultsTruncated": truncated}})


class FakeGate:
    """The gate as probes.py calls it: `answers` by tool, a list taken in order or one answer
    for every call; each call is kept with its arguments and reason."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, tool, arguments, reason):
        self.calls.append((tool, arguments, reason))
        answer = self.answers[tool]
        if isinstance(answer, list):
            answer = answer.pop(0)
        return answer if isinstance(answer, tuple) else (False, answer)


class FakeKubectl:
    def __init__(self, code=0, out="", err=""):
        self.code, self.out, self.err, self.calls = code, out, err, []

    def __call__(self, args):
        self.calls.append(args)
        return self.code, self.out, self.err


def run(probe, *, gate=None, kubectl=None, since=NOW - timedelta(hours=3)):
    return probes.run_probe(probe, execute=gate or FakeGate(), run=kubectl or FakeKubectl(), since=since, now=NOW)


NONE, SOME = {"type": "none"}, {"type": "some"}


def compare(op, value):
    return {"type": "compare", "op": op, "value": value}


def equals(value):
    return {"type": "equals", "value": value}


def prom(expect):
    return {"source": "prometheus", "query": 'sum(up{namespace="widgets"})', "expect": expect}


def loki(expect):
    return {"source": "loki", "query": '{namespace="widgets"} |~ "(?i)error"', "reason": "check the widgets errors stopped", "expect": expect}


def kube(expect, **fields):
    return {"source": "kubectl", "namespace": "widgets", "resource": "deployments", "expect": expect, **fields}


# --- each expect form, each outcome ---


@pytest.mark.parametrize(
    ("expect", "values", "outcome"),
    [
        (NONE, (), "met"),
        (NONE, (1,), "unmet"),
        (SOME, (1, 2), "met"),
        (SOME, (), "unmet"),
        (compare(">=", 1), (1,), "met"),
        (compare(">=", 1), (0,), "unmet"),
        (compare("==", 3), (3,), "met"),
        (compare("<", 0.5), (0.25,), "met"),
        (compare("!=", 0), (0,), "unmet"),
        # A compare reads one series: two, or none, is an error.
        (compare(">=", 1), (1, 1), "error"),
        (compare(">=", 1), (), "error"),
        # equals reads a kubectl jsonpath's output only.
        (equals("1"), (1,), "error"),
    ],
)
def test_a_prometheus_probe_is_an_instant_query_judged_by_its_series(expect, values, outcome):
    gate = FakeGate(query_prometheus=prom_answer(*values))
    got, observed, cause = run(prom(expect), gate=gate)
    assert got == outcome, cause
    assert observed["series"] == len(values)
    assert observed["value"] == (float(values[0]) if len(values) == 1 else None)
    ((tool, arguments, reason),) = gate.calls
    assert tool == "query_prometheus" and reason is None
    assert arguments == {"datasourceUid": "prometheus", "expr": 'sum(up{namespace="widgets"})', "queryType": "instant", "endTime": "now"}
    assert (cause is None) == (outcome != "error")


@pytest.mark.parametrize(
    ("expect", "lines", "outcome"),
    [
        (NONE, 0, "met"),
        (NONE, 2, "unmet"),
        (SOME, 1, "met"),
        (SOME, 0, "unmet"),
        (compare("<=", 3), 3, "met"),
        (compare("<=", 3), 4, "unmet"),
        (compare("==", 0), 0, "met"),
        (equals("3"), 3, "error"),
    ],
)
def test_a_loki_probe_counts_the_lines_and_keeps_none(expect, lines, outcome):
    gate = FakeGate(query_loki_logs=loki_answer(lines))
    got, observed, cause = run(loki(expect), gate=gate)
    assert got == outcome, cause
    assert observed["lines"] == lines and observed["capped"] is False
    assert LINE not in json.dumps([got, observed, cause])
    # Every Loki call carries the probe's reason, which the gate logs.
    assert all(reason == "check the widgets errors stopped" for _, _, reason in gate.calls)


@pytest.mark.parametrize(
    ("expect", "out", "outcome"),
    [
        (NONE, "", "met"),
        (NONE, "deployment.apps/widgets\n", "unmet"),
        (SOME, "deployment.apps/widgets\n", "met"),
        (SOME, "", "unmet"),
        (compare(">=", 2), "deployment.apps/a\ndeployment.apps/b\n", "met"),
        (compare(">=", 2), "deployment.apps/a\n", "unmet"),
        # equals needs a jsonpath.
        (equals("deployment.apps/a"), "deployment.apps/a\n", "error"),
    ],
)
def test_a_kubectl_probe_without_a_jsonpath_counts_the_objects(expect, out, outcome):
    kubectl = FakeKubectl(out=out)
    got, observed, cause = run(kube(expect), kubectl=kubectl)
    assert got == outcome, cause
    assert observed == {"objects": len(out.splitlines())}
    assert kubectl.calls == [["get", "deployments", "--namespace", "widgets", "--output", "name", "--request-timeout=30s"]]


@pytest.mark.parametrize(
    ("expect", "out", "outcome"),
    [
        (NONE, "", "met"),
        (SOME, "3", "met"),
        (SOME, "", "unmet"),
        (compare(">=", 2), "3", "met"),
        (compare(">=", 2), "1", "unmet"),
        (compare(">=", 2), "three", "error"),
        (equals("True"), "True", "met"),
        (equals("True"), "False", "unmet"),
        (equals("x" * 600), "x" * 600, "error"),
    ],
)
def test_a_kubectl_probe_with_a_jsonpath_reads_its_output(expect, out, outcome):
    kubectl = FakeKubectl(out=out)
    got, observed, cause = run(kube(expect, name="widgets", jsonpath="{.status.readyReplicas}"), kubectl=kubectl)
    assert got == outcome, cause
    assert observed["output"] == out[:500]
    assert kubectl.calls == [["get", "deployments", "widgets", "--namespace", "widgets", "--output", "jsonpath={.status.readyReplicas}", "--request-timeout=30s"]]


@pytest.mark.parametrize("expect", [NONE, SOME, compare(">=", 1), equals("1")])
@pytest.mark.parametrize("source", ["prometheus", "loki"])
def test_a_gate_or_query_error_is_an_error_row_with_a_cause(expect, source):
    tool = "query_prometheus" if source == "prometheus" else "query_loki_logs"
    gate = FakeGate(**{tool: (True, f"parse error near {LINE}")})
    probe = prom(expect) if source == "prometheus" else loki(expect)
    got, observed, cause = run(probe, gate=gate)
    assert got == "error" and observed is None and cause and "\n" not in cause
    if source == "loki":
        # A Loki error is named by its kind, never quoted: it could hold a line.
        assert cause == "Loki could not parse the query" and LINE not in cause


@pytest.mark.parametrize("expect", [NONE, SOME, compare(">=", 1), equals("1")])
def test_a_kubectl_failure_is_an_error_row_and_a_missing_named_object_is_none(expect):
    got, _, cause = run(kube(expect), kubectl=FakeKubectl(code=1, err="error: the server doesn't have a resource type\n"))
    assert got == "error" and cause.startswith("kubectl failed: ")
    missing = FakeKubectl(code=1, err='Error from server (NotFound): deployments.apps "widgets" not found\n')
    got, observed, _ = run(kube(expect, name="widgets"), kubectl=missing)
    assert observed == {"objects": 0}
    assert got == {"none": "met", "some": "unmet", "compare": "unmet", "equals": "error"}[expect["type"]]


@pytest.mark.parametrize(
    "fields",
    [{"namespace": "--all-namespaces"}, {"resource": "-o"}, {"name": "--kubeconfig=/tmp/x"}, {"jsonpath": "x"}, {"namespace": None}],
)
def test_a_kubectl_probe_with_a_field_kubectl_could_read_as_a_flag_is_never_run(fields):
    kubectl = FakeKubectl(out="deployment.apps/widgets\n")
    got, _, cause = run({**kube(SOME), **fields}, kubectl=kubectl)
    assert got == "error" and cause and kubectl.calls == []


def test_an_unknown_source_or_expect_is_an_error_row():
    assert run({"source": "shell", "query": "id", "expect": SOME})[0] == "error"
    assert run(prom({"type": "maybe"}), gate=FakeGate(query_prometheus=prom_answer(1)))[0] == "error"
    assert run(prom(compare("~", 1)), gate=FakeGate(query_prometheus=prom_answer(1)))[0] == "error"
    assert run("not a probe")[0] == "error"


def test_a_probe_that_raises_anything_is_an_error_row_not_a_failed_step():
    def broken(tool, arguments, reason):
        raise RuntimeError(LINE)

    got, _, cause = run(prom(SOME), gate=broken)
    assert got == "error" and cause == "the probe failed: RuntimeError"


# --- Loki's window ---


def test_loki_reads_from_the_merge_to_now_in_pieces_of_a_day_at_most():
    gate = FakeGate(query_loki_logs=loki_answer(0))
    got, observed, _ = run(loki(compare("==", 0)), gate=gate, since=NOW - timedelta(hours=50))
    assert got == "met"
    windows = [(a["startRfc3339"], a["endRfc3339"]) for _, a, _ in gate.calls]
    assert windows == [
        ("2026-12-09T12:00:00Z", "2026-12-10T12:00:00Z"),
        ("2026-12-08T12:00:00Z", "2026-12-09T12:00:00Z"),
        ("2026-12-08T10:00:00Z", "2026-12-08T12:00:00Z"),
    ]
    assert (observed["since"], observed["until"]) == ("2026-12-08T10:00:00Z", "2026-12-10T12:00:00Z")
    _, arguments, _ = gate.calls[0]
    assert arguments["datasourceUid"] == "P8E80F9AEF21F6940" and arguments["limit"] == 50 and arguments["format"] == "loki"


def test_loki_covers_at_most_the_last_seven_days():
    gate = FakeGate(query_loki_logs=loki_answer(0))
    _, observed, _ = run(loki(NONE), gate=gate, since=NOW - timedelta(days=30))
    assert len(gate.calls) == 7 and observed["since"] == "2026-12-03T12:00:00Z"


def test_a_none_or_some_loki_probe_stops_at_the_first_line():
    gate = FakeGate(query_loki_logs=[loki_answer(0), loki_answer(1), loki_answer(0)])
    got, observed, _ = run(loki(SOME), gate=gate, since=NOW - timedelta(days=3))
    assert got == "met" and observed["lines"] == 1 and len(gate.calls) == 2


def test_a_loki_probe_without_a_merge_time_is_an_error_and_reads_nothing():
    gate = FakeGate(query_loki_logs=loki_answer(0))
    got, _, cause = run(loki(NONE), gate=gate, since=None)
    assert got == "error" and "merge time" in cause and gate.calls == []


@pytest.mark.parametrize(
    ("expect", "outcome"),
    [
        (compare(">=", 40), "met"),
        (compare(">", 49), "met"),
        (compare("<", 10), "unmet"),
        (compare("==", 3), "unmet"),
        (compare("!=", 3), "met"),
        (compare(">=", 200), "error"),
        (compare("<=", 200), "error"),
    ],
)
def test_a_count_that_reaches_the_line_limit_decides_only_what_a_lower_bound_can(expect, outcome):
    gate = FakeGate(query_loki_logs=loki_answer(50, truncated=True))
    got, observed, cause = run(loki(expect), gate=gate, since=NOW - timedelta(hours=1))
    assert got == outcome, cause
    assert observed["capped"] is True and observed["lines"] == 50


def test_a_metric_query_in_a_loki_probe_is_an_error():
    answer = json.dumps({"data": {"resultType": "vector", "result": []}})
    got, _, cause = run(loki(NONE), gate=FakeGate(query_loki_logs=answer))
    assert got == "error" and "metric query" in cause


def test_a_reason_is_cut_to_what_the_gate_takes():
    gate = FakeGate(query_loki_logs=loki_answer(0))
    run({**loki(NONE), "reason": "r" * 500}, gate=gate)
    assert len(gate.calls[0][2]) == 300


# --- the whole step ---


def a_spec():
    return {
        "pr": {"repo": "sometimeskind/homelab", "number": 3700},
        "merged_at": (NOW - timedelta(hours=2)).isoformat(),
        "probes": [
            {"item": "2", "probe": prom(compare(">=", 1))},
            {"item": "3", "probe": loki(NONE)},
            {"item": "4", "probe": kube(SOME)},
        ],
    }


def test_the_step_writes_a_row_per_probe_in_order():
    gate = FakeGate(query_prometheus=prom_answer(1), query_loki_logs=loki_answer(2))
    results = probes.run_all(a_spec(), execute=gate, run=FakeKubectl(out="deployment.apps/w\n"), clock=lambda: NOW)
    assert results["pr"] == {"repo": "sometimeskind/homelab", "number": 3700}
    assert [(row["item"], row["outcome"]) for row in results["rows"]] == [("2", "met"), ("3", "unmet"), ("4", "met")]
    for row in results["rows"]:
        assert set(row) == {"item", "probe", "outcome", "observed", "at"} and row["at"] == "2026-12-10T12:00:00Z"
    assert results["rows"][1]["observed"]["lines"] == 2


def test_a_probe_after_the_step_s_time_is_an_error_row_and_is_not_run():
    ticks = iter([0, 1, probes.STEP_SECONDS + 1, probes.STEP_SECONDS + 2])
    gate = FakeGate(query_prometheus=prom_answer(1), query_loki_logs=loki_answer(0))
    results = probes.run_all(a_spec(), execute=gate, run=FakeKubectl(), clock=lambda: NOW, monotonic=lambda: next(ticks))
    assert [row["outcome"] for row in results["rows"]] == ["met", "error", "error"]
    assert [tool for tool, _, _ in gate.calls] == ["query_prometheus"]


def test_no_log_line_reaches_probe_results_json(tmp_path, monkeypatch):
    # Loki answers with lines, and Loki's error with one too; the file has counts and kinds only.
    spec_file, out = tmp_path / "probes.json", tmp_path / "probe-results.json"
    spec = a_spec()
    spec["probes"].append({"item": "5", "probe": loki(SOME)})
    # main runs on the real clock.
    spec["merged_at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    spec_file.write_text(json.dumps(spec))
    out.write_text("")
    gate = FakeGate(query_prometheus=prom_answer(1),
                    query_loki_logs=[loki_answer(50, truncated=True), (True, f"unexpected text near {LINE}")])
    monkeypatch.setattr(probes, "Gate", lambda mcp_path: type("G", (), {"execute": staticmethod(gate), "close": lambda self: None})())
    monkeypatch.setattr(probes, "run_kubectl", lambda args: (0, "deployment.apps/w\n", ""))
    assert probes.main(["probes.py", str(spec_file), str(out)]) == 0
    text = out.read_text()
    assert "LEAKED-LOG-LINE" not in text and "example.org" not in text
    rows = json.loads(text)["rows"]
    assert [row["outcome"] for row in rows] == ["met", "unmet", "met", "error"]
    assert rows[1]["observed"]["lines"] == 50 and rows[1]["observed"]["capped"] is True
    assert rows[3]["cause"] == "Loki or the gate answered with an error"


def test_the_file_is_never_written_through_a_symlink(tmp_path, monkeypatch):
    spec_file, target, out = tmp_path / "probes.json", tmp_path / "elsewhere", tmp_path / "probe-results.json"
    spec_file.write_text(json.dumps({"probes": []}))
    target.write_text("someone else's")
    out.symlink_to(target)
    monkeypatch.setattr(probes, "Gate", lambda mcp_path: type("G", (), {"execute": None, "close": lambda self: None})())
    with pytest.raises(OSError):
        probes.main(["probes.py", str(spec_file), str(out)])
    assert target.read_text() == "someone else's"


def test_an_unreadable_spec_writes_nothing():
    assert probes.main(["probes.py", "/nonexistent/probes.json", "/nonexistent/out.json"]) == 2
    assert probes.main(["probes.py"]) == 2


# --- the kit's `grafana` server, as the gate's client starts it ---

# Writes down each message it gets, answers those with an ID, and goes on until its stdin ends.
SERVER = """import json, os, sys
with open(os.environ["RECORD"], "a") as record:
    print(json.dumps({"method": "started", "params": sys.argv[1:]}), file=record, flush=True)
    for line in sys.stdin:
        msg = json.loads(line)
        print(line.strip(), file=record, flush=True)
        if "id" in msg:
            print("not a message", flush=True)
            result = {"content": [{"type": "text", "text": "an answer"}]}
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    print(json.dumps({"method": "ended"}), file=record, flush=True)
"""


def mcp_json(tmp_path, server):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"grafana": server}}))
    return path


def test_the_gate_client_speaks_mcp_to_one_server_and_sends_the_reason(tmp_path):
    record = tmp_path / "record"
    server = {"type": "stdio", "command": sys.executable, "args": ["-c", SERVER, "an-argument"], "env": {"RECORD": str(record)}}
    gate = probes.Gate(mcp_json(tmp_path, server), timeout=30)
    try:
        assert gate.execute("query_loki_logs", {"logql": "{namespace=\"widgets\"}"}, "a reason for the read") == (False, "an answer")
        assert gate.execute("query_prometheus", {"expr": "up"}) == (False, "an answer")
    finally:
        gate.close()
    seen = [json.loads(line) for line in record.read_text().splitlines()]
    assert [msg["method"] for msg in seen] == ["started", "initialize", "notifications/initialized", "tools/call", "tools/call", "ended"]
    assert seen[0]["params"] == ["an-argument"]
    assert seen[3]["params"] == {"name": "grafana_execute", "arguments": {
        "tool": "query_loki_logs", "arguments": {"logql": "{namespace=\"widgets\"}"}, "reason": "a reason for the read"}}
    assert seen[4]["params"]["arguments"] == {"tool": "query_prometheus", "arguments": {"expr": "up"}}


REFUSES = """import json, sys
for line in sys.stdin:
    print(json.dumps({"jsonrpc": "2.0", "id": json.loads(line)["id"], "error": {"code": -32000, "message": sys.argv[1]}}), flush=True)
"""


@pytest.mark.parametrize(
    ("server", "cause"),
    [
        ({"command": "/nonexistent/bridge"}, "the kit's grafana MCP server can't be started: "),
        ({"type": "http", "url": "http://127.0.0.1:9/mcp"}, "the kit's grafana MCP server is not one this step can start"),
        ({"command": sys.executable, "args": ["-c", REFUSES, LINE]}, "the gate refused initialize, or can't be reached"),
        ({"command": sys.executable, "args": ["-c", "import sys; sys.stdin.readline()"]}, "the gate closed the connection, or can't be reached"),
        ({"command": sys.executable, "args": ["-c", "import time; time.sleep(60)"]}, "the gate did not answer initialize in 2s"),
    ],
    ids=["not-there", "not-stdio", "refuses", "ends", "hangs"],
)
def test_a_gate_that_can_t_be_reached_is_an_error_row(tmp_path, monkeypatch, server, cause):
    monkeypatch.setattr(probes, "CLOSE_SECONDS", 0.5)
    hangs = "time.sleep" in json.dumps(server)
    gate = probes.Gate(mcp_json(tmp_path, server), timeout=2 if hangs else 30)
    # The second probe starts a server again, and says the same.
    for _ in range(2):
        got, _, said = probes.run_probe(prom(SOME), execute=gate.execute, run=FakeKubectl(), since=None, now=NOW)
        assert got == "error" and said.startswith(cause) and LINE not in said
        assert gate._proc is None


def test_an_mcp_json_that_can_t_be_read_is_an_error_row(tmp_path):
    (tmp_path / "mcp.json").write_text("{")
    gate = probes.Gate(tmp_path / "mcp.json")
    got, _, cause = probes.run_probe(prom(SOME), execute=gate.execute, run=FakeKubectl(), since=None, now=NOW)
    assert got == "error" and cause == "the kit's mcp.json can't be read: JSONDecodeError"


# --- the step in a run, through the `grafana` server of the run's kit (homelab#4705) ---


class McpGate:
    """What a gate answers to an MCP message, however it came. Each call is kept."""

    def __init__(self):
        self.calls = []

    def answer(self, msg):
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        else:
            call = msg["params"]["arguments"]
            self.calls.append((msg["params"]["name"], call["tool"], call.get("reason")))
            text = {"query_prometheus": prom_answer(1), "query_loki_logs": loki_answer(2)}[call["tool"]]
            result = {"content": [{"type": "text", "text": text}]}
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}


class HttpHandler(BaseHTTPRequestHandler):
    """silhouette's gate: MCP over HTTP at /mcp, in a session that `initialize` opens."""

    def reply(self, status, message=None, **headers):
        body = b"" if message is None else json.dumps(message).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/mcp":
            self.reply(404)
        elif msg["method"] == "initialize":
            self.reply(200, self.server.gate.answer(msg), Mcp_Session_Id="a-session")
        elif self.headers.get("Mcp-Session-Id") != "a-session":
            self.reply(400)
        elif "id" not in msg:
            self.reply(202)
        else:
            self.reply(200, self.server.gate.answer(msg))

    def do_DELETE(self):
        self.reply(200)

    def log_message(self, *args):
        pass


class SocketHandler(socketserver.StreamRequestHandler):
    """pilot's gate: a JSON-RPC message a line, over its Unix socket."""

    def handle(self):
        for line in self.rfile:
            msg = json.loads(line)
            if "id" in msg:
                self.wfile.write((json.dumps(self.server.gate.answer(msg)) + "\n").encode())


class SocketServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


@pytest.fixture
def serve():
    """Serves a gate until the test's end."""
    servers = []

    def start(server):
        server.gate = McpGate()
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def socket_path():
    # Not under tmp_path: a Unix socket's path is at most about 100 characters.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        yield os.path.join(directory, "gate.sock")


# What `socat STDIO UNIX-CONNECT:<path>` does, which CI's runner may not have.
SOCAT = """#!{python}
import os, socket, sys, threading
stdio, target = sys.argv[1:]
if stdio != "STDIO" or not target.startswith("UNIX-CONNECT:"):
    sys.exit("not the arguments of the kit")
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.connect(target.removeprefix("UNIX-CONNECT:"))
def back():
    while data := sock.recv(65536):
        os.write(1, data)
threading.Thread(target=back, daemon=True).start()
while data := os.read(0, 65536):
    sock.sendall(data)
"""


def program(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


def spec_of_now():
    """a_spec, merged two hours ago by the clock the step itself reads."""
    return a_spec() | {"merged_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat()}


def step(root, mcp):
    """The rows of the step, run as the launcher runs it in a run's directory whose kit has
    `mcp` as its mcp.json. Its kubectl lists one deployment."""
    (root / "bin").mkdir()
    (root / "kit").mkdir()
    program(root / "bin" / "kubectl", "#!/bin/sh\necho deployment.apps/widgets\n")
    (root / "kit" / "probes.json").write_text(json.dumps(spec_of_now()))
    if mcp is not None:
        (root / "kit" / "mcp.json").write_text(json.dumps(mcp))
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "kit/probes.json", "kit/probe-results.json"],
        cwd=root, env={"PATH": f"{root / 'bin'}:/usr/bin:/bin"}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 0, done.stderr
    text = (root / "kit" / "probe-results.json").read_text()
    assert "LEAKED-LOG-LINE" not in text + done.stdout + done.stderr
    return json.loads(text)["rows"]


def assert_all_answered(rows, gate):
    assert [(row["outcome"], row.get("cause")) for row in rows] == [("met", None), ("unmet", None), ("met", None)]
    assert rows[0]["observed"] == {"series": 1, "value": 1.0} and rows[1]["observed"]["lines"] == 2
    assert gate.calls == [
        ("grafana_execute", "query_prometheus", None),
        ("grafana_execute", "query_loki_logs", "check the widgets errors stopped"),
    ]


def test_in_a_pod_the_probes_reach_the_gate_over_http_through_the_kit_s_bridge(tmp_path, serve):
    """The whole of a pod's run: its launcher, the kit's server and the bridge of the image."""
    server = serve(ThreadingHTTPServer(("127.0.0.1", 0), HttpHandler))
    grafana = runner.GRAFANA_MCP_POD["mcpServers"]["grafana"]
    # The kit's own server, with the image's bridge and this test's gate where they are here.
    here = {
        **grafana,
        "command": program(tmp_path / "mcp-http-stdio", (IMAGE / "mcp-http-stdio.py").read_text()),
        "env": {
            name: value.replace(f"{runner.GRAFANA_GATE}:8080", f"127.0.0.1:{server.server_port}").replace(runner.GRAFANA_GATE, "127.0.0.1")
            for name, value in grafana["env"].items()
        },
    }
    files = {
        "probes.json": json.dumps(spec_of_now()),
        "role/probes.py": SCRIPT.read_text(),
        "mcp.json": json.dumps({"mcpServers": {"grafana": here}}),
    }
    pod = Pod(tmp_path)
    pod.fake("kubectl", "echo deployment.apps/widgets")
    try:
        assert pod.put(a_kit(files=files)).returncode == 0
        # The stage's proxy, which the gate may not be called through: nothing listens there.
        pod.start(http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")
        assert pod.wait_ended()["exit_status"] == 0
        text = (pod.dir / "kit" / "probe-results.json").read_text()
        assert "LEAKED-LOG-LINE" not in text + pod.log()
        assert_all_answered(json.loads(text)["rows"], server.gate)
    finally:
        pod.close()


def test_on_pilot_the_probes_reach_the_gate_through_the_kit_s_server(tmp_path, serve, socket_path):
    server = serve(SocketServer(socket_path, SocketHandler))
    grafana = runner.GRAFANA_MCP["mcpServers"]["grafana"]
    # The kit's own server, with this test's socket in place of the gate's.
    here = {
        **grafana,
        "command": program(tmp_path / "socat", SOCAT.format(python=sys.executable)),
        "args": [arg.replace(runner.GRAFANA_SOCKET, socket_path) for arg in grafana["args"]],
    }
    assert_all_answered(step(tmp_path, {"mcpServers": {"grafana": here}}), server.gate)


@pytest.mark.parametrize("mcp", [None, {"mcpServers": runner.GATEWAY_MCP}], ids=["no-mcp-json", "another-server-only"])
def test_without_a_grafana_server_in_the_kit_only_the_kubectl_probes_run(tmp_path, mcp):
    rows = step(tmp_path, mcp)
    assert [row["outcome"] for row in rows] == ["error", "error", "met"]
    assert [row.get("cause") for row in rows] == ["the run's kit has no grafana MCP server"] * 2 + [None]
