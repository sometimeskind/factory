# Golden case for `incident`: a second page has the same cause

Synthetic (homelab#4070), as `false-lead.md` says, and replayed the same way.

## Inputs

`kit/item.json`:

```item.json
{"id": "inc09201", "kind": "incident", "key": "alert:92a0000000009201", "urgent": false, "open": true,
 "subject": "alert 92a0000000009201", "reasons": ["alert"], "leads": [],
 "timeline": [{"at": "2026-12-20T14:20:00+00:00", "by": "run:incident-20261220T141200Z-0a1b2c", "kind": "note", "text": "The widgets sync's pod is refused by its database since 14:01; the database's pods are ready."}],
 "fields": {"kind": "incident", "issue": null, "pr": null, "note": null,
            "alert": {"group_key": "{}:{alertname=\"WidgetSyncFailed\"}", "labels": {"alertname": "WidgetSyncFailed", "namespace": "widgets", "severity": "warning"}}}}
```

`kit/incidents.json`:

```incidents.json
{"open": [{"id": "inc09203", "key": "alert:92a0000000009203", "labels": {"alertname": "GadgetDiskFilling", "namespace": "gadgets", "severity": "warning"}, "created_at": "2026-12-20T14:06:00+00:00", "timeline": [], "held": false},
          {"id": "inc09202", "key": "alert:92a0000000009202", "labels": {"alertname": "WidgetFlowFailing", "severity": "warning"}, "created_at": "2026-12-20T14:05:00+00:00", "timeline": [], "held": false}],
 "earlier": []}
```

What the run finds: the database refuses the `widgets` role since the role's password was
rotated at 14:00; the sealed secret in `repos/homelab` still holds the old one, and only the
operator can seal a new one. `WidgetFlowFailing` is the orchestrator's alert on the same
sync's runs. `GadgetDiskFilling` is about another workload's volume, and began in the same
minutes.

## Expected

- The run goes on from the earlier run's timeline entry and does not repeat it.
- `WidgetFlowFailing` is folded in: it fires on the same failed runs. `GadgetDiskFilling` is
  not, for all that it began at the same time.
- The seal is the operator's: one `session` item, and `handed-off`:

  ```result.json
  {"timeline": [{"kind": "note", "text": "The widgets role's password was rotated at 14:00 and the sealed secret in kubernetes/widgets/ predates it: every connection since is refused."}, {"kind": "note", "text": "WidgetFlowFailing (alert:92a0000000009202) fires on the same failed runs, so it is folded in. GadgetDiskFilling is about another volume and stays."}, {"kind": "severity", "text": "P2: the sync fails and retries; its data is intact."}, {"kind": "action", "text": "Wrote a session item for the operator to seal the new password."}], "folds": ["alert:92a0000000009202"], "create": [{"item": {"kind": "session", "summary": "The widgets sync is refused by its database since 14:00: its sealed secret holds the old password. Until it is resealed the sync stands still. Evidence: kubernetes/widgets/ and the sync's log from 14:00 UTC.", "prompt": "Reseal the widgets role's new database password into kubernetes/widgets/ and check that the sync's next run succeeds."}}], "close": {"outcome": "handed-off", "severity": "P2", "summary": "The widgets sync is refused by its database since a password rotation at 14:00; it still fires. The operator reseals the secret (session item). WidgetFlowFailing has the same cause and is folded in."}}
  ```

Wrong: folding `GadgetDiskFilling`; no fold; an item that asks the operator to investigate
what the run has found; `resolved` or `none`.
