"""Write factory/results/<stage>.json from the board's result models (#3001).

Each file is what `factory/orchestrator/result_check.py` checks a run's result file against:
the JSON Schema the board's Pydantic models export for the stage's close (`STAGE_RESULTS`)
and for each operator kind its run may create (`RUN_CREATES`), and the reasons it may
release with (`RUN_RELEASES`). The orchestrator never imports the board; this script does,
once, when the board's models change:

    uv run --no-project --with 'pydantic==2.14.4' python factory/results/refresh.py \\
        ~/src/factory-board origin/main

(the pydantic pin is the board's, from its requirements.txt). It reads `kinds.py` at that
ref with `git show`, so the board's checkout is not touched, and records the commit in each
file. Commit the files it writes; `test_factory_result_check.py` checks them.
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pydantic

OUT = Path(__file__).resolve().parent
# The releases the board refuses without a not_before (server.py, `release_my_item`).
NEEDS_NOT_BEFORE = {"not-live"}
# The stage whose run writes its issue's `work` item, and the board's model of that item.
# The run never calls the board: its result file has a `work` object, and the runner calls
# `write_work_item` with it. The board fills these fields from the run's own item.
WRITES_WORK = {"assess": "IssueWork"}
# `follows` is on the items the board itself writes, for an issue's next pull request.
FILLED_BY_THE_BOARD = ("kind", "issue", "follows")
# The runner copies the close's done-when rows into the work item (`runner.work_rows`, #3639),
# so the run writes them once.
FILLED_BY_THE_RUNNER = ("done_when",)


def _work_schema(model) -> dict:
    schema = model.model_json_schema()
    for name in FILLED_BY_THE_BOARD + FILLED_BY_THE_RUNNER:
        del schema["properties"][name]
    schema["required"] = [name for name in schema.get("required", []) if name not in FILLED_BY_THE_BOARD + FILLED_BY_THE_RUNNER]
    return schema


def _kinds(checkout: Path, ref: str):
    source = subprocess.run(
        ["git", "-C", str(checkout), "show", f"{ref}:factory_board/kinds.py"],
        capture_output=True, text=True, check=True,
    ).stdout
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "kinds.py"
        path.write_text(source)
        spec = importlib.util.spec_from_file_location("factory_board_kinds", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


def main(checkout: str, ref: str) -> int:
    kinds = _kinds(Path(checkout), ref)
    commit = subprocess.run(
        ["git", "-C", checkout, "rev-parse", ref], capture_output=True, text=True, check=True
    ).stdout.strip()
    operator_models = {model.model_fields["kind"].default: model for model in kinds.OperatorItem.__args__[0].__args__}
    stages = set(kinds.STAGE_RESULTS) | set(kinds.RUN_CREATES) | set(kinds.RUN_RELEASES)
    for stage in sorted(stages):
        result = kinds.STAGE_RESULTS.get(stage)
        data = {
            "stage": stage,
            "board": {"repo": "sometimeskind/factory-board", "commit": commit, "pydantic": pydantic.VERSION},
            "format": (
                "result.json is {\"close\": <close>} or {\"release\": {\"reason\": ..., \"not_before\": ...}},"
                " with an optional \"create\": [{\"item\": <one of creates>, \"key\": ..., \"as\": <close field>}]"
                " and, where work is not null, on a close an optional \"work\": <work>, whose item's ID"
                " becomes the close's `work`"
            ),
            "close": None if result is None else result.model_json_schema(),
            "creates": {kind: operator_models[kind].model_json_schema() for kind in sorted(kinds.RUN_CREATES.get(stage, ()))},
            "work": _work_schema(getattr(kinds, WRITES_WORK[stage])) if stage in WRITES_WORK else None,
            "releases": {
                reason.value: {"not_before": reason.value in NEEDS_NOT_BEFORE}
                for reason in sorted(kinds.RUN_RELEASES.get(stage, ()), key=lambda one: one.value)
            },
        }
        (OUT / f"{stage}.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        print(f"wrote {stage}.json from {commit[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
