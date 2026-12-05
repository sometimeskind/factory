"""wanted_report.py: a week's `wanted` by stage and capability, from the run lines (#3326)."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from factory.orchestrator import wanted_report
from factory.orchestrator.__main__ import _wanted

NOW = datetime(2026, 11, 30, 19, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=7)

# Run lines as the runner writes them (runner.py, `_line(event="run", …)`), read with
# `journalctl --output cat`, among the tick's other lines.
JOURNAL = """\
event=tick sha=abc123 mode=write issues=40 prs=6 read=rest,rest actions=0 written=0 errors=0 heartbeat=yes secs=4.1
event=run run=work-20261129T101500Z-aaaaaa item=it-work-1 stage=work seat=oslo session=s-1 unit=success harness=success cost_usd=1.20 model=claude-opus-5-5 egress=ok outcome=closed released=no wanted=run-code:slower,library-docs:blocked w5_start=10 w5_end=14 minutes=40
event=run run=review-20261129T120000Z-bbbbbb item=it-review-1 stage=review seat=rome session=s-2 unit=success harness=success cost_usd=0.80 model=claude-fable-5-2 egress=ok outcome=closed released=no w5_start=14 w5_end=15 minutes=12
event=error error="run work-x: the board refused the result: event=run wanted=web:blocked"
event=dispatch mode=run does=start item=it-work-2 stage=work seat=oslo
event=run run=work-20261129T180000Z-cccccc item=it-work-2 stage=work seat=oslo session=s-3 unit=success harness=success cost_usd=0.60 model=claude-opus-5-5 egress=ok outcome=closed released=no wanted=run-code:slower minutes=25
event=run run=deploy-check-20261130T080000Z-dddddd item=it-dc-1 stage=deploy-check seat=lima session=s-4 unit=success harness=success cost_usd=0.30 model=claude-sonnet-5-5 egress=ok alerts=none outcome=closed released=no wanted=metrics:slower minutes=8
event=run run=work-20261130T090000Z-eeeeee item=it-work-3 stage=work seat=oslo session=s-5 unit=success harness=success cost_usd=0.90 model=claude-opus-5-5 egress=ok outcome=closed released=no wanted=run-code:blocked minutes=60
"""


def item(item_id, run, *wants, closer=None):
    return {
        "id": item_id,
        "kind": "work",
        "claims": [{"run": "earlier-run"}, {"run": closer or run}],
        "result": {"outcome": "ready", "summary": "x", "wanted": [dict(zip(("capability", "effect", "why"), want, strict=True)) for want in wants]},
    }


ITEMS = [
    item(
        "it-work-1",
        "work-20261129T101500Z-aaaaaa",
        ("run-code", "slower", "Would have run the\nunit tests before pushing."),
        ("library-docs", "blocked", "Needed the current option list of a CLI."),
    ),
    item("it-work-2", "work-20261129T180000Z-cccccc", ("run-code", "slower", "x" * 400)),
    # The run that closed this item is not the run whose line asked: its why is not taken.
    item("it-work-3", "work-20261130T090000Z-eeeeee", ("run-code", "blocked", "Another run's reason."), closer="work-later"),
    {"id": "it-review-1", "kind": "review", "result": {"verdict": "pass", "wanted": []}},
    {"id": "it-open", "kind": "work", "result": None},
]


def test_a_run_line_without_wanted_and_one_with_two_are_read():
    found = wanted_report.runs(JOURNAL.splitlines())
    assert [run.run for run in found] == [
        "work-20261129T101500Z-aaaaaa",
        "review-20261129T120000Z-bbbbbb",
        "work-20261129T180000Z-cccccc",
        "deploy-check-20261130T080000Z-dddddd",
        "work-20261130T090000Z-eeeeee",
    ]
    assert found[0].wants == (("run-code", "slower"), ("library-docs", "blocked"))
    assert found[0].item == "it-work-1" and found[0].stage == "work"
    # No `wanted` field: the run is counted, with nothing asked.
    assert found[1].wants == ()


def test_other_lines_a_journal_prefix_and_a_repeated_line_are_handled():
    prefixed = "Nov 30 08:00:01 pilot factory-tick[4242]: event=run run=r-1 item=i stage=assess seat=paris outcome=closed wanted=web:slower"
    found = wanted_report.runs([prefixed, prefixed, "event=error error=\"event=run run=r-2\"", "no fields here"])
    assert found == [wanted_report.RunWants("r-1", "i", "assess", (("web", "slower"),))]


def test_a_malformed_wanted_entry_is_left_out():
    assert wanted_report.parse_wanted("run-code:slower,,metrics,:blocked,web:") == (("run-code", "slower"),)
    assert wanted_report.parse_wanted("") == ()


def test_the_report_counts_by_stage_and_capability_with_the_runs_and_their_whys():
    lines = wanted_report.report(wanted_report.runs(JOURNAL.splitlines()), ITEMS, SINCE)
    assert lines == [
        "wanted since=2026-11-23T19:00:00+00:00 runs=5 with_wanted=4",
        "stage=deploy-check want=metrics:slower runs=1 ids=deploy-check-20261130T080000Z-dddddd",
        "  deploy-check-20261130T080000Z-dddddd: (no why on the board)",
        "stage=work want=run-code:slower runs=2 ids=work-20261129T101500Z-aaaaaa,work-20261129T180000Z-cccccc",
        "  work-20261129T101500Z-aaaaaa: Would have run the unit tests before pushing.",
        "  work-20261129T180000Z-cccccc: " + "x" * (wanted_report.WHY_CHARS - 1) + "…",
        "stage=work want=library-docs:blocked runs=1 ids=work-20261129T101500Z-aaaaaa",
        "  work-20261129T101500Z-aaaaaa: Needed the current option list of a CLI.",
        "stage=work want=run-code:blocked runs=1 ids=work-20261130T090000Z-eeeeee",
        "  work-20261130T090000Z-eeeeee: (no why on the board)",
        (
            "capability=run-code runs=3 stages=work pattern=yes"
            " ids=work-20261129T101500Z-aaaaaa,work-20261129T180000Z-cccccc,work-20261130T090000Z-eeeeee"
        ),
        "capability=library-docs runs=1 stages=work pattern=no ids=work-20261129T101500Z-aaaaaa",
        "capability=metrics runs=1 stages=deploy-check pattern=no ids=deploy-check-20261130T080000Z-dddddd",
    ]


def test_without_the_board_the_counts_stand_and_no_why_is_printed():
    lines = wanted_report.report(wanted_report.runs(JOURNAL.splitlines()), None, SINCE)
    assert lines[1] == "whys=unavailable"
    assert not any(line.startswith("  ") for line in lines)
    assert "stage=work want=run-code:slower runs=2 ids=work-20261129T101500Z-aaaaaa,work-20261129T180000Z-cccccc" in lines


def test_a_week_with_no_wanted_prints_the_header_only():
    lines = wanted_report.report(wanted_report.runs(["event=run run=r-1 item=i stage=review outcome=closed"]), [], SINCE)
    assert lines == ["wanted since=2026-11-23T19:00:00+00:00 runs=1 with_wanted=0"]


def test_a_why_is_one_line():
    assert wanted_report.one_line("a\tb\n\nc\x07 d ") == "a b c d"
    assert wanted_report.one_line("abcdef", limit=4) == "abc…"


class FakeBoard:
    def __init__(self, items=None, fails=False):
        self.items, self.fails, self.asked = items or [], fails, []

    async def __aenter__(self):
        if self.fails:
            raise RuntimeError("board down")
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_pipeline_items(self, closed_since=None):
        self.asked.append(closed_since)
        return self.items


def args(tmp_path, **said):
    journal = tmp_path / "journal.txt"
    journal.write_text(JOURNAL)
    return argparse.Namespace(**({"config": None, "days": 7.0, "journal": journal, "no_board": False} | said))


def test_the_command_reads_the_lines_and_the_board_since_the_window_start(tmp_path, capsys):
    board = FakeBoard(ITEMS)
    assert asyncio.run(_wanted(args(tmp_path), board=board, now=NOW)) == 0
    assert board.asked == [SINCE.isoformat()]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "wanted since=2026-11-23T19:00:00+00:00 runs=5 with_wanted=4"
    assert "  work-20261129T101500Z-aaaaaa: Needed the current option list of a CLI." in out


def test_a_board_that_does_not_answer_leaves_the_counts(tmp_path, capsys):
    assert asyncio.run(_wanted(args(tmp_path), board=FakeBoard(fails=True), now=NOW)) == 0
    said = capsys.readouterr()
    assert "whys=unavailable" in said.out.splitlines()
    assert "board: RuntimeError" in said.err


def test_no_board_asks_no_board(tmp_path, capsys):
    board = FakeBoard(ITEMS)
    assert asyncio.run(_wanted(args(tmp_path, no_board=True), board=board, now=NOW)) == 0
    assert board.asked == []
    assert "whys=unavailable" in capsys.readouterr().out.splitlines()
