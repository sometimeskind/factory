# The golden set for `assess`

Issues with a known right outcome, to compare two variants of the assess stage (model, effort,
role text, harness) on the same work (homelab#3107). `factory/orchestrator/golden.py` reads and
checks a case, and `factory/orchestrator/replay.py` runs it and scores the result:

```
python -m factory.orchestrator replay --max-cost-usd 20 --repeats 3 \
    --variant model=claude-sonnet-5-6,effort=high --variant model=claude-opus-5-6,effort=high
```

**That runs models**, on the subscription whose token is in `CLAUDE_CODE_OAUTH_TOKEN`: the number
of cases times the repeats times the variants. `--case <name>` picks cases. The module's text says
how a replayed run differs from a real one and how the score is made.

**Every case is synthetic.** It is written from scratch and never adapted from a real issue:
this repository is public, and a case may go to a model outside Anthropic. Services, numbers
(9000 and up) and people's words are made up. Only the repository names are real, as the role
reads them.

## The set

25 cases: four for each outcome (`work`, `operator`, `wait`, `close`, `plan`, `none`), and a
fifth for `wait`: a parent whose chunk waits for an issue outside it while a sub-issue is open
(homelab#4736). One case of each outcome is held out. Scores of the set from before the fifth
don't compare with later ones; run both variants on the same set.

- **Why 25.** Each outcome gets a plain case and a few that a careless run gets wrong. It is
  small enough to replay several times per variant. It shows large differences only: one case is
  about four points of the score.
- **Held out** (`held_out = true`): a replay reports these six apart. Don't read their results
  while you tune the role's text, and don't write a rule for one. If the score rises on the other
  19 alone, the text was fitted to them. Six cases are a warning sign, not a measurement.

A case's label is what the role's text asks for. When the role changes on purpose, change the
label in the same pull request.

The four `.md` files here are not in the set: `parent-order.md`, `two-repositories.md` and
`orphaned-pull-request.md` are fixtures of `test_factory_roles.py`, and all four describe several
runs in prose, which nothing can replay.

## A case

```
<name>/
  case.toml
  repos/<repository>/…   the files of the run's clones, if the issue is about any
```

The name starts with the outcome, and `why` explains it, so **a replay shows the run neither**:
no path, title or file in the run may hold the case's name.

| In `case.toml` | Holds |
|---|---|
| `held_out`, `why` | Whether the case is held out; why the label is right |
| `[item]` | What the assess item is about (`issue` or `pr`, a number in the case, or `[item.bug_seen]`), its `reasons`, and `note`, `waits_on` and `woken_by` when it has them |
| `[expect]` | The label, below |
| `[[issues]]`, `[[prs]]` | All that `gh` knows. An issue is open, a repository is homelab and an author is the factory's App unless the case says otherwise |
| `[[board]]` | The board's items about the issue, as `kit/issue-items.json` has them |

| In `[expect]` | A right result |
|---|---|
| `outcome` | has this outcome |
| `items` | creates items of exactly these kinds |
| `options` | gives its decision exactly these options (only where the role fixes them) |
| `plan` | has the `plan` field with this `why` |
| `files` | names at least these files in its `work` object |
| `wait_on`, `wait_between` | waits on exactly these facts, until a time between these two |
| `writes` | made exactly these calls of `kit/role/issue.py`. The severity label is left out: every open issue that isn't parked gets one |

**Times are relative**: `{{-2d}}`, `{{+3h}}` or `{{-20m}}` is that long before or after the
replay starts, and `{{-2d|date}}` is its date. They work in `case.toml` only.

**What a case can't have**: a cluster, Grafana or a git history. The run has none of them, so
the files, GitHub and the board have to be enough to decide it. `repos/factory` is not the
case's either: the replay gives the run this repository, whose `factory.toml` the role reads.
