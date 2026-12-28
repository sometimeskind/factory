"""A run on silhouette as `runner.py` takes a run (homelab#4677): the calls of `pod_runner.py`, with
a pod's state said in the words of a unit's (`UnitState`), so that one `finish` reads both.

| The pod's run | As a unit |
|---|---|
| Waits for its kit, sets up, runs | Busy |
| Ended | Exited, or failed with the harness's status: collected either way |
| Ended, or is lost, after the dispatcher stopped it at its cap | `timeout`, as `RuntimeMaxSec` says it |
| Its setup failed, or the tick that started it was killed before the pod had its kit | `start-failed` |
| The container ended with nothing to collect | `pod-failed` |
| There is no such pod | Gone |

Two keys of the run's record are this module's: `starting`, from before the pod is made until the run
is known to have its kit, and `stopped`, once its cap was reached. `look` changes them in the record
it is given, and its caller keeps the record, also when `look` raised.

It is no part of `runner.py` because `pod_runner.py` takes its limits and errors from there."""

import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .pod_runner import (
    ENDED,
    GOING,
    GONE,
    RUNNING,
    SETUP,
    SETUP_FAILED,
    PodRun,
    PodRunner,
    RunState,
    pod_name,
)
from .runner import (
    POD_FAILED,
    START_FAILED,
    START_TIMEOUT_SECONDS,
    TIMEOUT,
    NotRemoved,
    RunnerError,
    UnitState,
)
from .secret import Secret

# How often a start asks whether the setup is over.
SETUP_POLL_SECONDS = 5.0


def _failed(result: str, state: RunState) -> UnitState:
    status = "" if state.exit_status is None else str(state.exit_status)
    return UnitState("loaded", "failed", "failed", result, status, state.detail)


def as_unit(state: RunState, *, stopped: bool) -> UnitState:
    """A run's state as a unit's. `stopped`: the dispatcher stopped it at its cap."""
    if state.name == RUNNING:
        return UnitState("loaded", "active", "running")
    if state.name in GOING:
        return UnitState("loaded", "activating", "start-pre")
    # A run that ended by itself just before the stop is no capped run: it has its result.
    if state.stopped or (stopped and state.name != ENDED):
        return _failed(TIMEOUT, state)
    if state.name == ENDED:
        return UnitState("loaded", "active", "exited", "success", "0") if state.exit_status == 0 else _failed("exit-code", state)
    if state.name == GONE:
        return UnitState("not-found", "inactive", "dead")
    return _failed(START_FAILED if state.name == SETUP_FAILED else POD_FAILED, state)


class SilhouettePods:
    """Every call blocks, as `PodRunner`'s do. Making one reads nothing: a tick with no run on
    silhouette and none to start there makes no call."""

    def __init__(
        self,
        pods: PodRunner | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._pods = pods or PodRunner()
        self._clock = clock
        self._sleep = sleep

    def start(self, run_id: str, cap_minutes: int, image: str, kit: bytes, credentials: Mapping[str, Secret]) -> bool:
        """Start the run and wait for its setup, as a unit's start does: a setup that fails fails the
        start, so the dispatcher's start back-off counts it. One that is not over after
        START_TIMEOUT_SECONDS, or can't be read, is left for `look`. Whether the run is known to be
        past its setup. When this raises, nothing of the run is left, unless it raises NotRemoved."""
        deadline = self._clock() + START_TIMEOUT_SECONDS
        self._pods.start(PodRun(run_id, cap_minutes, image, kit, credentials))
        while True:
            try:
                state = self._pods.read(run_id)
            except Exception:  # noqa: BLE001 - it has its kit: to raise here would lose a run that goes on
                return False
            if state.name != SETUP or self._clock() >= deadline:
                break
            self._sleep(SETUP_POLL_SECONDS)
        if state.name != SETUP_FAILED:
            return state.name in (RUNNING, ENDED)
        said = f"{pod_name(run_id)}: its setup failed: {state.detail or 'no reason given'}"
        try:
            self._pods.remove(run_id)
        except NotRemoved as left:
            raise NotRemoved(f"{said}; {left}") from left
        raise RunnerError(said)

    def look(self, record: dict[str, Any], now: datetime) -> UnitState:
        """Where the record's run is, once its cap is kept: a run at its cap is stopped, and is
        collected in a later tick."""
        run_id = record["run_id"]
        state = self._pods.read(run_id, stopped=record.get("stopped") is True)
        if record.get("starting"):
            if state.name not in (SETUP, RUNNING, ENDED):
                # Its tick was killed in the start, and no other tick hands over the kit.
                return _failed(START_FAILED, state)
            del record["starting"]
        try:
            if self._pods.keep_cap(run_id, state, record["cap_minutes"], now):
                record["stopped"] = True
        except Exception:
            # The stop may have reached the run: how it ends is still the cap's doing.
            record["stopped"] = True
            raise
        return as_unit(state, stopped=record.get("stopped") is True)

    def renew(self, run_id: str, token: Secret) -> None:
        self._pods.renew(run_id, token)

    def collect(self, run_id: str) -> dict[str, bytes]:
        return self._pods.collect(run_id)

    def out(self, run_id: str, name: str) -> bytes:
        return self._pods.out(run_id, name)

    def remove(self, run_id: str) -> None:
        self._pods.remove(run_id)
