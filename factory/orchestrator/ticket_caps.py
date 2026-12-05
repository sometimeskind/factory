"""The cap on a `work` ticket (#3001): the points of the 5-hour usage window its runs used.

The operator, 2026-11-29: the cap is in usage, not dollars. A ticket's runs add their points
up (`tickets.py`, `w5_end - w5_start` per run); once they reach `ticket_points` since the
operator last let it go on, the reconciler writes one `decision` item for the operator on
the ticket's issue and supersedes the ticket's open `work` items nobody holds, and the
runner refuses to start one (`runner.py`). The item holds the issue, so it waits on the
operator. When it is closed, whatever the answer, the ticket may use another
`ticket_points` and the board wakes the issue's assess, which reads the answer and writes
the next `work` item or does not.

`decide` is pure: the tickets, the board's pipeline items (with the open items the
reconciler wrote) and the cap in, steps out. `apply` writes them and keeps the tickets.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import tickets


@dataclass(frozen=True)
class Step:
    # "ask": write the decision item; "hold": supersede a work item of a capped ticket;
    # "allow": the decision was closed, so the ticket may go on.
    does: str
    issue: dict[str, Any]
    item_id: str | None = None
    item: dict[str, Any] | None = field(default=None, compare=False)
    key: str | None = None


def used(ticket: dict[str, Any]) -> int:
    """The points since the operator last let the ticket go on."""
    return int(ticket.get("points", 0)) - int(ticket.get("allowed_from", 0))


def capped(ticket: dict[str, Any], cap: int) -> bool:
    """The ticket may start no run: it reached its cap, or its decision is waiting."""
    return bool(ticket.get("cap_item")) or used(ticket) >= cap


def _key(issue: dict[str, Any], rounds: int) -> str:
    # The board's spelling of a key: no `/` or `#`.
    return f"ticket-cap:{issue['repo'].split('/')[-1]}:{issue['number']}:{rounds}"


def _is_ticket_s(item: dict[str, Any], ticket: dict[str, Any]) -> bool:
    fields = item.get("fields") or {}
    if fields.get("issue") == ticket["issue"]:
        return True
    return {"repo": fields.get("repo"), "number": fields.get("number")} in ticket.get("pull_requests", [])


def _question(ticket: dict[str, Any], cap: int) -> dict[str, Any]:
    issue = ticket["issue"]
    return {
        "kind": "decision",
        "ticket": issue,
        "summary": (
            f"The work ticket on {issue['repo']}#{issue['number']} has used {used(ticket)} points of the 5-hour "
            f"window in {ticket.get('runs', 0)} runs (${float(ticket.get('cost_usd', 0.0)):.2f} in all), past its cap "
            f"of {cap}. Its work items are held until this is answered; assess reads the answer."
        ),
        "options": [
            f"Go on: the ticket may use another {cap} points, and assess writes its next work item",
            "Stop: no more work runs on this issue; its pull requests and the issue are left to me",
        ],
    }


def decide(all_tickets: list[dict[str, Any]], items: list[dict[str, Any]], cap: int) -> list[Step]:
    open_ids = {item["id"] for item in items if item.get("open")}
    steps = []
    for ticket in all_tickets:
        issue = ticket["issue"]
        waiting = ticket.get("cap_item")
        if waiting and waiting not in open_ids:
            steps.append(Step("allow", issue, item_id=waiting))
            continue
        if not capped(ticket, cap):
            continue
        if not waiting:
            steps.append(Step("ask", issue, item=_question(ticket, cap), key=_key(issue, int(ticket.get("cap_rounds", 0)))))
        for item in items:
            if item.get("kind") == "work" and item.get("open") and item.get("held_by") is None and _is_ticket_s(item, ticket):
                steps.append(Step("hold", issue, item_id=item["id"]))
    return steps


async def apply(steps: list[Step], board: Any, directory: Path, line: Any, *, write: bool) -> tuple[int, list[str]]:
    """Carry the steps out, keeping each ticket as its step leaves it. One failed step does
    not stop the rest; the next tick decides again."""
    written, errors = 0, []
    for step in steps:
        where = f"{step.issue['repo']}#{step.issue['number']}"
        if not write:
            line(event="ticket", ticket=where, does=f"would-{step.does}", **({"item": step.item_id} if step.item_id else {}))
            continue
        try:
            ticket = tickets.of(directory, {"kind": "work", "fields": {"issue": step.issue}})
            assert ticket is not None
            if step.does == "ask":
                answer = await board.write_operator_item(step.item, key=step.key)
                item_id = (answer.get("item") or {}).get("id")
                if not item_id:
                    raise RuntimeError(f"write_operator_item named no item: {str(answer)[:120]}")
                tickets.keep(directory, ticket | {"cap_item": item_id})
                line(event="ticket", ticket=where, does="capped", cap_by="points", points=used(ticket), item=item_id)
            elif step.does == "hold":
                await board.close_for_fact(step.item_id, "ticket-cap")
                line(event="ticket", ticket=where, does="held", item=step.item_id)
            else:
                after = {key: value for key, value in ticket.items() if key != "cap_item"}
                after |= {"allowed_from": int(ticket.get("points", 0)), "cap_rounds": int(ticket.get("cap_rounds", 0)) + 1}
                tickets.keep(directory, after)
                line(event="ticket", ticket=where, does="allowed", item=step.item_id)
            written += 1
        except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
            errors.append(f"ticket {where} {step.does}: {str(exc)[:200]}")
    return written, errors
