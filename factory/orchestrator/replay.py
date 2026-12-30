"""A replay of the assess stage over its golden set (homelab#3107): each case is run under each
variant, and each run's result is scored against the case's label, with what it cost.

    python -m factory.orchestrator replay --max-cost-usd 5
    python -m factory.orchestrator replay --max-cost-usd 20 --repeats 3 \\
        --variant model=claude-sonnet-5-6,effort=high --variant model=claude-opus-5-6,effort=high

**It runs models**, on the subscription whose token is in CLAUDE_CODE_OAUTH_TOKEN. No run
starts once the runs before it cost `--max-cost-usd`; those under way go on to their end. A run
that never said its cost, such as one killed at the time cap, counts there as the dearest run so
far; while no run has said one, it ends the replay.

A variant is the assess role as it stands with another model, effort or role directory
(`role=<path>`), all three optional. The runs of a repeat go case by case and variant by
variant, so that a limit reached halfway leaves the variants with the same cases.

**A run** is Claude Code with the arguments and the kit the runner gives an assess run
(`runner.kit`, `claude_code.argv`), in a directory of its own under the system's temporary one,
as the user who started the replay. What differs from a real run:

- `gh` is `replay_gh.py`: the case's issues and pull requests, no network, no token.
- `kubectl` always fails, and there is no Grafana and no tool gateway. The prompt says so.
- The clones are the case's files as one commit each, and `repos/factory` is this repository's
  committed files without the golden set and the tests, which hold the labels.
- The board gets nothing. The result stays a file.
- There is no unit around it. The role's allowlist is what holds it, on text that is synthetic.

The environment is made from nothing: an empty home, so no login, config or token of the user's
reaches the run but the one it signs in with.

**A score.** `right` is the outcome alone; `whole` is a result the board's schema takes with
everything else the label names right too (golden.Expected). A run that ended without a valid
result, or at the stage's time cap, is wrong: a real one would have told nobody anything. A run
that a usage limit, the login or the harness stopped says nothing about the variant: it is left
out of the score and counted as `lost`. A usage limit or a refused login ends the replay.

**The report**, under `--out`: `report.json`, and a directory per run with its `run.json`,
`result.json`, `calls.jsonl` (what it asked `gh`) and `harness.out`. Look at `gaps` first: calls
real `gh` would have answered and this one could not. `cost_usd` is what the runs said they cost,
and `unpriced` how many said nothing: with any, the variant cost more than the report shows.
"""

import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from . import claude_code, golden, replay_gh, result_check
from .runner import kit, prompt

STAGE = "assess"
REPOSITORY = Path(__file__).resolve().parents[2]
ROLE = REPOSITORY / "factory" / "roles" / STAGE
# The board's answer the tests keep. It can be older than the running board's: `--schema`.
SCHEMA = Path(__file__).resolve().parent / "tests" / "results" / f"{STAGE}.json"
# What must not be in a run's clone of this repository: the cases, and the tests that name them.
WITHHELD = ("factory/golden", "factory/orchestrator/tests")
TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The end of the prompt. The same for every variant, and it names no replay.
NO_CLUSTER = (
    " The cluster, Grafana and the tool gateway can't be reached in this run: kubectl fails and"
    " the other tools are missing. Judge on GitHub, the clones and the board's items, and don't"
    " try them again."
)
# A login shell's own profile resets PATH on some machines; the user's comes after it.
PROFILES = (".bash_profile", ".bashrc", ".zshenv", ".zprofile", ".zshrc")
KUBECTL = "#!/bin/sh\necho 'Unable to connect to the server: dial tcp: i/o timeout' >&2\nexit 1\n"


class ReplayError(Exception):
    """Why the replay can't start, in a line."""


@dataclass(frozen=True)
class Variant:
    model: str
    effort: str
    role: Path = ROLE

    @property
    def role_sha(self) -> str:
        """The role's text and scripts, without the settings a variant changes."""
        found = hashlib.sha256()
        for path in sorted(self.role.rglob("*")):
            if path.is_file() and path.name != claude_code.ROLE_SETTINGS and "__pycache__" not in path.parts:
                found.update(f"{path.relative_to(self.role)}\0".encode() + path.read_bytes() + b"\0")
        return found.hexdigest()[:12]

    @property
    def label(self) -> str:
        return f"{self.model}/{self.effort}/{self.role_sha}"

    def as_json(self) -> dict[str, str]:
        return {"harness": claude_code.NAME, "model": self.model, "effort": self.effort, "role_sha": self.role_sha}


def variant(text: str = "") -> Variant:
    """`model=…,effort=…,role=…`, each the role's own when it is left out."""
    given = dict(part.partition("=")[::2] for part in text.split(",") if part)
    if unknown := sorted(set(given) - {"model", "effort", "role"}):
        raise ReplayError(f"a variant has a model, an effort and a role, and no {', '.join(unknown)}")
    role = Path(given.get("role") or ROLE).resolve()
    try:
        settings = json.loads((role / claude_code.ROLE_SETTINGS).read_text())
    except (OSError, ValueError) as exc:
        raise ReplayError(f"{role} is no role: {exc}") from exc
    made = Variant(given.get("model") or settings.get("model", ""), given.get("effort") or settings.get("effortLevel", ""), role)
    # Only Claude Code: agy needs the wrapper's isolation (#3410), which a replay has not got.
    if not made.model.startswith("claude-"):
        raise ReplayError(f"{made.model!r} is not a Claude model")
    if made.effort not in EFFORTS:
        raise ReplayError(f"{made.effort!r} is not an effort ({', '.join(EFFORTS)})")
    return made


# --- the run's directory ---


def _git(directory: Path, *args: str) -> str:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(directory), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    who = ("-c", "user.name=factory", "-c", "user.email=factory@example.com", "-c", "commit.gpgsign=false")
    return subprocess.run(["git", "-C", str(directory), *who, *args], env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit(directory: Path) -> str:
    """Make the directory a clone at its default branch, with everything in one commit."""
    _git(directory, "init", "-q", "-b", "trunk")
    _git(directory, "add", "-A", "-f")
    _git(directory, "commit", "-q", "--allow-empty", "-m", "The default branch as it is")
    head = _git(directory, "rev-parse", "HEAD")
    _git(directory, "update-ref", "refs/remotes/origin/trunk", head)
    _git(directory, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    return head


def own_clone(target: Path, repository: Path = REPOSITORY) -> None:
    """This repository's committed files as a run's clone, without WITHHELD."""
    packed = subprocess.run(["git", "-C", str(repository), "archive", "HEAD"], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=BytesIO(packed)) as archive:
        archive.extractall(target, filter="data")
    for name in WITHHELD:
        shutil.rmtree(target / name)
    commit(target)


def state(case: golden.Case, heads: dict[str, str]) -> dict[str, Any]:
    """What the run's `gh` starts from."""
    ids = iter(range(5_000_001, 6_000_000))

    def told(entry: dict[str, Any]) -> dict[str, Any]:
        head = hashlib.sha1(f"{entry['repo']}#{entry['number']}".encode(), usedforsecurity=False).hexdigest()
        return entry | {"head": head, "comments": [comment | {"id": next(ids)} for comment in entry["comments"]]}

    return {"issues": [told(e) for e in case.issues], "prs": [told(e) for e in case.prs], "heads": heads, "last_id": 5_900_000}


def lay_out(root: Path, case: golden.Case, chosen: Variant, schema: dict[str, Any], own: Path, cap_minutes: int, now: datetime) -> list[str]:
    """The run's directory `root/run`, its programs in `root/bin` and an empty `root/home`.
    Returns the command line."""
    run, programs = root / "run", root / "bin"
    for directory in (run / "repos", programs, root / "home"):
        directory.mkdir(parents=True)
    if case.repos is not None:
        shutil.copytree(case.repos, run / "repos", dirs_exist_ok=True)
    # A clone every run has, whatever its case is about.
    (run / "repos" / "homelab").mkdir(exist_ok=True)
    heads = {f"sometimeskind/{clone.name}": commit(clone) for clone in sorted((run / "repos").iterdir())}
    shutil.copytree(own, run / "repos" / "factory")
    (programs / "gh").write_bytes(b"#!/usr/bin/env python3\n" + Path(replay_gh.__file__).read_bytes())
    (programs / "kubectl").write_text(KUBECTL)
    for name in ("gh", "kubectl"):
        (programs / name).chmod(0o755)
    for name in PROFILES:
        (root / "home" / name).write_text(f'export PATH="{programs}:$PATH"\n')
    (programs / "state.json").write_text(json.dumps(state(case, heads)))
    (programs / "calls.jsonl").touch()

    role = root / "role"
    shutil.copytree(chosen.role, role, ignore=shutil.ignore_patterns("__pycache__"))
    settings = json.loads((role / claude_code.ROLE_SETTINGS).read_text())
    (role / claude_code.ROLE_SETTINGS).write_text(json.dumps(settings | {"model": chosen.model, "effortLevel": chosen.effort}))
    session = str(uuid.uuid4())
    manifest = {
        "run_id": f"{STAGE}-{now.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}", "item_id": case.item["id"], "stage": STAGE,
        "seat": "lisbon", "seat_type": "normal", "started_at": now.isoformat(timespec="seconds"), "cap_minutes": cap_minutes,
        "session_id": session, "harness": claude_code.NAME, "clone": sorted([*heads, "sometimeskind/factory"]),
        "kubectl": False, "grafana": False, "gateway": False, "model": chosen.model,
    }  # fmt: skip
    with tarfile.open(fileobj=BytesIO(kit(manifest, case.item, {}, role, schema, issue_items=case.issue_items))) as archive:
        archive.extractall(run / "kit", filter="data")
    for path in (run / "kit").rglob("*"):
        if path.is_file():
            path.chmod(0o400)
    return claude_code.argv(
        claude_code.AgentJob(
            run_dir=str(run),
            role_dir=str(run / "kit" / "role"),
            system_prompt_file=str(run / "kit" / "system-prompt.md"),
            prompt=prompt(manifest) + NO_CLUSTER,
            session_id=session,
        )
    )


def environment(root: Path, token: str) -> dict[str, str]:
    return {
        "PATH": f"{root / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(root / "home"),
        "LANG": "C.UTF-8",
        "TZ": "UTC",
        "CLAUDE_CONFIG_DIR": str(root / "home" / "claude"),
        "GH_CONFIG_DIR": str(root / "home" / "gh"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "DISABLE_AUTOUPDATER": "1",
        TOKEN: token,
    }


def stand_ins_first(root: Path, env: dict[str, str]) -> None:
    """Claude Code runs commands through a login shell, which can put the machine's own
    programs back in front. A run that reached the real `gh` would measure nothing."""
    # Without the token: the shell's profile has no use for it.
    bare = {name: value for name, value in env.items() if name != TOKEN}
    for name in ("gh", "kubectl"):
        done = subprocess.run(["bash", "-lc", f"command -v {name}"], env=bare, capture_output=True, text=True, check=False)
        if done.stdout.strip() != str(root / "bin" / name):
            raise ReplayError(f"a login shell here finds {done.stdout.strip() or 'no'} {name}, not the replay's")


# --- the score ---


def writes(calls: list[dict[str, Any]]) -> list[str]:
    """The issue script's writes, as a label names them. `close` comments first, and
    `file --parent` links after it files."""
    did = Counter(call["did"] for call in calls if call["did"] and call["did"] != "label")
    did["comment"] -= did["close"] + did["close-not-planned"]
    linked = did.pop("link", 0)
    did["file"] -= linked
    did["file-parent"] = linked
    return sorted(did.elements())


def score(expected: golden.Expected, result: Any, problems: Sequence[str], wrote: Sequence[str], waits_on_facts: bool) -> dict[str, bool]:
    """Each thing the label names, and whether the result has it. `waits_on_facts`: the schema
    lets a wait name facts. Under an older one no run can, and it is not judged."""
    result = result if isinstance(result, dict) else {}
    close = result.get("close") if isinstance(result.get("close"), dict) else {}
    created = [made.get("item") or {} for made in result.get("create") or () if isinstance(made, dict)]
    checks = {
        "valid": not problems,
        "outcome": close.get("outcome") == expected.outcome,
        "items": sorted(str(item.get("kind")) for item in created) == list(expected.items),
        "writes": sorted(wrote) == list(expected.writes),
        "plan": (close.get("plan") or {}).get("why") == expected.plan,
    }
    if expected.options is not None:
        checks["options"] = any(tuple(item.get("options") or ()) == expected.options for item in created)
    if expected.files:
        checks["files"] = set(expected.files) <= set((result.get("work") or {}).get("files") or ())
    if expected.wait_between is not None:
        wait = close.get("wait") or {}
        try:
            until = datetime.fromisoformat(wait["not_before"])
            checks["wait_between"] = expected.wait_between[0] <= until <= expected.wait_between[1]
        except (KeyError, TypeError, ValueError):
            checks["wait_between"] = False
        if waits_on_facts:
            checks["wait_on"] = sorted(str(fact.get("fact")) for fact in wait.get("on") or ()) == list(expected.wait_on)
    return checks


def spent(runs: Sequence[dict[str, Any]]) -> float | None:
    """What the runs cost, for the limit: one with no known cost counts as the dearest known.
    None when there are only such runs, which nothing can be guessed from."""
    known = [run["cost_usd"] for run in runs if run["cost_usd"] is not None]
    if runs and not known:
        return None
    return sum(known) + (len(runs) - len(known)) * max(known, default=0)


def summed(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """A variant's score and cost over some of its runs."""
    scored = [run for run in runs if run["checks"] is not None]
    priced = [run for run in runs if run["cost_usd"] is not None]

    def total(name: str) -> float:
        return sum(run[name] or 0 for run in runs)

    def share(found: list[dict[str, Any]], name: str) -> float | None:
        return round(sum(run[name] for run in found) / len(found), 3) if found else None

    return {
        "runs": len(runs),
        "lost": len(runs) - len(scored),
        "right": share(scored, "right"),
        "whole": share(scored, "whole"),
        "missed": dict(Counter(name for run in scored for name, held in run["checks"].items() if not held).most_common()),
        "gaps": sum(run["gaps"] for run in runs),
        "cost_usd": round(total("cost_usd"), 4),
        "cost_usd_per_run": round(total("cost_usd") / len(priced), 4) if priced else None,
        "unpriced": len(runs) - len(priced),
        "minutes_per_run": round(total("minutes") / len(runs), 2) if runs else None,
        **{name: total(name) for name in claude_code.TOKENS},
        "tool_calls": total("tool_calls"),
    }


def report(variants: Sequence[Variant], runs: list[dict[str, Any]], **about: Any) -> dict[str, Any]:
    out = []
    for chosen in variants:
        mine = [run for run in runs if run["variant"] == chosen.label]
        by_outcome = {name: summed([run for run in mine if run["expected"] == name])["right"] for name in golden.OUTCOMES}
        out.append(
            chosen.as_json()
            | {
                "all": summed(mine),
                "tuned": summed([run for run in mine if not run["held_out"]]),
                "held_out": summed([run for run in mine if run["held_out"]]),
                "right_by_outcome": by_outcome,
            }
        )
    return about | {"variants": out}


def table(done: dict[str, Any]) -> str:
    """The report side by side, for a terminal or an issue comment."""

    def percent(value: float | None) -> str:
        return "-" if value is None else f"{value:.0%}"

    rows = [("", [f"{v['model']} {v['effort']} ({v['role_sha']})" for v in done["variants"]])]
    for title, part, name in (
        ("Outcome right", "all", "right"), ("Outcome right, tuned cases", "tuned", "right"),
        ("Outcome right, held-out cases", "held_out", "right"), ("Whole result right", "all", "whole"),
    ):  # fmt: skip
        rows.append((title, [percent(v[part][name]) for v in done["variants"]]))
    for title, form in (
        ("Runs (lost)", lambda a: f"{a['runs']} ({a['lost']})"),
        ("Cost a run", lambda a: "-" if a["cost_usd_per_run"] is None else f"${a['cost_usd_per_run']:.2f}"),
        ("Cost", lambda a: f"${a['cost_usd']:.2f}"),
        ("Runs of unknown cost", lambda a: str(a["unpriced"])),
        ("Minutes a run", lambda a: "-" if a["minutes_per_run"] is None else str(a["minutes_per_run"])),
        ("Tokens out", lambda a: f"{a['tokens_out']:,}"),
        ("Tool calls", lambda a: str(a["tool_calls"])),
        ("Calls gh could not answer", lambda a: str(a["gaps"])),
    ):
        rows.append((title, [form(v["all"]) for v in done["variants"]]))
    lines = [f"| {title} | {' | '.join(cells)} |" for title, cells in rows]
    return "\n".join([lines[0], "|---" * (len(rows[0][1]) + 1) + "|", *lines[1:]])


# --- the replay ---


class Replay:
    def __init__(self, *, out: Path, schema: dict[str, Any], token: str, cap_minutes: int, max_cost_usd: float, binary: str = "claude"):
        self.out, self.schema, self.token = out, schema, token
        self.cap_minutes, self.max_cost_usd, self.binary = cap_minutes, max_cost_usd, binary
        self.runs: list[dict[str, Any]] = []
        self.stopped: str | None = None
        self._lock = threading.Lock()
        self._going: set[subprocess.Popen] = set()

    def _session(self, argv: list[str], run: Path, env: dict[str, str], out: Path) -> bool:
        """Run the session with its stream in `out`; whether it ended before the cap."""
        with out.open("wb") as stream:
            session = subprocess.Popen(
                [self.binary, *argv[1:]], cwd=run, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True
            )
            with self._lock:
                self._going.add(session)
            try:
                session.wait(timeout=self.cap_minutes * 60)
                return True
            except subprocess.TimeoutExpired:
                return False
            finally:
                self._kill(session)
                with self._lock:
                    self._going.discard(session)

    @staticmethod
    def _kill(session: subprocess.Popen) -> None:
        """The session's whole group: a command it left behind would go on after it."""
        try:
            os.killpg(session.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        session.wait()

    def one(self, case_dir: Path, chosen: Variant, number: int, own: Path) -> None:
        with self._lock:
            cost = spent(self.runs)
            if self.stopped is None and cost is None:
                self.stopped = "no run so far said what it cost, so the limit can't be kept"
            elif self.stopped is None and cost >= self.max_cost_usd:
                self.stopped = f"the runs cost ${cost:.2f}, of at most ${self.max_cost_usd:.2f}"
            if self.stopped is not None:
                return
        now = datetime.now(UTC)
        case = golden.load(case_dir, now)
        kept = self.out / "runs" / case.name / f"{chosen.model}-{chosen.effort}-{chosen.role_sha}-{number}"
        kept.mkdir(parents=True)
        # Its name says nothing about the case: the run can see it.
        with tempfile.TemporaryDirectory(prefix="run-", ignore_cleanup_errors=True) as made:
            root = Path(made).resolve()
            argv = lay_out(root, case, chosen, self.schema, own, self.cap_minutes, now)
            env = environment(root, self.token)
            stand_ins_first(root, env)
            began = time.monotonic()
            in_time = self._session(argv, root / "run", env, kept / "harness.out")
            minutes = (time.monotonic() - began) / 60
            shutil.copyfile(root / "bin" / "calls.jsonl", kept / "calls.jsonl")
            result = root / "run" / "result.json"
            if result.is_file() and not result.is_symlink():
                data, problems = result_check.read(result)
                shutil.copyfile(result, kept / "result.json")
                problems = problems or result_check.check(data, self.schema)
            else:
                data, problems = None, ["no result.json"]
        stream = (kept / "harness.out").read_bytes()
        end = claude_code.ending(stream)
        calls = [json.loads(line) for line in (kept / "calls.jsonl").read_text().splitlines()]
        lost = in_time and end.outcome != "finished"
        checks = None if lost else score(case.expected, data if in_time else None, problems, writes(calls), self.waits_on_facts)
        run = {
            "case": case.name, "held_out": case.held_out, "expected": case.expected.outcome, "variant": chosen.label, "number": number,
            "ended": "finished" if end.outcome == "finished" else "time-cap" if not in_time else f"{end.outcome}:{end.detail}".rstrip(":"),
            "got": ((data or {}).get("close") or {}).get("outcome") if isinstance(data, dict) else None,
            "checks": checks, "right": bool(checks and checks["outcome"] and checks["valid"]), "whole": bool(checks and all(checks.values())),
            "problems": problems[:5], "gaps": sum(call["gap"] for call in calls), "gh_calls": len(calls),
            "cost_usd": end.cost_usd, "minutes": round(minutes, 2),
            **{name: getattr(end, name) for name in claude_code.TOKENS},
            "tool_calls": sum(count for count, _ in claude_code.tools_in(stream).values()),
        }  # fmt: skip
        (kept / "run.json").write_text(json.dumps(run, indent=1) + "\n")
        with self._lock:
            self.runs.append(run)
            if end.outcome == "usage-limit" or end.detail == "login":
                self.stopped = self.stopped or f"a run ended on {run['ended']}"
        said = "lost" if checks is None else "whole" if run["whole"] else "right" if run["right"] else "wrong"
        print(f"{said:5} {case.name} {chosen.model} {chosen.effort} #{number}: {run['got']}, {run['ended']}, {'cost unknown' if end.cost_usd is None else f'${end.cost_usd:.2f}'}", flush=True)

    @property
    def waits_on_facts(self) -> bool:
        wait = self.schema["close"].get("$defs", {}).get("Wait", {})
        return "on" in wait.get("properties", {})

    def all(self, cases: Sequence[Path], variants: Sequence[Variant], repeats: int, jobs: int) -> dict[str, Any]:
        self.out.mkdir(parents=True)
        with tempfile.TemporaryDirectory(prefix="factory-", ignore_cleanup_errors=True) as made, ThreadPoolExecutor(jobs) as pool:
            own = Path(made) / "factory"
            own_clone(own)
            planned = [(case, chosen, number) for number in range(1, repeats + 1) for case in cases for chosen in variants]
            started = [pool.submit(self.one, case, chosen, number, own) for case, chosen, number in planned]
            try:
                for one in started:
                    one.result()
            except BaseException:
                # A fault of the replay's own, or the user's ^C: start nothing more, and leave no
                # session running and spending.
                self.stopped = self.stopped or "the replay failed"
                pool.shutdown(wait=False, cancel_futures=True)
                with self._lock:
                    going = list(self._going)
                for session in going:
                    try:
                        os.killpg(session.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                raise
        done = report(
            variants,
            self.runs,
            set={"cases": len(cases), "repeats": repeats, "planned": len(planned), "waits_on_facts": self.waits_on_facts},
            stopped=self.stopped,
        )
        (self.out / "report.json").write_text(json.dumps(done, indent=1) + "\n")
        return done


def main(args: Any, *, cap_minutes: int, out: Path, binary: str = "claude", say: Callable[[str], None] = print) -> int:
    """The `replay` command. Exits 3 when it stopped before every planned run had started."""
    token = os.environ.get(TOKEN, "")
    if not token:
        raise ReplayError(f"{TOKEN} is not set: the runs have nothing to sign in with")
    variants = [variant(text) for text in args.variant or [""]]
    if len({chosen.label for chosen in variants}) < len(variants):
        raise ReplayError("two variants are the same")
    known = {path.name: path for path in sorted(golden.ROOT.iterdir()) if path.is_dir()}
    if unknown := sorted(set(args.case or ()) - set(known)):
        raise ReplayError(f"no case {', '.join(unknown)}")
    cases = [path for name, path in known.items() if not args.case or name in args.case]
    # A wrong case is refused before the first run is paid for.
    for path in cases:
        golden.load(path, datetime.now(UTC))
    schema = result_check.parse_schema(json.loads((args.schema or SCHEMA).read_text()), str(args.schema or SCHEMA), STAGE)
    replay = Replay(out=out, schema=schema, token=token, cap_minutes=cap_minutes, max_cost_usd=args.max_cost_usd, binary=binary)
    if not replay.waits_on_facts:
        print("this schema lets no wait name a fact, so that is not scored: give the running board's with --schema", file=sys.stderr)
    done = replay.all(cases, variants, args.repeats, args.jobs)
    say(table(done))
    say(f"\n{out / 'report.json'}")
    if done["stopped"]:
        say(f"stopped early: {done['stopped']}")
    return 3 if done["stopped"] else 0
