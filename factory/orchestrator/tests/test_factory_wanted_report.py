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


# Refusals (homelab#4526): items as `list_pipeline_items` lists what the tool gateway refused
# their runs, under the item's own `wanted` (factory-board, `refusals_view`).
def refused(run, capability, target="widgets/deployment/press", reason="It still runs the old config.", at="2026-11-29T08:00:00+00:00"):
    return {"from": "gateway", "run": run, "capability": capability, "target": target, "reason": reason, "at": at}


REFUSED_ITEMS = [
    {
        "id": "it-r-1",
        "kind": "deploy-check",
        # The run's own word stays in its result: `metrics` is no gateway capability.
        "result": {"outcome": "healthy", "wanted": [{"capability": "metrics", "effect": "slower", "why": "x"}]},
        "wanted": [
            # One run asked twice for one capability, and the item's later run once.
            refused("dc-1", "rollout-restart"),
            refused("dc-1", "rollout-restart", target="widgets/deployment/lathe"),
            refused("dc-1", "delete", target=None, reason="A finished\nJob is in the way."),
            refused("dc-2", "rollout-restart"),
        ],
    },
    # An open item: its refusals count too, but not one from before the window.
    {
        "id": "it-r-2",
        "kind": "incident",
        "result": None,
        "wanted": [refused("inc-0", "annotate", at="2026-11-01T08:00:00+00:00"), refused("inc-1", "rollout-restart", reason="y" * 400)],
    },
    {"id": "it-r-3", "kind": "review", "result": {"verdict": "pass"}},
]


def test_the_refusals_are_counted_by_stage_and_capability_once_a_run():
    assert wanted_report.refusals_report(REFUSED_ITEMS, SINCE) == [
        "refusals since=2026-11-23T19:00:00+00:00 requests=5 with_refusals=3",
        "stage=deploy-check refused=rollout-restart runs=2 ids=dc-1,dc-2",
        "  dc-1: widgets/deployment/press: It still runs the old config.",
        "  dc-1: widgets/deployment/lathe: It still runs the old config.",
        "  dc-2: widgets/deployment/press: It still runs the old config.",
        "stage=deploy-check refused=delete runs=1 ids=dc-1",
        "  dc-1: A finished Job is in the way.",
        "stage=incident refused=rollout-restart runs=1 ids=inc-1",
        "  inc-1: widgets/deployment/press: " + "y" * (wanted_report.WHY_CHARS - 1) + "…",
        "gateway=rollout-restart runs=3 stages=deploy-check,incident pattern=yes ids=dc-1,dc-2,inc-1",
        "gateway=delete runs=1 stages=deploy-check pattern=no ids=dc-1",
    ]


def test_one_run_that_asks_three_times_is_no_pattern():
    items = [{"id": "i", "kind": "deploy-check", "wanted": [refused("dc-1", "annotate") for _ in range(3)]}]
    assert wanted_report.refusals_report(items, SINCE) == [
        "refusals since=2026-11-23T19:00:00+00:00 requests=3 with_refusals=1",
        "stage=deploy-check refused=annotate runs=1 ids=dc-1",
        "  dc-1: widgets/deployment/press: It still runs the old config.",
        "gateway=annotate runs=1 stages=deploy-check pattern=no ids=dc-1",
    ]


def test_an_entry_that_is_no_refusal_is_left_out_and_an_unreadable_time_counts():
    entries = [
        "x",
        refused("dc-0", "annotate") | {"from": "run"},
        refused(None, "annotate"),
        refused("dc-1", ""),
        refused("dc-2", "annotate", at=None),
    ]
    items = [{"id": "i", "kind": "deploy-check", "wanted": entries}, {"id": "j", "kind": "work", "wanted": "x"}]
    assert [refusal.run for refusal in wanted_report.refusals(items, SINCE)] == ["dc-2"]


def test_without_the_board_the_report_says_the_refusals_were_not_read():
    assert wanted_report.refusals_report(None, SINCE) == ["refusals since=2026-11-23T19:00:00+00:00", "refused=unavailable"]


def test_the_command_prints_the_refusals_apart_from_what_the_results_wanted(tmp_path, capsys):
    assert asyncio.run(_wanted(args(tmp_path), board=FakeBoard(ITEMS + REFUSED_ITEMS), now=NOW)) == 0
    out = capsys.readouterr().out.splitlines()
    start = out.index("refusals since=2026-11-23T19:00:00+00:00 requests=5 with_refusals=3")
    end = next(i for i, line in enumerate(out) if line.startswith("grants since="))
    # The lines before are those of a week with no refusal.
    assert out[:start] == wanted_report.report(wanted_report.runs(JOURNAL.splitlines()), ITEMS, SINCE)
    assert out[start:end] == wanted_report.refusals_report(REFUSED_ITEMS, SINCE)


def test_a_board_that_does_not_answer_leaves_the_refusals_unread(tmp_path, capsys):
    assert asyncio.run(_wanted(args(tmp_path), board=FakeBoard(fails=True), now=NOW)) == 0
    assert "refused=unavailable" in capsys.readouterr().out.splitlines()


# Grants (homelab#4534): items as `list_pipeline_items` lists the board's copy of what the tool
# gateway granted their runs, under `grants` (factory-board, `grant_view`). `ended` and
# `ended_at` are there once the gateway marked it ended, `revoked_by` and `revoked_at` once the
# operator revoked it.
def granted(run, capability, recorded, expires, state, target="widgets/deployment/press", justification="It still runs the old config.", **end):
    return {
        "grant": f"g-{run}-{recorded}",
        "run": run,
        "state": state,
        "capability": capability,
        "target": target,
        "justification": justification,
        "granted_by": "policy",
        "expires": expires,
        "recorded_at": recorded,
    } | end


EXPIRED = granted(
    "dc-1", "rollout-restart", "2026-11-29T08:00:00+00:00", "2026-11-29T08:30:00+00:00", "expired", ended="expired", ended_at="2026-11-29T08:30:00+00:00"
)
CLAIM_ENDED = granted(
    "dc-1",
    "rollout-restart",
    "2026-11-29T09:00:00+00:00",
    "2026-11-29T10:00:00+00:00",
    "claim-ended",
    target="widgets/deployment/lathe",
    ended="claim-ended",
    ended_at="2026-11-29T09:12:30+00:00",
)
# The operator revoked it, and the gateway has not marked it ended yet.
REVOKED = granted(
    "dc-1",
    "annotate",
    "2026-11-29T09:00:00+00:00",
    "2026-11-29T10:00:00+00:00",
    "revoked",
    justification="Marks the\nrestart it made.",
    revoked_by="human:operator",
    revoked_at="2026-11-29T09:05:00+00:00",
)
# Past its expiry, and the gateway has not marked it ended.
LAPSED = granted("dc-2", "rollout-restart", "2026-11-29T11:00:00+00:00", "2026-11-29T12:00:00+00:00", "expired")
OPEN = granted("inc-1", "rollout-restart", "2026-11-30T18:40:00+00:00", "2026-11-30T19:40:00+00:00", "live", justification="z" * 400)
# Recorded a minute before the window, and ended in it.
BEFORE = granted(
    "inc-0", "annotate", "2026-11-23T18:59:00+00:00", "2026-11-23T20:00:00+00:00", "expired", ended="expired", ended_at="2026-11-23T20:00:00+00:00"
)

GRANTED_ITEMS = [
    {"id": "it-g-1", "kind": "deploy-check", "result": {"outcome": "healthy"}, "grants": [EXPIRED, CLAIM_ENDED, REVOKED, LAPSED]},
    {"id": "it-g-2", "kind": "incident", "result": None, "grants": [BEFORE, OPEN]},
    {"id": "it-g-3", "kind": "review", "result": {"verdict": "pass"}},
]


def test_the_grants_are_counted_by_stage_and_capability_with_the_time_held_and_the_ends():
    assert wanted_report.grants_report(GRANTED_ITEMS, SINCE, NOW) == [
        "grants since=2026-11-23T19:00:00+00:00 grants=5 with_grants=3",
        "stage=deploy-check granted=rollout-restart grants=3 runs=2 held_minutes=102.5 ends=expired:2,claim-ended:1 ids=dc-1,dc-2",
        "  dc-1: expired held_minutes=30.0 widgets/deployment/press: It still runs the old config.",
        "  dc-1: claim-ended held_minutes=12.5 widgets/deployment/lathe: It still runs the old config.",
        "  dc-2: expired held_minutes=60.0 widgets/deployment/press: It still runs the old config.",
        "stage=deploy-check granted=annotate grants=1 runs=1 held_minutes=5.0 ends=revoked:1 ids=dc-1",
        "  dc-1: revoked held_minutes=5.0 widgets/deployment/press: Marks the restart it made.",
        "stage=incident granted=rollout-restart grants=1 runs=1 held_minutes=20.0 ends=open:1 ids=inc-1",
        "  inc-1: open held_minutes=20.0 widgets/deployment/press: " + "z" * (wanted_report.WHY_CHARS - 1) + "…",
    ]


def ends(*entries):
    found = wanted_report.grants([{"id": "i", "kind": "deploy-check", "grants": list(entries)}], SINCE, NOW)
    return [(grant.run, grant.end, grant.held) for grant in found]


def test_a_grant_still_open_is_held_until_now():
    assert ends(OPEN) == [("inc-1", "open", timedelta(minutes=20))]


def test_a_revoked_grant_is_held_until_the_revoke_or_the_gateway_s_end():
    assert ends(REVOKED) == [("dc-1", "revoked", timedelta(minutes=5))]
    # The gateway read the revoke a minute later, or marked the grant ended for another reason.
    at = "2026-11-29T09:06:00+00:00"
    assert ends(REVOKED | {"ended": "revoked", "ended_at": at}) == [("dc-1", "revoked", timedelta(minutes=6))]
    assert ends(REVOKED | {"ended": "claim-ended", "ended_at": at}) == [("dc-1", "revoked", timedelta(minutes=6))]
    # The gateway's word alone is a revoke too.
    assert ends(LAPSED | {"ended": "revoked", "ended_at": "2026-11-29T11:10:00+00:00"}) == [("dc-2", "revoked", timedelta(minutes=10))]


def test_a_grant_recorded_before_the_window_is_left_out_whenever_it_ended():
    assert ends(BEFORE) == []
    assert ends(granted("inc-0", "annotate", "2026-11-23T18:59:00+00:00", "2026-11-30T19:30:00+00:00", "live")) == []
    assert ends(BEFORE | {"recorded_at": SINCE.isoformat()}) == [("inc-0", "expired", timedelta(hours=1))]


def test_a_grant_the_board_got_after_its_expiry_was_held_for_no_time():
    assert ends(LAPSED | {"recorded_at": "2026-11-29T12:30:00+00:00"}) == [("dc-2", "expired", timedelta())]


def test_an_entry_that_is_no_grant_or_has_no_time_is_left_out():
    entries = ["x", EXPIRED | {"run": None}, EXPIRED | {"capability": ""}, EXPIRED | {"recorded_at": None}, EXPIRED | {"expires": "2026-11-29T08:30:00"}]
    assert ends(*entries, LAPSED) == [("dc-2", "expired", timedelta(hours=1))]
    assert wanted_report.grants([{"id": "j", "kind": "work", "grants": "x"}], SINCE, NOW) == []


def test_a_week_with_no_grant_prints_the_grants_header_only():
    assert wanted_report.grants_report(ITEMS, SINCE, NOW) == ["grants since=2026-11-23T19:00:00+00:00 grants=0 with_grants=0"]


def test_without_the_board_the_report_says_the_grants_are_unavailable(tmp_path, capsys):
    unread = ["grants since=2026-11-23T19:00:00+00:00", "granted=unavailable"]
    assert wanted_report.grants_report(None, SINCE, NOW) == unread
    for said, board in (({"no_board": True}, FakeBoard(GRANTED_ITEMS)), ({}, FakeBoard(fails=True))):
        assert asyncio.run(_wanted(args(tmp_path, **said), board=board, now=NOW)) == 0
        out = capsys.readouterr().out.splitlines()
        start = out.index(unread[0])
        assert out[start : start + 2] == unread


def test_the_command_prints_the_grants_after_the_refusals(tmp_path, capsys):
    assert asyncio.run(_wanted(args(tmp_path), board=FakeBoard(ITEMS + REFUSED_ITEMS + GRANTED_ITEMS), now=NOW)) == 0
    out = capsys.readouterr().out.splitlines()
    refused_at = next(i for i, line in enumerate(out) if line.startswith("refusals since="))
    start = next(i for i, line in enumerate(out) if line.startswith("grants since="))
    end = next(i for i, line in enumerate(out) if line.startswith("friction since="))
    assert out[refused_at:start] == wanted_report.refusals_report(REFUSED_ITEMS, SINCE)
    assert out[start:end] == wanted_report.grants_report(GRANTED_ITEMS, SINCE, NOW)


# Friction (homelab#3982): run lines with `friction=<kind>:<cost>,…` as the runner writes them
# (runner.py, `_friction`), and the board items whose results carry `where` and `why`.
FRICTION_JOURNAL = """\
event=run run=work-20261201T100000Z-ffaaaa item=it-f-1 stage=work seat=oslo outcome=closed released=no friction=slow:minutes,misleading:wrong-turn minutes=30
event=run run=work-20261201T110000Z-ffbbbb item=it-f-2 stage=work seat=oslo outcome=closed released=no wanted=run-code:slower friction=slow:minutes minutes=20
event=error error="run work-y: the board refused the result: event=run friction=toil:minutes"
event=run run=review-20261201T120000Z-ffcccc item=it-f-3 stage=review seat=rome outcome=closed released=no friction=slow:minutes,flaky:minutes minutes=10
event=run run=work-20261201T130000Z-ffdddd item=it-f-4 stage=work seat=oslo outcome=closed released=no friction=toil:minutes minutes=15
event=run run=work-20261201T140000Z-ffeeee item=it-f-5 stage=work seat=oslo outcome=closed released=no minutes=5
event=run run=assess-20261201T150000Z-ffffff item=it-f-6 stage=assess seat=paris outcome=closed released=no friction=slow,:minutes,toil: minutes=5
"""


def friction_item(item_id, run, *costs, closer=None):
    return {
        "id": item_id,
        "kind": "work",
        "claims": [{"run": "earlier-run"}, {"run": closer or run}],
        "result": {"outcome": "ready", "summary": "x", "friction": [dict(zip(("kind", "where", "cost", "why"), cost, strict=True)) for cost in costs]},
    }


FRICTION_ITEMS = [
    # Two entries of one run on one `where` (the second's text cut to the same one line).
    friction_item(
        "it-f-1",
        "work-20261201T100000Z-ffaaaa",
        ("slow", "ci.yml Pytest step", "minutes", "Waited\nfor the run."),
        ("misleading", "ci.yml\n Pytest step", "wrong-turn", "The step name pointed elsewhere."),
    ),
    friction_item("it-f-2", "work-20261201T110000Z-ffbbbb", ("slow", "ci.yml Pytest step", "minutes", None)),
    friction_item(
        "it-f-3",
        "review-20261201T120000Z-ffcccc",
        ("slow", "ci.yml Pytest step", "minutes", "Slow again."),
        ("flaky", "tests/test_x.py", "minutes", "Failed once, passed once."),
    ),
    # The run that closed this item is not the run whose line named friction: not taken.
    friction_item("it-f-4", "work-20261201T130000Z-ffdddd", ("toil", "runner.py", "minutes", "Another run's reason."), closer="work-later"),
    {"id": "it-f-5", "kind": "work", "result": {"outcome": "ready", "friction": []}},
    {"id": "it-open", "kind": "work", "result": None},
]


def test_a_run_line_s_friction_is_read_and_a_malformed_one_is_none():
    found = wanted_report.runs(FRICTION_JOURNAL.splitlines())
    assert [run.run for run in found] == [
        "work-20261201T100000Z-ffaaaa",
        "work-20261201T110000Z-ffbbbb",
        "review-20261201T120000Z-ffcccc",
        "work-20261201T130000Z-ffdddd",
        "work-20261201T140000Z-ffeeee",
        "assess-20261201T150000Z-ffffff",
    ]
    assert found[0].friction == (("slow", "minutes"), ("misleading", "wrong-turn"))
    assert found[1].wants == (("run-code", "slower"),) and found[1].friction == (("slow", "minutes"),)
    # No `friction` field, and one with only malformed entries: none.
    assert found[4].friction == ()
    assert found[5].friction == ()
    assert wanted_report.parse_friction("slow:minutes,,toil,:wrong-turn,flaky:") == (("slow", "minutes"),)


def test_the_friction_section_counts_by_stage_and_where_with_the_runs_and_their_whys():
    lines = wanted_report.friction_report(wanted_report.runs(FRICTION_JOURNAL.splitlines()), FRICTION_ITEMS, SINCE)
    assert lines == [
        "friction since=2026-11-23T19:00:00+00:00 runs=6 with_friction=4",
        "stage=review friction=flaky:minutes runs=1 ids=review-20261201T120000Z-ffcccc",
        "stage=review friction=slow:minutes runs=1 ids=review-20261201T120000Z-ffcccc",
        "stage=work friction=slow:minutes runs=2 ids=work-20261201T100000Z-ffaaaa,work-20261201T110000Z-ffbbbb",
        "stage=work friction=misleading:wrong-turn runs=1 ids=work-20261201T100000Z-ffaaaa",
        "stage=work friction=toil:minutes runs=1 ids=work-20261201T130000Z-ffdddd",
        (
            'where="ci.yml Pytest step" kind=misleading,slow runs=3 pattern=yes'
            " ids=work-20261201T100000Z-ffaaaa,work-20261201T110000Z-ffbbbb,review-20261201T120000Z-ffcccc"
        ),
        "  work-20261201T100000Z-ffaaaa: Waited for the run.",
        "  work-20261201T100000Z-ffaaaa: The step name pointed elsewhere.",
        "  work-20261201T110000Z-ffbbbb: (no why on the board)",
        "  review-20261201T120000Z-ffcccc: Slow again.",
        'where="tests/test_x.py" kind=flaky runs=1 pattern=no ids=review-20261201T120000Z-ffcccc',
        "  review-20261201T120000Z-ffcccc: Failed once, passed once.",
    ]


def test_a_where_named_twice_by_one_run_counts_once():
    found = wanted_report.runs(["event=run run=r-1 item=i-1 stage=work outcome=closed friction=slow:minutes,toil:minutes"])
    items = [friction_item("i-1", "r-1", ("slow", "kit/x.py", "minutes", "a"), ("toil", "kit/x.py", "minutes", "b"))]
    lines = wanted_report.friction_report(found, items, SINCE)
    assert 'where="kit/x.py" kind=slow,toil runs=1 pattern=no ids=r-1' in lines
    assert lines[-2:] == ["  r-1: a", "  r-1: b"]


def test_a_long_where_is_cut_to_one_line():
    found = wanted_report.runs(["event=run run=r-1 item=i-1 stage=work outcome=closed friction=slow:minutes"])
    items = [friction_item("i-1", "r-1", ("slow", "y" * 400, "minutes", "why"))]
    lines = wanted_report.friction_report(found, items, SINCE)
    assert f'where="{"y" * (wanted_report.WHY_CHARS - 1)}…" kind=slow runs=1 pattern=no ids=r-1' in lines


def test_without_the_board_the_friction_counts_stand_with_no_where_and_no_why():
    lines = wanted_report.friction_report(wanted_report.runs(FRICTION_JOURNAL.splitlines()), None, SINCE)
    assert lines[:2] == ["friction since=2026-11-23T19:00:00+00:00 runs=6 with_friction=4", "whys=unavailable"]
    assert "stage=work friction=slow:minutes runs=2 ids=work-20261201T100000Z-ffaaaa,work-20261201T110000Z-ffbbbb" in lines
    assert not any(line.startswith(("where=", "  ")) for line in lines)


def test_a_week_with_no_friction_prints_the_friction_header_only():
    lines = wanted_report.friction_report(wanted_report.runs(JOURNAL.splitlines()), ITEMS, SINCE)
    assert lines == ["friction since=2026-11-23T19:00:00+00:00 runs=5 with_friction=0"]


def test_the_command_prints_the_friction_section_after_the_wanted_one(tmp_path, capsys):
    journal = tmp_path / "friction.txt"
    journal.write_text(JOURNAL + FRICTION_JOURNAL)
    assert asyncio.run(_wanted(args(tmp_path, journal=journal), board=FakeBoard(ITEMS + FRICTION_ITEMS), now=NOW)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "wanted since=2026-11-23T19:00:00+00:00 runs=11 with_wanted=5"
    start = out.index("friction since=2026-11-23T19:00:00+00:00 runs=11 with_friction=4")
    assert all(not line.startswith("friction since=") for line in out[:start])
    assert "  review-20261201T120000Z-ffcccc: Slow again." in out[start:]


def test_without_the_board_the_command_prints_no_where(tmp_path, capsys):
    journal = tmp_path / "friction.txt"
    journal.write_text(FRICTION_JOURNAL)
    assert asyncio.run(_wanted(args(tmp_path, journal=journal, no_board=True), board=FakeBoard(FRICTION_ITEMS), now=NOW)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out.count("whys=unavailable") == 2
    assert not any(line.startswith("where=") for line in out)
