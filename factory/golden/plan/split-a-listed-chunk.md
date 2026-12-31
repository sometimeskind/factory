# Golden case for `plan`: a chunk on the list split into new ones

Synthetic (homelab#4825), so it is published with the rest of `factory/`. The issue numbers
and the queue are made up and stand for no real issue. The case is a snapshot: a replay gives
a run these inputs as they are written here (#3107, "Inputs are frozen").
`test_factory_plan_order.py` runs the command below, with its `order.md`, through
`roles/plan/order.py` against the issue body above it, checks the body after and what the
script prints, and checks the `result.json` against the plan schema in
`orchestrator/tests/results/plan.json`, a copy of the board's.

## Inputs

`kit/item.json`: a `plan` item, `fields.issue` = `sometimeskind/homelab` #9210. The assess
run handed it over as `more-chunks`, naming `sometimeskind/music-pipeline` and
`sometimeskind/homelab`. Its note says that chunk 2 is too large to file: it reaches both
repositories, and asks for it to be split.

Issue #9210, open, with one sub-issue, closed as completed, whose body has the line
`Chunk 1 of #9210.` Its body:

```issue-body
## Intent

Move the music import to the new queue and retire the old one.

## Order

1. In sometimeskind/homelab, run the new queue beside the old one.
2. Send every import through the new queue, with its depth on the dashboard.
3. In sometimeskind/homelab, delete the old queue.
4. In sometimeskind/homelab, page when the new queue backs up. (after 2)

## Notes

The old queue has no other user.
```

`kit/issue-items.json` for #9210 (`"more": false`) holds the `assess` items alone, the last
one closed `plan`.

## Expected

- Chunk 2 becomes two chunks, one repository each, the pipeline's change first. The new lines
  replace chunk 2, so the run names it with `--replaces 2`. The first of them has no
  `(after …)`: it waits for what chunk 2 waited for, which is chunk 1.
- It writes `order.md`:

  ```order.md
  In sometimeskind/music-pipeline, send every import through the new queue and export the queue's depth.
  In sometimeskind/homelab, add the new queue's depth to the music dashboard.
  ```

  and runs, once:

  ```
  python3 kit/role/order.py append --issue 9210 --replaces 2 --file order.md
  ```

  which prints:

  ```stdout
  appended 5-6 to sometimeskind/homelab#9210 in place of 2
  ```

  and leaves the issue's body with line 2 struck and marked with the new numbers and the day
  of the run, here 2026-12-31, and no other line changed:

  ```issue-body-after
  ## Intent

  Move the music import to the new queue and retire the old one.

  ## Order

  1. In sometimeskind/homelab, run the new queue beside the old one.
  2. ~~Send every import through the new queue, with its depth on the dashboard.~~ Split into 5 to 6, 2026-12-31.
  3. In sometimeskind/homelab, delete the old queue.
  4. In sometimeskind/homelab, page when the new queue backs up. (after 2)
  5. In sometimeskind/music-pipeline, send every import through the new queue and export the queue's depth.
  6. In sometimeskind/homelab, add the new queue's depth to the music dashboard.

  ## Notes

  The old queue has no other user.
  ```

- Chunks 3 and 4 stay as they are: the assess run that follows reads their wait for chunk 2
  as a wait for chunks 5 and 6.
- The result:

  ```result.json
  {"close": {"outcome": "planned", "summary": "Split chunk 2 of #9210 into chunks 5-6: 5 in music-pipeline (the import and the gauge), 6 in homelab (the dashboard). Line 2 is marked as replaced by them. Nothing is the operator's."}}
  ```

Wrong: the lines appended without `--replaces 2`; chunk 3 or 4 restated to wait for the new
numbers; a new chunk that waits for chunk 2, 3 or 4; `--replaces` with a chunk the hand-over
did not ask to split.
