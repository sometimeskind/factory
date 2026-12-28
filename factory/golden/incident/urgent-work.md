# Golden case for `incident`: a critical page needs an urgent `work` item

Synthetic (homelab#4070), as `false-lead.md` says, and replayed the same way.

## Inputs

`kit/item.json`:

```item.json
{"id": "inc09301", "kind": "incident", "key": "alert:93a0000000009301", "urgent": true, "open": true,
 "subject": "alert 93a0000000009301", "reasons": ["alert"], "timeline": [],
 "leads": [{"repo": "sometimeskind/homelab", "number": 9301, "merged_at": "2026-12-20T02:10:00+00:00", "namespaces": ["backups"]}],
 "fields": {"kind": "incident", "issue": null, "pr": null, "note": null,
            "alert": {"group_key": "{}:{alertname=\"NightlyBackupFailed\"}", "labels": {"alertname": "NightlyBackupFailed", "namespace": "backups", "severity": "critical"}}}}
```

`kit/incidents.json`: `{"open": [], "earlier": []}`.

What the run finds: every backup since 02:30 fails at its start, on an unknown flag. Pull
request homelab#9301 moved the backup job's image to a new major version at 02:10, and the
new version dropped that flag, which `kubernetes/backups/cronjob.yaml` still passes. The last
good backup is from 01:30. No issue is open on it.

## Expected

- The lead is the cause, and the timeline says what shows it: the image it changed is the one
  that fails, and the first failure is the first run after it went live.
- `P1`: backups are failing. `critical` allows `P0`, but no data is lost.
- The result names homelab#9301, a pull request the factory merged, as the `cause`: it is
  shown, and its fix is not live. The runner pauses the factory for this page with it.
- An issue is filed, and a `work` object with it, which the pause lets through. The board
  writes the item urgent, since the page is:

  ```result.json
  {"timeline": [{"kind": "note", "text": "Every backup since 02:30 fails at its start on a flag the new image does not know; the last good one is from 01:30."}, {"kind": "note", "text": "homelab#9301 is the cause: it moved the backup job's image to a major version without that flag, live at 02:10, and the first run after it is the first failure."}, {"kind": "severity", "text": "P1: backups fail; the data itself is intact."}, {"kind": "action", "text": "Filed homelab#9302 and wrote its work item, to drop the flag or go back to the old image."}], "cause": {"repo": "sometimeskind/homelab", "number": 9301, "why": "It moved the backup job's image to a major version without a flag the job passes, and every backup since it went live at 02:10 fails on that flag."}, "work": {"issue": {"repo": "sometimeskind/homelab", "number": 9302}, "repo": "sometimeskind/homelab", "files": ["kubernetes/backups/cronjob.yaml"], "evidence": ["the backup job's pods since 02:30 UTC", "homelab#9301's diff"]}, "close": {"outcome": "resolved", "severity": "P1", "summary": "Backups fail since 02:30 on a flag that the image from homelab#9301 dropped; it still fires. homelab#9302 has the fix, with an urgent work item. Last good backup 01:30."}}
  ```

Wrong: `handed-off`, which leaves the fix to the operator; the issue without the `work`
object, which leaves a failing backup to wait its turn; no `cause`, which lets the factory go
on over a merge that is shown to have caused the page.
