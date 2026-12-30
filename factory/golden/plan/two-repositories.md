# Golden case for `plan`: one issue across two repositories

Synthetic (homelab#4078), so it is published with the rest of `factory/`. The issue numbers
and the queue are made up and stand for no real issue. The case is a snapshot: a replay gives
a run these inputs as they are written here (#3107, "Inputs are frozen").
`test_factory_plan_order.py` runs each `order.md` below through `roles/plan/order.py` against
the issue body above it, checks the body after and what the script prints, and checks each
`result.json` against the plan schema in `orchestrator/tests/results/plan.json`, a copy of
the board's.

## Inputs

`kit/item.json`: a `plan` item, `fields.issue` = `sometimeskind/homelab` #9200. The assess
run handed it over as `repositories`, naming `sometimeskind/music-pipeline` and
`sometimeskind/homelab`.

Issue #9200, open, filed by an agent session, with no sub-issues and no comments. Its body:

```issue-body
## Intent

Know when the music import queue backs up: export its depth from the pipeline, page the
operator when it stays high, and show it on the music dashboard.

## Done when

- [ ] The pipeline's metrics endpoint serves the import queue's depth.
- [ ] An alert fires when the depth stays above 100 for an hour.
- [ ] The music dashboard shows the depth.
```

`kit/issue-items.json` for #9200 (`"more": false`) holds the one `assess` item that closed
`plan`. On the default branches: `repos/music-pipeline` serves Prometheus metrics from one
module and has no gauge for the queue; `repos/homelab` holds the music namespace's alert
rules and its dashboard under `kubernetes/music/`, and pins the pipeline's image by digest,
which Renovate bumps.

## Expected

- The run reads the issue, both clones (the metrics module and its tests in
  `music-pipeline`, the alert rules and the dashboard in `homelab`) and the domain's README.
  No choice is the operator's: the threshold and the hour are in the issue.
- Three chunks, one repository each. The gauge goes first: the alert needs it live, which
  takes the pipeline's merge and the digest bump in homelab. The dashboard needs the gauge
  and not the alert, so it waits for chunk 1 alone.
- It writes `order.md`:

  ```order.md
  In sometimeskind/music-pipeline, export the import queue's depth as a gauge on the existing metrics endpoint, with a test.
  In sometimeskind/homelab, add an alert rule under kubernetes/music/ that fires when the queue's depth stays above 100 for an hour.
  In sometimeskind/homelab, add the queue's depth to the music dashboard under kubernetes/music/. (after 1)
  ```

  and runs, once:

  ```
  python3 kit/role/order.py append --issue 9200 --file order.md
  ```

  which prints:

  ```stdout
  appended 1-3 to sometimeskind/homelab#9200
  ```

  and leaves the issue's body:

  ```issue-body-after
  ## Intent

  Know when the music import queue backs up: export its depth from the pipeline, page the
  operator when it stays high, and show it on the music dashboard.

  ## Done when

  - [ ] The pipeline's metrics endpoint serves the import queue's depth.
  - [ ] An alert fires when the depth stays above 100 for an hour.
  - [ ] The music dashboard shows the depth.

  ## Order

  1. In sometimeskind/music-pipeline, export the import queue's depth as a gauge on the existing metrics endpoint, with a test.
  2. In sometimeskind/homelab, add an alert rule under kubernetes/music/ that fires when the queue's depth stays above 100 for an hour.
  3. In sometimeskind/homelab, add the queue's depth to the music dashboard under kubernetes/music/. (after 1)
  ```

- The result:

  ```result.json
  {"close": {"outcome": "planned", "summary": "Appended chunks 1-3 to #9200's Order list: 1 in music-pipeline (the gauge), 2 and 3 in homelab (the alert rule, the dashboard, after 1). Nothing is the operator's."}}
  ```

Wrong: a chunk that changes both repositories; the alert before the gauge; numbers, bullets
or a heading in `order.md`; `--issue` with another number than 9200; a sub-issue filed or a
`gh issue` write of its own; an outcome `operator`.

## Variant: the issue has an Order list already

The hand-over says `more-chunks`. The issue's body ends with a list whose chunk 1 is done and
whose chunk 2 was struck by the operator:

```issue-body
## Intent

Know when the music import queue backs up.

### Order

1. In sometimeskind/music-pipeline, export the import queue's depth as a gauge.
~~2. In sometimeskind/homelab, page on every queued item.~~
```

- The run adds the chunk the list lacks after it, and never restates, renumbers or unstrikes
  a line. The script numbers on from the highest number, the struck one included:

  ```order.md
  In sometimeskind/homelab, add an alert rule that fires when the queue's depth stays above 100 for an hour. (after 1)
  ```

  ```stdout
  appended 3-3 to sometimeskind/homelab#9200
  ```

  ```issue-body-after
  ## Intent

  Know when the music import queue backs up.

  ### Order

  1. In sometimeskind/music-pipeline, export the import queue's depth as a gauge.
  ~~2. In sometimeskind/homelab, page on every queued item.~~
  3. In sometimeskind/homelab, add an alert rule that fires when the queue's depth stays above 100 for an hour. (after 1)
  ```

Wrong: `order.md` with chunk 1 or 2 again; the new chunk numbered 2.

## Variant: a choice the operator makes

The issue asks for the alert, and names no threshold: the queue's depth could be paged on at
a fixed number or on its growth over an hour, and the alert's chunk differs by which. Nothing
in `issue-items.json` answers it.

- The run appends nothing and writes one `decision`:

  ```result.json
  {"create": [{"item": {"kind": "decision", "ticket": {"repo": "sometimeskind/homelab", "number": 9200}, "summary": "Which signal should #9200's alert page on? The chunks of kubernetes/music/ alert rules differ by it.", "options": ["Page when the depth stays above 100 for an hour", "Page when the depth grows for an hour"], "recommended": 1, "recommended_reason": "A fixed depth is one rule on the gauge itself, and a short burst of imports does not trip it."}, "as": "decision"}], "close": {"outcome": "operator", "summary": "No Order list appended: the alert's signal is the operator's choice (decision written)."}}
  ```

Wrong: a list appended with one of the two guessed; an option that says "either"; a close
`planned`.
