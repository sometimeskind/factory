"""The plan run's order script (factory/roles/plan/order.py, homelab#4078): its one write, an
`## Order` list appended to the run's own issue, against a fake gh; and the golden plan case
(factory/golden/plan/), replayed through it."""

import importlib.util
import json
import re
from pathlib import Path

import pytest
from helpers_factory import RESULTS

from factory.orchestrator import result_check

DEFINITION = Path(__file__).resolve().parents[2]
SCRIPT = DEFINITION / "roles" / "plan" / "order.py"
spec = importlib.util.spec_from_file_location("plan_order", SCRIPT)
order = importlib.util.module_from_spec(spec)
spec.loader.exec_module(order)

HOMELAB = "sometimeskind/homelab"
ITEM = {"id": "pln00001", "kind": "plan", "fields": {"kind": "plan", "issue": {"repo": HOMELAB, "number": 3001}}}
APPEND = ["append", "--issue", "3001", "--file", "order.md"]
LIST = "Add the gauge in music-pipeline.\nPage on it in homelab.\n"


class Gh:
    def __init__(self, body="## Intent\n\nThe intent.\n", state="OPEN"):
        self.calls, self.body, self.state = [], body, state

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["issue", "view"]:
            return json.dumps({"body": self.body, "state": self.state})
        return ""

    def writes(self):
        return [args for args in self.calls if args[:2] != ["issue", "view"]]

    def body_after(self):
        ((*edit, body),) = self.writes()
        assert edit == ["issue", "edit", "3001", "--repo", HOMELAB, "--body"]
        return body


def run(tmp_path, text, argv=APPEND, item=ITEM, gh=None):
    gh = gh or Gh()
    (tmp_path / "item.json").write_text(json.dumps(item))
    (tmp_path / "order.md").write_text(text)
    argv = [str(tmp_path / arg) if arg.endswith(".md") else arg for arg in argv]
    return order.main(argv, gh=gh, item_path=tmp_path / "item.json"), gh


def test_an_issue_without_a_list_gets_one_at_the_end_of_its_body_numbered_from_1(tmp_path, capsys):
    status, gh = run(tmp_path, LIST)
    assert status == 0 and capsys.readouterr().out == f"appended 1-2 to {HOMELAB}#3001\n"
    assert gh.body_after() == "## Intent\n\nThe intent.\n\n## Order\n\n1. Add the gauge in music-pipeline.\n2. Page on it in homelab.\n"


def test_the_list_goes_on_the_item_s_own_issue_alone(tmp_path):
    _, gh = run(tmp_path, LIST)
    assert gh.calls[0] == ["issue", "view", "3001", "--repo", HOMELAB, "--json", "body,state"]
    assert [args[2:5] for args in gh.writes()] == [["3001", "--repo", HOMELAB]]


@pytest.mark.parametrize(
    ("body", "first"),
    [
        ("## Intent\n\nThe intent.\n\n## Order\n\n1. One.\n2. Two.\n", 3),
        # A struck line keeps its number, and the list goes on after the highest.
        ("Intent.\n\n### Order\n\n1. One.\n~~2. Two.~~\n", 3),
        # Numbers as a planning session left them: the highest counts, not the count.
        ("Intent.\n\n## Order\n\n1. One.\n4. Four.\n", 5),
    ],
    ids=["plain", "struck", "gap"],
)
def test_an_existing_list_s_numbering_goes_on(tmp_path, capsys, body, first):
    status, gh = run(tmp_path, LIST, gh=Gh(body=body))
    assert status == 0 and capsys.readouterr().out == f"appended {first}-{first + 1} to {HOMELAB}#3001\n"
    assert gh.body_after() == f"{body}{first}. Add the gauge in music-pipeline.\n{first + 1}. Page on it in homelab.\n"


def test_the_lines_go_in_after_the_list_and_nothing_in_the_body_changes(tmp_path):
    body = "Intent.\n\n## Order\n\n1. One.\n2. Two.\n\n## Notes\n\nKept as it is.\n"
    _, gh = run(tmp_path, "Three.\n", gh=Gh(body=body))
    after = gh.body_after()
    assert after == "Intent.\n\n## Order\n\n1. One.\n2. Two.\n3. Three.\n\n## Notes\n\nKept as it is.\n"
    # Append-only: the body before, with the new line put in at one place.
    cut = after.index("3. Three.\n")
    assert after[:cut] + after[cut + len("3. Three.\n"):] == body


def test_a_body_with_crlf_line_ends_keeps_them(tmp_path):
    body = "Intent.\r\n\r\n## Order\r\n\r\n1. One.\r\n"
    _, gh = run(tmp_path, "Two.\n", gh=Gh(body=body))
    assert gh.body_after() == body + "2. Two.\r\n"


def test_a_list_that_ends_with_these_lines_already_is_unchanged(tmp_path, capsys):
    body = "Intent.\n\n## Order\n\n1. Add the gauge in music-pipeline.\n2. Page on it in homelab.\n"
    status, gh = run(tmp_path, LIST, gh=Gh(body=body))
    assert status == 0 and gh.writes() == [] and capsys.readouterr().out == f"unchanged {HOMELAB}#3001\n"


def test_a_line_may_wait_for_an_earlier_chunk(tmp_path):
    body = "Intent.\n\n## Order\n\n1. One.\n2. Two.\n"
    status, gh = run(tmp_path, "Three.\nFour, beside three. (after 1, 2)\n", gh=Gh(body=body))
    assert status == 0 and gh.body_after().endswith("3. Three.\n4. Four, beside three. (after 1, 2)\n")


@pytest.mark.parametrize(
    "item",
    [
        {**ITEM, "fields": {"kind": "plan", "issue": {"repo": HOMELAB, "number": 3002}}},
        {**ITEM, "kind": "assess", "fields": {"kind": "assess", "issue": {"repo": HOMELAB, "number": 3001}}},
        {**ITEM, "fields": {"kind": "plan", "issue": None}},
    ],
    ids=["another-issue", "not-a-plan-item", "no-issue"],
)
def test_another_issue_than_the_item_s_own_is_refused(tmp_path, capsys, item):
    status, gh = run(tmp_path, LIST, item=item)
    assert status == 1 and gh.calls == [] and capsys.readouterr().err.startswith("refused: ")


def test_a_closed_issue_is_refused(tmp_path, capsys):
    status, gh = run(tmp_path, LIST, gh=Gh(state="CLOSED"))
    assert status == 1 and gh.writes() == [] and "is not open" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("", "empty"),
        ("One.\n\nTwo.\n", "line 2 is empty"),
        ("1. One.\n", "Markdown structure"),
        ("3) One.\n", "Markdown structure"),
        ("- One.\n", "Markdown structure"),
        ("* One.\n", "Markdown structure"),
        ("## Order\n", "Markdown structure"),
        ("> One.\n", "Markdown structure"),
        ("~~One.~~\n", "Markdown structure"),
        ("```\n", "Markdown structure"),
        ("One.\tTwo.\n", "control or format character"),
        ("One" + chr(0x202E) + ".\n", "control or format character"),
        ("x" * 301 + "\n", "over 300"),
        ("Line.\n" * 21, "over 20 lines"),
        ("One (after 1) more.\n", "goes at the end"),
        ("One. (after chunk 1)\n", "write what it waits for"),
        ("One. (after 1)\n", "not an earlier chunk"),
        ("One.\nTwo. (after 3)\n", "not an earlier chunk"),
        ("One.\nTwo. (after 0)\n", "not an earlier chunk"),
    ],
    ids=[
        "empty", "blank-line", "numbered", "numbered-paren", "dash", "star", "heading", "quote", "struck", "fence",
        "tab", "format-character", "long", "too-many", "after-inside", "after-words", "after-itself",
        "after-a-later-one", "after-zero",
    ],
)
def test_a_malformed_line_is_refused_and_nothing_is_written(tmp_path, capsys, text, says):
    status, gh = run(tmp_path, text)
    err = capsys.readouterr().err
    assert status == 1 and gh.writes() == [] and err.startswith("refused: ") and says in err


def test_an_issue_with_two_order_sections_is_refused(tmp_path, capsys):
    body = "## Order\n\n1. One.\n\n### Order\n\n1. Again.\n"
    status, gh = run(tmp_path, LIST, gh=Gh(body=body))
    assert status == 1 and gh.writes() == [] and "two Order sections" in capsys.readouterr().err


def test_a_body_that_would_grow_past_the_limit_is_refused(tmp_path, capsys):
    status, gh = run(tmp_path, LIST, gh=Gh(body="x" * order.BODY_MAX))
    assert status == 1 and gh.writes() == [] and "over 60000" in capsys.readouterr().err


def test_a_line_with_one_of_the_run_s_credentials_is_refused(tmp_path, capsys, monkeypatch):
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "harness").write_text("an-opaque-credential-of-the-unit-0123\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    status, gh = run(tmp_path, "Use an-opaque-credential-of-the-unit-0123 here.\n")
    assert status == 1 and gh.calls == [] and "credentials" in capsys.readouterr().err


@pytest.mark.parametrize(
    "secret",
    [
        "ghs_s3cretGitHubToken0123456789",
        "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
        "github_pat_" + "11ABCDEFG0123456789_abcdefghij",
        "sk-ant-" + "api03-AbCdEfGhIjKlMnOpQrStUv",
        "AKIA" + "IOSFODNN7EXAMPLE",
        "xoxb-" + "1234567890-abcdefghij",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ],
    ids=["github-app", "github-classic", "github-fine-grained", "anthropic", "aws", "slack", "private-key"],
)
def test_a_line_with_a_credential_shaped_string_is_refused(tmp_path, capsys, secret):
    status, gh = run(tmp_path, f"Add the gauge with {secret} in it.\n")
    assert status == 1 and gh.calls == [] and "credential's shape" in capsys.readouterr().err


# --- the golden case: factory/golden/plan/two-repositories.md ---

GOLDEN = DEFINITION / "golden" / "plan" / "two-repositories.md"
FENCE = re.compile(r"( *)```([a-z.-]*)")


def parts():
    """The golden case's parts by their `## ` heading, each with its fenced blocks as (info
    string, content), indentation taken off. A heading inside a block (an issue's body) is the
    block's."""
    out, heading, lines, at = {}, None, GOLDEN.read_text().split("\n"), 0
    while at < len(lines):
        opened = FENCE.fullmatch(lines[at])
        if opened is None:
            if lines[at].startswith("## "):
                heading = lines[at].removeprefix("## ")
                out[heading] = []
            at += 1
            continue
        indent, info, body = opened.group(1), opened.group(2), []
        at += 1
        while lines[at] != f"{indent}```":
            body.append(lines[at].removeprefix(indent))
            at += 1
        out[heading].append((info, "\n".join(body) + "\n"))
        at += 1
    return out


def replays():
    """Each issue body, `order.md`, what the script prints and the body after, in the order the
    golden case gives them: an issue body is the latest one above the `order.md`."""
    found, body = [], None
    for heading, part in parts().items():
        by_info: dict[str, str] = {}
        for info, content in part:
            if info == "issue-body":
                body = content
            elif info in ("order.md", "stdout", "issue-body-after"):
                by_info[info] = content
        if "order.md" in by_info:
            found.append(pytest.param(body, by_info["order.md"], by_info["stdout"], by_info["issue-body-after"], id=heading))
    return found


def test_the_golden_case_has_its_parts():
    assert set(parts()) == {
        "Inputs", "Expected", "Variant: the issue has an Order list already", "Variant: a choice the operator makes",
    }
    assert len(replays()) == 2


@pytest.mark.parametrize(("body", "text", "stdout", "after"), replays())
def test_the_golden_case_s_order_list_is_what_the_script_appends(tmp_path, capsys, body, text, stdout, after):
    item = {"id": "pln09200", "kind": "plan", "fields": {"kind": "plan", "issue": {"repo": HOMELAB, "number": 9200}}}
    gh = Gh(body=body)
    status, gh = run(tmp_path, text, argv=["append", "--issue", "9200", "--file", "order.md"], item=item, gh=gh)
    assert status == 0 and capsys.readouterr().out == stdout
    ((*edit, written),) = gh.writes()
    assert edit == ["issue", "edit", "9200", "--repo", HOMELAB, "--body"] and written == after


def test_the_golden_case_s_results_are_ones_the_board_takes():
    # The plan schema as the board serves it, from the tests' own copy (homelab#4166).
    schema = result_check.load_schema(RESULTS / "plan.json")
    results = [json.loads(content) for part in parts().values() for info, content in part if info == "result.json"]
    assert [result["close"]["outcome"] for result in results] == ["planned", "operator"]
    for result in results:
        assert result_check.check(result, schema) == []


@pytest.mark.parametrize("named_by", ["the kit", "the launcher"])
def test_a_line_with_the_run_s_renewed_token_is_refused_by_its_value(tmp_path, capsys, monkeypatch, named_by):
    # homelab#3482: a plan run may pass its first hour. The value check does not rest on the
    # shape check: this token has no shape the script knows.
    renewed = tmp_path / "github-token"
    renewed.write_text("a-renewed-token-of-no-known-shape-0123\n")
    if named_by == "the kit":
        monkeypatch.delenv("FACTORY_GITHUB_TOKEN_FILE", raising=False)
        monkeypatch.setattr(order, "RENEWED_TOKEN", renewed)
    else:
        monkeypatch.setattr(order, "RENEWED_TOKEN", tmp_path / "nowhere" / "github-token")
        monkeypatch.setenv("FACTORY_GITHUB_TOKEN_FILE", str(renewed))
    assert not order.CREDENTIAL_SHAPES.search("a-renewed-token-of-no-known-shape-0123")
    status, gh = run(tmp_path, "Use a-renewed-token-of-no-known-shape-0123 here.\n")
    assert status == 1 and gh.calls == [] and "holds one of this run's credentials" in capsys.readouterr().err


@pytest.mark.parametrize("state", ["missing", "empty", "directory", "unreadable"])
def test_a_renewed_token_that_is_not_there_or_can_t_be_read_stops_no_list(tmp_path, monkeypatch, state):
    renewed = tmp_path / "github-token"
    if state == "empty":
        renewed.write_text("")
    elif state == "directory":
        renewed.mkdir()
    elif state == "unreadable":
        renewed.write_bytes(b"\xff\xfe not text")
    monkeypatch.setattr(order, "RENEWED_TOKEN", renewed)
    monkeypatch.setenv("FACTORY_GITHUB_TOKEN_FILE", str(renewed))
    assert order._credentials() == []
    status, _ = run(tmp_path, LIST)
    assert status == 0

