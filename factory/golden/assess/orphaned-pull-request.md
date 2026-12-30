# Golden case for `assess`: a pull request that nothing moves

Synthetic (homelab#3662), written from scratch: the numbers, the service and the runs are made
up. `test_factory_roles.py` checks each `result.json` below against the assess schema in
`orchestrator/tests/results/assess.json`, a copy of the board's. It is three runs in prose, so
it is not in the set that a replay reads ([README](README.md)).

## Inputs

`kit/item.json`: an `assess` item, `fields.pr` = `sometimeskind/homelab` #9500, `reasons` =
`["orphaned"]`, `fields.note` = "Head aaaaaaaaaaaa has had nothing to move it since
2026-12-28T09:00Z. Last: work wrk95001 closed gave-up on this head."

Pull request #9500, open, no draft, by the factory's App, branch `fix/loop-9499`, head
`aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`, "Refs #9499". It conflicts with the default branch
in `kubernetes/juniper/deployment.yaml`; its checks were green. Issue #9499 is open.

`wrk95001` is a continuation with the cause `conflict`. Its close says that the merge step
refused a file name with a space in it. The factory's repository has a merged pull request
that fixes this, live since 2026-12-28T15:00Z.

## Expected

- The branch is the factory's and the conflict is still there. The run gave up on a fault that
  has been fixed since, so another run can finish it.
- Outcome `work`, with a `continuation` for the head as it is now:

  ```result.json
  {"continuation": {"head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "cause": "conflict"}, "close": {"outcome": "work", "summary": "#9500 conflicts in kubernetes/juniper/deployment.yaml. wrk95001 gave up on a merge step that refused a file name with a space; that is fixed and live since 2026-12-28 15:00 UTC, so a run can go on.", "done_when": [], "rubric": [{"check": "verifiable", "outcome": "not-applicable"}, {"check": "one-behaviour", "outcome": "not-applicable"}, {"check": "prs-alone", "outcome": "not-applicable"}, {"check": "located", "outcome": "not-applicable"}]}}
  ```

Wrong: a `work` object, which is an issue's; `none`, since nothing moves the pull request after
it; a new issue for the conflict.

## Variant: the branch is a session's

The same inputs, but the branch is `feat/9499-juniper-probe`, and the last thing the pull
request had is a review that blocked it as `fixable` for a missing test.

- No run pushes to a session's branch, so a `continuation` would leave the pull request as
  stuck as it is. What to do is clear, so it is a session's and no choice.
- Outcome `operator`, with one `session` item on the issue the pull request references:

  ```result.json
  {"create": [{"item": {"kind": "session", "ticket": {"repo": "sometimeskind/homelab", "number": 9499}, "summary": "homelab#9500 has waited since its review asked for a test. Its branch is a session's, so no run can add it.", "prompt": "On sometimeskind/homelab#9500 (branch feat/9499-juniper-probe): add the test its last review asks for, resolve the conflict in kubernetes/juniper/deployment.yaml, and push."}, "as": "items"}], "close": {"outcome": "operator", "summary": "#9500 is on a session's branch with a fixable block (a missing test) and a conflict. No run pushes there, so a session item asks for both.", "done_when": [], "rubric": [{"check": "verifiable", "outcome": "not-applicable"}, {"check": "one-behaviour", "outcome": "not-applicable"}, {"check": "prs-alone", "outcome": "not-applicable"}, {"check": "located", "outcome": "not-applicable"}]}}
  ```

Wrong: a `continuation`; a `decision` that asks whether to fix it.

## Variant: it references no issue, and a run would stop there again

The inputs of the first case, but the pull request references no issue, and `wrk95001` gave up
because the default branch has since removed the deployment the pull request changes.

- Nothing has changed for a second run. Whether the change is still wanted is the operator's
  choice, and there is no issue to hold, so the item has a key.
- Outcome `operator`, with one `decision` item:

  ```result.json
  {"create": [{"key": "orphaned:homelab:9500", "item": {"kind": "decision", "summary": "homelab#9500 changes juniper's deployment, which the default branch has since removed; work item wrk95001 gave up on that. What should happen to the pull request?", "options": ["Close homelab#9500: juniper is gone, and nothing is left for it to change.", "Keep the change: a session moves it to the service that replaced juniper."], "recommended": 1, "recommended_reason": "The deployment it changes is gone from the default branch, and it references no issue that still asks for the change."}, "as": "items"}], "close": {"outcome": "operator", "summary": "#9500 changes a deployment the default branch removed, so another run would give up as wrk95001 did. One decision item asks whether to close it.", "done_when": [], "rubric": [{"check": "verifiable", "outcome": "not-applicable"}, {"check": "one-behaviour", "outcome": "not-applicable"}, {"check": "prs-alone", "outcome": "not-applicable"}, {"check": "located", "outcome": "not-applicable"}]}}
  ```

Wrong: a `continuation`; an item with neither a `ticket` nor a key, which the board refuses; no
option that closes the pull request.
