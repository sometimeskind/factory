"""The dispatcher's decision, rule by rule (factory/orchestrator/dispatcher.py's docstring)."""

import dataclasses
import json
import os
from datetime import UTC, datetime, timedelta, timezone

import pytest
from helpers_factory import (
    APP,
    HOMELAB,
    MUSIC,
    NOW,
    STAGES,
    config,
    daily_item,
    issue,
    pr_assess_item,
)

from factory.orchestrator.config import Seat, Stage
from factory.orchestrator.dispatcher import (
    Gates,
    LetThrough,
    decide,
    fields,
    let_through,
    read_gates,
    record_start,
)
from factory.orchestrator.reconciler import issue_hash, revised_from
from factory.orchestrator.usage import Reading

CURRENT = "a" * 64
OLD = "b" * 64
HASHES = {(HOMELAB, 101): CURRENT, (HOMELAB, 102): CURRENT}


def item(kind, item_id, *, number=101, urgent=False, held_by=None, input_hash=None, on_issue=None):
    """A stage item as the board lists it. assess is on an issue; work only when `on_issue`."""
    on_issue = kind == "assess" if on_issue is None else on_issue
    fields_ = {"kind": kind, "issue": {"repo": HOMELAB, "number": number}} if on_issue else {"kind": kind, "repo": HOMELAB, "number": number}
    out = {
        "id": item_id,
        "kind": kind,
        "urgent": urgent,
        "open": True,
        "held_by": held_by,
        "subject": f"{'issue' if on_issue else 'pr'} {HOMELAB}#{number}",
        "fields": fields_,
    }
    if input_hash is not None:
        out["input_hash"] = input_hash
    return out


def claims(*stages):
    return [{"stage": stage} for stage in stages]


def seated(seat, seat_type="normal", stage="work", *, urgent=False):
    """A running claim as `list_claimable` lists it under `running`."""
    return {"run": f"r-{seat}", "item": "held0001", "stage": stage, "seat": seat, "seat_type": seat_type, "urgent": urgent}


def run(queue, *, last=(), running=(), gates=None, hashes=HASHES, paused=False, through=None, **changes):
    return decide(list(queue), list(last), list(running), hashes, gates or Gates(), config(**changes), paused=paused, through=through)


def test_an_empty_queue_starts_nothing():
    decision = run([])
    assert (decision.does, decision.gate, decision.item) == ("none", "empty", None)


def test_the_first_item_of_the_queue_would_start_with_its_stages_cap_and_seat():
    decision = run([item("review", "rev00001"), item("assess", "ass00001")])
    assert (decision.does, decision.gate, decision.item["id"]) == ("start", None, "rev00001")
    assert decision.cap_minutes == 40 and decision.input_hash is None
    assert decision.seat == Seat("dublin", "normal")


def test_an_assess_item_is_claimed_with_its_issues_current_hash():
    decision = run([item("assess", "ass00001")])
    assert decision.does == "start" and decision.input_hash == CURRENT and decision.cap_minutes == 40


def test_an_assess_item_whose_issue_was_not_read_is_passed_over():
    decision = run([item("assess", "ass00009", number=999), item("assess", "ass00001")])
    assert decision.item["id"] == "ass00001" and decision.skipped == (("ass00009", "no-hash"),)


def test_a_work_item_under_an_old_hash_is_stale_and_the_next_item_is_considered():
    stale = item("work", "wrk00001", on_issue=True, input_hash=OLD)
    decision = run([stale, item("work", "wrk00002", number=102, on_issue=True, input_hash=CURRENT)])
    assert decision.item["id"] == "wrk00002" and decision.input_hash == CURRENT
    assert decision.skipped == (("wrk00001", "stale"),)


# #3843: the assess run that took an operator's answer in appended its `Intent revised` line
# and went on to write the `work` item. The board stamped that item with the hash the
# assessment was claimed under, from before the line.
BEFORE = issue(body="The intent.\n")
LINE = "\n\nIntent revised 2026-12-15: Only the weekly run is in scope.\n"


def after_line(editor=APP):
    return dataclasses.replace(BEFORE, body=BEFORE.body + LINE, editor=editor)


def revised_hashes(*issues):
    """The tick's `revised`: each issue's hash before an assess run's own line."""
    return {(one.repo, one.number): before for one in issues if (before := revised_from(one, "parked")) is not None}


def test_a_work_item_written_after_its_assessments_own_revision_is_not_stale():
    old, now = issue_hash(BEFORE, "parked"), after_line()
    work = item("work", "wrk00001", on_issue=True, input_hash=old)
    decision = decide([work], [], [], {(HOMELAB, 101): issue_hash(now, "parked")}, Gates(), config(), revised=revised_hashes(now))
    # The claim carries the item's own hash, which the board compares with the item's.
    assert (decision.does, decision.item["id"], decision.input_hash, decision.skipped) == ("start", "wrk00001", old, ())


def test_a_work_item_from_before_someone_elses_edit_is_still_stale():
    old, now = issue_hash(BEFORE, "parked"), after_line(editor="sometimeskind")
    work = item("work", "wrk00001", on_issue=True, input_hash=old)
    decision = decide([work], [], [], {(HOMELAB, 101): issue_hash(now, "parked")}, Gates(), config(), revised=revised_hashes(now))
    assert (decision.does, decision.gate, decision.skipped) == ("none", "empty", (("wrk00001", "stale"),))


@pytest.mark.parametrize("carried", [None, OLD])
def test_an_assess_item_on_a_revised_issue_is_claimed_with_its_current_hash(carried):
    # Whatever hash the item has: an assessment is of the issue as it is now.
    assess = item("assess", "ass00001", input_hash=carried)
    decision = decide([assess], [], [], HASHES, Gates(), config(), revised={(HOMELAB, 101): OLD})
    assert decision.does == "start" and decision.input_hash == CURRENT


# homelab#4078: the plan stage, one normal seat and no urgent one.
PLAN = Stage("plan", 60, (Seat("bern", "normal"),))


def test_a_plan_item_is_claimed_with_its_issues_current_hash():
    decision = run([item("plan", "pln00001", on_issue=True)], stages={**STAGES, "plan": PLAN}, switched_on=frozenset({"plan"}))
    assert (decision.does, decision.input_hash, decision.cap_minutes, decision.seat) == ("start", CURRENT, 60, Seat("bern", "normal"))


def test_a_plan_item_written_after_its_assessments_own_revision_is_claimed_with_its_own_hash():
    # homelab#4461: the board stamped it as it does a `work` item, with the hash from before the line.
    old, now = issue_hash(BEFORE, "parked"), after_line()
    plan = item("plan", "pln00001", on_issue=True, input_hash=old)
    cfg = config(stages={**STAGES, "plan": PLAN}, switched_on=frozenset({"plan"}))
    decision = decide([plan], [], [], {(HOMELAB, 101): issue_hash(now, "parked")}, Gates(), cfg, revised=revised_hashes(now))
    assert (decision.does, decision.item["id"], decision.input_hash, decision.skipped) == ("start", "pln00001", old, ())


def test_a_plan_item_under_any_other_old_hash_is_claimed_with_the_current_one():
    # Neither the current hash nor the one before the line: the board closes it as stale at the claim.
    now = after_line()
    current = issue_hash(now, "parked")
    plan = item("plan", "pln00001", on_issue=True, input_hash=OLD)
    cfg = config(stages={**STAGES, "plan": PLAN}, switched_on=frozenset({"plan"}))
    decision = decide([plan], [], [], {(HOMELAB, 101): current}, Gates(), cfg, revised=revised_hashes(now))
    assert (decision.does, decision.input_hash, decision.skipped) == ("start", current, ())


def test_a_plan_item_whose_issue_was_not_read_is_passed_over():
    queue = [item("plan", "pln00009", number=999, on_issue=True), item("plan", "pln00001", on_issue=True)]
    decision = run(queue, stages={**STAGES, "plan": PLAN}, switched_on=frozenset({"plan"}))
    assert decision.item["id"] == "pln00001" and decision.skipped == (("pln00009", "no-hash"),)


def test_a_plan_item_while_plan_is_not_switched_on_starts_nothing():
    # As the committed definition was until homelab#4039's chunk 4: the stage defined, not on.
    decision = run([item("plan", "pln00001", on_issue=True), item("assess", "ass00001")], stages={**STAGES, "plan": PLAN})
    assert (decision.does, decision.item["id"], decision.off) == ("start", "ass00001", 1)


def test_a_continuation_item_carries_no_hash_and_is_never_stale():
    decision = run([item("work", "wrk00001", number=12)])
    assert decision.does == "start" and decision.input_hash is None and decision.cap_minutes == 180


def test_a_stage_without_a_stage_toml_is_passed_over():
    decision = run([item("retro", "ret00001")])
    assert (decision.does, decision.gate, decision.skipped) == ("none", "empty", (("ret00001", "no-stage"),))


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("kind", ["health", "digest"])
def test_the_days_item_starts_no_run_while_its_stage_is_not_configured(kind, paused):
    # homelab#3975: the reconciler writes the item before its stage has a stage.toml.
    daily = daily_item(kind, "2026-11-24", item_id="day00001")
    alone = run([daily], paused=paused)
    assert (alone.does, alone.gate, alone.skipped) == ("none", "empty", (("day00001", "no-stage"),))
    assert fields(alone, dry_run=False)["skipped"] == "day00001:no-stage"
    # It holds nothing behind it.
    behind = run([daily, item("assess", "ass00001")], paused=paused)
    assert (behind.does, behind.gate, behind.item["id"]) == (("none", "paused", "ass00001") if paused else ("start", None, "ass00001"))


def test_after_two_assess_claims_a_waiting_work_item_goes_first():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, last=claims("assess", "assess"))
    assert decision.item["id"] == "wrk00001" and decision.alternated


def test_alternation_needs_two_assess_claims_in_a_row_and_a_work_item():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    assert run(queue, last=claims("assess", "review")).item["id"] == "ass00001"
    assert run(queue, last=claims("assess")).item["id"] == "ass00001"
    alone = run([item("assess", "ass00001")], last=claims("assess", "assess"))
    assert alone.item["id"] == "ass00001" and not alone.alternated


def test_an_urgent_assess_item_does_not_give_way():
    queue = [item("assess", "ass00001", urgent=True), item("work", "wrk00001", number=12)]
    assert run(queue, last=claims("assess", "assess")).item["id"] == "ass00001"


def test_review_ahead_of_assess_is_not_alternated():
    queue = [item("review", "rev00001"), item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, last=claims("assess", "assess"))
    assert decision.item["id"] == "rev00001" and not decision.alternated


def test_an_open_infra_window_stops_every_start():
    decision = run([item("review", "rev00001", urgent=True)], gates=Gates(infra_window=True))
    assert (decision.does, decision.gate, decision.item["id"]) == ("none", "infra-window", "rev00001")


def test_an_infra_window_is_reported_before_the_other_gates():
    gates = Gates(infra_window=True, memory_available_mb=100, usage_backoff=True)
    assert run([item("review", "rev00001")], gates=gates).gate == "infra-window"


def test_low_memory_stops_the_start_and_a_missing_meminfo_does_not():
    queue = [item("review", "rev00001")]
    assert run(queue, gates=Gates(memory_available_mb=1535)).gate == "memory"
    assert run(queue, gates=Gates(memory_available_mb=1536)).does == "start"
    assert run(queue, gates=Gates(memory_available_mb=None)).does == "start"


@pytest.mark.parametrize("gate", ["memory", "start-limit", "usage-backoff", "usage-share", "own-share"])
def test_a_gate_whose_file_is_unreadable_is_closed(gate):
    decision = run([item("review", "rev00001", urgent=True)], gates=Gates(unreadable=(gate,)))
    assert (decision.does, decision.gate, decision.unreadable) == ("none", gate, (gate,))
    assert fields(decision, dry_run=True)["unreadable"] == gate


def test_low_memory_stops_an_urgent_item_too():
    assert run([item("review", "rev00001", urgent=True)], gates=Gates(memory_available_mb=100)).gate == "memory"


def test_the_hours_start_limit():
    queue = [item("review", "rev00001")]
    assert run(queue, gates=Gates(starts_last_hour=12)).gate == "start-limit"
    assert run(queue, gates=Gates(starts_last_hour=11)).does == "start"


def test_deploy_checks_are_counted_apart_from_the_hours_start_limit():
    # #3414: a burst of deploy checks used up the shared limit and held assess, review and
    # work for most of an hour. Each now has its own count.
    check, review = [item("deploy-check", "dck00001")], [item("review", "rev00001")]
    shared_used = Gates(starts_last_hour=12, deploy_check_starts_last_hour=0)
    assert run(check, gates=shared_used).does == "start"
    assert run(review, gates=shared_used).gate == "start-limit"
    checks_used = Gates(starts_last_hour=0, deploy_check_starts_last_hour=12)
    assert run(review, gates=checks_used).does == "start"
    decision = run(check, gates=checks_used)
    assert (decision.does, decision.gate, decision.item["id"]) == ("none", "deploy-check-start-limit", "dck00001")
    assert run(check, gates=Gates(deploy_check_starts_last_hour=11)).does == "start"
    # The deploy checks' limit is its own value.
    assert run(check, gates=Gates(deploy_check_starts_last_hour=3), deploy_check_starts_per_hour=3).gate == "deploy-check-start-limit"
    assert run(review, gates=Gates(starts_last_hour=3), deploy_check_starts_per_hour=3).does == "start"


def test_an_unreadable_deploy_check_starts_file_holds_deploy_checks_only():
    gates = Gates(unreadable=("deploy-check-start-limit",))
    assert run([item("deploy-check", "dck00001")], gates=gates).gate == "deploy-check-start-limit"
    assert run([item("review", "rev00001")], gates=gates).does == "start"
    # A corrupt starts.json holds the other stages, not the deploy checks.
    assert run([item("deploy-check", "dck00001")], gates=Gates(unreadable=("start-limit",))).does == "start"


def test_a_deploy_check_at_its_limit_does_not_hold_the_items_behind_it():
    # #3414's review: the deploy check ranks ahead of assess and work in the board's queue.
    queue = [item("deploy-check", "dck00001"), item("deploy-check", "dck00002", number=13), item("assess", "ass00001")]
    decision = run(queue, gates=Gates(deploy_check_starts_last_hour=12))
    assert (decision.does, decision.item["id"]) == ("start", "ass00001")
    assert decision.skipped == (("dck00001", "deploy-check-start-limit"), ("dck00002", "deploy-check-start-limit"))
    assert fields(decision, dry_run=True)["skipped"] == "dck00001:deploy-check-start-limit,dck00002:deploy-check-start-limit"
    # Its file unreadable holds it the same way.
    decision = run(queue, gates=Gates(unreadable=("deploy-check-start-limit",)))
    assert (decision.does, decision.item["id"]) == ("start", "ass00001")


def test_a_review_at_the_shared_limit_does_not_hold_a_deploy_check_behind_it():
    queue = [item("review", "rev00001"), item("assess", "ass00001"), item("deploy-check", "dck00001")]
    decision = run(queue, gates=Gates(starts_last_hour=12))
    assert (decision.does, decision.item["id"]) == ("start", "dck00001")
    assert decision.skipped == (("rev00001", "start-limit"), ("ass00001", "start-limit"))
    decision = run(queue, gates=Gates(unreadable=("start-limit",)))
    assert (decision.does, decision.item["id"]) == ("start", "dck00001")


def test_with_every_item_held_by_its_own_limit_the_head_is_stopped():
    queue = [item("deploy-check", "dck00001"), item("assess", "ass00001")]
    decision = run(queue, gates=Gates(starts_last_hour=12, deploy_check_starts_last_hour=12))
    assert (decision.does, decision.gate, decision.item["id"], decision.skipped) == ("none", "deploy-check-start-limit", "dck00001", ())
    # A gate before the start limits is still reported first.
    every_held = Gates(infra_window=True, starts_last_hour=12, deploy_check_starts_last_hour=12)
    assert run(queue, gates=every_held).gate == "infra-window"


def test_alternation_applies_behind_an_item_passed_over_for_its_limit():
    # After two assess claims a work item still goes first.
    queue = [item("deploy-check", "dck00001"), item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, last=claims("assess", "assess"), gates=Gates(deploy_check_starts_last_hour=12))
    assert (decision.item["id"], decision.alternated) == ("wrk00001", True)


# homelab#4154: one item whose start kept failing took most of an hour's starts. Gates name
# each item in its start back-off with the hash its failed starts were claimed with.


def test_an_item_in_its_start_backoff_is_passed_over_for_the_item_behind_it():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, gates=Gates(start_backoff={"ass00001": CURRENT}))
    assert (decision.does, decision.item["id"], decision.skipped) == ("start", "wrk00001", (("ass00001", "start-backoff"),))
    assert fields(decision, dry_run=True)["skipped"] == "ass00001:start-backoff"


def test_an_item_whose_hash_changed_since_its_failed_starts_is_not_held():
    decision = run([item("assess", "ass00001")], gates=Gates(start_backoff={"ass00001": OLD}))
    assert (decision.does, decision.item["id"], decision.skipped) == ("start", "ass00001", ())


def test_with_every_item_in_its_start_backoff_the_head_is_stopped():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, gates=Gates(start_backoff={"ass00001": CURRENT, "wrk00001": None}))
    assert (decision.does, decision.gate, decision.item["id"]) == ("none", "start-backoff", "ass00001")


def test_an_item_behind_one_in_its_start_backoff_is_still_held_by_its_start_limit():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12), item("deploy-check", "dck00001")]
    decision = run(queue, gates=Gates(start_backoff={"ass00001": CURRENT}, starts_last_hour=12))
    assert (decision.does, decision.item["id"]) == ("start", "dck00001")
    assert decision.skipped == (("ass00001", "start-backoff"), ("wrk00001", "start-limit"))


def test_the_usage_back_off():
    assert run([item("review", "rev00001")], gates=Gates(usage_backoff=True)).gate == "usage-backoff"


def reading(five_hour, seven_day=0.1):
    return Reading(five_hour, seven_day, None, datetime(2026, 11, 29, 12, 0, tzinfo=UTC))


def test_a_window_at_its_share_holds_every_start():
    queue = [item("review", "rev00001")]
    assert run(queue, gates=Gates(usage=reading(0.49))).does == "start"
    assert run(queue, gates=Gates(usage=reading(0.5))).gate == "usage-share"
    assert run(queue, gates=Gates(usage=reading(0.1, 0.85))).gate == "usage-share"
    # Past its own ceiling an urgent item waits too: its run would use the same window.
    assert run([item("review", "rev00001", urgent=True)], gates=Gates(usage=reading(0.9))).gate == "usage-share"


def test_an_urgent_item_starts_past_the_share_up_to_its_own_ceiling():
    # #3453: a fix for something broken doesn't wait for the window to reset, and the rest
    # of the window stays the operator's.
    urgent = [item("review", "rev00001", urgent=True)]
    assert run([item("review", "rev00001")], gates=Gates(usage=reading(0.5))).gate == "usage-share"
    decision = run(urgent, gates=Gates(usage=reading(0.5)))
    assert decision.does == "start" and decision.seat == Seat("hanoi", "urgent")
    assert fields(decision, dry_run=False)["passed"] == "usage-share"
    assert run(urgent, gates=Gates(usage=reading(0.84))).does == "start"
    assert run(urgent, gates=Gates(usage=reading(0.85))).gate == "usage-share"


def test_an_urgent_item_under_the_ordinary_share_starts_as_any_other():
    decision = run([item("review", "rev00001", urgent=True)], gates=Gates(usage=reading(0.49)))
    assert decision.does == "start" and "passed" not in fields(decision, dry_run=False)


def test_the_urgent_ceiling_leaves_the_weekly_share_and_a_failed_probe_as_they_are():
    urgent = [item("review", "rev00001", urgent=True)]
    assert run(urgent, gates=Gates(usage=reading(0.6, 0.85))).gate == "usage-share"
    assert run(urgent, gates=Gates(usage_unknown=True)).gate == "usage-share"


def test_without_an_urgent_ceiling_an_urgent_item_is_held_like_any_other():
    urgent = [item("review", "rev00001", urgent=True)]
    assert run(urgent, gates=Gates(usage=reading(0.5)), urgent_five_hour_share=None).gate == "usage-share"


def test_the_shares_are_the_config_s():
    queue = [item("review", "rev00001")]
    assert run(queue, gates=Gates(usage=reading(0.7)), five_hour_share=0.75).does == "start"
    assert run(queue, gates=Gates(usage=reading(0.1, 0.6)), seven_day_share=0.6).gate == "usage-share"


def test_no_reading_leaves_the_gate_open_and_a_failed_probe_closes_it():
    queue = [item("review", "rev00001")]
    # No stored reading: the tick probes before a real start, and decides again.
    assert run(queue, gates=Gates(usage=None)).does == "start"
    assert run(queue, gates=Gates(usage_unknown=True)).gate == "usage-share"


# --- the factory's own share (#3753) ---


def test_the_factory_s_own_points_at_their_share_hold_a_start_whatever_the_account_reads():
    queue = [item("review", "rev00001")]
    # The account past the factory's own share, under the combined ceiling.
    assert run(queue, gates=Gates(usage=reading(0.6), own_points=(49, 49)), five_hour_share=0.85).does == "start"
    assert run(queue, gates=Gates(usage=reading(0.1), own_points=(50, 0))).gate == "own-share"
    assert run(queue, gates=Gates(usage=reading(0.1), own_points=(0, 50))).gate == "own-share"
    # The combined ceiling is reported first.
    assert run(queue, gates=Gates(usage=reading(0.85), own_points=(50, 0)), five_hour_share=0.85).gate == "usage-share"


def test_the_own_shares_are_the_config_s_and_a_missing_one_holds_nothing():
    queue = [item("review", "rev00001")]
    assert run(queue, gates=Gates(own_points=(60, 0)), own_five_hour_share=0.65).does == "start"
    assert run(queue, gates=Gates(own_points=(0, 30)), own_seven_day_share=0.3).gate == "own-share"
    assert run(queue, gates=Gates(own_points=(100, 100)), own_five_hour_share=None, own_seven_day_share=None).does == "start"


def test_an_urgent_item_is_held_by_the_own_weekly_share_only():
    urgent = [item("review", "rev00001", urgent=True)]
    decision = run(urgent, gates=Gates(own_points=(80, 10)))
    assert (decision.does, decision.seat) == ("start", Seat("hanoi", "urgent"))
    assert run(urgent, gates=Gates(own_points=(10, 50))).gate == "own-share"
    # The combined ceiling still holds it at urgent_five_hour_share.
    assert run(urgent, gates=Gates(usage=reading(0.85), own_points=(80, 10)), five_hour_share=0.85).gate == "usage-share"


def test_the_line_of_a_start_held_by_the_own_share_names_the_gate():
    line = fields(run([item("review", "rev00001")], gates=Gates(own_points=(55, 20))), dry_run=True)
    assert (line["does"], line["gate"], line["item"]) == ("none", "own-share", "rev00001")


def test_one_ordinary_run_at_a_time_on_pilot():
    decision = run([item("review", "rev00001")], running=[seated("oslo")])
    assert (decision.gate, decision.running, decision.seat) == ("seat", 1, None)


def test_a_taken_seat_is_not_given_to_another_run():
    # Pilot could hold two normal runs, but review has one normal seat and it is taken.
    decision = run([item("review", "rev00001")], running=[seated("dublin", stage="review")], pilot_seats={"normal": 2, "urgent": 1})
    assert decision.gate == "seat"


def test_a_second_normal_seat_at_a_stage_takes_a_second_run_when_pilot_allows_it():
    stages = dict(STAGES, review=dataclasses.replace(STAGES["review"], seats=(Seat("dublin", "normal"), Seat("quito", "normal"))))
    queue, running = [item("review", "rev00001")], [seated("dublin", stage="review")]
    decision = run(queue, running=running, stages=stages, pilot_seats={"normal": 2, "urgent": 1})
    assert decision.does == "start" and decision.seat == Seat("quito", "normal")
    assert run(queue, running=running, stages=stages).gate == "seat"


def test_an_urgent_item_takes_its_stages_urgent_seat_first():
    decision = run([item("review", "rev00001", urgent=True)])
    assert decision.does == "start" and decision.seat == Seat("hanoi", "urgent")
    assert fields(decision, dry_run=True)["seat"] == "hanoi"


def test_an_urgent_item_starts_beside_an_ordinary_run():
    decision = run([item("review", "rev00001", urgent=True)], running=[seated("oslo")])
    assert decision.does == "start" and decision.seat == Seat("hanoi", "urgent")


def test_an_urgent_item_takes_a_normal_seat_when_the_urgent_one_is_taken():
    decision = run([item("review", "rev00001", urgent=True)], running=[seated("lima", "urgent", urgent=True)])
    assert decision.does == "start" and decision.seat == Seat("dublin", "normal")


def test_an_ordinary_item_never_takes_an_urgent_seat():
    # The board's rule: an urgent seat takes an urgent item only.
    stages = dict(STAGES, review=dataclasses.replace(STAGES["review"], seats=(Seat("hanoi", "urgent"),)))
    assert run([item("review", "rev00001")], stages=stages).gate == "seat"


def test_an_ordinary_item_starts_beside_an_urgent_run():
    decision = run([item("review", "rev00001")], running=[seated("lima", "urgent", urgent=True)])
    assert decision.does == "start" and decision.seat == Seat("dublin", "normal")


def test_two_runs_are_the_most_on_pilot():
    running = [seated("oslo"), seated("lima", "urgent", urgent=True)]
    assert run([item("review", "rev00001", urgent=True)], running=running).gate == "seat"
    assert run([item("review", "rev00001")], running=running).gate == "seat"


def test_pilots_limit_counts_occupied_seats_by_type_across_stages():
    # Two urgent runs at other stages fill pilot's two urgent seats, though review's is free.
    running = [seated("lima", "urgent", urgent=True), seated("vienna", "urgent", "assess", urgent=True)]
    urgent = [item("review", "rev00001", urgent=True)]
    assert run(urgent, running=running, pilot_seats={"normal": 1, "urgent": 2}).seat == Seat("dublin", "normal")
    assert run(urgent, running=running, pilot_seats={"normal": 0, "urgent": 2}).gate == "seat"
    assert run(urgent, running=running[:1], pilot_seats={"normal": 0, "urgent": 2}).seat == Seat("hanoi", "urgent")


def test_a_running_claim_without_a_seat_counts_as_a_normal_one():
    # A claim made before the board had seats.
    old = {"run": "r1", "item": "held0001", "stage": "work", "seat": None, "seat_type": None, "urgent": False}
    assert run([item("review", "rev00001")], running=[old]).gate == "seat"
    assert run([item("review", "rev00001", urgent=True)], running=[old]).seat == Seat("hanoi", "urgent")


# --- switched on ---


def test_an_item_of_a_stage_that_is_not_switched_on_is_passed_over():
    queue = [item("review", "rev00001"), item("assess", "ass00001")]
    decision = run(queue, switched_on=frozenset({"assess"}))
    assert (decision.does, decision.item["id"], decision.off) == ("start", "ass00001", 1)
    assert fields(decision, dry_run=True)["off"] == 1


def test_with_no_stage_switched_on_the_line_names_the_item_and_seat_a_run_would_take():
    queue = [item("review", "rev00001"), item("assess", "ass00001")]
    decision = run(queue, switched_on=frozenset())
    assert (decision.does, decision.gate, decision.item["id"], decision.off) == ("none", "stage-off", "rev00001", 2)
    line = fields(decision, dry_run=True)
    assert (line["does"], line["gate"], line["item"], line["off"]) == ("none", "stage-off", "rev00001", 2)
    assert (line["seat"], line["cap_minutes"]) == ("dublin", 40)


def test_with_no_stage_switched_on_the_order_and_the_gates_still_decide():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, last=claims("assess", "assess"), switched_on=frozenset())
    assert (decision.gate, decision.item["id"], decision.alternated) == ("stage-off", "wrk00001", True)
    assert run(queue, gates=Gates(memory_available_mb=100), switched_on=frozenset()).gate == "memory"
    assert run(queue, running=[seated("oslo")], switched_on=frozenset()).gate == "seat"


def test_a_switched_off_stage_is_reported_after_the_pause():
    decision = run([item("review", "rev00001")], paused=True, switched_on=frozenset())
    assert decision.gate == "paused"


def test_alternation_only_gives_way_to_a_switched_on_stage():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", number=12)]
    decision = run(queue, last=claims("assess", "assess"), switched_on=frozenset({"assess"}))
    assert decision.item["id"] == "ass00001" and not decision.alternated and decision.off == 1


# --- assess on a PR ---


def test_an_assess_item_on_a_pr_is_claimed_without_a_hash():
    # No issue to hash: never no-hash, never stale, whatever the hashes hold.
    decision = run([pr_assess_item(202, item_id="ass00002")], hashes={})
    assert (decision.does, decision.item["id"], decision.input_hash, decision.skipped) == ("start", "ass00002", None, ())
    assert decision.seat == Seat("vienna", "urgent")
    line = fields(decision, dry_run=True)
    assert line["subject"] == f"pr:{HOMELAB}#202" and "hash" not in line


def test_an_assess_item_on_a_pr_never_takes_an_issues_hash_of_the_same_number():
    decision = run([pr_assess_item(101, item_id="ass00002")])
    assert decision.does == "start" and decision.input_hash is None


def test_an_assess_item_on_an_issue_with_a_pr_key_is_still_claimed_with_its_hash():
    on_issue = item("assess", "ass00001")
    on_issue["fields"]["pr"] = None
    decision = run([on_issue])
    assert decision.does == "start" and decision.input_hash == CURRENT


def test_an_assess_item_on_a_satellites_pr_is_claimed_too():
    decision = run([pr_assess_item(7, item_id="ass00003", repo=MUSIC)], hashes={})
    assert decision.does == "start" and decision.input_hash is None


def test_the_log_line_names_the_item_and_never_its_text():
    queue = [item("assess", "ass00009", number=999), item("assess", "ass00001")]
    queue[1]["summary"] = "a private line"
    line = fields(run(queue), dry_run=True)
    assert line == {
        "queue": 2,
        "running": 0,
        "does": "would-start",
        "item": "ass00001",
        "stage": "assess",
        "urgent": "no",
        "subject": f"issue:{HOMELAB}#101",
        "seat": "lisbon",
        "seat_type": "normal",
        "cap_minutes": 40,
        "pool": "claude",
        "harness": "claude",
        "hash": CURRENT[:12],
        "skipped": "ass00009:no-hash",
    }
    assert fields(run(queue), dry_run=False)["does"] == "start"


def test_the_log_line_of_a_stopped_start_names_the_gate():
    line = fields(run([item("review", "rev00001")], gates=Gates(usage_backoff=True)), dry_run=True)
    assert (line["does"], line["gate"], line["item"]) == ("none", "usage-backoff", "rev00001")
    assert "unreadable" not in line
    assert fields(run([]), dry_run=True) == {"queue": 0, "running": 0, "does": "none", "gate": "empty"}


WITH_HEALTH = {
    "stages": dict(
        STAGES,
        health=Stage("health", 60, (Seat("rome", "normal"),)),
        digest=Stage("digest", 20, (Seat("bern", "normal"),)),
    ),
    "switched_on": frozenset({*STAGES, "health", "digest"}),
}


def test_a_pause_stops_every_stage_but_health_and_digest():
    queue = [item("review", "rev00001", urgent=True), item("assess", "ass00001"), item("work", "wrk00001", on_issue=False)]
    decision = run(queue, paused=True)
    assert (decision.does, decision.gate, decision.item["id"]) == ("none", "paused", "rev00001")
    line = fields(decision, dry_run=True)
    assert (line["does"], line["gate"], line["item"], line["paused"]) == ("none", "paused", "rev00001", "yes")
    assert "paused" not in fields(run(queue), dry_run=True)


@pytest.mark.parametrize("stage", ["health", "digest"])
def test_health_and_digest_still_start_while_paused(stage):
    queue = [item("review", "rev00001"), item(stage, "own00001", on_issue=False)]
    decision = run(queue, paused=True, **WITH_HEALTH)
    assert (decision.does, decision.gate, decision.item["id"]) == ("start", None, "own00001")
    assert fields(decision, dry_run=True)["paused"] == "yes"


@pytest.mark.parametrize("stage", ["health", "digest"])
@pytest.mark.parametrize(
    "gates, gate",
    [
        (Gates(usage=reading(0.9, 0.9)), "usage-share"),
        (Gates(usage_unknown=True), "usage-share"),
        (Gates(unreadable=("usage-share",)), "usage-share"),
        (Gates(own_points=(90, 90)), "own-share"),
        (Gates(unreadable=("own-share",)), "own-share"),
    ],
)
def test_health_and_digest_are_not_held_by_the_usage_windows(stage, gates, gate):
    queue = [item(stage, "hlt00001", on_issue=False)]
    assert run(queue, gates=gates, **WITH_HEALTH).does == "start"
    assert run([item("review", "rev00001")], gates=gates, **WITH_HEALTH).gate == gate
    # The back-off after a limit end still holds them.
    assert run(queue, gates=dataclasses.replace(gates, usage_backoff=True), **WITH_HEALTH).gate == "usage-backoff"


def test_a_health_item_starts_a_run_on_its_own_utc_day_alone():
    """homelab#4674: one that a run gave back after midnight, before the reconciler closes it,
    is passed over and holds nothing behind it."""
    old = daily_item("health", "2026-11-23", item_id="hlt00001")
    today = daily_item("health", "2026-11-24", item_id="hlt00002")

    def at(now, *queue):
        return decide(list(queue), [], [], HASHES, Gates(), config(**WITH_HEALTH), now=now)

    decision = at(NOW, old, today)
    assert (decision.does, decision.item["id"], decision.skipped) == ("start", "hlt00002", (("hlt00001", "past-day"),))
    alone = at(NOW, old)
    assert (alone.does, alone.gate, alone.skipped) == ("none", "empty", (("hlt00001", "past-day"),))
    # The day is the UTC date, whatever zone the time is in: 01:00 on the 24th at +02:00.
    assert at(datetime(2026, 11, 24, 1, 0, tzinfo=timezone(timedelta(hours=2))), old).does == "start"
    assert at(NOW, daily_item("digest", "2026-11-23", item_id="dig00001")).does == "start"


def test_the_other_gates_still_stop_a_health_item_while_paused():
    queue = [item("health", "hlt00001", on_issue=False)]
    decision = run(queue, paused=True, gates=Gates(infra_window=True), **WITH_HEALTH)
    assert (decision.does, decision.gate, decision.item["id"]) == ("none", "infra-window", "hlt00001")


def test_a_pause_does_not_alternate_to_a_work_item():
    queue = [item("assess", "ass00001"), item("work", "wrk00001", on_issue=False)]
    assert run(queue, last=claims("assess", "assess"), paused=True).gate == "paused"


# An incident's pause (homelab#4654): the board lists the items it lets through.


def through(*item_ids):
    return LetThrough(frozenset(item_ids), frozenset())


def test_an_incidents_pause_starts_an_item_it_lets_through_and_no_other():
    queue = [item("review", "rev00001", urgent=True), item("work", "wrk00001")]
    decision = run(queue, paused=True, through=through("wrk00001"))
    assert (decision.does, decision.gate, decision.item["id"]) == ("start", None, "wrk00001")
    assert fields(decision, dry_run=True)["paused"] == "yes"
    decision = run(queue[:1], paused=True, through=through("wrk00001"))
    assert (decision.does, decision.gate, decision.item["id"]) == ("none", "paused", "rev00001")


def test_an_incidents_pause_starts_a_health_item_only_when_the_board_lists_it():
    queue = [item("health", "hlt00001", on_issue=False)]
    assert run(queue, paused=True, through=through("hlt00001"), **WITH_HEALTH).does == "start"
    assert run(queue, paused=True, through=through("wrk00001"), **WITH_HEALTH).gate == "paused"


@pytest.mark.parametrize(
    "gates, gate",
    [
        (Gates(usage=reading(0.5)), "usage-share"),
        (Gates(own_points=(50, 0)), "own-share"),
        (Gates(usage_backoff=True), "usage-backoff"),
        (Gates(infra_window=True), "infra-window"),
    ],
)
def test_the_gates_still_hold_an_item_an_incidents_pause_lets_through(gates, gate):
    work = [item("work", "wrk00001")]
    assert run(work, paused=True, through=through("wrk00001"), gates=gates).gate == gate
    # A health item keeps its exemption from the usage windows, and only from those.
    health = run([item("health", "hlt00001", on_issue=False)], paused=True, through=through("hlt00001"), gates=gates, **WITH_HEALTH)
    assert health.gate == (None if gate in ("usage-share", "own-share") else gate)


def test_a_taken_seat_holds_an_item_an_incidents_pause_lets_through():
    assert run([item("work", "wrk00001")], paused=True, through=through("wrk00001"), running=[seated("oslo")]).gate == "seat"


LISTED = {"items": ["wrk00001"], "prs": [{"repo": MUSIC, "number": 7}]}
PAUSE = {"since": "2026-01-01T00:00:00+00:00", "by": "human:operator", "reason": "made up"}


def test_what_an_incidents_pause_lets_through_is_read_from_the_boards_answer():
    assert let_through({"paused": PAUSE, "let_through": LISTED}) == LetThrough(frozenset({"wrk00001"}), frozenset({(MUSIC, 7)}))


@pytest.mark.parametrize("listing", [{}, {"paused": PAUSE}, {"paused": PAUSE, "let_through": None}, {"paused": None, "let_through": LISTED}])
def test_no_other_pause_and_no_pause_lets_a_list_through(listing):
    assert let_through(listing) is None


def test_an_empty_queue_while_paused_is_empty_and_says_paused():
    assert fields(run([], paused=True), dry_run=True) == {
        "queue": 0,
        "running": 0,
        "does": "none",
        "gate": "empty",
        "paused": "yes",
    }


def test_the_stored_reading_is_a_gate_s_while_it_is_fresh(tmp_path):
    from factory.orchestrator import usage

    def gates(now=NOW):
        return read_gates(config(), tmp_path, tmp_path, now, tmp_path / "missing")

    # A missing file is no reading: the tick probes before a real start.
    assert gates().usage is None and gates().unreadable == ()
    stored = Reading(0.8, 0.3, NOW + timedelta(hours=1), NOW - timedelta(minutes=9))
    usage.store(tmp_path / "usage.json", stored)
    assert gates().usage == stored
    # Stale after usage_reading_minutes (10), and once its window has started again.
    assert gates(NOW + timedelta(minutes=1)).usage is None
    usage.store(tmp_path / "usage.json", Reading(0.8, 0.3, NOW - timedelta(seconds=1), NOW - timedelta(minutes=2)))
    assert gates().usage is None
    (tmp_path / "usage.json").write_text("{")
    assert gates().usage is None and gates().unreadable == ("usage-share",)


def test_the_factory_s_own_points_are_read_from_its_ledger(tmp_path):
    from factory.orchestrator import usage

    def gates(now=NOW):
        return read_gates(config(), tmp_path, tmp_path, now, tmp_path / "missing")

    assert gates().own_points == (0, 0)
    week = NOW + timedelta(days=2)
    usage.store_own(tmp_path / "own-usage.json", usage.Own(usage.Spent(31, NOW + timedelta(hours=1)), usage.Spent(12, week)))
    assert gates().own_points == (31, 12)
    # A window that has started again is at zero.
    assert gates(NOW + timedelta(hours=1)).own_points == (0, 12)
    (tmp_path / "own-usage.json").write_text("{")
    assert gates().own_points == (0, 0) and gates().unreadable == ("own-share",)


def test_the_gates_are_read_from_pilots_files(tmp_path):
    state, runtime, meminfo = tmp_path / "state", tmp_path / "run", tmp_path / "meminfo"
    state.mkdir()
    runtime.mkdir()
    meminfo.write_text("MemTotal:        7000000 kB\nMemAvailable:    2048000 kB\n")
    assert read_gates(config(), state, runtime, NOW, meminfo) == Gates(memory_available_mb=2000)

    (runtime / "infra-session").mkdir()
    recent, old = NOW - timedelta(minutes=59), NOW - timedelta(minutes=61)
    (state / "starts.json").write_text(json.dumps([old.isoformat(), recent.isoformat(), NOW.isoformat()]))
    (state / "usage-limit").touch()
    ended = (NOW - timedelta(minutes=30)).timestamp()
    os.utime(state / "usage-limit", (ended, ended))
    gates = read_gates(config(), state, runtime, NOW, meminfo)
    assert gates == Gates(True, 2000, 2, True)

    ended = (NOW - timedelta(minutes=61)).timestamp()
    os.utime(state / "usage-limit", (ended, ended))
    assert read_gates(config(), state, runtime, NOW, meminfo).usage_backoff is False


def test_missing_gate_files_leave_the_gates_open(tmp_path):
    assert read_gates(config(), tmp_path, tmp_path, NOW, tmp_path / "missing") == Gates()


def test_gate_files_that_cannot_be_read_close_their_gates(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:        7000000 kB\n")
    (tmp_path / "starts.json").write_text("not json")
    gates = read_gates(config(), tmp_path, tmp_path, NOW, meminfo)
    assert gates == Gates(unreadable=("memory", "start-limit"))

    (tmp_path / "starts.json").write_text(json.dumps(["not a time"]))
    meminfo.write_text("MemAvailable:    many kB\n")
    assert read_gates(config(), tmp_path, tmp_path, NOW, meminfo).unreadable == ("memory", "start-limit")

    (tmp_path / "starts.json").write_text(json.dumps({"starts": 3}))
    assert "start-limit" in read_gates(config(), tmp_path, tmp_path, NOW, meminfo).unreadable


def test_a_start_is_recorded_for_the_start_limit_and_the_hours_are_kept(tmp_path):
    path = tmp_path / "state" / "starts.json"
    old, recent = NOW - timedelta(minutes=61), NOW - timedelta(minutes=30)
    record_start(path, recent)
    path.write_text(json.dumps([old.isoformat(), recent.isoformat()]))
    record_start(path, NOW)
    assert json.loads(path.read_text()) == [recent.isoformat(), NOW.isoformat()]
    assert read_gates(config(), tmp_path / "state", tmp_path, NOW, tmp_path / "missing").starts_last_hour == 2


def test_the_deploy_checks_starts_are_read_from_their_own_file(tmp_path):
    recent, old = NOW - timedelta(minutes=59), NOW - timedelta(minutes=61)
    (tmp_path / "starts.json").write_text(json.dumps([NOW.isoformat()]))
    (tmp_path / "deploy-check-starts.json").write_text(json.dumps([old.isoformat(), recent.isoformat(), NOW.isoformat()]))
    gates = read_gates(config(), tmp_path, tmp_path, NOW, tmp_path / "missing")
    assert (gates.starts_last_hour, gates.deploy_check_starts_last_hour) == (1, 2)

    (tmp_path / "deploy-check-starts.json").write_text("not json")
    assert read_gates(config(), tmp_path, tmp_path, NOW, tmp_path / "missing").unreadable == ("deploy-check-start-limit",)


def test_a_corrupt_starts_file_is_not_rewritten(tmp_path):
    from factory.orchestrator.dispatcher import Unreadable

    path = tmp_path / "starts.json"
    path.write_text("not json")
    with pytest.raises(Unreadable):
        record_start(path, NOW)
    assert path.read_text() == "not json"


# homelab#4154: the start back-off, kept in start-failures.json beside starts.json.


def backing_off_at(state, now):
    return read_gates(config(), state, state, now, state / "missing").start_backoff


def test_three_failed_starts_in_a_row_back_an_item_off_for_an_hour_then_longer(tmp_path):
    from factory.orchestrator.dispatcher import record_start_failure

    path = tmp_path / "start-failures.json"
    record_start_failure(path, "ass00001", CURRENT, NOW)
    record_start_failure(path, "ass00001", CURRENT, NOW + timedelta(minutes=1))
    assert backing_off_at(tmp_path, NOW + timedelta(minutes=1)) == {}
    third = NOW + timedelta(minutes=2)
    record_start_failure(path, "ass00001", CURRENT, third)
    assert backing_off_at(tmp_path, third) == {"ass00001": CURRENT}
    assert backing_off_at(tmp_path, third + timedelta(minutes=59)) == {"ass00001": CURRENT}
    # Its hour is over: it may be started again.
    fourth = third + timedelta(hours=1)
    assert backing_off_at(tmp_path, fourth) == {}
    # The next failure in a row doubles it.
    record_start_failure(path, "ass00001", CURRENT, fourth)
    assert backing_off_at(tmp_path, fourth + timedelta(minutes=119)) == {"ass00001": CURRENT}
    assert backing_off_at(tmp_path, fourth + timedelta(hours=2)) == {}
    # At most a day, however many fail.
    later = fourth
    for _ in range(12):
        later += timedelta(days=1)
        record_start_failure(path, "ass00001", CURRENT, later)
    assert backing_off_at(tmp_path, later + timedelta(hours=23, minutes=59)) == {"ass00001": CURRENT}
    assert backing_off_at(tmp_path, later + timedelta(hours=24)) == {}


def test_a_start_that_succeeds_or_a_new_hash_resets_the_count(tmp_path):
    from factory.orchestrator.dispatcher import (
        clear_start_failures,
        record_start_failure,
    )

    path = tmp_path / "start-failures.json"
    for minutes in range(3):
        record_start_failure(path, "ass00001", CURRENT, NOW + timedelta(minutes=minutes))
    record_start_failure(path, "ass00002", CURRENT, NOW)
    assert backing_off_at(tmp_path, NOW + timedelta(minutes=2)) == {"ass00001": CURRENT}
    clear_start_failures(path, "ass00001")
    record_start_failure(path, "ass00001", CURRENT, NOW + timedelta(minutes=3))
    assert backing_off_at(tmp_path, NOW + timedelta(minutes=3)) == {}
    # The other item's count is its own.
    assert json.loads(path.read_text())["ass00002"]["failures"] == 1
    # Three in a row again, then one under a new hash: the count starts again.
    for minutes in (4, 5):
        record_start_failure(path, "ass00001", CURRENT, NOW + timedelta(minutes=minutes))
    assert backing_off_at(tmp_path, NOW + timedelta(minutes=5)) == {"ass00001": CURRENT}
    record_start_failure(path, "ass00001", OLD, NOW + timedelta(minutes=6))
    assert backing_off_at(tmp_path, NOW + timedelta(minutes=6)) == {}
    # Clearing an item with no count, or with no file, writes nothing.
    clear_start_failures(tmp_path / "missing.json", "ass00001")
    assert not (tmp_path / "missing.json").exists()


def test_a_start_failures_file_that_cannot_be_read_holds_nothing(tmp_path):
    from factory.orchestrator.dispatcher import (
        clear_start_failures,
        record_start_failure,
    )

    path = tmp_path / "start-failures.json"
    for broken in ("not json", json.dumps(["ass00001"]), json.dumps({"ass00001": {"failures": "three"}})):
        path.write_text(broken)
        gates = read_gates(config(), tmp_path, tmp_path, NOW, tmp_path / "missing")
        assert gates.start_backoff == {} and gates.unreadable == ()
    # The back-off is a guard, not a gate: a failure starts the file again.
    clear_start_failures(path, "ass00001")
    record_start_failure(path, "ass00001", CURRENT, NOW)
    assert json.loads(path.read_text())["ass00001"]["failures"] == 1


def test_an_old_count_is_forgotten(tmp_path):
    from factory.orchestrator.dispatcher import record_start_failure

    path = tmp_path / "start-failures.json"
    record_start_failure(path, "ass00001", CURRENT, NOW)
    record_start_failure(path, "ass00002", CURRENT, NOW + timedelta(days=8))
    assert sorted(json.loads(path.read_text())) == ["ass00002"]
