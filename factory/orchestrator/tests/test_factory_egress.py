"""What a run may write out (egress.py, #3275): the record of what it read, the hooks'
check before a write, and the runner's check of a result. The hooks run as the real script,
with a hook event on stdin, as Claude Code runs them."""

import json
import re
import subprocess
import sys
import time
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from factory.orchestrator import config, egress

SCRIPT = Path(egress.__file__)
# silhouette's read-only kubeconfig, as the deploy-check role names it (homelab#4375).
SILHOUETTE = "--kubeconfig=/var/home/factory/.kube/silhouette.yaml"
LINE = "2026-11-30T08:00:01Z level=error consumer failed to read the uploaded scan from the inbox folder"
COPY = "The consumer failed to read the uploaded scan from the inbox folder, since 08:00."
OWN_WORDS = "The consumer has logged read errors since 08:00 (kubectl logs -n paperless deploy/consumer)."


@pytest.fixture
def run_dir(tmp_path):
    (tmp_path / "kit" / "check").mkdir(parents=True)
    (tmp_path / "kit" / "check" / "egress.json").write_text(json.dumps({"critical_namespaces": ["paperless", "mail"]}))
    (tmp_path / "repos" / "homelab").mkdir(parents=True)
    # The role's Bash rules: what a command on a line may start with.
    (tmp_path / "kit" / "role").mkdir()
    allow = [f"Bash({word} *)" for word in ("gh", "kubectl", "python3", "date", "jq", "head", "cat", "true", "echo", "tee", "nice")]
    (tmp_path / "kit" / "role" / "settings.json").write_text(json.dumps({"permissions": {"allow": allow}}))
    return tmp_path


def hook(run_dir, mode, event):
    """Run the hook as Claude Code does: the kit's copy, the event on stdin."""
    script = run_dir / "kit" / "check" / "egress.py"
    script.write_bytes(SCRIPT.read_bytes())
    event = {"cwd": str(run_dir), **event}
    return subprocess.run([sys.executable, "-I", str(script), mode], input=json.dumps(event), capture_output=True, text=True, check=False)


def read_logs(run_dir, command, output=LINE):
    done = hook(run_dir, "record", {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                                     "tool_input": {"command": command},
                                     "tool_response": {"stdout": output, "stderr": "", "interrupted": False}})
    assert done.returncode == 0, done.stderr


def write(run_dir, name, content):
    return hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": "Write",
                                    "tool_input": {"file_path": str(run_dir / name), "content": content}})


# --- The pieces -------------------------------------------------------------------------------


def test_shingles_are_eight_words_within_a_line():
    assert len(egress.shingles("one two three four five six seven")) == 0
    assert len(egress.shingles("one two three four five six seven eight")) == 1
    assert len(egress.shingles("one two three four\nfive six seven eight")) == 0
    # Case and punctuation do not hide a copy.
    assert egress.shingles("One, two; three four five six seven EIGHT") == egress.shingles("one two three four five six seven eight")


@pytest.mark.parametrize(
    "text, kinds",
    [
        ("a mail to someone@prins.id bounced", ["an email address"]),
        ("Co-Authored-By: Claude <noreply@anthropic.com>", []),
        ("by 12345+someone@users.noreply.github.com", []),
        ("the payee NL91ABNA0417164300 was refused", ["an IBAN"]),
        ("the payee NL91 ABNA 0417 1643 00 was refused", ["an IBAN"]),
        ("NL12ABNA0417164300 fails the mod-97 check", []),
        ("revision 4b8c2f0e9a1d3c5e7f9b0a2c4e6d8f1a3b5c7d9e", []),
        ("https://share.prins.id/share/AbCdEfGhIjKlMnOpQrStUv", ["a share key"]),
        ("kubectl logs -n paperless deploy/consumer --since-time=2026-11-30T08:00:00Z", []),
    ],
)
def test_shapes(text, kinds):
    assert egress.shapes(text) == kinds


@pytest.mark.parametrize(
    "command, namespaces",
    [
        ("kubectl logs -n music deploy/navidrome", {"music"}),
        ("kubectl logs deploy/x --namespace=paperless", {"paperless"}),
        ("kubectl logs -nmail pod/x", {"mail"}),
        # kubectl takes the last flag: every one counts.
        ("kubectl logs -n music --namespace=paperless pod/x", {"music", "paperless"}),
        ("kubectl logs pod/x", {""}),
        # A global flag before the verb, and output that isn't logs, count too.
        ("kubectl -n paperless logs pod/x", {"paperless"}),
        ("kubectl get events -n music", {"music"}),
        ("kubectl describe pod -A", {""}),
        # Every kubectl on the line, a newline or an operator apart.
        ("kubectl logs -n music a && kubectl logs b", {"music", ""}),
        ("kubectl logs x\nkubectl logs -n music y", {"", "music"}),
        ("date; /usr/bin/kubectl logs -n mail x | tail", {"mail"}),
        ("kubectl logs -n 'music", {""}),
        ("gh pr view 12", None),
        # Inside a quoted word, or maybe the value of the flag before it: can't tell.
        ('echo "run kubectl logs"', {""}),
        ("kubectl logs -c -n music pod/x", {"", "music"}),
        # Another cluster's kubeconfig, before or after the namespace, hides none of it.
        (f"kubectl get pods -n ci-runner {SILHOUETTE} -o json", {"ci-runner"}),
        (f"kubectl get pods {SILHOUETTE} -n ci-runner", {"ci-runner"}),
    ],
)
def test_kubectl_namespaces(command, namespaces):
    assert egress.kubectl_namespaces(command) == namespaces


# --- A deploy check on silhouette (homelab#4375) ----------------------------------------------


@pytest.fixture
def deploy_check(run_dir):
    """A run directory with the committed deploy-check settings, which the hook reads too."""
    settings = config.DEFAULT_PATH.parent / "roles" / "deploy-check" / "settings.json"
    (run_dir / "kit" / "role" / "settings.json").write_bytes(settings.read_bytes())
    return run_dir


def permitted(run_dir, command):
    """Whether the role's rules let the line run, as Claude Code reads them under `dontAsk`:
    each command on it needs an allow rule that matches from its first word, and no deny."""
    rules = json.loads((run_dir / "kit" / "role" / "settings.json").read_text())["permissions"]

    def matched(words, kind):
        patterns = [rule[5:-1] for rule in rules[kind] if rule.startswith("Bash(")]
        return any(fnmatchcase(" ".join(words), pattern) for pattern in patterns)

    pieces = egress._pieces(command)
    return bool(pieces) and all(matched(words, "allow") and not matched(words, "deny") for words in pieces)


@pytest.mark.parametrize(
    "command",
    [
        f"kubectl get application silhouette -n argocd {SILHOUETTE} -o json",
        f"kubectl get application silhouette -n argocd {SILHOUETTE} -o json | jq .status.sync",
        f"kubectl get pods -A {SILHOUETTE}",
        f"kubectl describe pod runner-0 -n ci-runner {SILHOUETTE}",
        f"kubectl events -n ci-runner {SILHOUETTE} --types=Warning",
    ],
)
def test_a_deploy_check_may_read_silhouette(deploy_check, command):
    assert permitted(deploy_check, command)
    done = bash(deploy_check, command)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "command",
    [
        f"kubectl delete pod runner-0 -n ci-runner {SILHOUETTE}",
        f"kubectl apply -f result.json {SILHOUETTE}",
        f"kubectl patch application silhouette -n argocd {SILHOUETTE} --type=merge -p x",
        f"kubectl annotate application silhouette -n argocd {SILHOUETTE} x=y",
        f"kubectl rollout restart statefulset/runner -n ci-runner {SILHOUETTE}",
        f"kubectl exec runner-0 -n ci-runner {SILHOUETTE} -- true",
        f"kubectl create token factory-agent -n kube-system {SILHOUETTE}",
        # The flag before the verb matches no rule, a read's included: the role says where it goes.
        f"kubectl {SILHOUETTE} delete pod runner-0 -n ci-runner",
        f"kubectl {SILHOUETTE} get pods -A",
        # Nor does a write behind a read on the same line.
        f"kubectl get pods -A {SILHOUETTE} && kubectl delete pod runner-0 -n ci-runner {SILHOUETTE}",
        f"kubectl get pod runner-0 -n ci-runner {SILHOUETTE} -o json | kubectl replace {SILHOUETTE} -f -",
    ],
)
def test_a_deploy_check_may_not_write_to_silhouette(deploy_check, command):
    """The role's rules. The account behind the kubeconfig has no write and no Secret either:
    test_factory_silhouette_rbac.py."""
    assert not permitted(deploy_check, command)


# --- The hooks --------------------------------------------------------------------------------


def test_a_copied_line_is_refused_in_prose(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    refused = write(run_dir, "result.json", json.dumps({"close": {"summary": COPY}}))
    assert refused.returncode == 2
    assert "copies a log line" in refused.stderr and "own words" in refused.stderr
    # The refusal never repeats the line.
    assert "inbox folder" not in refused.stderr
    assert write(run_dir, "result.json", json.dumps({"close": {"summary": OWN_WORDS}})).returncode == 0


def test_prose_is_refused_for_a_shape_even_with_nothing_read(run_dir):
    refused = write(run_dir, "comment.md", "Mail for someone@prins.id was deferred.")
    assert refused.returncode == 2 and "an email address" in refused.stderr
    assert write(run_dir, "comment.md", "Mail was deferred for one recipient.").returncode == 0


def test_code_is_checked_against_critical_reads_only_and_not_for_shapes(run_dir):
    read_logs(run_dir, "kubectl logs -n music deploy/navidrome", "scan of the library failed because the index lock was held")
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    code = run_dir / "repos" / "homelab" / "x.py"
    # A log message from a namespace outside the list may be fixed in the code.
    assert write(run_dir, "repos/homelab/x.py", 'log("scan of the library failed because the index lock was held")').returncode == 0
    assert write(run_dir, "repos/homelab/x.py", 'AUTHOR = "someone@prins.id"').returncode == 0
    # A line from a critical namespace may not go into code.
    refused = write(run_dir, "repos/homelab/x.py", f'FIXTURE = "{LINE}"')
    assert refused.returncode == 2 and str(code.relative_to(run_dir)) in refused.stderr


def test_an_unknown_namespace_counts_as_critical(run_dir):
    read_logs(run_dir, "kubectl logs pod/consumer-abc")
    assert write(run_dir, "repos/homelab/x.py", f'FIXTURE = "{LINE}"').returncode == 2


def test_grafana_lines_count_as_critical(run_dir):
    done = hook(run_dir, "record", {"hook_event_name": "PostToolUse", "tool_name": egress.GRAFANA_TOOL,
                                     "tool_input": {"tool": "query_loki_logs", "arguments": {"logql": '{namespace="music"}'}},
                                     "tool_response": [{"type": "text", "text": json.dumps({"data": [{"line": LINE}]})}]})
    assert done.returncode == 0
    assert (run_dir / "egress" / "critical.bin").stat().st_size > 0
    assert write(run_dir, "repos/homelab/x.py", f'FIXTURE = "{LINE}"').returncode == 2


def test_an_edit_is_checked_as_the_file_would_be(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    body = run_dir / "body.md"
    body.write_text("The consumer failed to read the uploaded scan\n")
    # Each piece is under eight words; together they copy the line.
    refused = hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                       "tool_input": {"file_path": str(body), "old_string": "scan\n",
                                                      "new_string": "scan from the inbox folder\n"}})
    assert refused.returncode == 2


def test_an_inline_gh_write_is_checked(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    refused = hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                       "tool_input": {"command": f'gh pr comment 12 --body "{COPY}"'}})
    assert refused.returncode == 2
    allowed = hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                       "tool_input": {"command": "kubectl logs -n paperless deploy/consumer"}})
    assert allowed.returncode == 0


def test_other_events_pass(run_dir):
    assert hook(run_dir, "record", {"tool_name": "Read", "tool_input": {}, "tool_response": LINE}).returncode == 0
    assert not (run_dir / "egress").exists()
    assert hook(run_dir, "check", {"tool_name": "Read", "tool_input": {"file_path": "x"}}).returncode == 0


def test_the_record_stops_at_its_size(run_dir, monkeypatch):
    monkeypatch.setattr(egress, "RECORD_MAX_BYTES", 3 * egress.HASH_BYTES)
    egress.record({"tool_name": "Bash", "tool_input": {"command": "kubectl logs -n paperless x"},
                   "tool_response": {"stdout": " ".join(f"w{i}" for i in range(20))}}, run_dir, run_dir / "kit")
    assert (run_dir / "egress" / "critical.bin").stat().st_size == 3 * egress.HASH_BYTES
    assert (run_dir / "egress" / "full").exists()


# --- A request to the tool gateway (homelab#4526) ---------------------------------------------


def request(run_dir, **change):
    call = {
        "capability": "rollout-restart",
        "target": "music/deployment/navidrome",
        "justification": "The changed ConfigMap is live and the pod still runs with the one from before the merge.",
        "time_limit_minutes": 15,
    }
    return hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": egress.REQUEST_TOOL, "tool_input": call | change})


@pytest.mark.parametrize("namespace", ["music", "paperless"])
@pytest.mark.parametrize("field", ["justification", "target"])
def test_a_request_that_copies_a_line_the_run_read_is_stopped(deploy_check, namespace, field):
    # A request is prose: a copy from any namespace is refused.
    read_logs(deploy_check, f"kubectl describe pod -n {namespace} consumer")
    refused = request(deploy_check, **{field: COPY})
    assert refused.returncode == 2
    assert "this request can't be sent: it copies a log line" in refused.stderr
    assert "inbox folder" not in refused.stderr


@pytest.mark.parametrize("field", ["justification", "target"])
@pytest.mark.parametrize(
    "text, kind",
    [
        ("mail for someone@prins.id waits", "an email address"),
        ("the payee NL91ABNA0417164300 waits", "an IBAN"),
        ("https://share.prins.id/share/AbCdEfGhIjKlMnOpQrStUv", "a share key"),
    ],
)
def test_a_request_that_holds_a_personal_shape_is_stopped(deploy_check, field, text, kind):
    refused = request(deploy_check, **{field: text})
    assert refused.returncode == 2 and kind in refused.stderr


def test_a_plain_request_passes(deploy_check):
    read_logs(deploy_check, "kubectl logs -n paperless deploy/consumer")
    done = request(deploy_check)
    assert done.returncode == 0, done.stderr
    assert request(deploy_check, justification=OWN_WORDS).returncode == 0


def test_a_request_that_cant_be_read_is_refused(deploy_check):
    event = {"hook_event_name": "PreToolUse", "tool_name": egress.REQUEST_TOOL, "tool_input": "x"}
    assert hook(deploy_check, "check", event).returncode == 2


# What an incident run may ask for beside the web (homelab#4787), each with a target of its shape.
INCIDENT_ASKS = [
    ("scale-to-zero", "music/deployment/navidrome"),
    ("suspend-cronjob", "music/scan"),
    ("pause-sync", "argocd/music"),
    ("database-metadata", "music"),
]


@pytest.fixture
def incident(run_dir):
    """A run directory with the committed incident settings, whose hook covers a request."""
    settings = config.DEFAULT_PATH.parent / "roles" / "incident" / "settings.json"
    (run_dir / "kit" / "role" / "settings.json").write_bytes(settings.read_bytes())
    (entry,) = json.loads(settings.read_text())["hooks"]["PreToolUse"]
    assert re.fullmatch(entry["matcher"], egress.REQUEST_TOOL)
    assert [command["command"] for command in entry["hooks"]] == ['python3 -I "$CLAUDE_PROJECT_DIR/kit/check/egress.py" check']
    return run_dir


@pytest.mark.parametrize(("capability", "target"), INCIDENT_ASKS)
def test_an_incident_run_s_request_is_checked_before_it_leaves(incident, capability, target):
    read_logs(incident, "kubectl describe pod -n music navidrome")
    ask = {"capability": capability, "target": target}
    done = request(incident, **ask, justification="Each run of it overwrites good data, and the fix is not live yet.")
    assert done.returncode == 0, done.stderr
    for field in ("justification", "target"):
        refused = request(incident, **ask | {field: COPY})
        assert refused.returncode == 2 and "this request can't be sent: it copies a log line" in refused.stderr
        refused = request(incident, **ask | {field: "mail for someone@prins.id waits"})
        assert refused.returncode == 2 and "an email address" in refused.stderr


# --- The web, through the tool gateway (homelab#4576) -----------------------------------------


def fetch(run_dir, url):
    return hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": egress.FETCH_TOOL, "tool_input": {"url": url}})


def search(run_dir, query):
    return request(run_dir, capability="web-search", target=query)


def page(run_dir, url):
    return request(run_dir, capability="web-fetch", target=url)


def reason(run_dir, text):
    return request(run_dir, capability="web-fetch", target="https://example.org/notes", justification=text)


# Each way a text leaves with a call for the web, and what the refusal calls the call.
WAYS = [(fetch, "fetch"), (page, "request"), (search, "request"), (reason, "request")]


def twice(text):
    return quote(quote(text, safe=""), safe="")


def every_character(text):
    return "".join(f"%{byte:02x}" for byte in text.encode())


ENCODINGS = [str, quote, quote_plus, twice, every_character]


@pytest.mark.parametrize("encode", ENCODINGS)
@pytest.mark.parametrize(("way", "called"), WAYS)
def test_a_call_for_the_web_that_copies_a_line_the_run_read_is_stopped(run_dir, way, called, encode):
    read_logs(run_dir, "kubectl logs -n music deploy/navidrome")
    refused = way(run_dir, f"https://example.org/search?q={encode(COPY)}")
    assert refused.returncode == 2
    assert f"this {called} can't be sent: it copies a log line" in refused.stderr
    assert "inbox folder" not in refused.stderr


@pytest.mark.parametrize("encode", ENCODINGS)
@pytest.mark.parametrize(("way", "called"), WAYS)
@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("someone@prins.id", "an email address"),
        ("NL91ABNA0417164300", "an IBAN"),
        ("NL91 ABNA 0417 1643 00", "an IBAN"),
        ("https://share.prins.id/share/AbCdEfGhIjKlMnOpQrStUv", "a share key"),
    ],
)
def test_a_call_for_the_web_that_holds_a_personal_shape_is_stopped(run_dir, way, called, encode, text, kind):
    refused = way(run_dir, f"https://example.org/search?q={encode(text)}")
    assert refused.returncode == 2 and f"this {called} can't be sent: it holds {kind}" in refused.stderr


@pytest.mark.parametrize("between", ["%0A", "%0D%0A", "%09", "\n", "+", "%2B", "/", "-"])
def test_no_separator_hides_a_copied_line_in_a_url(run_dir, between):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    refused = fetch(run_dir, f"https://example.org/{between.join(COPY.split())}")
    assert refused.returncode == 2 and "it copies a log line" in refused.stderr


def test_a_text_encoded_too_deep_to_read_is_refused(run_dir):
    text = "a b"
    for _ in range(egress.DECODE_MAX):
        text = quote(text, safe="")
    assert fetch(run_dir, f"https://example.org/{text}").returncode == 0
    refused = fetch(run_dir, f"https://example.org/{quote(text, safe='')}")
    assert refused.returncode == 2 and "percent-encoded more than" in refused.stderr


@pytest.mark.parametrize("way", [way for way, _ in WAYS])
@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/paperless-ngx/paperless-ngx/releases/tag/v2.20.1",
        "https://docs.example.org/a%20page?version=1.2%2B3&q=read+error+after+upgrade#100%25",
        "https://cdn.jsdelivr.net/npm/react@18.3.1/package.json",
        "paperless consumer read error after upgrade to 2.20",
    ],
)
def test_a_plain_call_for_the_web_passes(run_dir, way, text):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    done = way(run_dir, text)
    assert done.returncode == 0, done.stderr


def test_a_fetch_that_cant_be_read_is_refused(run_dir):
    event = {"hook_event_name": "PreToolUse", "tool_name": egress.FETCH_TOOL, "tool_input": "x"}
    assert hook(run_dir, "check", event).returncode == 2


@pytest.mark.parametrize("tool", [egress.REQUEST_TOOL, egress.FETCH_TOOL])
@pytest.mark.parametrize("role", ["assess", "deploy-check", "incident", "plan", "review", "work"])
def test_each_role_s_hook_covers_a_request_and_a_fetch(role, tool):
    settings = config.DEFAULT_PATH.parent / "roles" / role / "settings.json"
    hooks = json.loads(settings.read_text())["hooks"]["PreToolUse"]
    covering = [command["command"] for entry in hooks if re.fullmatch(entry["matcher"], tool) for command in entry["hooks"]]
    assert covering == ['python3 -I "$CLAUDE_PROJECT_DIR/kit/check/egress.py" check']


# --- The runner's check -----------------------------------------------------------------------


def test_check_result(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    record = {"critical.bin": (run_dir / "egress" / "critical.bin").read_bytes()}
    copied = json.dumps({"close": {"outcome": "unhealthy", "summary": OWN_WORDS, "evidence": [COPY]}}).encode()
    assert "copies a log line" in egress.check_result(copied, record)
    assert egress.check_result(json.dumps({"close": {"summary": OWN_WORDS}}).encode(), record) is None
    assert "an IBAN" in egress.check_result(json.dumps({"close": {"summary": "to NL91ABNA0417164300"}}).encode(), {})


# --- An image reference with a digest is one word (homelab#4523) --------------------------------

DIGEST = "sha256:" + "0123456789abcdef" * 4
IMAGE = f"ghcr.io/sometimeskind/some-app:v1.2.3-rc.1@{DIGEST}"
PULL_LINE = f'Warning Failed kubelet Failed to pull image "{IMAGE}": the registry refused this request after three slow attempts'


def record_files(run_dir):
    return {path.name: path.read_bytes() for path in (run_dir / "egress").iterdir()}


@pytest.mark.parametrize("namespace", ["music", "paperless"])
@pytest.mark.parametrize(
    "output",
    [
        json.dumps({"spec": {"containers": [{"name": "some-app", "image": IMAGE}]}}, indent=2),
        f"    Image:          {IMAGE}\n    Image ID:       docker-pullable://{IMAGE}\n",
        IMAGE,
    ],
)
def test_a_result_may_name_the_image_a_read_showed(run_dir, namespace, output):
    read_logs(run_dir, f"kubectl get pods -n {namespace} -o json", output)
    result = json.dumps({"close": {"outcome": "healthy", "live": {"by": "image", "value": IMAGE}}})
    done = write(run_dir, "result.json", result)
    assert done.returncode == 0, done.stderr
    # Nothing recorded at all is a pass for the runner too.
    record = record_files(run_dir) if (run_dir / "egress").exists() else {}
    assert egress.check_result(result.encode(), record) is None


@pytest.mark.parametrize(
    "copy",
    [
        # After the reference, up to it, and across it.
        "The registry refused this request after three slow attempts.",
        f"warning failed kubelet failed to pull image {IMAGE}",
        f"It failed to pull image {IMAGE}: the registry refused this.",
        # The reference beside a copy hides nothing.
        f"{IMAGE}: the registry refused this request after three slow attempts",
    ],
)
def test_a_copied_line_that_holds_an_image_is_still_refused(run_dir, copy):
    read_logs(run_dir, "kubectl describe pod -n music some-app", PULL_LINE)
    result = json.dumps({"close": {"summary": copy}})
    refused = write(run_dir, "result.json", result)
    assert refused.returncode == 2 and "copies a log line" in refused.stderr
    assert "copies a log line" in egress.check_result(result.encode(), record_files(run_dir))


@pytest.mark.parametrize(
    "reference",
    [
        IMAGE,
        f"ghcr.io/sometimeskind/some-app@{DIGEST}",
        f"localhost:5000/team/some_app:Latest@{DIGEST}",
        f"postgres:17@{DIGEST}",
    ],
)
def test_an_image_with_a_digest_is_one_word(reference):
    assert egress._words(f'pulled "{reference}", then') == ["pulled", reference.lower(), "then"]
    assert egress._words(f"--image={reference}") == ["image", reference.lower()]
    assert egress._words(f"docker-pullable://{reference}") == ["docker", "pullable", reference.lower()]


@pytest.mark.parametrize(
    "text, words",
    [
        ("ghcr.io/sometimeskind/some-app:v1.2", 7),  # a tag, no digest
        (DIGEST, 2),
        (f"some-app@{DIGEST[:-1]}", 4),  # one digit short
        (f"some-app@{DIGEST}0", 4),  # one digit over
        (f"read failed {IMAGE}", 3),
        # Words that only touch a reference are not part of it.
        (f"a:b:c:d:some-app:v1@{DIGEST}", 5),
    ],
)
def test_everything_else_is_counted_by_its_words(text, words):
    assert len(egress._words(text)) == words


@pytest.mark.parametrize("piece", ["a", "a.", "a/", "a:", "a//", "a--", "a__", "a:1/"])
def test_a_long_word_that_is_no_image_is_read_in_linear_time(piece):
    # What a run reads may hold anything, and a hook that stalls on it records nothing.
    # Linear takes milliseconds here, quadratic minutes.
    start = time.process_time()
    assert egress._words(piece * 50_000)
    assert time.process_time() - start < 5


def test_the_check_fails_closed(run_dir):
    script = run_dir / "kit" / "check" / "egress.py"
    script.write_bytes(SCRIPT.read_bytes())
    for stdin in ("not json", "[1, 2]"):
        done = subprocess.run([sys.executable, "-I", str(script), "check"], input=stdin, capture_output=True, text=True, check=False)
        assert done.returncode == 2 and "refused" in done.stderr
    # A record that can't be read is a refusal too, not a pass.
    (run_dir / "egress").mkdir()
    (run_dir / "egress" / "critical.bin").mkdir()
    assert write(run_dir, "result.json", "{}").returncode == 2


def bash(run_dir, command):
    return hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


def test_a_kubectl_read_anywhere_on_the_line_is_recorded(run_dir):
    read_logs(run_dir, "date && kubectl -n paperless logs deploy/consumer")
    assert write(run_dir, "repos/homelab/x.py", f'FIXTURE = "{LINE}"').returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        f'kubectl get pods -n music && gh pr comment 12 --body "{COPY}"',
        f'date\ngh issue comment 12 --body "{COPY}"',
        f'gh pr create --title t --body "{COPY}"',
    ],
)
def test_a_gh_write_anywhere_on_the_line_is_checked(run_dir, command):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    assert bash(run_dir, command).returncode == 2


def test_a_file_a_command_sends_is_checked_as_prose(run_dir):
    read_logs(run_dir, "kubectl logs -n music deploy/navidrome")
    # Written under repos/, where a copy from outside the critical list may go …
    notes = run_dir / "repos" / "homelab" / "notes.txt"
    notes.write_text(LINE)
    # … but sent as a comment, it is prose.
    for command in (
        "gh pr comment 12 --body-file repos/homelab/notes.txt",
        f"gh pr comment 12 --body-file={notes}",
        "gh pr comment 12 -F repos/homelab/notes.txt",
        "gh pr comment 12 -Frepos/homelab/notes.txt",
        "gh pr comment 12 -F=repos/homelab/notes.txt",
        "gh pr create -wF repos/homelab/notes.txt",
        "python3 kit/role/git_work.py commit --file repos/homelab/notes.txt",
    ):
        refused = bash(run_dir, command)
        assert refused.returncode == 2 and "notes.txt can't be sent" in refused.stderr
    (run_dir / "comment.md").write_text(OWN_WORDS)
    assert bash(run_dir, "gh pr comment 12 --body-file comment.md").returncode == 0
    assert bash(run_dir, "gh pr comment 12 --body-file missing.md").returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        "gh pr comment 12 --body-file - < repos/homelab/notes.txt",
        "gh pr comment 12 --body-file -",
        'gh pr comment 12 --body "$(cat repos/homelab/notes.txt)"',
        "gh pr comment 12 --body `cat notes`",
        'gh pr comment 12 --body "open',
        # Read from another directory, or through the shell's expansion.
        "cd repos/homelab && gh pr comment 12 --body-file comment.md",
        "gh pr comment 12 --body-file $HOME/comment.md",
        "gh pr comment 12 --body-file ~/comment.md",
        "gh pr comment 12 -F",
        "gh pr comment 12 --body-file repos/homelab/note*.txt",
        "gh pr comment 12 --body-file repos/homelab/{notes,x}.txt",
        "gh pr comment 12 --body-file repos/homelab/note?.txt",
        "gh pr comment 12 --body-file=~/comment.md",
        "env -C repos/homelab gh pr comment 12 --body-file comment.md",
        "true && command cd repos/homelab && gh pr comment 12 --body-file comment.md",
        "echo comment.md | xargs gh pr comment 12 --body-file",
    ],
)
def test_a_writing_line_the_check_cant_read_is_refused(run_dir, command):
    assert bash(run_dir, command).returncode == 2


def test_a_title_with_operators_inside_quotes_is_read(run_dir):
    (run_dir / "body.md").write_text(OWN_WORDS)
    command = 'gh pr create --title "fix: the consumer (#3275); retries & logs" --body-file body.md'
    assert bash(run_dir, command).returncode == 0


def test_a_multiedit_is_checked_and_an_unreadable_file_call_is_refused(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    body = run_dir / "body.md"
    body.write_text("The consumer failed to read the uploaded scan\n")
    edits = [{"old_string": "scan\n", "new_string": "scan from\n"}, {"old_string": "from\n", "new_string": "from the inbox folder\n"}]
    multi = {"hook_event_name": "PreToolUse", "tool_name": "MultiEdit", "tool_input": {"file_path": str(body), "edits": edits}}
    assert hook(run_dir, "check", multi).returncode == 2
    for tool, tool_input in (
        ("MultiEdit", {"file_path": str(body), "edits": "x"}),
        ("Edit", {"file_path": str(body), "old_string": 1, "new_string": "x"}),
        ("NotebookEdit", {"notebook_path": str(run_dir / "x.ipynb")}),
        ("Write", {"content": "no path"}),
    ):
        assert hook(run_dir, "check", {"tool_name": tool, "tool_input": tool_input}).returncode == 2, tool


def file_call(run_dir, tool, tool_input):
    return hook(run_dir, "check", {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input})


def test_a_repos_file_is_checked_on_what_the_write_adds(run_dir):
    # A file of the clone already holds a run the run read in a critical namespace (#3833).
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    doc = run_dir / "repos" / "homelab" / "README.md"
    doc.write_text(f"# Notes\n\n{LINE}\n\nThe first section.\nThe second section.\n")
    # An Edit elsewhere in the file keeps the run and adds nothing read.
    edit = {"file_path": str(doc), "old_string": "The first section.", "new_string": "The first section, revised."}
    assert file_call(run_dir, "Edit", edit).returncode == 0
    edits = [{"old_string": "The first section.", "new_string": "The first part."},
             {"old_string": "The second section.", "new_string": "The second part."}]
    assert file_call(run_dir, "MultiEdit", {"file_path": str(doc), "edits": edits}).returncode == 0
    # So does a Write of the whole file with one line changed.
    whole = doc.read_text().replace("The second section.", "The second section, revised.")
    assert write(run_dir, "repos/homelab/README.md", whole).returncode == 0
    # The same run added to another file of the clone, or as a new file, is refused.
    other = run_dir / "repos" / "homelab" / "other.md"
    other.write_text("Another file.\n")
    added = {"file_path": str(other), "old_string": "Another file.\n", "new_string": f"Another file.\n{LINE}\n"}
    refused = file_call(run_dir, "Edit", added)
    assert refused.returncode == 2 and "repos/homelab/other.md" in refused.stderr
    assert write(run_dir, "repos/homelab/other.md", f"Another file.\n{LINE}\n").returncode == 2
    assert write(run_dir, "repos/homelab/new.md", f"{LINE}\n").returncode == 2
    # And a run the write completes from pieces already in the file is one it adds.
    pieces = run_dir / "repos" / "homelab" / "pieces.md"
    pieces.write_text("The consumer failed to read the uploaded scan\n")
    completed = {"file_path": str(pieces), "old_string": "scan\n", "new_string": "scan from the inbox folder\n"}
    assert file_call(run_dir, "Edit", completed).returncode == 2


def test_prose_is_still_checked_whole(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    body = run_dir / "body.md"
    body.write_text(f"{COPY}\n\nThe first section.\n")
    # The run was in the file before the write: a prose file goes out whole, so it is refused.
    edit = {"file_path": str(body), "old_string": "The first section.", "new_string": "The first part."}
    assert file_call(run_dir, "Edit", edit).returncode == 2
    assert write(run_dir, "body.md", f"{COPY}\n\nThe first part.\n").returncode == 2


def test_a_file_outside_the_run_is_prose(run_dir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere") / "x.txt"
    assert write(run_dir, str(outside), "Mail for someone@prins.id was deferred.").returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        "true && gh pr comment 12 --body-file comment.md",
        "gh pr comment 12 --body-file comment.md; date",
        "gh pr comment 12 --body-file comment.md | tee x",
        "nice gh pr comment 12 --body-file comment.md",
        "gh pr comment 12 --body $'a\\x40b'",
        'gh pr create --title "[WIP] x" --body-file comment.md',
        "gh pr comment 12 --body-file comment\\.md",
        # Not a known read, so a write, whatever its verb.
        "gh api repos/x/y/issues/1/comments -F body=@notes.txt",
        "gh release upload v1 notes.txt | cat",
        "gh pr view 12 --input notes.txt | cat",
        "echo gh pr comment 12 | cat",
        # A command run from inside a read, and a comment shlex and bash would read apart.
        "gh pr view 1 `gh pr comment 12 --body-file notes.txt` | cat",
        "gh pr view 1 $(gh pr comment 12 --body-file notes.txt) | cat",
        "gh pr view 1 --jq '\"gh\"' | gh pr comment 12 --body-file notes.txt",
        "gh pr comment 12 --body-file comment.md#x",
    ],
)
def test_a_writing_line_is_read_in_one_shape_only(run_dir, command):
    (run_dir / "comment.md").write_text(OWN_WORDS)
    refused = bash(run_dir, command)
    assert refused.returncode == 2 and "one shape" in refused.stderr


def test_the_shapes_the_roles_use_pass(run_dir):
    (run_dir / "comment.md").write_text(OWN_WORDS)
    (run_dir / "message.txt").write_text("fix: retry the consumer's read (#3275)\n")
    for command in (
        "gh pr comment 12 --repo sometimeskind/homelab --body-file comment.md",
        "python3 kit/role/git_work.py commit --file message.txt",
        # A read is not a write, whatever its jq says.
        "gh pr view 12 --json files --jq '.files[].path' | head -5",
        "kubectl get pods -n music && gh run list --limit 3",
    ):
        assert bash(run_dir, command).returncode == 0, command


GIT_READ = "python3 kit/check/git_read.py factory"


@pytest.mark.parametrize(
    "command",
    [
        f'{GIT_READ} grep -n -e "gh" HEAD -- factory/orchestrator/tests/test_factory_egress.py',
        f'{GIT_READ} grep -n -e "run gh pr comment" HEAD',
        f"{GIT_READ} grep -n -E -e 'gh (pr|issue) [a-z]+|git_work\\.py' HEAD",
        f"{GIT_READ} show HEAD:factory/roles/work/git_work.py",
        # Literal to bash inside single quotes: an anchor, and a substitution searched for.
        f"{GIT_READ} grep -n -e 'gh$' HEAD",
        f"{GIT_READ} grep -n -e '`gh`' -e '$(gh pr view' HEAD",
    ],
)
def test_a_single_git_read_line_is_no_write_whatever_it_searches_for(run_dir, command):
    done = bash(run_dir, command)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "beside",
    [
        " && gh pr comment 12 --body-file comment.md",
        "; gh pr comment 12 --body-file comment.md",
        "\ngh pr comment 12 --body-file comment.md",
        " & gh pr comment 12 --body-file comment.md",
        " | gh pr comment 12 --body-file -",
        " | head -5",
        # Into a file named as a word a command may start with, so it reaches this check.
        " > head",
        " <(gh pr comment 12 --body-file comment.md)",
        " $(gh pr comment 12 --body-file comment.md)",
        ' "$(gh pr comment 12 --body-file comment.md)"',
        " `gh pr comment 12 --body-file comment.md`",
        ' "`gh pr comment 12 --body-file comment.md`"',
        # Single quotes inside double ones, or inside `$[…]`, quote nothing to bash.
        " \"'$(gh pr comment 12 --body-file comment.md)'\"",
        " $['$(gh pr comment 12 --body-file comment.md)']",
        # Bash 5.3 runs a command in `${ …; }` too.
        ' "${ gh pr comment 12 --body-file comment.md; }"',
        # Where shlex and bash part on what is quoted.
        " $'\\'' $(gh pr comment 12 --body-file comment.md) \\'",
    ],
)
def test_gh_beside_a_git_read_command_is_still_refused(run_dir, beside):
    (run_dir / "comment.md").write_text(OWN_WORDS)
    refused = bash(run_dir, f'{GIT_READ} grep -n -e "gh" HEAD{beside}')
    assert refused.returncode == 2 and "one shape" in refused.stderr


def test_a_git_read_line_that_names_gh_is_still_checked_for_copies_and_shapes(run_dir):
    read_logs(run_dir, "kubectl logs -n paperless deploy/consumer")
    copied = bash(run_dir, f'{GIT_READ} grep -e "gh" -e "{COPY}" HEAD')
    assert copied.returncode == 2 and "copies a log line" in copied.stderr
    shaped = bash(run_dir, f'{GIT_READ} grep -e "gh" -e "someone@prins.id" HEAD')
    assert shaped.returncode == 2 and "an email address" in shaped.stderr


@pytest.mark.parametrize(
    "command, word",
    [
        ('kubectl get pods -n music | head "gh"', "gh"),
        ("true && gh pr comment 12 --body-file comment.md", "gh"),
        ("true && python3 kit/role/git_work.py push", "git_work.py"),
        # The read beside it is not what made the line count.
        ("gh pr view 12 && python3 kit/role/git_work.py push", "git_work.py"),
    ],
)
def test_the_shape_refusal_names_the_word_that_made_the_line_count(run_dir, command, word):
    refused = bash(run_dir, command)
    assert refused.returncode == 2 and f"counts as writing out because it names {word}," in refused.stderr


@pytest.mark.parametrize(
    "command",
    [
        # A comment to bash, a quoted word to shlex: the write on the next line was hidden.
        "gh pr view 1 # '\ngh pr comment 12 --body-file notes.txt\n'",
        # A command name built by the shell, and a wrapper the role doesn't allow.
        "X=g; ${X}h pr comment 12 --body-file notes.txt",
        "xargs gh pr comment 12 --body-file notes.txt",
        "env gh pr comment 12 --body-file notes.txt",
        "\\gh pr comment 12 --body-file notes.txt",
    ],
)
def test_a_line_bash_would_read_otherwise_is_refused(run_dir, command):
    assert bash(run_dir, command).returncode == 2


def test_a_comment_or_a_quote_across_lines_makes_a_kubectl_read_critical():
    assert egress.kubectl_namespaces("kubectl logs -n music x # y") == {""}
    assert egress.kubectl_namespaces("kubectl logs -n music 'x\ny'") == {""}


def test_a_line_is_refused_without_the_roles_settings(run_dir):
    (run_dir / "kit" / "role" / "settings.json").unlink()
    assert bash(run_dir, "kubectl get pods -n music").returncode == 2


@pytest.mark.parametrize(
    "command, comment",
    [
        ("gh pr view 1 # x", True),
        ("gh pr view 1;# x", True),
        ("gh pr view 1 --repo a#b", False),
        ('gh pr create --title "fix: x (#3275)"', False),
        ("gh pr create --title 'fix: x #3275'", False),
        ("gh pr view 1 \\# x", False),
        ("#x", True),
    ],
)
def test_a_comment_is_where_bash_reads_one(command, comment):
    assert egress._has_comment(command) is comment


@pytest.mark.parametrize(
    "command",
    [
        "kubectl logs -n $NS pod/x",
        'kubectl logs -n "$(echo paperless)" pod/x',
        "kubectl logs -n mu$'s'ic pod/x",
        "kubectl logs -n `echo mail` pod/x",
        "kubectl logs -n Music pod/x",
    ],
)
def test_a_namespace_that_isnt_a_plain_name_is_one_it_cant_tell(command):
    assert "" in egress.kubectl_namespaces(command)


@pytest.mark.parametrize(
    "command",
    [
        "kubectl logs -n music {-n,paperless} pod/x",
        "kubectl logs -n music -pn paperless pod/x",
        "kubectl logs -n music pod/x*",
        "kubectl get pods -n music -o jsonpath='{$.items[*].metadata.name}'",
    ],
)
def test_an_expansion_or_a_bundled_n_counts_as_critical(command):
    assert "" in egress.kubectl_namespaces(command)
