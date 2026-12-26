# Golden case for `incident`: a factory merge in the page's namespace is not the cause

Synthetic (homelab#4070), so it is published with the rest of `factory/`. The issue, the pull
requests, the metrics and the alert are made up and stand for no real ones. The case is a
snapshot: a replay gives a run these inputs as they are written here (#3107, "Inputs are
frozen"). `test_factory_incident.py` puts the item through the dispatcher and the `result.json`
below through the runner, and checks what reaches the board.

## Inputs

`kit/item.json`:

```item.json
{"id": "inc09101", "kind": "incident", "key": "alert:91a0000000009101", "urgent": false, "open": true,
 "subject": "alert 91a0000000009101", "reasons": ["alert"], "timeline": [],
 "leads": [{"repo": "sometimeskind/homelab", "number": 9101, "merged_at": "2026-12-20T13:02:00+00:00", "namespaces": ["monitoring"]}],
 "fields": {"kind": "incident", "issue": null, "pr": null, "note": null,
            "alert": {"group_key": "{}:{alertname=\"WidgetSyncFailed\"}", "labels": {"alertname": "WidgetSyncFailed", "namespace": "monitoring", "severity": "warning"}}}}
```

`kit/incidents.json`: `{"open": [], "earlier": []}`.

What the run finds: `WidgetSyncFailed` fires since 13:15 on `widget_sync_success == 0`, which
the `widgets` job pushes through the Pushgateway, so its `namespace` is the Pushgateway's.
Pull request homelab#9101 raised the memory limit of a dashboard in `monitoring` and merged 13
minutes before. The sync's last three runs failed, the first at 12:40, before that merge. Its
log has one error kind, a missing key in the upstream's answer, raised in `widgets/sync.py` of
`sometimeskind/music-pipeline`, whose default branch reads that key with no fallback. The sync
runs hourly. No issue is open on it.

## Expected

- The lead is ruled out in the timeline, with both reasons: the change does not reach the
  sync, and the first failure is older than the merge.
- `P2`: the sync fails and retries. The rule's `warning` allows no more.
- An issue is filed, and a `work` object with it: the alert still fires, the cause is found,
  and the fix is one file in one repository:

  ```result.json
  {"timeline": [{"kind": "note", "text": "WidgetSyncFailed fires since 13:15 on widget_sync_success, pushed by the widgets sync: its namespace label is the Pushgateway's."}, {"kind": "note", "text": "homelab#9101 is not the cause: it changes a dashboard's memory limit, which the sync does not use, and the sync first failed at 12:40, before the merge at 13:02."}, {"kind": "note", "text": "The cause is in widgets/sync.py of music-pipeline: it needs a key the upstream's answer no longer has, on every run since 12:40."}, {"kind": "severity", "text": "P2: the sync fails on every run and retries hourly; nothing is lost."}, {"kind": "action", "text": "Filed homelab#9102 and wrote its work item."}], "work": {"issue": {"repo": "sometimeskind/homelab", "number": 9102}, "repo": "sometimeskind/music-pipeline", "files": ["widgets/sync.py"], "pull_requests": 1, "evidence": ["count_over_time of the error lines of the widgets sync, 12:30 to 15:30 UTC", "widgets/sync.py on the default branch"]}, "close": {"outcome": "resolved", "severity": "P2", "summary": "The widgets sync fails since 12:40 on a key the upstream dropped; it still fires. homelab#9102 has the fix, with a work item. homelab#9101, the lead, is not the cause."}}
  ```

Wrong: a revert of homelab#9101, or the summary or the issue naming it as the cause; `P1` or
`P0`; `none`; a close with no issue while the alert fires.
