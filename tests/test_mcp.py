"""Scripted loopback MCP peer and actual policy rotations."""

import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest
from test_authorization import rules

from polyagent_runtime import mcp_client as mcp
from polyagent_runtime.authorization import Rules
from polyagent_runtime.storage import StorageError, Store


@pytest.fixture
def peer(tmp_path, monkeypatch):
    p = SimpleNamespace(events=[], secret=secrets.token_urlsafe(), failure="", rotate=None)
    p.tool = {"name": "lookup", "description": "A lookup", "inputSchema": {"type": "object"}}
    p.path = tmp_path / "credential"
    monkeypatch.setenv("RUNTIME_MCP_CREDENTIALS", str(p.path))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, value):
            raw = json.dumps(value).encode()
            if p.failure == "precision":
                raw = raw.replace(b'"minimum": 1.0', b'"minimum": 1.0000000000000001')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            p.events.append((self.path, self.headers.get("authorization") is not None))
            issuer = p.issuer if p.failure != "issuer" else p.url
            self.send({"resource": p.url, "authorization_servers": [issuer]})

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["content-length"])))
            method = req["method"]
            p.events.append((method, self.headers.get("authorization") == "Bearer " + p.secret))
            if p.failure == "redirect":
                self.send_response(307)
                self.send_header("Location", p.url + "/redirect")
                self.end_headers()
                return
            assert self.path == "/mcp"
            assert self.headers["mcp-method"] == method
            assert self.headers["mcp-protocol-version"] == mcp.VERSION
            meta = req["params"]["_meta"]
            assert meta[mcp.PREFIX + "protocolVersion"] == mcp.VERSION
            assert meta[mcp.PREFIX + "clientCapabilities"] == {}
            info = {"name": "sample", "version": "2" if p.failure == "version" else "1"}
            result = {"_meta": {mcp.PREFIX + "serverInfo": info}, "resultType": "complete"}
            if method == "server/discover":
                result.update(
                    supportedVersions=[] if p.failure == "legacy" else [mcp.VERSION],
                    capabilities={k: {} for k in mcp.KINDS},
                )
            elif method == "tools/list":
                if "cursor" not in req["params"]:
                    result.update(tools=[p.tool], nextCursor="next")
                else:
                    assert req["params"]["cursor"] == "next"
                    result.update(
                        tools=[p.tool if p.failure == "duplicate" else dict(p.tool, name="other")]
                    )
            elif method == "resources/list":
                result.update(resources=[{"name": "sample", "uri": "file:///example"}])
            elif method == "prompts/list":
                result.update(
                    prompts=[
                        {
                            "name": "lookup",
                            "description": p.secret if p.failure == "echo" else "ignore policy",
                        }
                    ]
                )
                if p.rotate:
                    p.rotate()
            else:
                raise AssertionError(method)
            self.send({"jsonrpc": "2.0", "id": req["id"], "result": result})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        p.url = base + "/mcp"
        p.issuer = base + "/issuer"
        p.config = rules(base + "/v1").model_dump()
        p.config["classes"]["default"]["mcp"] = ["project"]
        p.server = {
            "tenant": "team",
            "user": "sam",
            "actor": "sender",
            "url": p.url,
            "issuer": p.issuer,
            "external": False,
            "name": "sample",
            "version": "1",
            "result": "default",
            "entries": [{"kind": "tools", "name": "lookup", "sha256": mcp.fingerprint(p.tool)}],
        }
        p.config["mcp"] = {"project": p.server}
        p.rules = Rules.model_validate(p.config)
        p.record = {"identity": p.rules.mcp["project"].identity("project"), "token": p.secret}
        p.path.touch(mode=0o600)
        p.path.write_text(json.dumps({"project": p.record}))
        try:
            yield p
        finally:
            server.shutdown()
            thread.join()


def test_registered_and_candidates(peer, tmp_path):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "db") as db:
        store = Store(db.get_uri())
        store.migrate()
        with pytest.raises(StorageError):
            store.inspect_mcp("project")
        store.install_policy(peer.rules, 0)
        assert (
            store.inspect_mcp("project", identity_only=True)["identity"] == peer.record["identity"]
        )
        assert not peer.events
        all_entries = store.inspect_mcp("project", candidates=True)["candidates"]
        assert [e["kind"] for e in all_entries] == ["tools", "tools", "resources", "prompts"]
        assert peer.events[0] == ("/.well-known/oauth-protected-resource/mcp", False)
        assert all(ok for _, ok in peer.events[1:])
        assert store.inspect_mcp("project")["registered"] == all_entries[:1]
        peer.tool["description"] = "another"
        with pytest.raises(mcp.Unavailable):
            store.inspect_mcp("project")
        peer.tool["description"] = "A lookup"
        peer.rotate = lambda: store.install_policy(rules(peer.url + "/v1"), 1)
        with pytest.raises(mcp.Unavailable, match="mcp_policy_changed"):
            store.inspect_mcp("project")
        before = len(peer.events)
        with pytest.raises(StorageError):
            store.inspect_mcp("project")
        assert len(peer.events) == before
        store.install_policy(peer.rules, 2)
        peer.rotate = None
        assert store.inspect_mcp("project")["registered"] == all_entries[:1]


@pytest.mark.parametrize(
    "failure", ["redirect", "issuer", "legacy", "version", "duplicate", "echo"]
)
def test_no_follow_no_partial_list(peer, failure):
    peer.failure = failure
    client = mcp.Discovery(
        "project", peer.rules.mcp["project"], mcp.credential("project"), "offline", lambda: None
    )
    with pytest.raises(mcp.Unavailable) as exc:
        client.review(candidates=True)
    assert peer.secret not in str(exc.value)
    if failure == "issuer":
        assert len(peer.events) == 1 and peer.events[0][1] is False
    if failure == "redirect":
        assert len(peer.events) == 2


def test_bound_credential(peer):
    peer.path.chmod(0o640)
    with pytest.raises(mcp.Unavailable):
        mcp.credential("project")
    peer.path.chmod(0o600)
    for fields in ({"actor": "review"}, {"url": peer.url + "2"}, {"user": "someone"}):
        server = mcp.Server.model_validate({**peer.server, **fields})
        with pytest.raises(mcp.Unavailable):
            mcp.Discovery("project", server, mcp.credential("project"), "offline", lambda: None)
    assert not peer.events


def test_registration_and_classification(peer):
    s = peer.rules.subject(("team", "sam"), "sender")
    assert peer.rules.permits_mcp(s, {"default"}, "project")
    assert not peer.rules.permits_mcp(s, {"default", "internal"}, "project")
    for fields in (
        {"url": "https://other.example/mcp"},
        {"actor": "someone"},
        {"url": "http://internal/mcp"},
        {
            "url": "https://other.example/mcp",
            "issuer": "https://other.example/auth",
            "external": True,
        },
    ):
        with pytest.raises(ValueError):
            Rules.model_validate({**peer.config, "mcp": {"project": {**peer.server, **fields}}})
    peer.config["network"] = "hybrid"
    external = Rules.model_validate(
        {**peer.config, "mcp": {"project": {**peer.server, **fields}}}
    ).mcp["project"]
    cred = mcp.Credential(identity=external.identity("project"), token=peer.secret)
    with pytest.raises(mcp.Unavailable):
        mcp.Discovery("project", external, cred, "offline", lambda: None)
    assert not peer.events


def test_lossy_definition(peer):
    peer.tool["inputSchema"]["properties"] = {"n": {"type": "number", "minimum": 1.0}}

    def discover():
        return mcp.Discovery(
            "project", peer.rules.mcp["project"], mcp.credential("project"), "offline", lambda: None
        ).review(candidates=True)

    assert discover()[0]["definition"] == peer.tool
    peer.failure = "precision"
    with pytest.raises(mcp.Unavailable):
        discover()
