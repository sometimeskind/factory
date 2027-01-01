"""A run's result file, and the check of its shape (#3001, build step 4, phase A).

The agent never sees the board: it writes one file, `result.json` in its run directory, and
the runner submits it with the run's token. The file is one of

    {"close": {<the stage's result fields>}, "create": [<items>]}
    {"release": {"reason": "not-live", "not_before": "2026-11-26T15:00:00+00:00"}, "create": [...]}

`create` is optional: the operator's items the run writes, each `{"item": {...}}` with an
optional `"key"`, and on a close an optional `"as": "<field>"`, which puts the created item's
ID into that field of the close (a `stuck` deploy-check's `decision`). A field that is a
list takes each item named for it, in order (an assess close's `items`). The runner creates
them first, in order, then closes or releases. Two more are optional (homelab#4872): `"after"`,
the positions in `create`, from 0, of the earlier entries whose items this one waits on, for
which the runner puts in the IDs; and on a `session` item `"closes_on"`, the fact on GitHub that
shows it is done: `{"type": "pr-ready", "repo": ..., "branch": ...}` or `{"type": "comment-done"}`.

`work` is for a stage whose schema file has one (assess), on a close only: the issue's
`work` item, `{"repo": ..., "files": [...], "evidence": [...]}`. The runner writes it before
anything else (the board's `write_work_item`) and puts its ID into the close's `work`.

`continuation` is for a stage whose schema file has one (assess), on a close only, in place of
`work`: it sends the pull request the run assesses back to work (homelab#3662),
`{"head_sha": ..., "cause": ...}`. The runner writes it with the board's
`write_continuation_item` and puts its ID into the close's `work`.

`timeline` and `folds` are for an `incident` run (INCIDENT_STAGE, homelab#4070): what it found
and did, `[{"kind": "note" | "action" | "severity", "text": ...}]`, at least one, and the keys
of the open pages with the same cause (`alert:<16 hex digits>`). The runner puts them on the
page's item first. Its `work` names the issue it is for, and its close has no field for the ID.

`cause` is an `incident` run's too (homelab#4678): the factory merge its diagnosis blames,
`{"repo": ..., "number": ..., "why": ...}`. The runner pauses the factory for the incident with
it, before it writes the `work` item. It needs a `work` object or the close `handed-off`
(`cause_rules`).

`handoff` is for a `work` run (HANDOFF_STAGES, homelab#3693): its note for the ticket's next
run, Markdown of at most HANDOFF_MAX characters. It never reaches the board: the runner keeps
it with the ticket and puts it in a fresh continuation's kit as `handoff.md`. It rides in
result.json because `factory-run collect` hands back a fixed set of files, and so it gets the
same egress check as the rest of the result.

What a stage may close with, create and release with is the board's (`STAGE_RESULTS`,
`RUN_CREATES`, `RUN_RELEASES` in factory-board's `kinds.py`). The board's Pydantic models
export JSON Schema, and the running board serves it (its dispatcher tool `result_schemas`,
homelab#4166): the runner reads the run's stage's when it builds the kit, puts it there as
`check/result.schema.json` and keeps the same copy in the run's record for its own check
before the submit. Nothing here imports the board or reads it: this file checks a schema it
is handed (`parse_schema`) or reads one file (`load_schema`). JSON Schema carries the shape
only: the models' cross-field rules (a `stuck` close needs
`decision`, a revision is a full SHA, options differ) are checked by the board alone, and a
result it refuses ends the run. Two are checked here too, as their refusals cost runs: a
done-when row of kind `probe` carries its `probe`, whatever the outcome (`done_when_rules`,
#3781), and a work close carries `head_sha` and `more` only when its outcome is `ready`
(`work_close_rules`, #3921).

The file is standard library only and stands alone: the runner copies it into each run's kit
as `kit/check/result_check.py`, and the agent runs

    python3 kit/check/result_check.py kit/check/result.schema.json result.json

before it finishes. It prints `ok`, or one problem a line and exits 1. The runner runs the
same check again before it submits anything: the agent's own check is a help, not a guard.

A deploy check's kit also has `check/release.json` beside the schema, `{"refused": [...]}`:
why the runner refuses this run's release, worked out at the start (runner.py's
`release_refused`, #3657), each line saying what to do instead. The check reports a release
as one problem per line there, and the runner refuses it again from its record. A kit
without the file refuses no release.

A health run's kit has `check/dry-run.json` there, `{"dry_run": true | false}` (factory.toml's
`[health] dry_run`, homelab#4674). In a dry run the close is all a result may hold: an item for
the operator, an issue's `work` item or any other field beside it is refused, whatever the
stage's schema allows, and the runner refuses it again from its record. A kit without the file
is no dry run.
"""

import json
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

# A result file larger than this is refused unread.
MAX_BYTES = 256 * 1024
# The runner's refusals of the run's release, beside the schema file in the kit (#3657).
RELEASE_FILE = "release.json"
# Whether the run is a dry run, beside the schema file in the kit (homelab#4674).
DRY_RUN_FILE = "dry-run.json"
MAX_CREATES = 5
# A placeholder for an ID the runner fills in after the create, so the close can be checked
# before the item exists. It has the shape of the board's ItemRef.
PLACEHOLDER_ID = "00000000"
# The stages whose result may carry a `handoff` note for the ticket's next run (homelab#3693),
# and its length: a few hundred words.
HANDOFF_STAGES = frozenset({"work"})
HANDOFF_MAX = 3000
# In a handoff note a line break and a tab are text, not controls.
_HANDOFF_WHITESPACE = frozenset("\n\t")

# The stage whose result carries a `timeline` and may carry `folds` (homelab#4070); the entries'
# kinds and length and a page's key are the board's (`TimelineKind`, `Prose`, `fold_page`).
INCIDENT_STAGE = "incident"
TIMELINE_KINDS = ("note", "action", "severity")
TIMELINE_MAX = 10
TIMELINE_TEXT_MAX = 500
FOLDS_MAX = 5
PAGE_KEY = re.compile(r"alert:[0-9a-f]{16}")
# What the board's `pause_for_incident` takes (its `Repo`, `Number` and `Prose`): an incident
# run's `cause` (homelab#4678).
CAUSE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["repo", "number", "why"],
    "properties": {
        "repo": {"type": "string", "maxLength": 140, "pattern": r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$"},
        "number": {"type": "integer", "exclusiveMinimum": 0},
        "why": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
# The `closes_on` of a session item (homelab#4872), by its type: the two of the board's facts
# (its `ClosesOn`) that show a session done. Its schema of a result doesn't carry them.
CLOSES_ON = {
    "pr-ready": {
        "type": "object",
        "additionalProperties": False,
        "required": ["type", "repo", "branch"],
        "properties": {
            "type": {"type": "string"},
            "repo": CAUSE["properties"]["repo"],
            "branch": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$"},
        },
    },
    "comment-done": {"type": "object", "additionalProperties": False, "required": ["type"], "properties": {"type": {"type": "string"}}},
}

# The JSON Schema keywords the board's export uses, and the ones that only describe.
_CHECKED = {
    "$ref", "type", "enum", "const", "pattern", "minLength", "maxLength", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "items", "minItems", "maxItems", "properties",
    "required", "additionalProperties", "anyOf", "oneOf", "allOf", "prefixItems",
}
_DESCRIPTIVE = {"title", "description", "default", "examples", "$defs", "discriminator", "format", "$comment"}
# Controls (newline and tab among them), format characters, surrogates, line and paragraph
# separators: the board refuses them in every text field (kinds.py `_one_line`).
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class SchemaError(ValueError):
    """The schema is not a stage's, or uses something this checker does not know: the
    board's models changed in a way this file has to learn."""


def _keywords(schema: Any, where: str) -> None:
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict):
        raise SchemaError(f"{where}: a schema is an object")
    unknown = sorted(set(schema) - _CHECKED - _DESCRIPTIVE)
    if unknown:
        raise SchemaError(f"{where}: keyword(s) this checker does not know: {', '.join(unknown)}")
    for key in ("items", "additionalProperties"):
        if key in schema and not isinstance(schema[key], bool):
            _keywords(schema[key], f"{where}/{key}")
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        for index, sub in enumerate(schema.get(key, ())):
            _keywords(sub, f"{where}/{key}/{index}")
    for name, sub in schema.get("properties", {}).items():
        _keywords(sub, f"{where}/properties/{name}")
    for name, sub in schema.get("$defs", {}).items():
        _keywords(sub, f"{where}/$defs/{name}")


def _type_ok(value: Any, kind: str) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    raise SchemaError(f"unknown type {kind!r}")


def _one_line(value: str) -> str | None:
    for char in value:
        if unicodedata.category(char) in _REFUSED_CATEGORIES:
            return f"control or format character U+{ord(char):04X} is not allowed"
    if value != value.strip():
        return "leading or trailing whitespace is not allowed"
    return None


def validate(value: Any, schema: Any, root: dict[str, Any], where: str = "") -> list[str]:
    """The problems with `value` under `schema`, one a line, each with its path."""
    at = where or "/"
    if schema is True:
        return []
    if schema is False:
        return [f"{at}: not allowed"]
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            raise SchemaError(f"{at}: only local $defs references are known, not {ref}")
        return validate(value, root["$defs"][ref.removeprefix("#/$defs/")], root, where)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            branches = [validate(value, sub, root, where) for sub in schema[key]]
            fits = sum(1 for problems in branches if not problems)
            if fits == 0 or (key == "oneOf" and fits > 1):
                # The closest branch's problems say the most.
                return min(branches, key=len) if fits == 0 else [f"{at}: fits more than one choice"]
    problems: list[str] = []
    for sub in schema.get("allOf", ()):
        problems += validate(value, sub, root, where)
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, kind) for kind in kinds):
            return [f"{at}: must be {' or '.join(kinds)}"]
    if "const" in schema and value != schema["const"]:
        problems.append(f"{at}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{at}: must be one of {', '.join(json.dumps(one) for one in schema['enum'])}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            problems.append(f"{at}: at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            problems.append(f"{at}: at most {schema['maxLength']} characters")
        # JSON Schema's pattern is a search; the board's patterns are anchored.
        if "pattern" in schema and not re.search(schema["pattern"], value):
            problems.append(f"{at}: does not match {schema['pattern']}")
        said = _one_line(value)
        if said:
            problems.append(f"{at}: {said}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{at}: at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{at}: at most {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            problems.append(f"{at}: more than {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            problems.append(f"{at}: less than {schema['exclusiveMaximum']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            problems.append(f"{at}: at least {schema['minItems']} entries")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            problems.append(f"{at}: at most {schema['maxItems']} entries")
        prefix = schema.get("prefixItems", [])
        for index, entry in enumerate(value):
            sub = prefix[index] if index < len(prefix) else schema.get("items", True)
            problems += validate(entry, sub, root, f"{where}/{index}")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                problems.append(f"{where}/{name}: required")
        extra = schema.get("additionalProperties", True)
        for name, entry in value.items():
            if name in properties:
                problems += validate(entry, properties[name], root, f"{where}/{name}")
            elif extra is False:
                problems.append(f"{where}/{name}: unknown field")
            else:
                problems += validate(entry, extra, root, f"{where}/{name}")
    return problems


def parse_schema(data: Any, where: str, stage: str | None = None) -> dict[str, Any]:
    """A stage's schema as the board serves it, checked for keywords this checker does not
    know; with `stage`, also that it is that stage's. `where` names it in the error."""
    if not isinstance(data, dict) or not isinstance(data.get("stage"), str):
        raise SchemaError(f"{where}: not a stage's schema")
    if stage is not None and data["stage"] != stage:
        raise SchemaError(f"{where}: the {data['stage']} stage's schema, not the {stage} stage's")
    if data.get("close") is not None:
        _keywords(data["close"], "close")
    for kind, schema in (data.get("creates") or {}).items():
        _keywords(schema, f"creates/{kind}")
    if data.get("work") is not None:
        _keywords(data["work"], "work")
    if data.get("continuation") is not None:
        _keywords(data["continuation"], "continuation")
    return data


def load_schema(path: Path) -> dict[str, Any]:
    """A stage's schema file (the kit's `check/result.schema.json`), checked as `parse_schema`
    checks the board's answer."""
    return parse_schema(json.loads(path.read_text()), str(path))


def list_fields(schema: dict[str, Any]) -> set[str]:
    """The fields of a stage's close that are lists: `as` adds a created item's ID to one."""
    properties = (schema.get("close") or {}).get("properties") or {}
    return {name for name, field in properties.items() if isinstance(field, dict) and field.get("type") == "array"}


def _aware(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    try:
        return datetime.fromisoformat(text).tzinfo is not None
    except ValueError:
        return False


def done_when_rules(close: Any) -> list[str]:
    """The board's rule on a close's done-when rows that JSON Schema can't carry (#3781): a
    row of kind `probe` has a `probe`, for every outcome, or the runner has nothing to run.
    A row whose probe isn't written has no kind."""
    rows = close.get("done_when") if isinstance(close, dict) else None
    if not isinstance(rows, list):
        return []
    return [
        f"/close/done_when/{index}/probe: a row of kind probe carries its probe"
        for index, row in enumerate(rows)
        if isinstance(row, dict) and row.get("kind") == "probe" and row.get("probe") is None
    ]


# The fields of a work close that the board takes on the outcome `ready` only (#3921).
READY_ONLY = ("head_sha", "more")


def work_close_rules(close: Any) -> list[str]:
    """The board's rule on a work close that JSON Schema can't carry (#3921): `head_sha` and
    `more` are for the outcome `ready` only. A field that is there at all is refused on
    another outcome, null or false too, so the run leaves it out."""
    if not isinstance(close, dict) or close.get("outcome") == "ready":
        return []
    return [f"/close/{name}: for the outcome ready only; leave it out" for name in READY_ONLY if name in close]


def handoff_rules(handoff: Any) -> list[str]:
    """The problems with a `handoff` note (homelab#3693): text of 1 to HANDOFF_MAX characters,
    with line breaks and tabs but no other control or format character."""
    if not isinstance(handoff, str):
        return ["/handoff: must be string"]
    problems = []
    if not handoff.strip():
        problems.append("/handoff: at least 1 character")
    if len(handoff) > HANDOFF_MAX:
        problems.append(f"/handoff: at most {HANDOFF_MAX} characters")
    for char in handoff:
        if char not in _HANDOFF_WHITESPACE and unicodedata.category(char) in _REFUSED_CATEGORIES:
            problems.append(f"/handoff: control or format character U+{ord(char):04X} is not allowed")
            break
    return problems


def timeline_rules(timeline: Any) -> list[str]:
    """The problems with an incident run's `timeline`: 1 to TIMELINE_MAX entries, each a kind
    and one line of text."""
    if not isinstance(timeline, list) or not 1 <= len(timeline) <= TIMELINE_MAX:
        return [f"/timeline: 1 to {TIMELINE_MAX} entries: what this run found and did"]
    entry = {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "text"],
        "properties": {"kind": {"enum": list(TIMELINE_KINDS)}, "text": {"type": "string", "minLength": 1, "maxLength": TIMELINE_TEXT_MAX}},
    }
    return validate(timeline, {"items": entry}, entry, "/timeline")


def fold_rules(folds: Any) -> list[str]:
    """The problems with an incident run's `folds`: at most FOLDS_MAX pages' keys, each once."""
    if not isinstance(folds, list) or len(folds) > FOLDS_MAX:
        return [f"/folds: at most {FOLDS_MAX} pages' keys"]
    problems = [
        f"/folds/{index}: a page's key, alert:<16 hex digits>"
        for index, key in enumerate(folds) if not isinstance(key, str) or not PAGE_KEY.fullmatch(key)
    ]
    if not problems and len(set(folds)) != len(folds):
        problems.append("/folds: each page once")
    return problems


def cause_rules(data: dict[str, Any]) -> list[str]:
    """The problems with an incident run's `cause` (homelab#4678): its shape, and a result that
    would pause the factory with nothing to end the pause. Under an incident's pause only the
    work the incident wrote goes on, so a cause comes with a `work` object, or with the close
    `handed-off`, on which the board tells the operator why the pause stands."""
    problems = validate(data["cause"], CAUSE, CAUSE, "/cause")
    close = data.get("close")
    handed_off = isinstance(close, dict) and close.get("outcome") == "handed-off"
    if not isinstance(data.get("work"), dict) and not handed_off:
        problems.append("/cause: only with a `work` object or the close handed-off: it pauses all work but this page's own")
    return problems


def after_rules(after: Any, index: int, at: str) -> list[str]:
    """The problems with what a created item waits on: earlier entries of `create`, each once."""
    if not isinstance(after, list) or not after:
        return [f"{at}/after: a list of positions in `create`, from 0; leave it out when the item waits on none"]
    if any(type(n) is not int or not 0 <= n < index for n in after) or len(set(after)) != len(after):
        return [f"{at}/after: positions of entries before this one in `create`, from 0, each once"]
    return []


def closes_on_rules(closes_on: Any, item: Any, at: str) -> list[str]:
    """The problems with the fact that closes a created item."""
    if not isinstance(item, dict) or item.get("kind") != "session":
        return [f"{at}/closes_on: on a session item only"]
    shape = CLOSES_ON.get(str(closes_on.get("type"))) if isinstance(closes_on, dict) else None
    if shape is None:
        return [f"{at}/closes_on: an object whose type is one of {', '.join(CLOSES_ON)}"]
    problems = validate(closes_on, shape, shape, f"{at}/closes_on")
    if closes_on["type"] == "comment-done" and item.get("ticket") is None:
        problems.append(f"{at}/closes_on: comment-done needs the item's ticket: the comment goes there")
    return problems


def check(data: Any, schema: dict[str, Any]) -> list[str]:
    """The problems with a result file's content under a stage's schema file: empty when
    the runner may submit it."""
    stage = schema["stage"]
    if not isinstance(data, dict):
        return ["/: the result is an object"]
    known = {"close", "release", "create", "work", "continuation"} | ({"handoff"} if stage in HANDOFF_STAGES else set())
    if stage == INCIDENT_STAGE:
        known |= {"timeline", "folds", "cause"}
    problems = [f"/{name}: unknown field" for name in sorted(set(data) - known)]
    if "handoff" in data and stage in HANDOFF_STAGES:
        problems += handoff_rules(data["handoff"])
    if stage == INCIDENT_STAGE:
        problems += timeline_rules(data.get("timeline"))
        problems += fold_rules(data.get("folds", []))
        if "cause" in data:
            problems += cause_rules(data)
    if ("close" in data) == ("release" in data):
        return [*problems, "/: one of close or release, not both and not neither"]
    creates = data.get("create", [])
    # What the runner fills in the close: a field's one ID, or a list field's IDs.
    filled: dict[str, Any] = {}
    lists = list_fields(schema)
    if "work" in data and "continuation" in data:
        problems.append("/: one of work or continuation: the first is an issue's, the other a pull request's")
    for name in ("work", "continuation"):
        if name not in data:
            continue
        if schema.get(name) is None:
            problems.append(f"/{name}: a {stage} run writes no {'work item' if name == 'work' else 'continuation of a pull request'}")
        elif "close" not in data:
            problems.append(f"/{name}: only a close names a work item")
        else:
            problems += validate(data[name], schema[name], schema[name], f"/{name}")
            if "work" in ((schema.get("close") or {}).get("properties") or {}):
                filled["work"] = PLACEHOLDER_ID
    if not isinstance(creates, list):
        problems.append("/create: must be array")
        creates = []
    if len(creates) > MAX_CREATES:
        problems.append(f"/create: at most {MAX_CREATES} items")
    allowed = schema.get("creates") or {}
    for index, entry in enumerate(creates):
        at = f"/create/{index}"
        if not isinstance(entry, dict):
            problems.append(f"{at}: must be object")
            continue
        problems += [f"{at}/{name}: unknown field" for name in sorted(set(entry) - {"item", "key", "as", "after", "closes_on"})]
        item = entry.get("item")
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind not in allowed:
            names = ", ".join(sorted(allowed)) or "none"
            problems.append(f"{at}/item/kind: a {stage} run creates {names}, not {kind!r}")
        else:
            problems += validate(item, allowed[kind], allowed[kind], f"{at}/item")
        if "key" in entry:
            key = entry["key"]
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", key):
                problems.append(f"{at}/key: an identifier, e.g. finding:widget-press-hot")
        if "after" in entry:
            problems += after_rules(entry["after"], index, at)
        if "closes_on" in entry:
            problems += closes_on_rules(entry["closes_on"], item, at)
        if "as" in entry:
            name = entry["as"]
            if "close" not in data:
                problems.append(f"{at}/as: only a close takes a created item's ID")
            elif isinstance(name, str) and name in lists:
                filled.setdefault(name, []).append(PLACEHOLDER_ID)
            elif not isinstance(name, str) or name in filled:
                problems.append(f"{at}/as: a field of the close, named once")
            else:
                filled[name] = PLACEHOLDER_ID
    if "close" in data:
        if schema.get("close") is None:
            return [*problems, f"/close: the board has no result fields for a {stage} run yet"]
        close = data["close"]
        if isinstance(close, dict):
            clash = sorted(set(filled) & set(close))
            problems += [f"/close/{name}: filled from `work`, `continuation` or create's `as`; leave it out" for name in clash]
            close = {**close, **filled}
        problems += validate(close, schema["close"], schema["close"], "/close")
        problems += done_when_rules(close)
        if stage == "work":
            problems += work_close_rules(close)
    else:
        release = data["release"]
        releases = schema.get("releases") or {}
        if not isinstance(release, dict):
            return [*problems, "/release: must be object"]
        problems += [f"/release/{name}: unknown field" for name in sorted(set(release) - {"reason", "not_before"})]
        reason = release.get("reason")
        if reason not in releases:
            names = ", ".join(sorted(releases))
            problems.append(f"/release/reason: a {stage} run releases with {names or 'nothing: it closes'}, not {reason!r}")
        elif releases[reason].get("not_before") and "not_before" not in release:
            problems.append(f"/release/not_before: {reason} needs it: when to look again")
        if "not_before" in release and not _aware(release["not_before"]):
            problems.append("/release/not_before: an ISO time with its UTC offset, e.g. 2026-01-31T08:00:00+00:00")
    return problems


def refused_release(data: Any, refused: list[str]) -> list[str]:
    """The problems of a release the runner refuses (#3657): one for each of `refused`, the
    runner's reasons, when the result is a release; none for a close."""
    if not isinstance(data, dict) or "release" not in data:
        return []
    return [f"/release: refused: {why}" for why in refused]


def load_refused(path: Path) -> list[str]:
    """The refusals in a kit's `release.json`; none when there is no such file."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    refused = data.get("refused") if isinstance(data, dict) else None
    if not isinstance(refused, list) or not all(isinstance(why, str) for why in refused):
        raise SchemaError(f"{path}: not the runner's release refusals")
    return refused


def refused_in_dry_run(data: Any, dry_run: bool) -> list[str]:
    """The problems of a dry run's result that would write anything (homelab#4674): one for
    each field beside its close. None when the run is no dry run. A release is not this
    rule's: it writes nothing."""
    if not dry_run or not isinstance(data, dict):
        return []
    return [
        f"/{name}: refused: a dry run files no issue and writes no item; say it as a finding"
        for name in sorted(set(data) - {"close", "release"})
    ]


def load_dry_run(path: Path) -> bool:
    """Whether a kit's `dry-run.json` says it is a dry run; False when there is no such file."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    dry_run = data.get("dry_run") if isinstance(data, dict) else None
    if not isinstance(dry_run, bool):
        raise SchemaError(f"{path}: does not say whether this is a dry run")
    return dry_run


def read(path: Path) -> tuple[Any, list[str]]:
    """A result file's content, or the problem that keeps it from being read."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None, [f"{path.name}: missing"]
    if size > MAX_BYTES:
        return None, [f"{path.name}: larger than {MAX_BYTES} bytes"]
    try:
        return json.loads(path.read_bytes()), []
    except (OSError, ValueError) as exc:
        return None, [f"{path.name}: not JSON ({type(exc).__name__})"]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: result_check.py <schema file> <result file>", file=sys.stderr)
        return 2
    schema = load_schema(Path(argv[0]))
    refused = load_refused(Path(argv[0]).parent / RELEASE_FILE)
    dry_run = load_dry_run(Path(argv[0]).parent / DRY_RUN_FILE)
    data, problems = read(Path(argv[1]))
    if not problems:
        problems = check(data, schema) + refused_release(data, refused) + refused_in_dry_run(data, dry_run)
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
