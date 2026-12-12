"""#3698: factory-agent has no pods/log, so no stage reads pod logs with kubectl. A run reads
them in Loki through the Grafana gate, which records a reason for a personal-data namespace
(#3275). kubernetes/agent-rbac/ is checked by scripts/tests/test_agent_rbac.py."""

import json

import pytest

from factory.orchestrator import config

DEFINITION = config.DEFAULT_PATH.parent
ROLES = sorted(path.name for path in (DEFINITION / "roles").iterdir() if path.is_dir())


@pytest.mark.parametrize("role", ROLES)
def test_no_role_allows_kubectl_logs(role):
    allow = json.loads((DEFINITION / "roles" / role / "settings.json").read_text())["permissions"]["allow"]
    assert [rule for rule in allow if rule.startswith("Bash(kubectl") and "logs" in rule] == []


@pytest.mark.parametrize("role", ROLES)
def test_a_role_with_kubectl_says_pod_logs_are_in_loki(role):
    if not config.load().stages[role].kubectl:
        pytest.skip(f"{role} has no kubectl")
    text = " ".join((DEFINITION / "roles" / role / "AGENTS.md").read_text().split())
    assert "No `kubectl logs`" in text and "no `pods/log` (#3698)" in text
    assert "`kubectl get`, `describe`, `logs`" not in text and "(`get`, `describe`, `logs`" not in text
