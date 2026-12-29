"""The metrics the monitor serves."""

from prometheus_client import Gauge

PROBE_OK = Gauge("bridge_probe_ok", "1 when the probe's last run passed", ["probe"])


def record(probe: str, ok: bool) -> None:
    PROBE_OK.labels(probe=probe).set(1 if ok else 0)
