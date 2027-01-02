#!/usr/bin/python3 -I
"""The factory's egress proxy (#4167, #4348, of #4160): the way out to the network for a stage's runs.

    factory-egress-proxy --allowlist <stage file> --listen <host:port> --stats <file>

An HTTP proxy that does one thing: CONNECT, to a destination on the stage's allowlist
(ucore/factory/allowlists/<stage>.txt). Everything else is refused and counted:

- a CONNECT to a destination the list does not name: 403;
- any other method (a plain GET through the proxy, an absolute URI): 405;
- a request it can't read (no CONNECT target, a bad port, a name that is not a host name): 400.

A destination is matched as the client gave it, and the proxy resolves the name itself, so a
listed host can't be reached by its address: `CONNECT 140.82.112.3:443` is refused while
`github.com:443` is listed. An IP literal passes only when the list names that address
(the cluster's API endpoint is one, talos/cluster.tf). The list holds `host:port` lines; a
leading `*.` label is the only wildcard, and it matches one or more labels in front of the
rest, never the rest alone.

A name's IPv4 addresses are tried before its IPv6 ones, each for at most CONNECT_TIMEOUT: a host
with no way out over IPv6 (silhouette, #4838) would otherwise wait that long first.

One process serves every run of its stage. A run names itself by the username of the proxy
credentials (`Proxy-Authorization: Basic`, from a proxy URL `http://<run ID>:<placeholder>@...`);
the password is ignored. A request without a run ID there is decided by the same allowlist and
counted under no run, never answered 407. The name is not authentication: a run can give
another's ID. The counts are a signal, the allowlist is the control.

The counts are kept in the --stats file, rewritten after every request, for each run
(`runs`, by run ID) and once more for the requests of no run (`no_run`): allowed and refused
counts, connections the proxy allowed but could not open, and the refused `host:port` set, at
most REFUSED_KEPT of them (requests for further ones are counted in
`refused_destinations_dropped`). At most RUNS_KEPT runs are held: a new one drops the run whose
last request is the oldest, counted in `runs_dropped`. So the file stays under STATS_MAX_BYTES.
The same JSON is printed on stdout when the proxy exits (SIGTERM or SIGINT). Each decision is a
line on stderr that names the run, or `run=none`.

Nothing starts it yet: a later chunk of #4160 puts the runs behind it. Standard library only:
it runs under /usr/bin/python3 -I.
"""

import argparse
import base64
import ipaddress
import json
import re
import select
import signal
import socket
import socketserver
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# The run IDs the dispatcher makes (factory-run.sh's RUN_ID_RE).
RUN_ID_RE = re.compile(r"^(assess|incident|plan|work|review|deploy-check|retro|health|digest|approver|postmortem)-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")
LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$")
HEAD_MAX = 8192
HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
# A tunnel with no byte either way for this long is closed.
IDLE_TIMEOUT = 3600.0
# The refused destinations kept for each run, and the runs kept. A destination is at most 259
# characters (a 253-character name and its port), so a run takes at most about 13.5 kB of the
# stats file, and RUNS_KEPT runs with the requests of no run about 445 kB.
REFUSED_KEPT = 50
RUNS_KEPT = 32
STATS_MAX_BYTES = 512 * 1024


class ListError(ValueError):
    pass


@dataclass(frozen=True)
class Allowlist:
    exact: frozenset[str]
    # (suffix, port) of each `*.suffix:port` line.
    wildcards: frozenset[tuple[str, int]]

    def allows(self, host: str, port: int) -> bool:
        if destination(host, port) in self.exact:
            return True
        if is_ip(host):
            return False
        return any(port == p and host.endswith("." + suffix) for suffix, p in self.wildcards)


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _hostname(text: str) -> str | None:
    """The name, lowercased, when it is a DNS host name: labels of letters, digits and
    hyphens, at most 253 characters, and a last label that is not all digits (that would be
    an address written short, `127.1`)."""
    name = text.lower()
    if not name or len(name) > 253:
        return None
    labels = name.split(".")
    # fullmatch: `$` alone lets a label end in a newline, which would break the log line.
    if not all(LABEL_RE.fullmatch(label) for label in labels) or labels[-1].isdigit():
        return None
    return name


def split_host_port(text: str) -> tuple[str, int] | None:
    """`host:port` or `[v6]:port`, the host as the destination key holds it (a name
    lowercased, an address in its canonical form); None when it is neither."""
    if text.startswith("["):
        close = text.find("]")
        if close < 0 or text[close + 1 : close + 2] != ":":
            return None
        host_text, port_text = text[1:close], text[close + 2 :]
        try:
            address = ipaddress.ip_address(host_text)
        except ValueError:
            return None
        # A scope (`fe80::1%eth0`) is free text of any length: it would end up in the log line
        # and the stats file, and no destination needs one.
        if address.version != 6 or address.scope_id is not None:
            return None
        host = str(address)
    else:
        host_text, sep, port_text = text.rpartition(":")
        if not sep:
            return None
        try:
            address = ipaddress.ip_address(host_text)
        except ValueError:
            name = _hostname(host_text)
            if name is None:
                return None
            host = name
        else:
            if address.version != 4:
                return None  # a v6 address is written in brackets
            host = str(address)
    if not PORT_RE.match(port_text) or not 1 <= int(port_text) <= 65535:
        return None
    return host, int(port_text)


def destination(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def parse_allowlist(text: str) -> Allowlist:
    """One `host:port` a line; `#` starts a comment. No scheme, no path, no user, and no
    wildcard but a leading `*.` label before at least two labels."""
    exact: set[str] = set()
    wildcards: set[tuple[str, int]] = set()
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if any(c.isspace() for c in line):
            raise ListError(f"line {number}: one host:port a line")
        if "://" in line or "/" in line or "@" in line or "?" in line:
            raise ListError(f"line {number}: a host and a port only, no scheme, path or user")
        wildcard = line.startswith("*.")
        body = line[2:] if wildcard else line
        if "*" in body:
            raise ListError(f"line {number}: the only wildcard is a leading `*.` label")
        parsed = split_host_port(body)
        if parsed is None:
            raise ListError(f"line {number}: not a host:port")
        host, port = parsed
        if wildcard:
            if is_ip(host) or host.count(".") < 1:
                raise ListError(f"line {number}: `*.` stands before a name of two labels or more")
            if (host, port) in wildcards:
                raise ListError(f"line {number}: listed twice")
            wildcards.add((host, port))
        else:
            name = destination(host, port)
            if name in exact:
                raise ListError(f"line {number}: listed twice")
            exact.add(name)
    if not exact and not wildcards:
        raise ListError("the list names no destination")
    return Allowlist(frozenset(exact), frozenset(wildcards))


def load_allowlist(path: Path) -> Allowlist:
    return parse_allowlist(path.read_text())


class Counts:
    """What one run asked for, or every request of no run together."""

    def __init__(self) -> None:
        self.allowed = 0
        self.refused = 0
        self.failed = 0
        self.refused_destinations: set[str] = set()
        self.dropped = 0

    def add(self, outcome: str, dest: str | None) -> None:
        if outcome == "allowed":
            self.allowed += 1
        elif outcome == "failed":
            self.failed += 1
        else:
            self.refused += 1
            if dest is not None and dest not in self.refused_destinations:
                if len(self.refused_destinations) < REFUSED_KEPT:
                    self.refused_destinations.add(dest)
                else:
                    self.dropped += 1

    def snapshot(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "refused": self.refused,
            "failed": self.failed,
            "refused_destinations": sorted(self.refused_destinations),
            "refused_destinations_dropped": self.dropped,
        }


class Stats:
    """The counts of each run and of no run, written to the stats file after every request."""

    def __init__(self, path: Path):
        self.path = path
        # By run ID, the run whose last request is the oldest first.
        self.runs: dict[str, Counts] = {}
        self.runs_dropped = 0
        self.no_run = Counts()
        self._lock = threading.Lock()

    def record(self, run: str | None, outcome: str, dest: str | None = None) -> None:
        with self._lock:
            self._counts(run).add(outcome, dest)
            self._write()

    def _counts(self, run: str | None) -> Counts:
        if run is None:
            return self.no_run
        counts = self.runs.pop(run, None)
        if counts is None:
            counts = Counts()
            if len(self.runs) >= RUNS_KEPT:
                del self.runs[next(iter(self.runs))]
                self.runs_dropped += 1
        self.runs[run] = counts
        return counts

    def snapshot(self) -> dict[str, object]:
        return {
            "runs": {run: counts.snapshot() for run, counts in self.runs.items()},
            "runs_dropped": self.runs_dropped,
            "no_run": self.no_run.snapshot(),
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def write(self) -> str:
        """Write the file, and return the text it now holds."""
        with self._lock:
            return self._write()

    def _write(self) -> str:
        text = json.dumps(self.snapshot()) + "\n"
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(text)
        tmp.chmod(0o644)
        tmp.replace(self.path)
        return text


def run_of(head: bytes) -> str | None:
    """The run a request names: the username of its Basic proxy credentials, when that is a run
    ID. None for no credentials, two of them, unreadable ones or any other username. Not
    authentication: nothing checks that the run is the one it says."""
    given = []
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.lower() == b"proxy-authorization":
            given.append(value.strip())
    if len(given) != 1:
        return None
    scheme, _, credentials = given[0].partition(b" ")
    if scheme.lower() != b"basic":
        return None
    try:
        decoded = base64.b64decode(credentials.strip(), validate=True)
        username = decoded.partition(b":")[0].decode("ascii")
    except ValueError:  # not base64, or not ASCII
        return None
    # fullmatch: `$` alone lets the name end in a newline.
    return username if RUN_ID_RE.fullmatch(username) else None


def _response(code: int, reason: str, text: str) -> bytes:
    body = (text + "\n").encode()
    head = (
        f"HTTP/1.1 {code} {reason}\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    return head.encode() + body


def _read_head(conn: socket.socket) -> tuple[bytes, bytes] | None:
    """The request head and whatever came after it; None for a head that never ends."""
    conn.settimeout(HEAD_TIMEOUT)
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > HEAD_MAX:
            return None
        try:
            chunk = conn.recv(4096)
        except OSError:
            return None
        if not chunk:
            return None
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    if len(head) > HEAD_MAX:
        return None
    return head, rest


def _connect(host: str, port: int) -> socket.socket:
    """A connection to the first address of `host` that answers, its IPv4 ones before the others
    and otherwise in the resolver's order, each tried for at most CONNECT_TIMEOUT. When none
    answers, the error of the last one."""
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    error = OSError("the name has no address")
    for *_, address in sorted(found, key=lambda info: info[0] != socket.AF_INET):
        try:
            return socket.create_connection(address[:2], timeout=CONNECT_TIMEOUT)
        except OSError as exc:
            error = exc
    raise error


def _relay(a: socket.socket, b: socket.socket) -> None:
    a.settimeout(None)
    b.settimeout(None)
    peers = {a: b, b: a}
    open_ = {a, b}
    while open_:
        ready, _, _ = select.select(list(open_), [], [], IDLE_TIMEOUT)
        if not ready:
            return
        for src in ready:
            try:
                data = src.recv(65536)
            except OSError:
                return
            dst = peers[src]
            if not data:
                open_.discard(src)
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                continue
            try:
                dst.sendall(data)
            except OSError:
                return


class Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], allowlist: Allowlist, stats: Stats, log=None):
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        self.allowlist = allowlist
        self.stats = stats
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        super().__init__(address, Handler)


class Handler(socketserver.BaseRequestHandler):
    server: Proxy
    # The run the request names, once its head is read; None is no run.
    run: str | None = None

    def _refuse(self, code: int, reason: str, text: str, why: str, dest: str | None = None) -> None:
        self.server.stats.record(self.run, "refused", dest)
        self.server.log(
            f"event=egress-refused run={self.run or 'none'} why={why}"
            + (f" destination={dest}" if dest else "")
        )
        try:
            self.request.sendall(_response(code, reason, text))
        except OSError:
            pass

    def handle(self) -> None:
        conn: socket.socket = self.request
        read = _read_head(conn)
        if read is None:
            self._refuse(400, "Bad Request", "the request head did not end", "unread")
            return
        head, rest = read
        self.run = run_of(head)
        request_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = request_line.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            self._refuse(400, "Bad Request", "not an HTTP/1 request", "unread")
            return
        method, target, _version = parts
        if method != "CONNECT":
            self._refuse(405, "Method Not Allowed", "this proxy only tunnels: CONNECT host:port", "method")
            return
        parsed = split_host_port(target)
        if parsed is None:
            self._refuse(400, "Bad Request", "CONNECT takes host:port", "unread")
            return
        host, port = parsed
        dest = destination(host, port)
        if not self.server.allowlist.allows(host, port):
            self._refuse(403, "Forbidden", f"{dest} is not on this stage's allowlist", "unlisted", dest)
            return
        try:
            upstream = _connect(host, port)
        except OSError as exc:
            self.server.stats.record(self.run, "failed")
            self.server.log(
                f"event=egress-failed run={self.run or 'none'} destination={dest} error={type(exc).__name__}"
            )
            try:
                conn.sendall(_response(502, "Bad Gateway", f"{dest} could not be reached"))
            except OSError:
                pass
            return
        self.server.stats.record(self.run, "allowed")
        self.server.log(f"event=egress-allowed run={self.run or 'none'} destination={dest}")
        with upstream:
            try:
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            except OSError:
                return
            _relay(conn, upstream)


def parse_listen(text: str) -> tuple[str, int]:
    if text.startswith("["):
        close = text.find("]")
        if close < 0 or text[close + 1 : close + 2] != ":":
            raise ValueError("listen on host:port or [v6]:port")
        host, port = text[1:close], text[close + 2 :]
    else:
        host, _, port = text.rpartition(":")
    ipaddress.ip_address(host)
    if not port.isdigit() or not 0 <= int(port) <= 65535:
        raise ValueError("a port is 0 to 65535")
    return host, int(port)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="factory-egress-proxy", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--allowlist", required=True, type=Path, help="the stage's allowlist file")
    parser.add_argument("--listen", required=True, help="the address to listen on, host:port (an IP address)")
    parser.add_argument("--stats", required=True, type=Path, help="the counts per run and of no run, as JSON")
    args = parser.parse_args(argv)

    def log(text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    try:
        allowlist = load_allowlist(args.allowlist)
        address = parse_listen(args.listen)
    except (OSError, ValueError) as exc:
        log(f"event=egress-proxy-failed error={json.dumps(str(exc))}")
        return 2
    stats = Stats(args.stats)
    try:
        stats.write()
        server = Proxy(address, allowlist, stats, log)
    except OSError as exc:
        log(f"event=egress-proxy-failed error={json.dumps(str(exc))}")
        return 1
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    host, port = server.server_address[:2]
    log(f"event=egress-proxy-listening address={destination(host, port)}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        while not stop.wait(1.0):
            pass
    finally:
        server.shutdown()
        server.server_close()
        sys.stdout.write(stats.write())
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
