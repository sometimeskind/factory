"""usage.py: a reading of the subscription's usage windows (#3240)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from factory.orchestrator import usage
from factory.orchestrator.usage import Reading

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
RESETS = NOW + timedelta(hours=2)


def event(five_hour=0.47, seven_day=0.32, **info):
    windows = {
        "five_hour": {"utilization": five_hour, "resetsAt": int(RESETS.timestamp()), "status": "allowed"},
        "seven_day": {"utilization": seven_day, "resetsAt": int(RESETS.timestamp()) + 86400, "status": "allowed"},
    }
    return {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": windows, **info}}


def stream(*events):
    return "\n".join(json.dumps(e) for e in events).encode()


def test_a_stream_s_rate_limit_event_is_the_reading():
    reading = usage.parse(stream({"type": "system"}, event(), {"type": "result", "total_cost_usd": 0.0004}), NOW)
    assert reading == Reading(0.47, 0.32, RESETS, NOW, RESETS + timedelta(days=1))
    assert reading.cost_usd == 0.0004
    # The first event is the reading; a result without a cost is no cost.
    later = usage.parse(stream(event(), event(five_hour=0.9), {"type": "result", "total_cost_usd": "free"}), NOW)
    assert later.five_hour == 0.47 and later.cost_usd is None


@pytest.mark.parametrize(
    "said",
    [
        b"",
        b"not json\n",
        stream({"type": "result"}),
        stream({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}),
        stream(event(five_hour="half")),
        stream(event(seven_day=True)),
        stream(event(five_hour=-0.1)),
    ],
)
def test_a_stream_without_both_windows_is_no_reading(said):
    assert usage.parse(said, NOW) is None


def test_a_reading_is_fresh_until_its_age_or_its_window_s_reset():
    reading = Reading(0.6, 0.3, RESETS, NOW)
    ten = timedelta(minutes=10)
    assert reading.fresh(NOW + timedelta(minutes=9), ten)
    assert not reading.fresh(NOW + ten, ten)
    # The window started again: what it read says nothing about the new one.
    assert not reading.fresh(RESETS, timedelta(hours=5))
    weekly = Reading(0.1, 0.9, None, NOW, NOW + timedelta(minutes=3))
    assert weekly.fresh(NOW + timedelta(minutes=2), ten) and not weekly.fresh(NOW + timedelta(minutes=3), ten)
    # A reading from the future (a clock set back) is not believed.
    assert not reading.fresh(NOW - timedelta(seconds=1), ten)


def test_either_window_at_its_share_is_over():
    assert Reading(0.5, 0.1, None, NOW).over(0.5, 0.85)
    assert Reading(0.1, 0.85, None, NOW).over(0.5, 0.85)
    assert not Reading(0.49, 0.84, None, NOW).over(0.5, 0.85)


def test_a_reading_is_stored_and_read_back(tmp_path):
    path = tmp_path / "state" / "usage.json"
    assert usage.load(path) is None
    for reading in (Reading(0.47, 0.32, RESETS, NOW), Reading(0.0, 1.0, None, NOW)):
        usage.store(path, reading)
        assert usage.load(path) == reading


@pytest.mark.parametrize("text", ["", "[]", '{"five_hour": 0.4}', '{"five_hour": "x", "seven_day": 0.1, "five_hour_resets": null, "at": "2026-11-29T12:00:00+00:00"}'])
def test_a_stored_reading_that_does_not_parse_is_unreadable(tmp_path, text):
    path = tmp_path / "usage.json"
    path.write_text(text)
    with pytest.raises(usage.Unreadable):
        usage.load(path)


def test_a_reading_is_logged_in_whole_points():
    assert usage.points(Reading(0.47, 0.325, None, NOW)) == {"w5": "47", "w7": "32"}
    assert usage.points(None) == {}


def test_the_probe_is_the_wrapper_s_verb_with_no_argument_and_no_stdin(monkeypatch):
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs, argv=argv)

        class Done:
            stdout = stream(event(0.12, 0.3))

        return Done()

    monkeypatch.setattr(usage.subprocess, "run", run)
    assert usage.probe(NOW) == Reading(0.12, 0.3, RESETS, NOW, RESETS + timedelta(days=1))
    # As factory, through the root wrapper; the session's command line is the wrapper's (#3248).
    assert seen["argv"] == ("sudo", "-n", "/usr/local/libexec/factory/factory-run", "probe")
    assert seen["stdin"] is usage.subprocess.DEVNULL and seen["timeout"] == usage.PROBE_SECONDS


@pytest.mark.parametrize("error", [FileNotFoundError("sudo"), usage.subprocess.TimeoutExpired("sudo", 15)])
def test_a_probe_that_fails_or_runs_out_of_time_is_no_reading(monkeypatch, error):
    def run(argv, **kwargs):
        raise error

    monkeypatch.setattr(usage.subprocess, "run", run)
    assert usage.probe(NOW) is None


def test_a_tick_s_probe_is_asked_once_and_says_what_it_read_and_cost():
    asked, lines = [], []

    def probe(now):
        asked.append(now)
        return Reading(0.31, 0.2, None, now, cost_usd=0.00042)

    once = usage.once(probe, lambda **fields: lines.append(fields))
    first = once(NOW)
    assert once(NOW + timedelta(seconds=30)) is first and asked == [NOW]
    assert lines == [{"event": "usage-probe", "w5": "31", "w7": "20", "cost_usd": "0.0004"}]


def test_a_tick_s_probe_without_an_answer_is_not_asked_again():
    asked, lines = [], []
    once = usage.once(lambda now: asked.append(now), lambda **fields: lines.append(fields))
    assert once(NOW) is None and once(NOW) is None and len(asked) == 1
    assert lines == [{"event": "usage-probe", "usage": "unknown"}]


def test_a_stored_reading_from_before_the_weekly_reset_was_kept_is_read(tmp_path):
    path = tmp_path / "usage.json"
    path.write_text(json.dumps({"five_hour": 0.2, "seven_day": 0.3, "five_hour_resets": None, "at": NOW.isoformat()}))
    assert usage.load(path) == Reading(0.2, 0.3, None, NOW)
    kept = Reading(0.2, 0.3, RESETS, NOW, RESETS + timedelta(days=1))
    usage.store(path, kept)
    assert usage.load(path) == kept
