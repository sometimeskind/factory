# The factory definition

Everything that steers the factory (#3001), in one code-owned directory (`/factory/` in
`.github/CODEOWNERS`): a change here needs the operator's approval.

| Path | Holds |
|------|-------|
| `factory.toml` | The orchestrator's config: the board, the repos and what deploys in each, the trusted authors, the reconciler's mode, periods and limits, the dispatcher's mode, the stages switched on, the gates and pilot's limit on occupied seats, which repos the factory may merge in (`merge = true`) and the merge script's mode (`[merge] mode`) |
| `stages/<stage>/stage.toml` | One stage (`assess`, `work`, `review`, `deploy-check`): its seats (a capital city's name and a type, `normal` or `urgent`), its time cap, its run's GitHub token (the repos and permissions it is narrowed to), and `kubectl = true` when its runs read the cluster |
| `roles/<stage>/` | The role a stage's runs start with (`deploy-check`, `review` and `assess` have one; `work` comes in phase B): `AGENTS.md` (the system prompt), `settings.json` (Claude Code's allowlist, denies and model), `skills/`, and a script the role allows by its whole command line (`assess/issue.py`, an assess run's three writes on GitHub). No role allows `git`: a run reads its clones through `orchestrator/git_read.py`, which the runner packs into every kit (#3229). A stage without one is never started |
| `results/<stage>.json` | What a stage's run may close with, create and release with: the JSON Schema of the board's result models, written by `results/refresh.py` from a factory-board checkout (its docstring has the command). Refresh it when the board's `kinds.py` changes |
| `orchestrator/` | The orchestrator, a Python package with its tests: the reconciler (issues, PRs, the orphaned sweep; `verdicts.py` writes a closed review item's verdict as the commit status `pipeline/review` on the PR's head, as `core`, and its tripwire pauses the factory on a success no closed review accounts for), the dispatcher (the decision with its seat gate; the claim, the narrowed token), the merge script (`merge.py`: after the dispatcher's read of the pause it reads each open `merge` item's PR again and squash-merges it pinned to the item's head; a merge GitHub refuses becomes a `pr-merge` item for the operator), and the runner (`runner.py`: a run as a unit of the user `factory`, its result submitted with the run's token, or released as `result-refused` when it can't be (a board reason from factory-board, needed live before `mode = "run"`); `claude_code.py`, the one adapter for Claude Code; `result_check.py`, the result file's check, which each run gets a copy of; a review run's kit also gets `issues/<number>.md`, the text of the issues its PR references, read by `github.issue_files` as `core`). `python -m factory.orchestrator tick` from the repo root; `python -m factory.orchestrator wanted` prints what a week's runs said they lacked (`wanted_report.py`, #3326) |
| `golden/` | Golden-set data for the stages (#3107) |

How it runs on pilot (the timer, the token, the log, the modes) is in
[`docs/pilot/README.md`](../docs/README.md), "The factory's tick", and how a run
starts, where its files are and how to stop one in "The runner". The design is in the
work doc `work/3001-backlog-loop.md` until the effort's wrap-up.

Tests: `pytest factory` (Validate runs them with every other `test_*.py`). They need nothing
beyond the standard library: the board, `gh`, the wrapper, the unit's state and the harness
are fakes. The wrapper, the launcher and the in-run `gh` (`ucore/factory/factory-run*.sh`,
`factory-gh.sh`) are tested in `ucore/tests/test_factory_run.py`, with the wrapper's collect and
remove running their real `find`, `tar` and `rm` against a made-up runs directory.
