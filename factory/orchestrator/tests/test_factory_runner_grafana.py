"""The runner's side of #3275: a stage with `grafana = true` gets the gate as its MCP server,
every kit gets the egress hooks' script, and a collected result is checked against the
run's record of what it read before it is submitted."""

import asyncio
import dataclasses
import json
import shutil
from pathlib import Path

import pytest
from helpers_factory import STAGES, config
from test_factory_runner import (
    EXITED,
    HEALTHY,
    ITEM,
    RESULTS,
    RUN_ID,
    RUN_TOKEN,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    a_run,
    harness_tail,
    run_line,
    untar,
)

from factory.orchestrator import egress
from factory.orchestrator import runner as runner_module
from factory.orchestrator.runner import SystemdRunner
from factory.orchestrator.secret import Secret

LINE = "level=error the consumer failed to read the uploaded scan from the inbox folder"
COPY = "The consumer failed to read the uploaded scan from the inbox folder."


@pytest.fixture
def definition(tmp_path):
    """A fixture role for deploy-check, as test_factory_runner's, beside no policy file."""
    root = tmp_path / "checkout" / "factory"
    role = root / "roles" / "deploy-check"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You check that a merged change is live and healthy.\n")
    (role / "settings.json").write_text(json.dumps({"model": "sonnet", "permissions": {"deny": ["WebFetch"]}}))
    (root / "results").mkdir()
    shutil.copy(RESULTS / "deploy-check.json", root / "results" / "deploy-check.json")
    return root


def make(tmp_path, definition, *, grafana=True, sudo=None, board_log=None):
    log = [] if board_log is None else board_log
    stage = dataclasses.replace(STAGES["deploy-check"], kubectl=True, grafana=grafana)
    cfg = config(stages={**STAGES, "deploy-check": stage})
    runner = SystemdRunner(
        cfg,
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard(log, ITEM, None) if token == Secret(RUN_TOKEN) else None,
        sudo=sudo or FakeSudo(),
        show=lambda run_id: EXITED,
        sha="abc1234",
        grafana_counts=tmp_path / "grafana",
        grafana_policy=tmp_path / "policy" / "grafana-gate-policy.toml",
    )
    return runner, log


def start(tmp_path, definition, **kwargs):
    sudo = kwargs.pop("sudo", None) or FakeSudo()
    runner, log = make(tmp_path, definition, sudo=sudo, **kwargs)
    asyncio.run(runner.start(a_run()))
    ((_, stdin),) = [call for call in sudo.calls if call[0][0] == "start"]
    return runner, untar(stdin), log


def test_a_grafana_stage_gets_the_gate_as_its_one_mcp_server(tmp_path, definition):
    policy = tmp_path / "policy" / "grafana-gate-policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text('critical_namespaces = ["paperless", "mail"]\n')
    _, kit, _ = start(tmp_path, definition)
    assert json.loads(kit["mcp.json"]) == runner_module.GRAFANA_MCP
    assert runner_module.GRAFANA_MCP["mcpServers"]["grafana"]["args"][-1] == "UNIX-CONNECT:/run/factory-grafana-mcp.sock"
    argv = json.loads(kit["agent.json"])["argv"]
    at = argv.index("--mcp-config")
    # Variadic: the next argument is a flag, so the prompt is never read as a config.
    assert argv[at + 1] == f"/var/home/factory/runs/{RUN_ID}/kit/mcp.json" and argv[at + 2] == "--strict-mcp-config"
    assert json.loads(kit["manifest.json"])["grafana"] is True
    assert kit["check/egress.py"] == Path(egress.__file__).read_bytes()
    assert json.loads(kit["check/egress.json"]) == {"critical_namespaces": ["mail", "paperless"]}


def test_a_stage_without_grafana_has_no_mcp_server_but_the_hooks_script(tmp_path, definition):
    _, kit, _ = start(tmp_path, definition, grafana=False)
    assert "mcp.json" not in kit
    argv = json.loads(kit["agent.json"])["argv"]
    assert "--mcp-config" not in argv and "--strict-mcp-config" in argv
    # No policy installed: every read counts as critical.
    assert json.loads(kit["check/egress.json"]) == {"critical_namespaces": []}


def finish(tmp_path, definition, collected, counts=None):
    sudo = FakeSudo(collected)
    runner, log = make(tmp_path, definition, sudo=sudo)
    asyncio.run(runner.start(a_run()))
    if counts is not None:
        (tmp_path / "grafana").mkdir()
        (tmp_path / "grafana" / f"{RUN_ID}.json").write_text(json.dumps(counts))
    queue = FakeDispatcher()
    asyncio.run(runner.finish(queue))
    return log, queue


def test_a_result_that_copies_a_line_the_run_read_is_refused_here(tmp_path, definition, capsys):
    record = b"".join(sorted(egress.shingles(LINE)))
    result = {"close": HEALTHY["close"] | {"summary": COPY}}
    log, queue = finish(tmp_path, definition, {"result.json": result, "harness.tail": harness_tail(), "egress/critical.bin": record})
    assert [call[0] for call in log] == ["my_item"]
    assert queue.releases == [("dck00001", "result-refused")]
    out = capsys.readouterr().out
    assert run_line(out)["outcome"] == "egress" and "copies a log line" in out
    assert "inbox folder" not in out


def test_a_result_with_an_address_is_refused_with_no_record(tmp_path, definition, capsys):
    result = {"close": HEALTHY["close"] | {"summary": "Mail for someone@prins.id was deferred."}}
    _, queue = finish(tmp_path, definition, {"result.json": result, "harness.tail": harness_tail()})
    assert queue.releases == [("dck00001", "result-refused")]
    assert "someone@" not in capsys.readouterr().out


def test_the_run_line_has_the_gates_counts_the_alerts_and_the_egress_check(tmp_path, definition, capsys):
    result = {"close": HEALTHY["close"] | {"alerts": {"state": "read"}}}
    files = {"result.json": result, "harness.tail": harness_tail(), "egress/other.bin": b"\x00" * 8, "egress/full": b"x"}
    log, queue = finish(tmp_path, definition, files, counts={"run": RUN_ID, "calls": 5, "gated": 1, "refused": 0})
    assert log[1:] == [("close_my_item", result["close"])] and queue.releases == []
    fields = run_line(capsys.readouterr().out)
    assert (fields["grafana"], fields["alerts"], fields["egress"]) == ("5/1/0", "read", "full")


def test_a_close_without_alerts_and_a_run_with_no_calls_say_so(tmp_path, definition, capsys):
    finish(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": harness_tail()})
    fields = run_line(capsys.readouterr().out)
    assert (fields["grafana"], fields["alerts"], fields["egress"]) == ("-", "-", "ok")
