"""The assess run's probe step (factory/roles/assess/probes.py, #3680): each source's read,
each `expect` form's `met`, `unmet` and `error`, Loki's window, and that no log line reaches
`probe-results.json`. Against a fake gate and a fake kubectl: nothing here reaches Grafana or
a cluster."""

import importlib.util
import json
import os
import socket
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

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
    monkeypatch.setattr(probes, "Gate", lambda: type("G", (), {"execute": staticmethod(gate), "close": lambda self: None})())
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
    monkeypatch.setattr(probes, "Gate", lambda: type("G", (), {"execute": None, "close": lambda self: None})())
    with pytest.raises(OSError):
        probes.main(["probes.py", str(spec_file), str(out)])
    assert target.read_text() == "someone else's"


def test_an_unreadable_spec_writes_nothing():
    assert probes.main(["probes.py", "/nonexistent/probes.json", "/nonexistent/out.json"]) == 2
    assert probes.main(["probes.py"]) == 2


# --- the gate's socket ---


def test_the_gate_client_speaks_mcp_to_the_socket_and_sends_the_reason():
    seen = []
    directory = tempfile.mkdtemp(dir="/tmp")
    path = os.path.join(directory, "gate.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)

    def serve():
        conn, _ = server.accept()
        with conn, conn.makefile("rwb") as stream:
            for line in stream:
                msg = json.loads(line)
                seen.append(msg)
                if "id" not in msg:
                    continue
                if msg["method"] == "initialize":
                    result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
                else:
                    result = {"content": [{"type": "text", "text": loki_answer(0)}]}
                stream.write((json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n").encode())
                stream.flush()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    gate = probes.Gate(path, timeout=5)
    try:
        failed, text = gate.execute("query_loki_logs", {"logql": "{namespace=\"widgets\"}"}, "a reason for the read")
    finally:
        gate.close()
        thread.join(5)
        server.close()
        os.unlink(path)
        os.rmdir(directory)
    assert failed is False and json.loads(text)["data"]["resultType"] == "streams"
    assert [msg["method"] for msg in seen] == ["initialize", "notifications/initialized", "tools/call"]
    assert seen[2]["params"] == {"name": "grafana_execute", "arguments": {
        "tool": "query_loki_logs", "arguments": {"logql": "{namespace=\"widgets\"}"}, "reason": "a reason for the read"}}


def test_a_gate_that_can_t_be_reached_is_an_error_row():
    gate = probes.Gate("/nonexistent/factory-grafana-mcp.sock", timeout=1)
    got, _, cause = probes.run_probe(prom(SOME), execute=gate.execute, run=FakeKubectl(), since=None, now=NOW)
    assert got == "error" and cause.startswith("the gate's socket can't be reached")
