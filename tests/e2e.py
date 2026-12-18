#!/usr/bin/env python3
"""End-to-end test of docker-compose.yml.

Brings the deployment up together with tests/compose.ci.yml (Pebble instead of
Let's Encrypt) and a few Yggdrasil test nodes (yggstack containers on the host
network):

  hub     static peer of the deployment (YGG_PEERS); it also exposes the mock
          yggpeers instance on its Yggdrasil address, so the deployment has one
          clearnet and one Yggdrasil yggpeers instance (YGGPEERS_INSTANCES);
  target  the public peer the discovery must pick;
  target2 the replacement once target goes down;
  client  peers with the deployment over every printed YGGDRASIL_PEER URI.

Checks:
  * the YGGDRASIL_PEER / YGGDRASIL_NODE lines (logs == addresses.txt);
  * the client is up over tls, quic, tcp and wss at the same time;
  * wss: the certificate comes from the ACME CA, a cross-origin (browser)
    handshake is accepted, any other path answers 404;
  * discovery: both instances were asked, the deployment connected to the
    target, and ./ygg_state/auto_peers holds it (the node itself, the hosts of
    YGG_PEERS, minority-only and unreachable peers are not picked); when the
    target goes down it is replaced with target2 without a restart;
  * the generated private key survives `docker compose down` / `up`.

Requirements on the host: docker compose, IPv4 loopback 127.0.0.0/8, ports
80 and 17000-17200 free, YGG_ADDR (default ygg.test) resolving to 127.0.0.1.

Usage:
  tests/e2e.py
  tests/e2e.py --keep --artifacts out/
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"
COMPOSE = REPO / "docker-compose.yml"


def compose_image(path: Path, pattern: str) -> str:
    """Single source of truth for image versions (kept up to date by Dependabot)."""
    return re.search(rf"^\s*image:\s*(\S*{pattern}:\S+)", path.read_text(), re.M)[1]


YGGSTACK_IMAGE = compose_image(COMPOSE, "/yggstack")
PEBBLE_IMAGE = compose_image(TESTS / "compose.ci.yml", "/pebble")

# Deployment
PORT_TLS = 17001
PORT_QUIC = 17001
PORT_TCP = 17002
PORT_WSS = 17443
PORT_WS_INTERNAL = 17080
PORT_SOCKS = 17081
WS_PATH = "/e2e-ws"
# Test nodes
HUB_LISTEN = "tcp://127.0.0.1:17100"
HUB_ADMIN = 17101
TARGET_HOST = "127.0.0.2"
TARGET_URI = f"tls://{TARGET_HOST}:17110"
TARGET_ADMIN = 17111
TARGET2_HOST = "127.0.0.5"
TARGET2_URI = f"tls://{TARGET2_HOST}:17130"
TARGET2_ADMIN = 17131
CLIENT_ADMIN = 17121
MOCK_PORT = 17200

PEER_RE = re.compile(r"^YGGDRASIL_PEER (tls|quic|tcp|wss) (\S+)$")
NODE_RE = re.compile(r"^YGGDRASIL_NODE (public_key|address) (\S+)$")


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("check", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, **kw)


@dataclass
class Result:
    name: str
    ok: bool
    detail: str


# --- Mock yggpeers instances ---------------------------------------------------


class MockYggpeers:
    """Serves /a/api/v1/peers and /b/api/v1/peers (two instances) and counts the requests.

    /a is used as the clearnet instance, /b is reached through the hub's
    Yggdrasil address. Both report the target, the deployment itself, a worse
    protocol of the target's host and an unreachable host; only /a reports a
    minority peer.
    """

    def __init__(self, self_uri: str):
        common = [
            {"uri": TARGET_URI},
            {"uri": f"tcp://{TARGET_HOST}:17112"},
            {"uri": self_uri},
            {"uri": "tls://192.0.2.1:9"},
            {"uri": "ws://127.0.0.4:9"},
        ]
        self.peers = {"a": common + [{"uri": "tls://127.0.0.3:9"}], "b": common}
        self.hits: dict[str, int] = {"a": 0, "b": 0}
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                m = re.match(r"^/(a|b)/api/v1/peers(\?.*)?$", self.path)
                if not m:
                    self.send_error(404)
                    return
                mock.hits[m[1]] += 1
                body = json.dumps({"peers": mock.peers[m[1]]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                log(f"  mock yggpeers: {fmt % args}")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()


# --- Yggdrasil test nodes ----------------------------------------------------------


def admin(port: int, request: str, **arguments) -> dict:
    """One request to a node's TCP admin socket."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(json.dumps({"request": request, "arguments": arguments}).encode())
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            try:
                reply = json.loads(buf)
                break
            except ValueError:
                continue
    if reply.get("status") != "success":
        raise RuntimeError(f"admin {request}: {reply}")
    return reply["response"]


class Node:
    def __init__(self, name: str, admin_port: int, listen: list[str], peers: list[str], args: list[str] = ()):
        self.name = f"e2e-ygg-{name}"
        self.admin_port = admin_port
        conf = json.loads(run(["docker", "run", "--rm", YGGSTACK_IMAGE, "-genconf", "-json"],
                              capture_output=True).stdout)
        conf.update(Listen=listen, Peers=peers, AdminListen=f"tcp://127.0.0.1:{admin_port}",
                    MulticastInterfaces=[], IfName="none")
        self.conf = Path(tempfile.mkdtemp(prefix=f"{self.name}-")) / "yggdrasil.conf"
        self.conf.write_text(json.dumps(conf))
        self.conf.chmod(0o644)
        run(["docker", "rm", "-f", self.name], check=False, capture_output=True)
        run(["docker", "run", "-d", "--name", self.name, "--network", "host",
             "--add-host", "ygg.test:127.0.0.1",
             "-v", f"{self.conf}:/yggdrasil.conf:ro", YGGSTACK_IMAGE,
             "-useconffile", "/yggdrasil.conf", *args], capture_output=True)
        deadline = time.monotonic() + 30
        while True:
            try:
                self.self = admin(admin_port, "getself")
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        log(f"Test node {name}: {self.self['address']}, key {self.self['key'][:16]}...")

    def peers(self) -> list[dict]:
        return admin(self.admin_port, "getpeers").get("peers") or []

    def stop(self, artifacts: Path) -> None:
        out = run(["docker", "logs", self.name], check=False, capture_output=True)
        (artifacts / f"{self.name}.log").write_text(out.stdout + out.stderr)
        run(["docker", "rm", "-f", self.name], check=False, capture_output=True)


# --- Deployment ------------------------------------------------------------------


class Deployment:
    def __init__(self, addr: str, workdir: Path, artifacts: Path, overrides: list[Path]):
        self.addr = addr
        self.workdir = workdir
        self.artifacts = artifacts
        self.overrides = overrides
        self.project = "e2e-yggdrasil"
        self.env = dict(os.environ)

    def compose(self, *args: str, **kw) -> subprocess.CompletedProcess:
        files = ["-f", str(self.workdir / "docker-compose.yml"), "-f", str(TESTS / "compose.ci.yml")]
        for o in self.overrides:
            files += ["-f", str(o)]
        return run(["docker", "compose", "-p", self.project, "--project-directory", str(self.workdir),
                    *files, *args], env=self.env, **kw)

    def prepare(self, settings: dict[str, str]) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        shutil.copy(COMPOSE, self.workdir / "docker-compose.yml")
        lines = [
            line for line in (REPO / ".env").read_text().splitlines()
            if line.split("=", 1)[0].strip() not in settings
        ]
        lines += [f"{k}={v}" for k, v in settings.items()]
        (self.workdir / ".env").write_text("\n".join(lines) + "\n")

        # Caddy must trust Pebble's HTTPS endpoint: take Pebble's root from its image.
        ca = self.workdir / "pebble.minica.pem"
        run(["docker", "pull", "-q", PEBBLE_IMAGE], stdout=subprocess.DEVNULL)
        cid = run(["docker", "create", PEBBLE_IMAGE], capture_output=True).stdout.strip()
        try:
            run(["docker", "cp", f"{cid}:/test/certs/pebble.minica.pem", str(ca)])
        finally:
            run(["docker", "rm", cid], stdout=subprocess.DEVNULL)
        self.env["PEBBLE_ROOT_CA"] = str(ca)

    def up(self) -> None:
        log(f"Starting the deployment (project {self.project})")
        self.compose("up", "-d", "--quiet-pull")

    def wait_addresses(self, timeout: int = 300) -> tuple[dict[str, str], dict[str, str]]:
        log("Waiting for the addresses service")
        cid = self.compose("ps", "-a", "-q", "addresses", capture_output=True).stdout.strip()
        code = run(["docker", "wait", cid], capture_output=True, timeout=timeout).stdout.strip()
        if code != "0":
            raise RuntimeError(f"addresses service exited with code {code}")

        logs = self.compose("logs", "--no-log-prefix", "--no-color", "addresses", capture_output=True).stdout
        from_logs = [line for line in logs.splitlines() if line.startswith("YGGDRASIL_")]
        from_file = (self.workdir / "addresses.txt").read_text().splitlines()
        if from_logs[-len(from_file):] != from_file:
            raise RuntimeError(f"addresses.txt differs from logs:\n{from_file}\n{from_logs}")

        peers, node = {}, {}
        for line in from_file:
            if m := PEER_RE.match(line):
                peers[m[1]] = m[2]
            elif m := NODE_RE.match(line):
                node[m[1]] = m[2]
            else:
                raise RuntimeError(f"malformed address line: {line!r}")
            log(f"  {line}")
        expected = {
            "tls": f"tls://{self.addr}:{PORT_TLS}",
            "quic": f"quic://{self.addr}:{PORT_QUIC}",
            "tcp": f"tcp://{self.addr}:{PORT_TCP}",
            "wss": f"wss://{self.addr}:{PORT_WSS}{WS_PATH}",
        }
        if peers != expected or set(node) != {"public_key", "address"} or len(from_file) != 6:
            raise RuntimeError(f"expected peers {expected} and the node key/address, got {from_file}")
        return peers, node

    def dump_logs(self, suffix: str = "") -> None:
        out = self.compose("logs", "--no-color", "--timestamps", check=False, capture_output=True)
        (self.artifacts / f"compose{suffix}.log").write_text(out.stdout + out.stderr)
        ps = self.compose("ps", "-a", check=False, capture_output=True)
        (self.artifacts / f"compose-ps{suffix}.txt").write_text(ps.stdout + ps.stderr)

    def down(self, volumes: bool = True) -> None:
        self.compose("down", *(["-v"] if volumes else []), "--remove-orphans", check=False, capture_output=True)


# --- Checks ---------------------------------------------------------------------


def wait_for(name: str, check, timeout: float) -> Result:
    """Retries check() (returns (ok, detail)) until it passes or the timeout."""
    deadline = time.monotonic() + timeout
    detail = ""
    while True:
        try:
            ok, detail = check()
        except Exception as e:  # noqa: BLE001 - keep retrying on any error
            ok, detail = False, f"{type(e).__name__}: {e}"
        if ok or time.monotonic() > deadline:
            return Result(name, ok, detail)
        time.sleep(2)


def check_client(client: Node, uris: dict[str, str], key: str) -> tuple[bool, str]:
    peers = client.peers()
    state = {}
    for kind, uri in uris.items():
        match = [p for p in peers if p.get("remote") == uri]
        state[kind] = "up" if any(p.get("up") and p.get("key") == key for p in match) else \
            (match[0].get("last_error") or "down") if match else "absent"
    return all(v == "up" for v in state.values()), ", ".join(f"{k}: {v}" for k, v in state.items())


def https_request(addr: str, port: int, raw: str) -> tuple[str, bytes]:
    """Sends a raw HTTP/1.1 request over TLS (SNI addr) to 127.0.0.1:port; returns (head, peer cert)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the ACME test CA is not trusted
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        with ctx.wrap_socket(sock, server_hostname=addr) as tls:
            tls.sendall(raw.encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                head += chunk
            return head.split(b"\r\n\r\n", 1)[0].decode(errors="replace"), tls.getpeercert(binary_form=True)


def check_wss_endpoint(addr: str) -> list[Result]:
    results = []
    upgrade = (
        f"GET {WS_PATH} HTTP/1.1\r\nHost: {addr}:{PORT_WSS}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
        "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Protocol: ygg-ws\r\nOrigin: https://browser-app.example\r\n\r\n"
    )
    head, cert = https_request(addr, PORT_WSS, upgrade)
    status = head.splitlines()[0] if head else "no response"
    ok = " 101 " in status and re.search(r"(?im)^sec-websocket-protocol:\s*ygg-ws\s*$", head) is not None
    results.append(Result("wss cross-origin handshake", ok, status))

    issuer = run(["openssl", "x509", "-noout", "-issuer"], input=ssl.DER_cert_to_PEM_cert(cert),
                 capture_output=True, check=False).stdout.strip()
    results.append(Result("wss certificate from the ACME CA", "Pebble" in issuer, issuer))

    head, _ = https_request(addr, PORT_WSS, f"GET / HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n")
    status = head.splitlines()[0] if head else "no response"
    results.append(Result("other paths answer 404", " 404" in status, status))
    return results


def check_discovery(target: Node, uri: str, workdir: Path, mock: MockYggpeers, key: str) -> tuple[bool, str]:
    inbound = [p for p in target.peers() if p.get("key") == key and p.get("up")]
    auto = (workdir / "ygg_state" / "auto_peers").read_text().split() \
        if (workdir / "ygg_state" / "auto_peers").exists() else []
    ok = bool(inbound) and auto == [uri] and mock.hits["a"] > 0 and mock.hits["b"] > 0
    return ok, f"target sees the deployment: {bool(inbound)}, auto_peers: {auto}, instance hits: {mock.hits}"


# --- Main ------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--addr", default="ygg.test", help="server domain, must resolve to 127.0.0.1")
    ap.add_argument("--workdir", type=Path, help="deployment directory (default: temporary)")
    ap.add_argument("--artifacts", type=Path, help="logs (default: <workdir>/artifacts)")
    ap.add_argument("--override", type=Path, action="append", default=[],
                    help="extra compose file merged on top (e.g. proxy settings of the test host)")
    ap.add_argument("--timeout", type=int, default=180, help="seconds for every check to pass")
    ap.add_argument("--keep", action="store_true", help="do not tear the deployment down")
    args = ap.parse_args()

    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="e2e-yggdrasil-"))
    artifacts = args.artifacts or workdir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    try:
        resolved = socket.gethostbyname(args.addr)
    except OSError:
        resolved = None
    if resolved != "127.0.0.1":
        log(f"{args.addr} must resolve to 127.0.0.1 (got {resolved}); add it to /etc/hosts")
        return 2

    dep = Deployment(args.addr, workdir, artifacts, [o.resolve() for o in args.override])
    mock = MockYggpeers(self_uri=f"tls://{args.addr}:{PORT_TLS}")
    nodes: list[Node] = []
    results: list[Result] = []
    try:
        hub = Node("hub", HUB_ADMIN, [HUB_LISTEN], [], ["-remote-tcp", f"80:127.0.0.1:{MOCK_PORT}"])
        target = Node("target", TARGET_ADMIN, [TARGET_URI], [])
        nodes += [hub, target]

        dep.prepare({
            "YGG_ADDR": args.addr,
            "ACME_CA": "https://localhost:14000/dir",
            "YGG_PORT_TLS": str(PORT_TLS),
            "YGG_PORT_QUIC": str(PORT_QUIC),
            "YGG_PORT_TCP": str(PORT_TCP),
            "YGG_PORT_WSS": str(PORT_WSS),
            "YGG_WS_PATH": WS_PATH,
            "YGG_WS_INTERNAL_PORT": str(PORT_WS_INTERNAL),
            "YGG_SOCKS_PORT": str(PORT_SOCKS),
            "YGG_PEERS": HUB_LISTEN,
            "YGGPEERS_INSTANCES": f"http://127.0.0.1:{MOCK_PORT}/a http://[{hub.self['address']}]/b/",
            "YGGPEERS_COUNT": "2",
            "YGGPEERS_CHECK_INTERVAL": "1",
            "YGG_NODEINFO": '{"name":"e2e"}',
        })
        dep.up()
        uris, node = dep.wait_addresses()
        key = node["public_key"]

        results.append(Result("generated private key kept", (workdir / "ygg_state" / "private_key").is_file(),
                              "./ygg_state/private_key"))

        client = Node("client", CLIENT_ADMIN, [], list(uris.values()))
        nodes.append(client)

        results.append(wait_for("client peers over tls, quic, tcp, wss",
                                lambda: check_client(client, uris, key), args.timeout))
        results.extend(check_wss_endpoint(args.addr))
        results.append(wait_for("public peers discovery",
                                lambda: check_discovery(target, TARGET_URI, workdir, mock, key), args.timeout))
        hub_up = wait_for("static peer (YGG_PEERS) up",
                          lambda: (any(p.get("key") == key and p.get("up") for p in hub.peers()), "hub"), 30)
        results.append(hub_up)

        # The auto peer goes down: it must be blacklisted and replaced at runtime
        target2 = Node("target2", TARGET2_ADMIN, [TARGET2_URI], [])
        nodes.append(target2)
        for peers in mock.peers.values():
            peers.append({"uri": TARGET2_URI})
        nodes.remove(target)
        target.stop(artifacts)
        results.append(wait_for("dead auto peer replaced",
                                lambda: check_discovery(target2, TARGET2_URI, workdir, mock, key), args.timeout))

        # The key and the discovered peers must survive a restart of the whole deployment
        dep.dump_logs("-1")
        log("Restarting the deployment")
        dep.down(volumes=False)
        dep.up()
        _, node2 = dep.wait_addresses()
        results.append(Result("same key after restart", node2["public_key"] == key,
                              f"{key[:16]}... -> {node2['public_key'][:16]}..."))
        results.append(wait_for("auto peer reconnected after restart",
                                lambda: check_discovery(target2, TARGET2_URI, workdir, mock, key), args.timeout))
    except Exception as e:  # noqa: BLE001 - any setup failure fails the run
        results.append(Result("setup", False, f"{type(e).__name__}: {e}"))
    finally:
        dep.dump_logs()
        for n in nodes:
            n.stop(artifacts)
        mock.stop()
        if not args.keep:
            dep.down()

    log("")
    for r in results:
        log(f"{'PASS' if r.ok else 'FAIL'}  {r.name}: {r.detail}")
    ok = bool(results) and all(r.ok for r in results)
    log(f"\n{'OK' if ok else 'FAILED'}: {sum(r.ok for r in results)}/{len(results)} checks passed; artifacts in {artifacts}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
