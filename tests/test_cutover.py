"""Observe attempts to contact retired destinations during network cutover."""

import json
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from threading import Event, Thread
from time import monotonic, sleep

import certifi
import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fake_inference import text
from fastapi.testclient import TestClient
from test_authorization import OWNER, decide, instance, rules, submit  # noqa: F401
from test_mcp import call, peer  # noqa: F401
from test_runtime import person

from polyagent_runtime import mcp_client as mcp
from polyagent_runtime.api import create_app
from polyagent_runtime.authorization import Rules
from polyagent_runtime.storage import StorageError


def test_retired_destination(instance):  # noqa: F811
    store, fake, worker = instance
    old = rules(fake.url)
    old.network = "hybrid"
    old.targets["local"].external = True
    store.install_policy(old, 0)
    people = [person(*OWNER, id="sender"), person(*OWNER, id="review", approve=True)]
    with TestClient(
        create_app(store, people, worker.gateway, mode="agent", embedded_worker=False)
    ) as client:
        assert client.get("/health/ready").is_success
        assert fake.model_auth == [False, True]
        store.install_policy(rules("http://internal/v1"), 1)
        rid = submit(store)
        response = client.get("/health/ready")
        assert worker.once()
        print(
            "after switch",
            response.status_code,
            "gateway list probes",
            fake.model_auth[2:],
            "metadata",
            len(fake.discovery),
            "posts",
            len(fake.requests),
        )
        assert response.status_code == 503
        assert not fake.requests and len(fake.model_auth) == 2 and not fake.discovery
        assert store.get_run(OWNER, rid)["error"] == "policy_destination"


def _wait_for_writer(store, change):
    with psycopg.connect(store.dsn, autocommit=True) as con:
        until = monotonic() + 2
        while not change.done() and monotonic() < until:
            if con.execute("""SELECT EXISTS (SELECT FROM pg_locks
                    WHERE locktype='advisory' AND mode='ExclusiveLock' AND NOT granted
                    AND database = (SELECT oid FROM pg_database WHERE datname=current_database())
                    AND objid = hashtext('polyagent.policy')::oid)""").fetchone()[0]:
                print("policy writer waiting on active request")
                return
            sleep(0.01)
    pytest.fail("expected policy replacement to wait for the open connection")


def test_recheck_before_key(instance):  # noqa: F811
    store, fake, worker = instance
    old = rules(fake.url)
    old.network = "hybrid"
    old.targets["local"].external = True
    store.install_policy(old, 0)
    fake.hold_list = True
    people = [person(*OWNER, id="sender"), person(*OWNER, id="review", approve=True)]
    with (
        TestClient(
            create_app(store, people, worker.gateway, mode="agent", embedded_worker=False)
        ) as client,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        ready = pool.submit(client.get, "/health/ready")
        try:
            assert fake.held.wait(5)
            change = pool.submit(store.install_policy, rules("http://internal/v1"), 1)
            _wait_for_writer(store, change)
        finally:
            fake.release.set()
        assert change.result(timeout=5) == 2
        assert ready.result(timeout=5).status_code == 503
        print("model listing authorization headers", fake.model_auth)
        assert fake.model_auth == [False]


def _certificate(root, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "loopback")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(who)
        .issuer_name(who)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    ca = root / "test.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private = root / "test.key"
    private.touch(mode=0o600)
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ca, private)
    monkeypatch.setattr(certifi, "where", lambda: str(ca))
    return tls


@pytest.mark.parametrize("slow", [False, True])
def test_disconnect_external_discovery(peer, instance, monkeypatch, tmp_path, slow):  # noqa: F811
    store, fake, worker = instance
    entered, release, hold = Event(), Event(), Event()
    peer.writes = []
    peer.during = None
    schema = {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]}
    peer.tool.update(inputSchema=schema, outputSchema=schema)
    retired = {**peer.tool, "name": "outside_lookup"}
    sent = []
    disconnected = Event()

    class Outside(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, obj):
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            sent.append(("metadata", "Authorization" in self.headers))
            self.reply({"resource": url, "authorization_servers": [issuer]})

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["content-length"])))
            sent.append(
                (req["method"], self.headers.get("Authorization") == "Bearer " + peer.secret)
            )
            if hold.is_set():
                entered.set()
                if slow:
                    try:
                        for part in b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n":
                            self.wfile.write(bytes([part]))
                            sleep(0.12)
                    except OSError:
                        disconnected.set()
                    return
                assert release.wait(5)
            result = {
                "resultType": "complete",
                "_meta": {mcp.PREFIX + "serverInfo": {"name": "sample", "version": "1"}},
                "supportedVersions": [mcp.VERSION],
                "capabilities": {"tools": {}},
            }
            if req["method"] == "tools/list":
                result["tools"] = [retired]
            self.reply({"jsonrpc": "2.0", "id": req["id"], "result": result})

    with ThreadingHTTPServer(("127.0.0.1", 0), Outside) as server:
        server.socket = _certificate(tmp_path, monkeypatch).wrap_socket(
            server.socket, server_side=True
        )
        base = f"https://127.0.0.1:{server.server_port}"
        url, issuer = base + "/mcp", base + "/issuer"
        off = rules(fake.url)
        off.mcp = peer.rules.mcp.copy()
        off.mcp["project"].entries[0].sha256 = mcp.fingerprint(peer.tool)
        peer.record["identity"] = off.mcp["project"].identity("project")
        off.classes["default"].mcp = ["project"]
        off.classes["default"].tools.append("mcp_request")
        off.results["mcp_request"] = "default"
        old = off.model_copy(deep=True)
        old.mcp["outside"] = mcp.Server.model_validate(
            {
                **peer.server,
                "external": True,
                "url": url,
                "issuer": issuer,
                "entries": [
                    {"kind": "tools", "name": "outside_lookup", "sha256": mcp.fingerprint(retired)}
                ],
            }
        )
        old.classes["default"].mcp.append("outside")
        with pytest.raises(ValueError):
            Rules.model_validate(old.model_dump())
        old.network = "hybrid"
        store.install_policy(Rules.model_validate(old.model_dump()), 0)
        cred = {"identity": old.mcp["outside"].identity("outside"), "token": peer.secret}
        peer.path.write_text(json.dumps({"project": peer.record, "outside": cred}))
        first = store.enqueue(
            OWNER, None, "request", "read", "agent", recipient="sender", mcp="outside"
        )
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            fake.replies = [call(name="outside_lookup")]
            assert worker.once()
            assert store.get_run(OWNER, first)["status"] == "awaiting_approval"
            assert "outside_lookup" in str(fake.requests[0]["tools"])
            assert all(item[0] != "tools/call" for item in sent)
            print("before switch", sent)
            sent.clear()
            fake.requests.clear()
            rid = store.enqueue(
                OWNER, None, "queued", "read", "agent", recipient="sender", mcp="outside"
            )
            hold.set()
            with ThreadPoolExecutor(max_workers=2) as pool:
                look = pool.submit(store.inspect_mcp, "outside")
                try:
                    assert entered.wait(6)
                    change = pool.submit(
                        store.install_policy, Rules.model_validate(off.model_dump()), 1
                    )
                    _wait_for_writer(store, change)
                finally:
                    release.set()
                assert change.result(timeout=5) == 2
                with pytest.raises(
                    mcp.Unavailable, match="mcp_unavailable" if slow else "mcp_policy_changed"
                ):
                    look.result()
                if slow:
                    assert disconnected.wait(2)
                    print("peer observed client close during incomplete headers")
            with pytest.raises(StorageError, match="policy_changed"):
                decide(store, first)
            with pytest.raises(StorageError, match="unknown_server"):
                store.inspect_mcp("outside")
            with pytest.raises(StorageError, match="policy_tool"):
                store.enqueue(
                    OWNER, None, "new", "read", "agent", recipient="sender", mcp="outside"
                )
            assert worker.once()
            assert store.get_run(OWNER, rid)["status"] == "failed" and not fake.requests
            assert sent == [("metadata", False), ("server/discover", True)]
            assert store.inspect_mcp("project")["registered"][0]["name"] == "lookup"
            print(
                "outside",
                sent,
                "retired model prompts",
                len(fake.requests),
                "remaining internal",
                peer.events,
            )
            fake.replies = [call(), text("done", usage={"total_tokens": 11})]
            internal = store.enqueue(
                OWNER, None, "internal", "read", "agent", recipient="sender", mcp="project"
            )
            assert worker.once()
            assert "lookup" in str(fake.requests[0]["tools"])
            assert "outside_lookup" not in str(fake.requests)
            decide(store, internal)
            assert worker.once()
            assert store.get_run(OWNER, internal)["status"] == "succeeded"
            assert peer.writes == [{"item": "pen"}] and "teal" in str(fake.requests[-1]["messages"])
            assert sent == [("metadata", False), ("server/discover", True)]
            print("internal tool delivered", peer.writes, "outside methods", sent)
        finally:
            release.set()
            server.shutdown()
            thread.join()
