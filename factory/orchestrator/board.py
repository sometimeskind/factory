"""The board as the orchestrator uses it: the reconciler's tools of factory-board#11 and #13,
the dispatcher's of #12 and #16 (and `result_schemas`, #68), and nothing else.

`McpBoard` is the reconciler's (an MCP client over the private route, with the static
process:reconciler token) and `McpDispatcherBoard` the dispatcher's, with its own token: the
board tells the two apart by token and refuses each the other's tools. `McpRunBoard` is a
run's (factory-board#17), with the token its claim answered, which the runner holds for an
agent that never sees the board. `NoBoard` stands in
for the reconciler's in github-only mode. The tests use fakes with the same methods.
"""

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Self

from .secret import Secret

OP_TOKEN_FILE = Path.home() / ".config/op/service-account-token"
# A cached token younger than this is kept when the board refuses a connection, so an outage
# costs one 1Password read an hour, not one a tick.
TOKEN_RETRY_SECONDS = 3600


class Board(Protocol):
    async def list_pipeline_items(self, closed_since: str | None = None) -> list[dict[str, Any]]: ...
    async def list_assessments(self, repo: str) -> list[dict[str, Any]]: ...
    async def list_operator_items(self) -> list[dict[str, Any]]: ...
    async def get_item(self, item_id: str) -> dict[str, Any]: ...
    async def write_stage_item(
        self,
        item: dict[str, Any],
        not_before: str | None,
        reasons: list[str],
        *,
        closed_as: str | None = None,
        after: list[str] | None = None,
        urgent: bool = False,
        carried_by: str | None = None,
        key: str | None = None,
    ) -> dict[str, Any]: ...
    async def write_operator_item(
        self, item: dict[str, Any], *, key: str | None = None, urgent: bool = False, holds: bool = True
    ) -> dict[str, Any]: ...
    async def close_for_fact(
        self, item_id: str, cause: str, *, superseded: bool = True, comment: str | None = None
    ) -> dict[str, Any]: ...
    async def heartbeat(self) -> dict[str, Any]: ...
    async def pause(self, reason: str) -> dict[str, Any]: ...
    async def lift_incident_pause(self) -> dict[str, Any]: ...
    async def record_lead(self, item_id: str, lead: dict[str, Any]) -> dict[str, Any]: ...
    async def report_issues(self, repos: list[str], issues: list[dict[str, Any]]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Claimed:
    """The board's yes: the run holds the item as run:<run_id>, and `token` is the run's
    token, which the board answers once and keeps only the hash of. `gateway_token` is the
    run's token for the tool gateway (homelab#3991), minted with it and good there only;
    None from a board that mints none."""

    run_id: str
    token: Secret
    gateway_token: Secret | None = None


@dataclass(frozen=True)
class NotClaimed:
    """The board's no, as one of the refusals a dispatcher meets in its ordinary course:
    `stale` (a work item assessed under another hash: the board closed it as superseded),
    `seat-taken`, `paused`, `not-claimable` (held, deferred, waiting, gone) or `closed`.
    Nothing was claimed. Any other refusal is an error and is raised."""

    why: str
    # The board's message, cut short. It names the item, the seat or the run; no item text.
    message: str = ""


# The board's messages for the refusals above (migrations/0011_seats_and_pause.sql,
# claim_item). The tool's error carries the message only, not the SQLSTATE, so the message
# is what tells them apart: BRD03 is both "seat taken" and "not claimable".
REFUSALS = (
    (re.compile(r"seat \S+ is taken by run \S+"), "seat-taken"),  # BRD03
    (re.compile(r"the factory is paused"), "paused"),  # BRD05
    (re.compile(r"item \S+ is not claimable"), "not-claimable"),  # BRD03
    (re.compile(r"no item \S+ to claim"), "not-claimable"),  # BRD03
    (re.compile(r"item \S+ is closed and cannot be changed"), "closed"),  # BRD01
)


def refusal(message: str) -> str | None:
    """Which ordinary refusal a claim's error is, or None for any other error."""
    return next((why for pattern, why in REFUSALS if pattern.search(message)), None)


class DispatcherBoard(Protocol):
    async def __aenter__(self) -> Self: ...
    async def __aexit__(self, *exc: object) -> None: ...
    async def list_claimable(self) -> dict[str, Any]: ...
    async def claim(
        self, item_id: str, run_id: str, cap_minutes: int, seat: str, seat_type: str, input_hash: str | None
    ) -> Claimed | NotClaimed: ...
    async def release(self, item_id: str, reason: str) -> dict[str, Any]: ...
    async def report_run(self, record: dict[str, Any]) -> dict[str, Any]: ...
    async def report_status(self, status: dict[str, Any]) -> dict[str, Any]: ...
    async def result_schemas(self, stage: str) -> dict[str, Any]: ...


class NoBoard:
    """github-only mode: an empty board that can't be written to."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def list_pipeline_items(self, closed_since: str | None = None) -> list[dict[str, Any]]:
        return []

    async def list_assessments(self, repo: str) -> list[dict[str, Any]]:
        return []

    async def list_operator_items(self) -> list[dict[str, Any]]:
        return []

    async def get_item(self, item_id: str) -> dict[str, Any]:
        raise RuntimeError(f"github-only mode has no board to read item {item_id} from")

    async def write_stage_item(self, item, not_before, reasons, *, closed_as=None, after=None, urgent=False, carried_by=None, key=None):
        raise RuntimeError("github-only mode has no board to write to")

    async def write_operator_item(self, item, *, key=None, urgent=False, holds=True):
        raise RuntimeError("github-only mode has no board to write to")

    async def close_for_fact(self, item_id, cause, *, superseded=True, comment=None):
        raise RuntimeError("github-only mode has no board to write to")

    async def heartbeat(self):
        raise RuntimeError("github-only mode has no board to write to")

    async def pause(self, reason):
        raise RuntimeError("github-only mode has no board to write to")

    async def lift_incident_pause(self):
        raise RuntimeError("github-only mode has no board to write to")

    async def record_lead(self, item_id, lead):
        raise RuntimeError("github-only mode has no board to write to")

    async def report_issues(self, repos, issues):
        raise RuntimeError("github-only mode has no board to write to")


def _op_read(ref: str) -> str:
    env = dict(os.environ)
    if "OP_SERVICE_ACCOUNT_TOKEN" not in env and OP_TOKEN_FILE.is_file():
        env["OP_SERVICE_ACCOUNT_TOKEN"] = OP_TOKEN_FILE.read_text().strip()
    done = subprocess.run(["op", "read", ref], capture_output=True, text=True, timeout=30, env=env, check=False)
    if done.returncode != 0 or not done.stdout.strip():
        raise RuntimeError(f"cannot read {ref} from 1Password")
    return done.stdout.strip()


class TokenCache:
    """The token on tmpfs, read from 1Password only when the file is missing.

    A read per tick would be 1,440 a day against the service account's rate limit; this is
    one per boot. The file is as readable as the 1Password token beside it: both are `core`'s.
    """

    def __init__(self, ref: str, path: Path, read=_op_read) -> None:
        self._ref = ref
        self._path = path
        self._read = read

    def get(self) -> str:
        try:
            token = self._path.read_text().strip()
        except OSError:
            token = ""
        if token:
            return token
        token = self._read(self._ref)
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(token)
        return token

    def refused(self, now: float | None = None) -> None:
        """The board refused the connection: drop the file if it is old, since the token may
        have been rotated. A young file stays, so an outage doesn't mean a read every tick."""
        try:
            age = (time.time() if now is None else now) - self._path.stat().st_mtime
        except OSError:
            return
        if age >= TOKEN_RETRY_SECONDS:
            self._path.unlink(missing_ok=True)


class _McpClient:
    def __init__(self, url: str, tokens: TokenCache) -> None:
        self._url = url
        self._tokens = tokens
        self._client: Any = None

    async def __aenter__(self) -> Self:
        # Imported here: CI runs the tests without the package, against a fake board.
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport

        transport = StreamableHttpTransport(self._url, auth=self._tokens.get())
        self._client = Client(transport)
        try:
            await self._client.__aenter__()
        except Exception:
            self._tokens.refused()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.__aexit__(*exc)

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return (await self._client.call_tool(tool, arguments, timeout=20)).data

    async def list_pipeline_items(self, closed_since: str | None = None) -> list[dict[str, Any]]:
        """Every repo's, in one call: the open ones, and those closed from `closed_since` on."""
        return (await self._call("list_pipeline_items", {"closed_since": closed_since}))["items"]


class McpDispatcherBoard(_McpClient):
    async def list_claimable(self) -> dict[str, Any]:
        """The queue in the order to take it (`items`, each with its `rank`), the two claims
        made last (`last_claims`), the claims that have not ended with their seats
        (`running`), the pause (`paused`) and, under an incident's pause only, what it lets
        through (`let_through`, `dispatcher.let_through`). The board first counts the claims
        that ran out."""
        return await self._call("list_claimable", {})

    async def claim(
        self, item_id: str, run_id: str, cap_minutes: int, seat: str, seat_type: str, input_hash: str | None
    ) -> Claimed | NotClaimed:
        """Claim the item for the run `run_id`, from `seat`. `input_hash` is the issue's
        current hash, for an assess or a plan item on an issue and a work item that carries
        one; for a plan or a work item it may be the one from before an assess run's own
        revision (`dispatcher._claimable`)."""
        arguments: dict[str, Any] = {
            "item_id": item_id,
            "run_id": run_id,
            "cap_minutes": cap_minutes,
            "seat": seat,
            "seat_type": seat_type,
        }
        if input_hash is not None:
            arguments["input_hash"] = input_hash
        try:
            answer = await self._call("claim", arguments)
        except Exception as exc:
            why = refusal(str(exc))
            if why is None:
                raise
            return NotClaimed(why, str(exc)[:200])
        if answer.get("status") == "stale":
            return NotClaimed("stale")
        if answer.get("status") != "claimed" or not answer.get("token"):
            raise RuntimeError(f"claim answered {answer.get('status')!r} with no token")
        # The answer's tokens go into Secrets and nowhere else: the answer is not kept.
        gateway = answer.get("gateway_token")
        return Claimed(run_id, Secret(answer["token"]), Secret(gateway) if isinstance(gateway, str) and gateway else None)

    async def release(self, item_id: str, reason: str) -> dict[str, Any]:
        """Give the claim on `item_id` back: the item returns to the queue at once, and the
        release does not count as an expiry. `reason` is one of the board's: the
        dispatcher's is `start-failed`."""
        return await self._call("release", {"item_id": item_id, "reason": reason})

    async def report_run(self, record: dict[str, Any]) -> dict[str, Any]:
        """Write a collected run's record onto its claim (factory-board's `report_run`,
        homelab#3979): `runner.run_record` builds it. The board answers `recorded`, or
        `already-recorded` for the same record sent again; a different record, or a run never
        claimed, is refused and raises."""
        return await self._call("report_run", {"record": record})

    async def report_status(self, status: dict[str, Any]) -> dict[str, Any]:
        """Send the tick's status on this pass (factory-board's `report_status`, its
        `TickStatus`, homelab#4121): `__main__.tick_status` builds it. The board keeps the
        latest only and answers `stored`; a status outside its model is refused and raises."""
        return await self._call("report_status", {"status": status})

    async def result_schemas(self, stage: str) -> dict[str, Any]:
        """What a `stage` run's result may hold, as JSON Schema built from the running board's
        models (factory-board's `result_schemas`, homelab#4117): `stage`, `close`, `creates`,
        `work`, `releases`, `format` and `board`. The runner reads it when it builds a run's
        kit (homelab#4166). A stage the board has no result for is refused and raises."""
        return await self._call("result_schemas", {"stage": stage})


class _RunToken:
    """A run's board token as `_McpClient` takes a token: never cached here (the runner keeps
    it in its run's file), and a refusal drops nothing."""

    def __init__(self, token: Secret) -> None:
        self._token = token

    def get(self) -> str:
        return self._token.reveal()

    def refused(self, now: float | None = None) -> None:
        return None


class RunBoard(Protocol):
    async def __aenter__(self) -> Self: ...
    async def __aexit__(self, *exc: object) -> None: ...
    async def my_item(self) -> dict[str, Any]: ...
    async def get_item(self, item_id: str) -> dict[str, Any]: ...
    async def create_item(
        self, item: dict[str, Any], key: str | None, after: list[str] | None = None, closes_on: dict[str, Any] | None = None
    ) -> dict[str, Any]: ...
    async def my_issue_items(self) -> dict[str, Any]: ...
    async def write_work_item(self, work: dict[str, Any]) -> dict[str, Any]: ...
    async def write_continuation_item(self, continuation: dict[str, Any]) -> dict[str, Any]: ...
    async def add_timeline_entry(self, text: str, kind: str) -> dict[str, Any]: ...
    async def fold_page(self, key: str) -> dict[str, Any]: ...
    async def pause_for_incident(self, repo: str, number: int, reason: str) -> dict[str, Any]: ...
    async def close_my_item(self, result: dict[str, Any]) -> dict[str, Any]: ...
    async def release_my_item(self, reason: str, not_before: str | None) -> dict[str, Any]: ...


class McpRunBoard(_McpClient):
    """A run's own row of tools (factory-board#17), called by the runner with the run's token
    for an agent that never sees the board. None but `get_item` takes an item ID: the token names
    the item. A close or a release kills the token."""

    def __init__(self, url: str, token: Secret) -> None:
        super().__init__(url, _RunToken(token))  # type: ignore[arg-type]

    async def my_item(self) -> dict[str, Any]:
        return await self._call("my_item", {})

    async def get_item(self, item_id: str) -> dict[str, Any]:
        """For a postmortem run: the incident item its own item names (factory-board#115), with
        its timeline, its result and its `claims`, each with the run's `grants` and `wanted`.
        The board refuses any other item, and any other stage's run. The answer is taken as
        `McpBoard.get_item` takes it."""
        answer = await self._call("get_item", {"item_id": item_id})
        found = answer.get("item")
        return found if isinstance(found, dict) else answer

    async def create_item(
        self, item: dict[str, Any], key: str | None, after: list[str] | None = None, closes_on: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """An item for the operator, of a kind the run's stage may write. An item already open
        under the same key comes back in place of a new one. `after` has the IDs of the items it
        waits on, `closes_on` the fact that closes it."""
        arguments: dict[str, Any] = {"item": item}
        if key is not None:
            arguments["key"] = key
        if after:
            arguments["after"] = after
        if closes_on is not None:
            arguments["closes_on"] = closes_on
        return await self._call("create_item", arguments)

    async def my_issue_items(self) -> dict[str, Any]:
        """For an assess run: every item about its issue, open and closed, with the replies."""
        return await self._call("my_issue_items", {})

    async def write_work_item(self, work: dict[str, Any]) -> dict[str, Any]:
        """For an assess run: the `work` item for its issue (`repo`, `files`, `evidence`); an
        incident run names the issue too (`issue`). An open one comes back in its place, with
        a `note`."""
        return await self._call("write_work_item", work)

    async def write_continuation_item(self, continuation: dict[str, Any]) -> dict[str, Any]:
        """For an assess run on a pull request (factory-board#116): the `work` item that sends
        it back to work (`head_sha`, `cause`). An open one comes back in its place, with a
        `note`."""
        return await self._call("write_continuation_item", continuation)

    async def add_timeline_entry(self, text: str, kind: str) -> dict[str, Any]:
        """For an incident run: a `note`, an `action` or a `severity` on its page's timeline."""
        return await self._call("add_timeline_entry", {"text": text, "kind": kind})

    async def fold_page(self, key: str) -> dict[str, Any]:
        """For an incident run: fold the page under `key` (`alert:<ref>`) into its own. The
        board refuses a page whose item is closed or is not an incident's."""
        return await self._call("fold_page", {"group_key_ref": key})

    async def pause_for_incident(self, repo: str, number: int, reason: str) -> dict[str, Any]:
        """For an incident run: pause the factory for its page, naming the factory merge it
        blames (factory-board#106, homelab#4678). It answers `paused`, `added` (to another
        incident's pause), `repeat` (this incident is in it already) or `already-paused` (the
        operator's or the reconciler's stands, and stays as it is)."""
        return await self._call("pause_for_incident", {"repo": repo, "number": number, "reason": reason})

    async def _last_call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """A call that kills the run's token. The MCP client checks a tool's answer against
        the tool's output schema, and when it has not listed the tools in this session yet
        it lists them after the call: with a dead token that request gets 401, and the call
        raises although the board did what was asked (the first live runs, 2026-11-27: every
        close that worked was logged as refused). So the tools are listed first, while the
        token lives, and the call that returns is final."""
        await self._client.list_tools()
        return await self._call(tool, arguments)

    async def close_my_item(self, result: dict[str, Any]) -> dict[str, Any]:
        return await self._last_call("close_my_item", {"result": result})

    async def release_my_item(self, reason: str, not_before: str | None) -> dict[str, Any]:
        arguments: dict[str, Any] = {"reason": reason}
        if not_before is not None:
            arguments["not_before"] = not_before
        return await self._last_call("release_my_item", arguments)


class McpBoard(_McpClient):
    async def list_assessments(self, repo: str) -> list[dict[str, Any]]:
        return (await self._call("list_assessments", {"repo": repo}))["items"]

    async def list_operator_items(self) -> list[dict[str, Any]]:
        """The operator's open items, deferred ones included, read every pass: for the PR
        side's urgency (#3460) and the orphaned sweep. The board lets the reconciler call
        `list_items` since factory-board#14."""
        return (await self._call("list_items", {"include_deferred": True}))["items"]

    async def get_item(self, item_id: str) -> dict[str, Any]:
        """One item by its ID, open or closed, with its `resolution` and `result` (#3746): the
        decision a review's `escalate` block wrote. `list_pipeline_items` lists only the
        reconciler's own operator items, and `list_items` only open ones, so nothing else
        shows how a run's decision closed. The board's answer is the item, or the item under
        `item` as `create_item` answers: both are taken."""
        answer = await self._call("get_item", {"item_id": item_id})
        found = answer.get("item")
        return found if isinstance(found, dict) else answer

    async def write_stage_item(self, item, not_before, reasons, *, closed_as=None, after=None, urgent=False, carried_by=None, key=None):
        """`after` (factory-board#32) is sent only when set: a hand-applied change's check.
        `urgent` (the tool's since factory-board#11) only when true: a PR's item for an urgent
        fix (#3460). An item that is already open keeps its own urgency. `carried_by`
        (factory-board#55) only when set: a chained merge's deploy-check closed with the
        outcome of the digest PR's check it names (#3978). `key` (factory-board#85) only when
        set: the board needs it for a `health` or a `digest` item (`<kind>:<YYYY-MM-DD>`,
        homelab#3975) and refuses it for every other kind."""
        arguments = {"item": item, "not_before": not_before, "reasons": reasons}
        if closed_as is not None:
            arguments["closed_as"] = closed_as
        if carried_by is not None:
            arguments["carried_by"] = carried_by
        if after:
            arguments["after"] = after
        if urgent:
            arguments["urgent"] = True
        if key is not None:
            arguments["key"] = key
        return await self._call("write_stage_item", arguments)

    async def write_operator_item(self, item, *, key=None, urgent=False, holds=True):
        """`key` and `urgent` (factory-board#22) are sent only when set: the tripwire's item.
        `holds` only when false: an item that does not keep its issue with the operator."""
        arguments = {"item": item}
        if key is not None:
            arguments["key"] = key
        if urgent:
            arguments["urgent"] = True
        if not holds:
            arguments["holds"] = False
        return await self._call("write_operator_item", arguments)

    async def close_for_fact(self, item_id, cause, *, superseded=True, comment=None):
        """`comment`, the link of an issue comment, is sent only when set: the board needs it
        for the cause `commented` and refuses it for every other (homelab#4506)."""
        arguments = {"item_id": item_id, "cause": cause, "superseded": superseded}
        if comment is not None:
            arguments["comment"] = comment
        return await self._call("close_for_fact", arguments)

    async def heartbeat(self):
        return await self._call("heartbeat", {})

    async def pause(self, reason):
        """Pause the factory. A pause of the operator's or the reconciler's that already stands
        is kept, with its own reason; an incident's becomes the reconciler's. Only the operator
        lifts one set here."""
        return await self._call("pause", {"reason": reason})

    async def lift_incident_pause(self):
        """Ask the board to lift an incident's pause (factory-board#110, homelab#4673). The board
        judges the checks and lifts no other pause. It answers `lifted` (the pause that stood as
        `was`, with its `incidents`), `waiting` (`incidents`: each `incident` with its `failing`
        checks), `not-an-incidents` or `not-paused`."""
        return await self._call("lift_incident_pause", {})

    async def record_lead(self, item_id, lead):
        """Record a factory merge on an open page's assess item as a lead (#3697): once per
        PR; a closed item is left as it is."""
        return await self._call("record_lead", {"item_id": item_id, "lead": lead})

    async def report_issues(self, repos, issues):
        """Replace the board's snapshot of `repos` with `issues`, every open issue there with
        its state (factory-board's `report_issues`, homelab#4122): `issue_state.report` builds
        them. The board keeps the latest only and answers `stored`; one entry outside its
        `ReportedIssue` has the whole report refused, which raises."""
        return await self._call("report_issues", {"repos": repos, "issues": issues})
