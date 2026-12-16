"""Probe the client view of a service with independently failing routes."""

import asyncio
import json
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_hex, token_urlsafe
from threading import Thread
from uuid import uuid4

import pytest

from polyagent_runtime.availability import CASE, Observation, measure, parse, summarize

TOKEN = token_urlsafe(32)
BODY = b"synthetic-output"
HASH = sha256(BODY).hexdigest()
RUN = str(uuid4())


def spec(kind, **fields):
    return CASE.validate_python(
        dict(subject="test-a", network="inside", sample=token_hex(16), operation=kind, **fields)
    )


@pytest.fixture
def endpoint():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, data):
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            if self.path.startswith("/artifacts/"):
                self.send_header("X-Artifact-SHA256", HASH)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization")))
            if self.path == "/health/ready":
                return self.send(200, b'{"status":"ready","mode":"agent"}')
            if self.path.startswith("/artifacts/"):
                return self.send(200, self.server.content)
            if self.server.broken:
                return self.send(self.server.broken, b"unavailable")
            return self.send(
                200,
                json.dumps({"status": "succeeded", "id": RUN, "result": BODY.decode()}).encode(),
            )

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(
                (
                    self.path,
                    self.headers.get("Authorization"),
                    payload,
                    self.headers.get("Idempotency-Key"),
                )
            )
            if self.path.startswith("/approvals/"):
                if self.server.lose:
                    self.close_connection = True
                    return
                return self.send(204, b"")
            if self.server.redirect:
                self.send_response(307)
                self.send_header("Location", "/wrong")
                self.end_headers()
                return
            return self.send(202, json.dumps({"id": RUN, "session_id": str(uuid4())}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        http.broken = http.redirect = http.lose = False
        http.content = BODY
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield http, calls
        finally:
            http.shutdown()
            thread.join()


def test_only_result_lookup_is_unavailable(endpoint):
    http, calls = endpoint

    def check(kind, **fields):
        return asyncio.run(measure(spec(kind, **fields), http.server_port, TOKEN))

    target = {"run_id": RUN, "sha256": HASH}
    http.broken = 503
    assert check("ready", mode="agent").outcome == "confirmed"
    assert calls[0][1] is None
    result = check("result", **target)
    assert (result.status, result.outcome) == (503, "http_error")
    submit = check("submit", mode="agent")
    assert submit.outcome == "confirmed" and calls[-1][3] == "probe-" + submit.sample
    approval = str(uuid4())
    assert (
        check("approval", approval_id=approval, digest=HASH, approve=False).outcome == "confirmed"
    )
    assert calls[-1][:3] == (
        f"/approvals/{approval}/decision",
        "Bearer " + TOKEN,
        {"approve": False, "digest": HASH},
    )
    http.broken = 700
    assert check("result", **target).outcome == "unconfirmed"
    http.broken = False
    assert check("result", **target).outcome == "confirmed"
    assert check("result", run_id=str(uuid4()), sha256=HASH).outcome == "mismatch"
    assert check("result", run_id=RUN, sha256="0" * 64).outcome == "mismatch"
    print("GET failed alone, readiness, submission, pinned decision and restored read confirmed")
    for row in (result, submit):
        for value in (TOKEN, RUN, BODY.decode(), HASH):
            assert value not in row.model_dump_json()


def test_dropped_decision_redirect_and_artifact_body(endpoint):
    http, calls = endpoint

    def observe(case):
        return asyncio.run(measure(case, http.server_port, TOKEN))

    http.lose = True
    item = observe(spec("approval", approval_id=str(uuid4()), digest=HASH, approve=True))
    assert item.outcome == "unconfirmed" and len(calls) == 1
    http.redirect = True
    refused = observe(spec("submit", mode="agent"))
    assert refused.status == 307 and len(calls) == 2
    artifact = spec("artifact", artifact_id=RUN, grant_id=token_hex(16), sha256=HASH)
    assert observe(artifact).outcome == "confirmed"
    http.content = b"corrupted"
    assert observe(artifact).outcome == "mismatch"
    print("one attempted decision, no retry or redirect, corrupted artifact withheld")


def test_gaps_and_failed_intervals():
    def row(second, ok, site="inside"):
        return Observation(
            network=site,
            subject="primary",
            sample=token_hex(16),
            operation="result",
            at_ns=second * 10**9,
            elapsed_ns=900,
            status=200 if ok else 503,
            outcome="confirmed" if ok else "http_error",
        )

    failed = row(5, False)
    archive = [
        failed,
        row(1, True),
        row(7, False),
        row(10, True),
        row(100, False),
        row(7, True, "outside"),
    ]
    inside, outside = summarize(archive, 5)["series"]
    assert inside["confirmed_fraction"] == 2 / 5
    assert inside["estimated_unavailable_ns"] == 5 * 10**9 and inside["unobserved_ns"] == 90 * 10**9
    assert inside["last_outcome"] == "http_error"
    assert outside["confirmed_fraction"] == 1 and outside["samples"] == 1
    for records in ([], [failed, failed], [failed, row(5, True)]):
        with pytest.raises(ValueError):
            summarize(records, 5)
    with pytest.raises(ValueError):
        Observation.model_validate({**failed.model_dump(), "status": 200})
    with pytest.raises(ValueError):
        parse(b'{"operation":"ready","operation":"approval"}')
    with pytest.raises(ValueError):
        spec("approval", digest=HASH, approval_id=RUN)
    print("5 estimated unavailable seconds, 90 unknown, last observation still failed")
