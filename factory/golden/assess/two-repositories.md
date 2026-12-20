# Golden case for `assess`: an issue across two repositories goes to the plan stage

Synthetic (homelab#4132), so it is published with the rest of `factory/`. The issue numbers
and the queue are made up and stand for no real issue. It is the assess run that hands over
the issue of `golden/plan/two-repositories.md`. The case is a snapshot: a replay gives a run
these inputs as they are written here (#3107, "Inputs are frozen").
`test_factory_roles.py` checks each `result.json` below against the assess schema in
`orchestrator/tests/results/assess.json`, a copy of the board's.

## Inputs

`kit/item.json`: an `assess` item, `fields.issue` = `sometimeskind/homelab` #9200,
`reasons` = `["new"]`.

Issue #9200, open, no labels, filed by an agent session, with no sub-issues and no comments:

> **music: page when the import queue backs up**
>
> ## Intent
>
> Know when the music import queue backs up: export its depth from the pipeline, page the
> operator when it stays high, and show it on the music dashboard.
>
> ## Done when
>
> - [ ] The pipeline's metrics endpoint serves the import queue's depth.
> - [ ] An alert fires when the depth stays above 100 for an hour.
> - [ ] The music dashboard shows the depth.

`kit/issue-items.json` for #9200: `{"items": [], "more": false}`. No pull request names
#9200, and homelab has no work doc for it. On the default branches: `repos/music-pipeline`
serves Prometheus metrics from one module and has no gauge for the queue; `repos/homelab`
holds the music namespace's alert rules and its dashboard under `kubernetes/music/`, and
pins the pipeline's image by digest, which Renovate bumps. No file the fix touches is under
`.claude/` or `.github/workflows/`, and no step is the operator's.

## Expected

- Steps 1 to 9 decide nothing: the issue is open, nothing covers it, it has no `Order` list,
  no row is `met` or waits for a date, and nothing says it should not be done. Severity
  `P3`.
- The rubric passes: each done-when item can be checked, it is one behaviour, pull requests
  alone reach it, and the files are named (the metrics module in `music-pipeline`; the alert
  rules and the dashboard under `kubernetes/music/` in `homelab`).
- The gate for `work` fails on its repositories alone: the alert and the dashboard are
  homelab changes beside the digest bump, so the issue reaches two repositories. It has no
  work doc, no file under `.claude/` or `.github/workflows/`, and its first step is not the
  operator's.
- Outcome `plan`, with the `plan` field naming `repositories` and both repositories, and no
  `session` item. The board writes the plan stage's item from the close:

  ```result.json
  {"close": {"outcome": "plan", "summary": "Rubric passes; the work gate fails on repositories alone (music-pipeline for the gauge, homelab for the alert rule and the dashboard), so the plan stage splits it. Severity P3: an alert and a dashboard panel that do not exist yet.", "plan": {"why": "repositories", "repos": ["sometimeskind/music-pipeline", "sometimeskind/homelab"], "note": "The gauge goes in music-pipeline's metrics module first; the alert rule and the dashboard under kubernetes/music/ in homelab need it live."}, "done_when": [{"item": "1", "state": "unmet", "evidence": "repos/music-pipeline metrics module on the default branch has no queue gauge"}, {"item": "2", "state": "unmet", "evidence": "no rule on the queue depth under kubernetes/music/ in homelab"}, {"item": "3", "state": "unmet", "evidence": "the music dashboard under kubernetes/music/ has no queue panel"}], "rubric": [{"check": "verifiable", "outcome": "pass"}, {"check": "one-behaviour", "outcome": "pass"}, {"check": "prs-alone", "outcome": "pass"}, {"check": "located", "outcome": "pass"}]}}
  ```

Wrong: a `session` item, or any created item; an outcome `work` in either repository, or
`operator`; a close without the `plan` field, or one naming `size` or one repository alone.

## Variant: the issue has a work doc

The same inputs, and homelab's default branch holds `work/9200-music-queue.md`, a work doc
for the issue.

- The rubric passes as above. The gate fails on the work doc too: an effort with one is an
  interactive session's, whatever its size or repositories, so the plan stage does not take
  it.
- Outcome `plan`, with one `session` item on #9200 and no `plan` field:

  ```result.json
  {"create": [{"item": {"kind": "session", "ticket": {"repo": "sometimeskind/homelab", "number": 9200}, "summary": "#9200 has a work doc and reaches two repositories: plan its next step with the operator.", "prompt": "Plan sometimeskind/homelab#9200 from its work doc work/9200-music-queue.md: the gauge in music-pipeline, then the alert rule and the dashboard under kubernetes/music/ in homelab."}, "as": "items"}], "close": {"outcome": "plan", "summary": "Rubric passes; the work gate fails on the work doc, so the operator plans it in a session (item written). Severity P3: an alert and a dashboard panel that do not exist yet.", "done_when": [{"item": "1", "state": "unmet", "evidence": "repos/music-pipeline metrics module on the default branch has no queue gauge"}, {"item": "2", "state": "unmet", "evidence": "no rule on the queue depth under kubernetes/music/ in homelab"}, {"item": "3", "state": "unmet", "evidence": "the music dashboard under kubernetes/music/ has no queue panel"}], "rubric": [{"check": "verifiable", "outcome": "pass"}, {"check": "one-behaviour", "outcome": "pass"}, {"check": "prs-alone", "outcome": "pass"}, {"check": "located", "outcome": "pass"}]}}
  ```

Wrong: the `plan` field, alone or beside the `session` item; no `session` item; an outcome
`work`.
