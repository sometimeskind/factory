"""The assess run's probes (#3680, chunk 3 of #3638): run before the model starts.

    python3 -I kit/role/probes.py kit/probes.json kit/probe-results.json

The launcher inside the run's unit (ucore/factory/factory-run-unit.sh) runs it when the kit
has `probes.json`, which the runner packs for an assess run whose issue's latest closed `work`
item carries probes (runner.probes_spec): each probe with its done-when item, and the merge
time of that item's pull request. The probes run here, in the run's own unit, with the run's
kubeconfig and through the Grafana gate, so the gate logs every call under the run's ID, a
Loki call with the probe's reason. No model is involved.

The gate is reached as the run's model reaches it: through the `grafana` server that `mcp.json`
beside `probes.json` names, started here and spoken to over stdio. On pilot that is `socat` to
the gate's socket, in a pod on silhouette the HTTP bridge to that cluster's gate. A kit without
that server makes each Prometheus and Loki probe an `error` row; kubectl probes need none.

Each probe is one row of `probe-results.json`: the item, the probe, an outcome (`met`,
`unmet` or `error`), what was observed and when it ran. What is observed is a count or a
number (Prometheus: the series count and the only series' value; Loki: the line count;
kubectl: the object count, or the jsonpath's output). **No log line is ever written**: a
Loki answer is only counted, and an error from Loki is named by its kind, not quoted. An
`error` row has a one-line cause, and no probe's error fails the run: this script always
writes the file and exits 0 once it has read its input.

Loki's window runs from the pull request's merge to now, and covers at most the last
LOKI_DAYS days. The gate's mcp-grafana refuses a range over 24 hours and returns at most
LOKI_LIMIT lines a query, so the window is read in pieces of at most a day, and a count that
reaches the limit in a piece is a lower bound (`capped`). A Prometheus probe is an instant
query, run now. Standard library only: it runs under /usr/bin/python3 -I.
"""

import contextlib
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# The run's MCP servers, beside probes.json in the kit, and the one that reaches the gate. Which
# gate that is, and how, is the runner's to say there (GRAFANA_MCP, GRAFANA_MCP_POD).
MCP_FILE = "mcp.json"
SERVER = "grafana"
PROMETHEUS_UID = "prometheus"
LOKI_UID = "P8E80F9AEF21F6940"
LOKI_DAYS = 7
# mcp-grafana's own bounds behind the gate (ucore/factory/grafana-gate-policy.toml).
LOKI_PIECE = timedelta(hours=24)
LOKI_LIMIT = 50
# The gate's bounds on a reason (grafana-gate.py REASON_MIN, REASON_MAX).
REASON_MAX = 300
# pilot's gate waits 120 s for mcp-grafana, and a pod's bridge 120 s for its gate; a call here
# waits a little longer.
CALL_SECONDS = 130.0
# How long the server may take to end once its stdin has: a pod's bridge gives its goodbye 2 s.
CLOSE_SECONDS = 5
KUBECTL_SECONDS = 60
# The whole step: a probe that would start after this is an `error` row, so the model starts
# in time whatever the probes do.
STEP_SECONDS = 300
OUTPUT_MAX = 500
CAUSE_MAX = 300
OPS: dict[str, Callable[[float, float], bool]] = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}
# The fields of a kubectl probe, as the board's assess schema has them (`result_schemas`):
# none of them can be read by kubectl as a flag.
DNS_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
JSONPATH = re.compile(r"\{.+\}", re.DOTALL)


class ProbeError(Exception):
    """A probe that could not be run or read: its `error` row's cause."""


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:CAUSE_MAX]


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- The gate --------------------------------------------------------------------------------


def grafana_server(mcp_path: Path) -> tuple[list[str], dict[str, str]]:
    """The command line of the kit's `grafana` server, and the variables it adds."""
    try:
        config = json.loads(mcp_path.read_text())
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as exc:
        raise ProbeError(f"the kit's {mcp_path.name} can't be read: {type(exc).__name__}") from None
    servers = config.get("mcpServers") if isinstance(config, dict) else None
    server = servers.get(SERVER) if isinstance(servers, dict) else None
    if server is None:
        raise ProbeError(f"the run's kit has no {SERVER} MCP server")
    command = server.get("command") if isinstance(server, dict) else None
    if not isinstance(command, str):
        raise ProbeError(f"the kit's {SERVER} MCP server is not one this step can start")
    args, env = server.get("args") or [], server.get("env") or {}
    if not isinstance(args, list) or not isinstance(env, dict):
        raise ProbeError(f"the kit's {SERVER} MCP server is not one this step can start")
    return [command, *map(str, args)], {name: str(value) for name, value in env.items()}


class Gate:
    """An MCP client of the Grafana gate, through the `grafana` server of the run's kit, as the
    run's model reaches it: a child that speaks MCP over stdio, one for the whole step. It is
    started by the first call, so a step without one needs no server."""

    def __init__(self, mcp_path: Path, timeout: float = CALL_SECONDS):
        self._mcp_path = mcp_path
        self._timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        # What the server writes, a line at a time, and an empty one at its end.
        self._lines: queue.Queue[bytes] = queue.Queue()
        self._next = 1

    def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(msg) + "\n").encode())
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        msg_id = self._next
        self._next += 1
        deadline = time.monotonic() + self._timeout
        self._send({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise ProbeError(f"the gate did not answer {method} in {self._timeout:.0f}s") from None
            if not line:
                raise ProbeError("the gate closed the connection, or can't be reached")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == msg_id:
                if "error" in msg:
                    # A bridge answers so for a gate it can't reach, too.
                    raise ProbeError(f"the gate refused {method}, or can't be reached")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    def _connect(self) -> None:
        if self._proc is not None:
            return
        command, env = grafana_server(self._mcp_path)
        try:
            # Its stderr is dropped: a bridge quotes there what the gate answered.
            proc = subprocess.Popen(command, env={**os.environ, **env}, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise ProbeError(f"the kit's {SERVER} MCP server can't be started: {exc.strerror or type(exc).__name__}") from None
        self._proc, self._lines = proc, queue.Queue()
        threading.Thread(target=self._read, args=(proc.stdout, self._lines), daemon=True).start()
        self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "factory-assess-probes", "version": "1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    @staticmethod
    def _read(stdout: Any, lines: queue.Queue[bytes]) -> None:
        with stdout:
            for line in stdout:
                lines.put(line)
        lines.put(b"")

    def execute(self, tool: str, arguments: dict[str, Any], reason: str | None = None) -> tuple[bool, str]:
        """(failed, text): the tool's answer as the gate passes it on."""
        try:
            self._connect()
            params: dict[str, Any] = {"tool": tool, "arguments": arguments}
            if reason:
                params["reason"] = reason
            result = self._request("tools/call", {"name": "grafana_execute", "arguments": params})
        except ProbeError:
            # The next probe connects again.
            self.close()
            raise
        except OSError as exc:
            self.close()
            raise ProbeError(f"the gate did not answer: {type(exc).__name__}") from None
        content = result.get("content")
        texts = [part.get("text", "") for part in content if isinstance(part, dict)] if isinstance(content, list) else []
        return bool(result.get("isError")), "".join(text for text in texts if isinstance(text, str))

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        assert proc.stdin is not None
        # The end of its stdin ends the server, once it has closed its session at the gate.
        with contextlib.suppress(OSError):
            proc.stdin.close()
        try:
            proc.wait(timeout=CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


# --- The three sources -----------------------------------------------------------------------

Execute = Callable[[str, dict[str, Any], str | None], tuple[bool, str]]
Kubectl = Callable[[list[str]], tuple[int, str, str]]


def prometheus(probe: dict[str, Any], execute: Execute) -> dict[str, Any]:
    """An instant query, now: the series count, and the value when there is one series."""
    failed, text = execute("query_prometheus", {"datasourceUid": PROMETHEUS_UID, "expr": probe["query"],
                                                "queryType": "instant", "endTime": "now"}, None)
    if failed:
        raise ProbeError(f"Prometheus answered with an error: {_one_line(text)}")
    try:
        data = json.loads(text).get("data")
    except (ValueError, AttributeError):
        raise ProbeError("Prometheus's answer is not JSON") from None
    if isinstance(data, dict):
        # A scalar or a string result, as Prometheus's own API gives it.
        data = [{"value": data.get("result")}] if data.get("resultType") in ("scalar", "string") else data.get("result")
    if not isinstance(data, list):
        raise ProbeError("Prometheus's answer has no series list")
    observed: dict[str, Any] = {"series": len(data), "value": None}
    if len(data) == 1:
        value = data[0].get("value") if isinstance(data[0], dict) else None
        try:
            number = float(value[1])
        except (TypeError, ValueError, IndexError):
            raise ProbeError("the series has no value") from None
        observed["value"] = number if math.isfinite(number) else str(number)
    return observed


def _loki_kind(text: str) -> str:
    """What kind of error Loki or the gate gave, never its text: an error could hold a line."""
    lowered = text.lower()
    if "guardrail" in lowered:
        return "Loki's cost guardrail refused the query"
    if "needs a reason" in lowered:
        return "the gate refused the query without a reason it accepts"
    if "parse error" in lowered or "syntax error" in lowered:
        return "Loki could not parse the query"
    if "not a tool" in lowered:
        return "the gate does not offer query_loki_logs to this run"
    return "Loki or the gate answered with an error"


def loki(probe: dict[str, Any], execute: Execute, since: datetime | None, now: datetime,
         stop_at_first: bool) -> dict[str, Any]:
    """The lines the query returns from `since` to `now`, counted and never kept."""
    if since is None:
        raise ProbeError("the pull request's merge time is not known, so Loki has no window")
    start = max(since, now - timedelta(days=LOKI_DAYS))
    if start >= now:
        raise ProbeError("the merge is not before now, so Loki has no window")
    reason = _one_line(probe.get("reason") or "")[:REASON_MAX]
    lines, capped, end = 0, False, now
    # Newest first: a `none` or `some` probe is decided by the first line it finds.
    while end > start:
        begin = max(start, end - LOKI_PIECE)
        failed, text = execute("query_loki_logs", {
            "datasourceUid": LOKI_UID, "logql": probe["query"], "queryType": "range",
            "startRfc3339": _iso(begin), "endRfc3339": _iso(end), "limit": LOKI_LIMIT,
            "direction": "backward", "format": "loki",
        }, reason)
        if failed:
            raise ProbeError(_loki_kind(text))
        try:
            answer = json.loads(text)
            data = answer["data"]
            if data.get("resultType") != "streams":
                raise ProbeError("the query is a metric query, not a log query")
            piece = sum(len(stream.get("values") or []) for stream in data.get("result") or [])
            truncated = bool((answer.get("metadata") or {}).get("resultsTruncated"))
        except ProbeError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ProbeError("Loki's answer is not the shape of a log query's") from None
        lines += piece
        capped = capped or truncated or piece >= LOKI_LIMIT
        if stop_at_first and lines:
            break
        end = begin
    return {"lines": lines, "capped": capped, "since": _iso(start), "until": _iso(now)}


def _kubectl_args(probe: dict[str, Any]) -> list[str]:
    namespace, resource = probe.get("namespace"), probe.get("resource")
    name, jsonpath = probe.get("name"), probe.get("jsonpath")
    if not isinstance(namespace, str) or not NAMESPACE.fullmatch(namespace):
        raise ProbeError("the probe's namespace is not a namespace's name")
    if not isinstance(resource, str) or not DNS_NAME.fullmatch(resource):
        raise ProbeError("the probe's resource is not a resource's name")
    if name is not None and (not isinstance(name, str) or not DNS_NAME.fullmatch(name)):
        raise ProbeError("the probe's name is not an object's name")
    if jsonpath is not None and (not isinstance(jsonpath, str) or not JSONPATH.fullmatch(jsonpath)):
        raise ProbeError("the probe's jsonpath is not one")
    args = ["get", resource, *([name] if name else []), "--namespace", namespace]
    args += ["--output", f"jsonpath={jsonpath}"] if jsonpath else ["--output", "name"]
    return [*args, "--request-timeout=30s"]


def kubectl(probe: dict[str, Any], run: Kubectl) -> dict[str, Any]:
    """A read-only `kubectl get`: the objects it lists, or the jsonpath's output."""
    args = _kubectl_args(probe)
    code, out, err = run(args)
    if code != 0:
        if probe.get("name") and "NotFound" in err:
            # The named object is not there: nothing listed, nothing output.
            return {"objects": 0} if not probe.get("jsonpath") else {"output": ""}
        first = err.strip().splitlines()[0] if err.strip() else f"exit status {code}"
        raise ProbeError(f"kubectl failed: {_one_line(first)}")
    if probe.get("jsonpath"):
        return {"output": out[:OUTPUT_MAX], **({"truncated": True} if len(out) > OUTPUT_MAX else {})}
    return {"objects": len([line for line in out.splitlines() if line.strip()])}


def run_kubectl(args: list[str]) -> tuple[int, str, str]:
    try:
        done = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=KUBECTL_SECONDS,
                              stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        raise ProbeError(f"kubectl did not answer in {KUBECTL_SECONDS}s") from None
    except OSError as exc:
        raise ProbeError(f"kubectl can't be run: {exc.strerror or type(exc).__name__}") from None
    return done.returncode, done.stdout, done.stderr


# --- What is expected ------------------------------------------------------------------------


def _number(text: str) -> float:
    try:
        number = float(text.strip())
    except ValueError:
        raise ProbeError("the jsonpath's output is not a number") from None
    if not math.isfinite(number):
        raise ProbeError("the jsonpath's output is not a finite number")
    return number


def _capped_compare(op: str, at_least: float, value: float) -> bool:
    """A compare on a count that is only a lower bound: decided when every count from it up
    gives the same answer, else an error."""
    if op in (">=", ">") and OPS[op](at_least, value):
        return True
    if op == "!=" and at_least > value:
        return True
    if op in ("<=", "==") and at_least > value:
        return False
    if op == "<" and at_least >= value:
        return False
    raise ProbeError(f"Loki returned its limit of {LOKI_LIMIT} lines a query, so the count is at least {int(at_least)}: too few to decide")


def judge(probe: dict[str, Any], observed: dict[str, Any]) -> str:
    """`met` or `unmet` from what was observed; ProbeError when the expect can't read it."""
    expect = probe.get("expect") or {}
    kind = expect.get("type")
    source = probe["source"]
    if source == "prometheus":
        count: float = observed["series"]
    elif source == "loki":
        count = observed["lines"]
    elif "output" in observed:
        count = len(observed["output"].strip())
    else:
        count = observed["objects"]
    if kind == "none":
        return "met" if count == 0 else "unmet"
    if kind == "some":
        return "met" if count > 0 else "unmet"
    if kind == "compare":
        op, value = expect.get("op"), expect.get("value")
        if op not in OPS or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ProbeError("the expect is not a compare this script reads")
        if source == "prometheus":
            if observed["series"] != 1:
                raise ProbeError(f"a compare needs one series, and the query returned {observed['series']}")
            if not isinstance(observed["value"], float):
                raise ProbeError("the series' value is not a finite number")
            number = observed["value"]
        elif source == "loki":
            if observed["capped"]:
                return "met" if _capped_compare(op, observed["lines"], value) else "unmet"
            number = observed["lines"]
        elif "output" in observed:
            number = _number(observed["output"])
        else:
            number = observed["objects"]
        return "met" if OPS[op](number, value) else "unmet"
    if kind == "equals":
        if source != "kubectl" or "output" not in observed:
            raise ProbeError("equals reads a kubectl probe's jsonpath output only")
        if observed.get("truncated"):
            raise ProbeError(f"the jsonpath's output is over {OUTPUT_MAX} characters")
        return "met" if observed["output"] == expect.get("value") else "unmet"
    raise ProbeError("the expect is not one of none, some, compare and equals")


# --- The step --------------------------------------------------------------------------------


def run_probe(probe: dict[str, Any], *, execute: Execute, run: Kubectl, since: datetime | None,
              now: datetime) -> tuple[str, dict[str, Any] | None, str | None]:
    """(outcome, observed, cause) of one probe."""
    if not isinstance(probe, dict):
        return "error", None, "the probe is not an object"
    source = probe.get("source")
    observed: dict[str, Any] | None = None
    try:
        if source == "prometheus":
            if not isinstance(probe.get("query"), str):
                raise ProbeError("the probe has no query")
            observed = prometheus(probe, execute)
        elif source == "loki":
            if not isinstance(probe.get("query"), str):
                raise ProbeError("the probe has no query")
            kind = (probe.get("expect") or {}).get("type")
            observed = loki(probe, execute, since, now, stop_at_first=kind in ("none", "some"))
        elif source == "kubectl":
            observed = kubectl(probe, run)
        else:
            raise ProbeError("the probe's source is not prometheus, loki or kubectl")
        return judge(probe, observed), observed, None
    except ProbeError as exc:
        return "error", observed, _one_line(str(exc))
    except Exception as exc:  # noqa: BLE001 - a probe's error never fails the run, nor stops the next probe
        return "error", observed, _one_line(f"the probe failed: {type(exc).__name__}")


def run_all(spec: dict[str, Any], *, execute: Execute, run: Kubectl,
            clock: Callable[[], datetime] = lambda: datetime.now(UTC),
            monotonic: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """The rows of `probe-results.json`, a row per probe of the spec, in its order."""
    merged_at = spec.get("merged_at")
    try:
        since = datetime.fromisoformat(merged_at) if isinstance(merged_at, str) else None
        if since is not None and since.tzinfo is None:
            since = None
    except ValueError:
        since = None
    deadline = monotonic() + STEP_SECONDS
    rows = []
    for entry in spec.get("probes") or []:
        entry = entry if isinstance(entry, dict) else {}
        probe = entry.get("probe")
        if monotonic() > deadline:
            outcome, observed, cause = "error", None, f"the probe step's {STEP_SECONDS}s ran out before this probe"
        else:
            outcome, observed, cause = run_probe(probe, execute=execute, run=run, since=since, now=clock())
        row = {"item": entry.get("item"), "probe": probe, "outcome": outcome, "observed": observed, "at": _iso(clock())}
        if cause is not None:
            row["cause"] = cause
        rows.append(row)
    return {"pr": spec.get("pr"), "merged_at": merged_at if since is not None else None, "rows": rows}


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: probes.py <probes.json> <probe-results.json>", file=sys.stderr)
        return 2
    spec_path, out_path = Path(argv[1]), Path(argv[2])
    try:
        spec = json.loads(spec_path.read_text())
        if not isinstance(spec, dict):
            raise TypeError("not an object")
    except (OSError, ValueError, TypeError) as exc:
        print(f"probes: {spec_path} can't be read: {type(exc).__name__}", file=sys.stderr)
        return 2
    gate = Gate(spec_path.with_name(MCP_FILE))
    try:
        results = run_all(spec, execute=gate.execute, run=run_kubectl)
    finally:
        gate.close()
    # The kit is read-only but for this file (factory-run.sh): written in place, whole.
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(results, indent=1) + "\n")
    counts = {outcome: sum(1 for row in results["rows"] if row["outcome"] == outcome) for outcome in ("met", "unmet", "error")}
    print(f"probes: {len(results['rows'])} run, met={counts['met']} unmet={counts['unmet']} error={counts['error']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
