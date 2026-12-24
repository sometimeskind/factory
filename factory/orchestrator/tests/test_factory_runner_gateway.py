"""The runner's side of homelab#3991: a stage with `gateway = true` whose claim came with a
gateway token gets the tool gateway's bridge as an MCP server, and the token as a file for the
unit's credential, never in the kit."""

import asyncio
import dataclasses
import json

import pytest
from helpers_factory import STAGES, FakeSchemas, config
from test_factory_runner import (
    EXITED,
    ITEM,
    RUN_ID,
    RUN_TOKEN,
    FakeRunBoard,
    FakeSudo,
    a_run,
    untar,
)

from factory.orchestrator import runner as runner_module
from factory.orchestrator.runner import SystemdRunner
from factory.orchestrator.secret import Secret

GATEWAY_TOKEN = "gateway-token-s3cret-0123456789"
BRIDGE = "/usr/local/libexec/factory/bin/gateway-mcp"


@pytest.fixture
def definition(tmp_path):
    root = tmp_path / "checkout" / "factory"
    role = root / "roles" / "deploy-check"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You check that a merged change is live and healthy.\n")
    (role / "settings.json").write_text(json.dumps({"model": "sonnet", "permissions": {"deny": ["WebFetch"]}}))
    return root


class SeeingSudo(FakeSudo):
    """Notes which secret files are there while the wrapper's start runs."""

    def __init__(self, secrets):
        super().__init__()
        self._secrets = secrets
        self.seen = None

    def __call__(self, args, stdin):
        if args[0] == "start":
            self.seen = {path.name: path.read_text() for path in sorted(self._secrets.iterdir())}
        return super().__call__(args, stdin)


def start(tmp_path, definition, *, gateway=True, grafana=True, token=GATEWAY_TOKEN, **lean):
    stage = dataclasses.replace(STAGES["deploy-check"], kubectl=True, grafana=grafana, gateway=gateway, **lean)
    sudo = SeeingSudo(tmp_path / "runtime" / "runs" / RUN_ID)
    runner = SystemdRunner(
        config(stages={**STAGES, "deploy-check": stage}),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda board_token: FakeRunBoard([], ITEM, None) if board_token == Secret(RUN_TOKEN) else None,
        sudo=sudo,
        show=lambda run_id: EXITED,
        sha="abc1234",
        grafana_counts=tmp_path / "grafana",
        grafana_policy=tmp_path / "policy" / "grafana-gate-policy.toml",
        result_schemas=FakeSchemas(),
    )
    run = dataclasses.replace(a_run(), gateway_token=None if token is None else Secret(token))
    asyncio.run(runner.start(run))
    ((_, stdin),) = [call for call in sudo.calls if call[0][0] == "start"]
    return untar(stdin), sudo


def test_a_gateway_stage_gets_the_bridge_beside_the_grafana_gate(tmp_path, definition):
    kit, sudo = start(tmp_path, definition)
    servers = json.loads(kit["mcp.json"])["mcpServers"]
    assert set(servers) == {"grafana", "gateway"}
    assert servers["gateway"] == {"type": "stdio", "command": BRIDGE, "args": []}
    assert servers["grafana"] == runner_module.GRAFANA_MCP["mcpServers"]["grafana"]
    assert json.loads(kit["manifest.json"])["gateway"] is True
    argv = json.loads(kit["agent.json"])["argv"]
    assert argv[argv.index("--mcp-config") + 1].endswith("/kit/mcp.json")
    # The token is a file for the unit's LoadCredential= while the wrapper starts the run,
    # and gone once the start returned. It is in no file of the kit.
    assert sudo.seen["gateway-token"] == GATEWAY_TOKEN
    assert "gateway-token" not in {path.name for path in sudo._secrets.iterdir()}
    assert all(GATEWAY_TOKEN.encode() not in (content or b"") for content in kit.values())
    # The board token stays where it was: core's, and never the unit's.
    assert sudo.seen["board-token"] == RUN_TOKEN


def test_a_stage_s_lean_flags_reach_the_run_s_command_line(tmp_path, definition):
    kit, _ = start(tmp_path, definition, tools=("Bash", "Read"), static_system_prompt=True)
    argv = json.loads(kit["agent.json"])["argv"]
    assert argv[argv.index("--tools") + 1] == "Bash,Read" and "--exclude-dynamic-system-prompt-sections" in argv


def test_the_gateway_is_a_run_s_only_server_on_a_stage_without_grafana(tmp_path, definition):
    kit, _ = start(tmp_path, definition, grafana=False)
    assert set(json.loads(kit["mcp.json"])["mcpServers"]) == {"gateway"}


def test_a_claim_without_a_gateway_token_starts_the_run_without_the_gateway(tmp_path, definition):
    kit, sudo = start(tmp_path, definition, token=None)
    assert set(json.loads(kit["mcp.json"])["mcpServers"]) == {"grafana"}
    assert json.loads(kit["manifest.json"])["gateway"] is False
    assert "gateway-token" not in sudo.seen


def test_a_stage_without_the_gateway_gets_neither_the_bridge_nor_the_token(tmp_path, definition):
    kit, sudo = start(tmp_path, definition, gateway=False)
    assert set(json.loads(kit["mcp.json"])["mcpServers"]) == {"grafana"}
    assert json.loads(kit["manifest.json"])["gateway"] is False
    assert "gateway-token" not in sudo.seen
