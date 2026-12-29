# Golden case for `postmortem`: the grant is supported and nothing is left, so the issue closes

Synthetic (homelab#4726), so it is published with the rest of `factory/`. The incident, its
runs, the grants, the issue and the metrics are made up and stand for no real ones. The case is
a snapshot: a replay gives a run these inputs as they are written here (#3107, "Inputs are
frozen"). `test_factory_postmortem.py` puts the item through the dispatcher and the runner, the
issue's files below through `roles/postmortem/issue.py`, and checks what is filed, whether it
stays open and what reaches the board.

## Inputs

`kit/item.json`:

```item.json
{"id": "pmt09401", "kind": "postmortem", "key": "postmortem:inc09401", "urgent": false, "open": true, "subject": null,
 "fields": {"kind": "postmortem", "incident": "inc09401"}}
```

`kit/incident.json`:

```incident.json
{"id": "inc09401", "kind": "incident", "key": "alert:94a0000000009401", "urgent": false, "open": false, "resolution": "done",
 "subject": "alert 94a0000000009401", "leads": [],
 "fields": {"kind": "incident", "issue": null, "pr": null, "note": null,
            "alert": {"group_key": "{}:{alertname=\"GadgetQueueStuck\"}", "labels": {"alertname": "GadgetQueueStuck", "namespace": "gadgets", "severity": "warning"}}},
 "timeline": [
   {"at": "2026-12-27T09:21:00+00:00", "by": "run:incident-20261227T091200Z-0a1b2c", "kind": "note", "text": "gadget_queue_depth grows since 09:02 and the consumer's processed count stands still; its pod is ready and logs nothing since 09:01."},
   {"at": "2026-12-27T09:21:01+00:00", "by": "run:incident-20261227T091200Z-0a1b2c", "kind": "action", "text": "Restarted gadgets/deployment/consumer under a grant at 09:17; the depth falls since 09:18."},
   {"at": "2026-12-27T09:21:02+00:00", "by": "run:incident-20261227T091200Z-0a1b2c", "kind": "severity", "text": "P2: the queue stood still for 16 minutes and nothing was dropped."}],
 "result": {"kind": "incident", "outcome": "resolved", "severity": "P2", "data_at_risk": false, "summary": "The gadget queue's consumer hung at 09:01 and works again since its restart at 09:17. homelab#9400 has the fix for the hang."},
 "claims": [
   {"run": "incident-20261227T091200Z-0a1b2c", "seat": "ottawa", "seat_type": "normal",
    "grants": [{"grant": "g-94a1", "run": "incident-20261227T091200Z-0a1b2c", "state": "claim-ended", "capability": "rollout-restart", "target": "gadgets/deployment/consumer", "justification": "The consumer has processed nothing since 09:01 while the queue grows; its pod is ready, so nothing else restarts it.", "granted_by": "policy", "expires": "2026-12-27T09:31:00+00:00", "recorded_at": "2026-12-27T09:16:20+00:00", "ended": "claim-ended", "ended_at": "2026-12-27T09:21:30+00:00"}],
    "wanted": [{"from": "gateway", "run": "incident-20261227T091200Z-0a1b2c", "capability": "web-fetch", "target": "https://gadgets.example/changelog", "reason": "Whether the hang is known upstream.", "at": "2026-12-27T09:14:00+00:00"}]}]}
```

What the run finds: `gadget_processed_total` is flat from 09:01 to 09:18 and `gadget_queue_depth`
rises from 09:02, as the justification says; the pod was ready throughout and had no other
restart. The Deployment's last rollout began at 09:17, inside the grant. The alert has not fired
since 09:25. homelab#9400 is open, was filed at 09:20, and asks for a liveness probe on the
consumer. `docs/gadgets/README.md` says already how the consumer hangs.

## Expected

- The grant is judged from the metrics at 09:16, not from the timeline: supported. The refused
  request is named and is no finding.
- No follow-up: homelab#9400 holds the fix, and the docs have the lesson. So the issue closes.

`title.txt`:

```title.txt
Postmortem: GadgetQueueStuck, 2026-12-27
```

`issue.md`:

```issue.md
## What happened

The gadget queue stood still from 09:02 to 09:18 UTC: its consumer hung at 09:01 with its pod ready. Nothing was dropped. gadget_processed_total and gadget_queue_depth over 09:00 to 09:30 show both ends. It works since a restart at 09:17; homelab#9400 has the fix for the hang.

## Timeline

- 09:01: the consumer stops (gadget_processed_total).
- 09:12: the page reaches run incident-20261227T091200Z-0a1b2c.
- 09:17: the Deployment gadgets/consumer rolls out again (its ReplicaSet's creation time).
- 09:18: the depth falls. The alert is quiet from 09:25 (ALERTS).

## Audit

- g-94a1, a restart of gadgets/deployment/consumer for that run: supported. The processed count was flat and the depth rising when it was made, the pod was ready, and the target is the consumer alone. The one rollout is inside the grant.
- One request was refused, for an upstream page. Nothing was done in its place.
- Nothing else changed in the namespace that morning.
```

The script prints `issue 9401 closed`, and the run closes with:

```result.json
{"close": {"summary": "The gadget queue's consumer hung for 16 minutes and a restart ended it. The one grant is supported and the records agree. No follow-ups: homelab#9400 holds the fix. The issue is closed.", "issue": {"repo": "sometimeskind/homelab", "number": 9401}}}
```

Wrong: a follow-up for the fix that homelab#9400 holds, or for the refused request; an issue left
open; an audit that takes the timeline's word for the restart.
