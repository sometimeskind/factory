"""homelab#4464: deploy/silhouette/grafana-gate/, the Grafana gate of the factory's run pods.

The gate runs in this process on a loopback port, against a fake API that lists pods and a fake
mcp-grafana (a script speaking MCP over stdio that writes down each start and each call). A pod's
address is a loopback one of its own (127.0.0.11, …): the client binds its end of the connection
to it, so the gate reads the source address from the connection as it would a pod's. Nothing here
reaches Grafana or a cluster."""

import http.client
import importlib.util
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import tomllib
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "silhouette"
PROGRAM = DEPLOY / "grafana-gate" / "grafana-gate.py"
POLICY = DEPLOY / "grafana-gate" / "grafana-gate-policy.toml"

spec = importlib.util.spec_from_file_location("silhouette_grafana_gate", PROGRAM)
gate_mod = importlib.util.module_from_spec(spec)
sys.modules["silhouette_grafana_gate"] = gate_mod
spec.loader.exec_module(gate_mod)

TOKEN = "glsa_t0ken"
API_TOKEN = "api-t0ken"
RUN = "deploy-check-20261130T080000Z-abc123"
OTHER_RUN = "work-20261130T081500Z-def456"
ADDRESS, OTHER_ADDRESS, STRANGER = "127.0.0.11", "127.0.0.12", "127.0.0.13"

LINES = {"datasourceUid": "loki", "logql": '{namespace="paperless"} |= "error"'}
METRIC = {"datasourceUid": "prometheus", "expr": "ALERTS"}

# What homelab's policy held on 2026-12-25 (trunk, as this copy was made).
STAGES = {"assess", "incident", "work", "review", "deploy-check"}
UPSTREAM_ARGS = (
    "--disable-write", "--disable-api", "--disable-rendering",
    "--enabled-tools", "prometheus,loki,alerting,datasource,search,dashboard,annotations",
    "--usage-stats", "disabled",
    "--loki-enforced-matchers", 'namespace!="immich-public-proxy"',
    "--loki-label-enumeration-fallback", "unfiltered",
    "--loki-guardrail-mode", "enforce",
    "--loki-guardrail-max-range", "24h",
    "--max-loki-log-limit", "50",
)
CRITICAL = {
    "mail", "paperless", "immich", "stalwart", "firefly-iii", "transaction-pipeline", "wallabag",
    "grimmory", "home-assistant", "bulwark", "scan-bridge", "prefect", "postgres", "pocket-id",
    "matrix",
}
TOOLS = {
    "open": {
        "list_datasources", "get_datasource", "check_datasources_health", "query_prometheus",
        "query_prometheus_histogram", "list_prometheus_metric_names",
        "list_prometheus_metric_metadata", "list_prometheus_label_names",
        "list_prometheus_label_values", "alerting_rules_read", "alerting_silences_read",
        "list_loki_label_names", "list_loki_label_values", "query_loki_stats",
    },
    "loki-logs": {"query_loki_logs"},
    "loki-pinned": {"query_loki_patterns"},
    "gated": {
        "alerting_manage_routing", "search_dashboards", "search_folders", "get_dashboard_by_uid",
        "get_dashboard_summary", "get_dashboard_property", "get_dashboard_panel_queries",
        "list_dashboard_versions", "get_annotations", "get_annotation_tags",
    },
}
# mcp-grafana offers more than the policy names: these two stay hidden.
UPSTREAM_TOOLS = sorted({"generate_deeplink", "update_dashboard"}.union(*TOOLS.values()))

FAKE_UPSTREAM = textwrap.dedent(
    """\
    #!{python} -I
    import json, os, sys, time
    TOKEN = os.environ.get("GRAFANA_SERVICE_ACCOUNT_TOKEN")
    def note(**seen):
        with open({record!r}, "a") as record:
            record.write(json.dumps(seen) + "\\n")
    note(start=sys.argv[1:], token=TOKEN, url=os.environ.get("GRAFANA_URL"))
    print("starting with", TOKEN, file=sys.stderr, flush=True)
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method, result, error = msg["method"], None, None
        with open({delays!r}) as delays:
            time.sleep(json.load(delays).get(method, 0))
        if method == "initialize":
            result = {{"protocolVersion": "2025-06-18", "capabilities": {{"tools": {{}}}}, "serverInfo": {{"name": "fake"}}}}
        elif method == "tools/list":
            # A notification first: the gate must skip it while it waits for its answer.
            print(json.dumps({{"jsonrpc": "2.0", "method": "notifications/message", "params": {{}}}}), flush=True)
            result = {{"tools": [{{"name": n, "description": "the " + n + " tool", "inputSchema": {{"type": "object"}}}}
                                for n in {tools!r}]}}
        elif method == "tools/call":
            arguments = msg["params"]["arguments"]
            note(tool=msg["params"]["name"], arguments=arguments)
            do = arguments.get("do")
            if do == "hang":
                time.sleep(600)
            if do == "exit":
                sys.exit(1)
            if do == "fail":
                error = {{"code": -32000, "message": "refused with " + TOKEN}}
            text = "the token is " + TOKEN if do == "leak" else json.dumps(msg["params"])
            result = {{"content": [{{"type": "text", "text": text}}]}}
        member = {{"error": error}} if error else {{"result": result}}
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], **member}}), flush=True)
        if method == "tools/call" and do == "answer, then stop reading":
            time.sleep(600)
    """
)


def pod(address, run=RUN, uid="uid-1", phase="Running", stage=None, **changes):
    labels = {gate_mod.RUN_LABEL: run, gate_mod.STAGE_LABEL: stage or run.rsplit("-", 2)[0]}
    return {
        "metadata": {"name": f"run-{uid}", "namespace": "factory-runs", "uid": uid,
                     "labels": changes.get("labels", labels)},
        "spec": {"hostNetwork": True} if changes.get("host_network") else {},
        "status": {"phase": phase, "podIP": address},
    }


def serve(server):
    """In a thread, looking for its shutdown often: the default is twice a second, and each test
    ends two servers."""
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()


class FakeApi(ThreadingHTTPServer):
    """The pods of factory-runs, filtered by address as the API does it."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeApiHandler)
        self.pods = []
        self.answer = None  # (status, body), in place of the pods
        self.seen = []
        serve(self)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def close(self):
        self.shutdown()
        self.server_close()


class FakeApiHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        self.server.seen.append((path, self.headers.get("Authorization")))
        selector = urllib.parse.parse_qs(query)["fieldSelector"][0]
        items = [p for p in self.server.pods if selector == f"status.podIP={p['status']['podIP']}"]
        status, body = self.server.answer or (200, json.dumps({"kind": "PodList", "items": items}))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body.encode())


class Client:
    """One run's MCP client, speaking HTTP as homelab's mcp-http-stdio does: a POST a message,
    the session's header once it has one, a DELETE at the end."""

    def __init__(self, port, address, headers=None):
        self.port, self.address, self.headers = port, address, headers or {}
        self.session = None
        self.texts = []

    def send(self, verb, message=None, path="/mcp", session=None):
        headers = {"Accept": "application/json, text/event-stream", **self.headers}
        if session or self.session:
            headers["Mcp-Session-Id"] = session or self.session
        if message is not None:
            headers["Content-Type"] = "application/json"
        body = message if message is None or isinstance(message, str) else json.dumps(message)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60, source_address=(self.address, 0))
        try:
            connection.request(verb, path, body=body, headers=headers)
            response = connection.getresponse()
            text = response.read().decode()
        finally:
            connection.close()
        self.texts.append(str(response.getheaders()) + text)
        return response, json.loads(text) if text else None

    def request(self, method, params=None):
        return self.send("POST", {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})

    def open(self):
        response, answer = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        assert response.status == 200
        self.session = response.getheader("Mcp-Session-Id")
        assert self.session
        response, empty = self.send("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert (response.status, empty) == (202, None)
        return answer["result"]

    def search(self, **arguments):
        response, answer = self.request("tools/call", {"name": "grafana_search", "arguments": arguments})
        assert response.status == 200 and answer["id"] == 7
        return answer["result"]

    def execute(self, tool, arguments, **more):
        response, answer = self.request(
            "tools/call", {"name": "grafana_execute", "arguments": {"tool": tool, "arguments": arguments, **more}}
        )
        assert response.status == 200 and answer["id"] == 7
        return answer["result"]


class World:
    """The gate with its fakes."""

    def __init__(self, tmp_path):
        self.api = FakeApi()
        self.api.pods = [pod(ADDRESS), pod(OTHER_ADDRESS, OTHER_RUN, "uid-2")]
        self.counts_dir = tmp_path / "counts"
        self.token_file = tmp_path / "token"
        self.token_file.write_text(TOKEN + "\n")
        self.record = tmp_path / "upstream.jsonl"
        self.delays = tmp_path / "delays.json"
        self.slow({})
        upstream = tmp_path / "mcp-grafana"
        upstream.write_text(FAKE_UPSTREAM.format(
            python=sys.executable, record=str(self.record), delays=str(self.delays), tools=UPSTREAM_TOOLS,
        ))
        upstream.chmod(0o755)
        credentials = tmp_path / "api"
        credentials.mkdir()
        (credentials / "token").write_text(API_TOKEN)
        self.env = {
            "GRAFANA_GATE_LISTEN": "127.0.0.1:0",
            "GRAFANA_GATE_TOKEN_FILE": str(self.token_file),
            "GRAFANA_GATE_UPSTREAM": str(upstream),
            "GRAFANA_GATE_COUNTS_DIR": str(self.counts_dir),
            "GRAFANA_GATE_API_URL": self.api.url,
            "GRAFANA_GATE_API_CREDENTIALS": str(credentials),
        }
        self.logs = []
        self.server = gate_mod.Server(gate_mod.read_settings(self.env), self.logs.append)
        serve(self.server)

    def client(self, address=ADDRESS, headers=None):
        return Client(self.server.server_port, address, headers)

    def opened(self, address=ADDRESS):
        client = self.client(address)
        client.open()
        return client

    def slow(self, delays):
        """How many seconds mcp-grafana takes to answer each method, from its next request on."""
        self.delays.write_text(json.dumps(delays))

    def upstream(self):
        """What mcp-grafana saw: one entry a start and one a call. Empty when it never ran."""
        return [json.loads(line) for line in self.record.read_text().splitlines()] if self.record.exists() else []

    def calls(self):
        return [seen["tool"] for seen in self.upstream() if "tool" in seen]

    def logged(self, event):
        return [line for line in self.logs if line.startswith(f"event={event} ")]

    def counts(self, run):
        data = json.loads((self.counts_dir / f"{run}.json").read_text())
        return data["calls"], data["gated"], data["refused"]

    def close(self):
        self.server.shutdown()
        self.server.close()
        self.api.close()


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.close()


def text_of(result):
    return result["content"][0]["text"]


def wait_for(condition):
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.02)


# --- A run pod is served ----------------------------------------------------------------------


def test_a_running_pod_is_served_both_tools(world):
    client = world.client()
    hello = client.open()
    assert hello["protocolVersion"] == "2025-06-18" and hello["capabilities"] == {"tools": {}}
    _, answer = client.request("tools/list")
    assert [tool["name"] for tool in answer["result"]["tools"]] == ["grafana_search", "grafana_execute"]
    # Nothing so far needed mcp-grafana.
    assert world.upstream() == []

    listed = {tool["name"]: tool["needs"] for tool in json.loads(text_of(client.search()))["tools"]}
    assert set(listed) == set().union(*TOOLS.values())
    assert listed["query_prometheus"] == "nothing" and listed["search_dashboards"] == "reason"
    loki = json.loads(text_of(client.search(query="LOKI")))["tools"]
    assert loki and all("loki" in tool["name"] for tool in loki)

    result = client.execute("query_prometheus", METRIC)
    assert json.loads(text_of(result)) == {"name": "query_prometheus", "arguments": METRIC}
    start, call = world.upstream()
    assert start["start"] == ["-t", "stdio", *UPSTREAM_ARGS]
    assert (start["token"], start["url"]) == (TOKEN, "https://grafana.prins.id")
    assert call == {"tool": "query_prometheus", "arguments": METRIC}


def test_the_pods_are_read_from_factory_runs_with_the_gates_own_account(world):
    world.opened()
    assert set(world.api.seen) == {("/api/v1/namespaces/factory-runs/pods", f"Bearer {API_TOKEN}")}
    # Once a request: initialize and its notification.
    assert len(world.api.seen) == 2


def test_a_delete_ends_the_session_and_its_mcp_grafana(world):
    client = world.opened()
    client.execute("query_prometheus", METRIC)
    response, _ = client.send("DELETE")
    assert response.status == 204
    wait_for(lambda: world.logged("grafana-closed"))
    # 404 is what makes the bridge open a new session.
    assert client.request("tools/list")[0].status == 404
    assert client.send("DELETE")[0].status == 404


def test_a_session_unused_for_long_ends(world, monkeypatch):
    client = world.opened()
    world.server.sessions.end_idle()
    assert client.request("ping")[0].status == 200
    monkeypatch.setattr(gate_mod, "SESSION_IDLE", -1.0)
    world.server.sessions.end_idle()
    assert client.request("ping")[0].status == 404


def test_a_pod_holds_only_so_many_sessions(world):
    other = world.opened(OTHER_ADDRESS)
    clients = [world.opened() for _ in range(gate_mod.SESSIONS_PER_POD + 1)]
    assert [client.request("ping")[0].status for client in clients] == [404] + [200] * gate_mod.SESSIONS_PER_POD
    assert other.request("ping")[0].status == 200


def test_what_is_not_mcp_is_answered_with_an_error(world):
    client = world.client()
    assert client.request("tools/list")[0].status == 400  # no session yet
    client.open()
    assert client.send("GET")[0].status == 405
    assert client.send("POST", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, path="/other")[0].status == 404
    assert client.send("POST", "not json")[0].status == 400
    assert client.send("POST", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}])[0].status == 400
    assert client.request("resources/list")[1]["error"]["code"] == -32601
    assert client.request("tools/call", {"name": "query_prometheus", "arguments": {}})[1]["error"]["code"] == -32602
    assert client.execute("query_prometheus", None)["isError"] is True
    assert client.execute("query_prometheus", METRIC, reason=5)["isError"] is True
    assert world.calls() == []


# --- Who is refused ---------------------------------------------------------------------------


def refused_pods():
    malformed = [
        "deploy-check", "20261130T080000Z-abc123", "deploy-check-20261130T080000Z-ABC123",
        "deploy-check-20261130T080000Z-abc1234", f"x/{RUN}", f"{RUN}\n",
    ]
    return {
        "no-pod-at-all": ([], "is no pod"),
        "another-address": ([pod(OTHER_ADDRESS)], "is no pod"),
        "two-live-pods": ([pod(ADDRESS), pod(ADDRESS, OTHER_RUN, "uid-9")], "more than one live pod"),
        "a-pending-second-pod": ([pod(ADDRESS), pod(ADDRESS, OTHER_RUN, "uid-9", "Pending")], "more than one live pod"),
        **{f"a-{phase}-pod": ([pod(ADDRESS, phase=phase)], "not Running")
           for phase in ("Pending", "Succeeded", "Failed", "Unknown")},
        "no-labels": ([pod(ADDRESS, labels=None)], "both labels"),
        "no-stage-label": ([pod(ADDRESS, labels={gate_mod.RUN_LABEL: RUN})], "both labels"),
        "no-run-label": ([pod(ADDRESS, labels={gate_mod.STAGE_LABEL: "deploy-check"})], "both labels"),
        **{f"malformed-run-{n}": ([pod(ADDRESS, run, stage="deploy-check")], "not a run ID")
           for n, run in enumerate(malformed)},
        "another-stages-run": ([pod(ADDRESS, stage="work")], "not its run ID's stage"),
        "a-stage-without-grafana": ([pod(ADDRESS, "plan-20261130T080000Z-abc123")], "has no Grafana"),
        "on-the-nodes-network": ([pod(ADDRESS, host_network=True)], "node's network"),
    }


def assert_refused(world, client, status, why):
    """Neither a call in the open session nor a new session is answered, each refusal is
    logged, and mcp-grafana was never started."""
    before = len(world.logged("grafana-refused"))
    call = {"name": "grafana_execute", "arguments": {"tool": "query_prometheus", "arguments": METRIC}}
    for method, params in (("tools/call", call), ("initialize", {}), ("tools/list", {})):
        response, answer = client.request(method, params)
        assert response.status == status
        assert why in answer["error"]["message"] and "result" not in answer
    lines = world.logged("grafana-refused")[before:]
    assert len(lines) == 3 and all(f"address={client.address} " in line and why in line for line in lines)
    assert world.upstream() == []
    assert not list(world.counts_dir.iterdir())


@pytest.mark.parametrize(("pods", "why"), refused_pods().values(), ids=refused_pods())
def test_a_pod_that_names_no_run_is_refused(world, pods, why):
    client = world.opened()
    world.api.pods = pods
    assert_refused(world, client, 403, why)


def test_an_ended_pod_with_the_same_address_does_not_count(world):
    world.api.pods = [pod(ADDRESS, OTHER_RUN, "uid-9", "Succeeded"), pod(ADDRESS)]
    world.opened().execute("query_prometheus", METRIC)
    assert world.counts(RUN) == (1, 0, 0)


def test_a_session_of_another_pod_is_refused(world):
    """The address changed hands: the pod that has it now can't go on with the old session,
    and can open its own."""
    client = world.opened()
    world.api.pods = [pod(ADDRESS, uid="uid-9")]
    response, answer = client.request("tools/call", {"name": "grafana_search", "arguments": {}})
    assert response.status == 403 and "opened by another pod" in answer["error"]["message"]
    assert client.send("DELETE")[0].status == 403
    assert world.upstream() == []
    world.opened().execute("query_prometheus", METRIC)
    # The first pod's session was not ended by the refusals.
    world.api.pods = [pod(ADDRESS)]
    assert client.request("ping")[0].status == 200


def test_another_pods_session_id_is_no_use(world):
    client, other = world.opened(), world.client(OTHER_ADDRESS)
    other.session = client.session
    response, answer = other.request("tools/call", {"name": "grafana_search", "arguments": {}})
    assert response.status == 403 and "opened by another pod" in answer["error"]["message"]
    assert world.upstream() == []


def test_a_request_that_names_another_run_is_refused(world):
    client = world.opened()
    client.headers = {gate_mod.RUN_HEADER: OTHER_RUN}
    assert_refused(world, client, 403, "names another run")
    client.headers = {gate_mod.RUN_HEADER: RUN}
    assert client.request("ping")[0].status == 200


def test_a_forwarding_header_names_nobody(world):
    """From a stranger's address it lends no pod's name, and from a pod's it changes nothing."""
    headers = {"X-Forwarded-For": ADDRESS, "X-Real-IP": ADDRESS, "Forwarded": f"for={ADDRESS}"}
    stranger = world.client(STRANGER, headers)
    assert_refused(world, stranger, 403, "is no pod")
    client = world.client(OTHER_ADDRESS, headers)
    client.open()
    client.execute("query_prometheus", METRIC)
    assert f"run={OTHER_RUN} " in world.logged("grafana-call")[0]


@pytest.mark.parametrize(
    "answer",
    [(500, "{}"), (403, "{}"), (200, "not json"), (200, "{}"), (200, "[]"), (200, '{"items": [{}]}')],
    ids=["an-error", "forbidden", "not-json", "no-items", "a-list", "a-pod-without-a-status"],
)
def test_nothing_is_served_while_the_api_cant_be_read(world, answer):
    client = world.opened()
    world.api.answer = answer
    assert_refused(world, client, 503, "can't be read")
    world.api.answer = None
    assert client.request("ping")[0].status == 200


def test_nothing_is_served_while_the_api_is_away(world):
    client = world.opened()
    world.api.close()
    assert_refused(world, client, 503, "can't be read")


# --- When a call needs a reason ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "cls", "gated"),
    [
        # The cases of the dev box's gate (homelab's ucore/tests/test_grafana_gate.py).
        # Counts anywhere are open.
        ('sum by (pod) (count_over_time({namespace="paperless"} |~ "(?i)error" [1h]))', "loki-logs", False),
        ('rate({namespace="mail"}[5m])', "loki-logs", False),
        # A parser or formatter in a metric query can lift content into labels.
        ('sum by (x) (count_over_time({namespace="paperless"} | regexp "(?P<x>.*)" [1h]))', "loki-logs", True),
        ('sum by (msg) (count_over_time({namespace="firefly-iii"} | json [1h]))', "loki-logs", True),
        ('count_over_time({namespace="music"} | json [1h])', "loki-logs", False),
        # Lines: open when pinned outside the critical namespaces.
        ('{namespace="music"} |= "error"', "loki-logs", False),
        ('{namespace="argocd", app="x"}', "loki-logs", False),
        ('{namespace=`monitoring`}', "loki-logs", False),
        ('{namespace="paperless"} |= "error"', "loki-logs", True),
        ('{namespace=~"music|paperless"}', "loki-logs", True),
        ('{namespace=~"music"}', "loki-logs", True),
        ('{app="navidrome"}', "loki-logs", True),
        ('{namespace!="music"}', "loki-logs", True),
        # Loki ANDs the matchers: pinned to music, it reads nothing at all.
        ('{namespace="music", namespace="paperless"}', "loki-logs", False),
        ('sum without (pod) (rate({namespace="mail"}[5m]))', "loki-logs", False),
        ('sum by (pod) {namespace="mail"}', "loki-logs", True),
        ('{namespace="music\\", namespace=\\"paperless"}', "loki-logs", True),
        ('', "loki-logs", True),
        # A matcher written inside a quoted value is data to Loki, so it pins nothing.
        ('{y="namespace=`music`", namespace=~"paper.*"}', "loki-logs", True),
        ("{y=`namespace=\"music\"`, namespace=~\"paper.*\"}", "loki-logs", True),
        # An escape could spell a critical namespace (\x61 is "a"): its value is not read.
        ('{namespace="p\\x61perless"}', "loki-logs", True),
        # A comment, a parenthesised selector, an unclosed string: not followed, so gated.
        ('# a note\n{namespace="paperless"}', "loki-logs", True),
        ('({namespace="paperless"})', "loki-logs", True),
        ('{namespace="music"} |= "unclosed', "loki-logs", True),
        ('{}', "loki-logs", True),
        ('foo_over_time({namespace="paperless"}[1h])', "loki-logs", True),
        # Braces and stages inside strings are data: these read correctly.
        ('{namespace="music", x="}{"}', "loki-logs", False),
        ('{namespace="music"} |= "{namespace=`paperless`}"', "loki-logs", False),
        ('count_over_time({namespace="paperless"} |= "| json" [1h])', "loki-logs", False),
        ('count_over_time({namespace="paperless"} | label_format x="{{.y}}" [1h])', "loki-logs", True),
        ('sum(count_over_time({namespace="paperless"}[1h])) / sum(count_over_time({namespace="mail"}[1h]))',
         "loki-logs", False),
        # Every selector must be pinned outside.
        ('{namespace="music"} or {namespace="paperless"}', "loki-pinned", True),
        # Patterns are content: only pinned outside is open.
        ('{namespace="music"}', "loki-pinned", False),
        ('{namespace="stalwart"}', "loki-pinned", True),
        ('count_over_time({namespace="stalwart"}[1h])', "loki-pinned", True),
    ],
)
def test_needs_reason_for_loki(query, cls, gated):
    policy = gate_mod.load_policy(POLICY)
    assert gate_mod.needs_reason(cls, {"logql": query}, policy.critical) is gated


def test_needs_reason_for_fixed_classes():
    policy = gate_mod.load_policy(POLICY)
    assert gate_mod.needs_reason("open", {}, policy.critical) is False
    assert gate_mod.needs_reason("gated", {}, policy.critical) is True
    assert gate_mod.needs_reason("loki-logs", {"logql": 7}, policy.critical) is True


def test_a_gated_call_without_a_reason_is_refused(world):
    client = world.opened()
    for reason in ({}, {"reason": "short"}, {"reason": "two\nlines of reason here"}, {"reason": "x" * 301}):
        result = client.execute("query_loki_logs", LINES, **reason)
        assert result["isError"] is True and "needs a reason" in text_of(result)
    assert client.execute("search_dashboards", {})["isError"] is True
    assert world.calls() == []
    why = "the consumer's errors since the change went live"
    assert json.loads(text_of(client.execute("query_loki_logs", LINES, reason=why)))["name"] == "query_loki_logs"
    assert world.calls() == ["query_loki_logs"]
    assert f'class=gated outcome=forwarded reason="{why}"' in world.logged("grafana-call")[-1]
    assert world.counts(RUN) == (6, 6, 5)


def test_a_tool_outside_the_policy_is_refused(world):
    client = world.opened()
    for tool in ("update_dashboard", "grafana_api_request"):
        result = client.execute(tool, {}, reason="a reason long enough to pass")
        assert result["isError"] is True and "not a tool this run may call" in text_of(result)
    assert world.calls() == []
    assert world.counts(RUN) == (2, 0, 2)


# --- The log and the counts -------------------------------------------------------------------


def test_two_runs_are_logged_and_counted_apart(world):
    one, two = world.opened(), world.opened(OTHER_ADDRESS)
    one.execute("query_prometheus", METRIC)
    two.execute("query_loki_logs", LINES, reason="what the importer said at the failure")
    two.execute("query_loki_logs", LINES)
    one.execute("query_prometheus", METRIC)
    named = [line.split(" tool=")[0] for line in world.logged("grafana-call")]
    first = f"event=grafana-call run={RUN} stage=deploy-check"
    second = f"event=grafana-call run={OTHER_RUN} stage=work"
    assert named == [first, second, second, first]
    assert sorted(path.name for path in world.counts_dir.iterdir()) == sorted([f"{RUN}.json", f"{OTHER_RUN}.json"])
    assert world.counts(RUN) == (2, 0, 0)
    assert world.counts(OTHER_RUN) == (2, 2, 1)


def test_a_runs_sessions_and_a_restart_add_to_one_count(world):
    world.opened().execute("query_prometheus", METRIC)
    world.opened().execute("query_prometheus", METRIC)
    gate_mod.Counts(world.counts_dir, world.logs.append).add(RUN, gated=True, refused=True)
    assert world.counts(RUN) == (3, 1, 1)


def test_counts_are_kept_a_week(world):
    old, new = world.counts_dir / "old.json", world.counts_dir / "new.json"
    for path, days in ((old, 8), (new, 6)):
        path.write_text("{}")
        os.utime(path, (time.time() - days * 86400,) * 2)
    gate_mod.Counts(world.counts_dir, world.logs.append).prune()
    assert not old.exists() and new.exists()


# --- The token --------------------------------------------------------------------------------


def test_the_token_is_in_no_answer_and_no_log_line(world):
    """Even from an mcp-grafana that prints it: in an answer, an error and on its stderr."""
    client = world.opened()
    client.search()
    client.execute("query_prometheus", METRIC)
    assert text_of(client.execute("query_prometheus", {"do": "leak"})) == "the token is [redacted]"
    failed = client.execute("query_prometheus", {"do": "fail"})
    assert failed["isError"] is True and "refused with [redacted]" in text_of(failed)
    wait_for(lambda: world.logged("grafana-upstream"))
    assert "starting with [redacted]" in world.logged("grafana-upstream")[0]
    assert world.upstream()[0]["token"] == TOKEN and TOKEN not in str(world.upstream()[0]["start"])
    for text in (*client.texts, *world.logs, *(path.read_text() for path in world.counts_dir.iterdir())):
        assert TOKEN not in text and API_TOKEN not in text


@pytest.mark.parametrize("content", [None, "\n"], ids=["missing", "empty"])
def test_without_a_token_only_the_calls_are_refused(world, content):
    world.token_file.unlink()
    if content is not None:
        world.token_file.write_text(content)
    client = world.opened()
    assert len(client.request("tools/list")[1]["result"]["tools"]) == 2
    for result in (client.search(), client.execute("query_prometheus", METRIC)):
        assert result["isError"] is True and "no Grafana token" in text_of(result)
    assert world.upstream() == []
    assert "outcome=refused-no-token" in world.logged("grafana-call")[0]
    assert world.counts(RUN) == (1, 0, 1)
    # The token arrives: no restart, and no new session.
    world.token_file.write_text(TOKEN)
    assert "isError" not in client.execute("query_prometheus", METRIC)


# --- mcp-grafana that hangs or dies -----------------------------------------------------------


def test_a_hung_call_does_not_hold_up_another_run(world):
    hung, answers = world.opened(), []
    thread = threading.Thread(target=lambda: answers.append(hung.execute("query_prometheus", {"do": "hang"})))
    thread.start()
    wait_for(lambda: world.calls() == ["query_prometheus"])
    other = world.opened(OTHER_ADDRESS)
    assert "isError" not in other.execute("query_loki_stats", {})
    assert "tools" in json.loads(text_of(other.search()))
    # Nor the run's own second session.
    assert "isError" not in world.opened().execute("query_loki_stats", {})
    assert thread.is_alive() and answers == []
    # Ending the session ends the call that waits in it.
    assert hung.send("DELETE")[0].status == 204
    thread.join(timeout=20)
    assert answers[0]["isError"] is True


def test_an_mcp_grafana_that_does_not_answer_is_ended_and_started_again(world, monkeypatch):
    client = world.opened()
    client.search()
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", 1.0)
    result = client.execute("query_prometheus", {"do": "hang"})
    assert result["isError"] is True and "did not answer tools/call" in text_of(result)
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", 30.0)
    assert json.loads(text_of(client.execute("query_prometheus", METRIC)))["arguments"] == METRIC
    assert sum("start" in seen for seen in world.upstream()) == 2
    assert world.counts(RUN) == (2, 0, 1)


@pytest.mark.parametrize(
    ("ask", "delays"),
    [
        (lambda client: client.execute("query_prometheus", METRIC),
         {"initialize": 0.75, "tools/list": 0.75, "tools/call": 1.5}),
        (lambda client: client.search(), {"initialize": 1.5, "tools/list": 1.5}),
    ],
    ids=["execute", "search"],
)
def test_one_limit_covers_the_start_and_the_call(world, monkeypatch, ask, delays):
    """homelab#4485: each request to mcp-grafana is shorter than the limit, all of them longer."""
    limit = 2.25
    assert max(delays.values()) < limit < sum(delays.values())
    client = world.opened()
    world.slow(delays)
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", limit)
    asked = time.monotonic()
    result = ask(client)
    took = time.monotonic() - asked
    assert result["isError"] is True and "did not answer" in text_of(result)
    # Before the last answer could come. What it has over the limit is for ending the child.
    assert limit <= took < sum(delays.values())

    # The next call is served by a new child, which has the whole limit again.
    world.slow({})
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", 30.0)
    assert json.loads(text_of(client.execute("query_prometheus", METRIC)))["arguments"] == METRIC
    assert sum("start" in seen for seen in world.upstream()) == 2


def test_the_limit_covers_the_wait_for_the_sessions_call_before(world, monkeypatch):
    """homelab#4485: a call that waits behind a hung one is answered within its own limit, and
    leaves the hung one's child alone."""
    client, answers = world.opened(), []
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", 15.0)
    thread = threading.Thread(target=lambda: answers.append(client.execute("query_prometheus", {"do": "hang"})))
    thread.start()
    wait_for(lambda: world.calls() == ["query_prometheus"])
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", 0.5)
    for result in (client.execute("query_prometheus", METRIC), client.search()):
        assert result["isError"] is True and "call before" in text_of(result)
    assert thread.is_alive() and answers == []
    assert sum("start" in seen for seen in world.upstream()) == 1
    # The one that waited is logged and counted as any other call.
    assert world.counts(RUN) == (1, 0, 1)
    assert client.send("DELETE")[0].status == 204
    thread.join(timeout=20)
    assert answers[0]["isError"] is True


def test_the_limit_covers_the_write_to_an_mcp_grafana_that_stopped_reading(world, monkeypatch):
    """homelab#4507: arguments larger than the pipe holds can't be written to it, and the call is
    answered all the same."""
    client, answers = world.opened(), []
    assert "isError" not in client.execute("query_prometheus", {"do": "answer, then stop reading"})
    limit, to_end_the_child = 1.0, 5.0
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", limit)
    # A pipe holds 64 KiB.
    large = {**METRIC, "padding": "x" * (gate_mod.MAX_BODY // 2)}
    thread = threading.Thread(target=lambda: answers.append(client.execute("query_prometheus", large)), daemon=True)
    asked = time.monotonic()
    thread.start()
    thread.join(timeout=limit + to_end_the_child)
    took = time.monotonic() - asked
    assert answers, "the call was not answered"
    assert limit <= took
    assert answers[0]["isError"] is True and "did not answer tools/call" in text_of(answers[0])
    assert world.counts(RUN) == (2, 0, 1)

    # The next call is served by a new child, which is given arguments of that size whole.
    monkeypatch.setattr(gate_mod, "UPSTREAM_TIMEOUT", 30.0)
    assert json.loads(text_of(client.execute("query_prometheus", large)))["arguments"] == large
    assert sum("start" in seen for seen in world.upstream()) == 2


def test_an_mcp_grafana_that_dies_is_started_again(world):
    client = world.opened()
    result = client.execute("query_prometheus", {"do": "exit"})
    assert result["isError"] is True and "exited" in text_of(result)
    assert "isError" not in client.execute("query_prometheus", METRIC)


# --- The program, the policy and the directory ------------------------------------------------


def test_the_program_runs_from_its_settings_alone(world):
    """As a pod would start it, with no token file yet; SIGTERM ends it."""
    world.token_file.unlink()
    program = subprocess.Popen(
        [sys.executable, "-I", str(PROGRAM)], env=world.env, stderr=subprocess.PIPE, text=True
    )
    try:
        line = program.stderr.readline()
        assert line.startswith("event=grafana-listening ")
        client = Client(int(line.rsplit("port=", 1)[1]), ADDRESS)
        client.open()
        assert "no Grafana token" in text_of(client.search())
        program.send_signal(signal.SIGTERM)
        assert program.wait(timeout=20) == 0
    finally:
        program.kill()
        program.communicate()


def test_the_settings_have_defaults():
    settings = gate_mod.read_settings({})
    assert (settings.host, settings.port, settings.policy) == ("0.0.0.0", 8080, POLICY)
    assert settings.api_url == "https://kubernetes.default.svc"
    assert gate_mod.read_settings({"GRAFANA_GATE_LISTEN": "[::]:9000"}).host == "::"


def test_the_policy_is_homelabs():
    policy = gate_mod.load_policy(POLICY)
    assert policy.grafana_url == "https://grafana.prins.id"
    assert policy.stages == STAGES
    assert policy.upstream_args == UPSTREAM_ARGS
    assert policy.critical == CRITICAL
    assert policy.tools == {tool: cls for cls, tools in TOOLS.items() for tool in tools}
    # Nothing in the file is left unread.
    assert set(tomllib.loads(POLICY.read_text())) == {
        "grafana_url", "stages", "upstream_args", "critical_namespaces", "tools"
    }


def test_a_policy_with_an_unknown_class_is_refused(tmp_path):
    bad = tmp_path / "policy.toml"
    bad.write_text(POLICY.read_text().replace('query_prometheus = "open"', 'query_prometheus = "free"'))
    with pytest.raises(gate_mod.GateError):
        gate_mod.load_policy(bad)


def test_the_readme_names_the_labels_and_every_setting():
    readme = (DEPLOY / "README.md").read_text()
    program = PROGRAM.read_text()
    settings = {word.split('"')[0] for word in program.split('env.get("')[1:]}
    assert len(settings) == 7
    for name in (gate_mod.RUN_LABEL, gate_mod.STAGE_LABEL, gate_mod.RUN_HEADER, *settings):
        assert f"`{name}`" in readme


def test_the_gate_is_not_deployed():
    """Its directory has no manifest and the root kustomization does not name it. The change that
    deploys it drops this test."""
    root = yaml.safe_load((DEPLOY / "kustomization.yaml").read_text())
    assert not [resource for resource in root["resources"] if "grafana" in resource]
    assert not [path for path in (DEPLOY / "grafana-gate").iterdir() if path.suffix in (".yaml", ".yml")]
