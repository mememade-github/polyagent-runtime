"""Real processes: the API server, `once` workers and the fake gateway on their own ports."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic, sleep
from uuid import uuid4

import httpx
import psycopg
import pytest
from fake_inference import FakeInference, text, tool_call

from polyagent_runtime.storage import Limits, StorageError, Store

CLI = str(Path(sys.executable).with_name("polyagent-runtime"))
KEY = "synthetic-gateway-key"
MODEL = "local-agent"
DOC = "Meeting at 10:30."
ANSWER = "Your note says: " + DOC
USAGE = {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}


@pytest.fixture
def store():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL database")
    db = Store(url)
    db.migrate()
    return db


@pytest.fixture
def processes():
    started = []
    yield started
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
        process.stdout.close()
        process.stderr.close()


def until(condition, what, seconds=60):
    deadline = monotonic() + seconds
    while not condition():
        if monotonic() > deadline:
            pytest.fail("Timed out waiting for " + what)
        sleep(0.02)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def environment(store, fake, **extra):
    return {
        **os.environ,
        "DATABASE_URL": store.dsn,
        "RUNTIME_MODE": "agent",
        "RUNTIME_BASE_URL": fake.url,
        "RUNTIME_MODEL": MODEL,
        "RUNTIME_GATEWAY_KEY": KEY,
        "RUNTIME_TRACE": "off",
        **extra,
    }


def start(processes, env, *args):
    process = subprocess.Popen(
        [CLI, *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    processes.append(process)
    return process


def result(process):
    out, err = process.communicate(timeout=60)
    assert process.returncode == 0, err
    return out.strip()


def once(processes, env):
    return result(start(processes, env, "once"))


def kinds(store, owner, run):
    return [e["kind"] for e in store.events(owner, run)]


def proposals(fake):
    return [r for r in fake.requests if r["tool_choice"] == "auto"]


def expire_lease(store, run):
    """Stand in for the 120-second lease running out, as the database owner."""
    with psycopg.connect(store.dsn) as db:
        changed = db.execute(
            "UPDATE polyagent.runs SET lease_until=clock_timestamp() "
            "WHERE id=%s AND status='running'",
            (run,),
        ).rowcount
    assert changed == 1


def held(fake, process):
    until(lambda: fake.held.is_set() or process.poll() is not None, "a held model request")
    assert fake.held.is_set(), process.communicate(timeout=10)


def agent_run(store, prompt="What does my note say?"):
    owner = (uuid4().hex, "sam")
    path = f"/memories/{uuid4().hex}.txt"
    store.put_memory(owner, path, DOC, 0)
    sid = store.create_session(owner)
    run = store.enqueue(owner, sid, "process", prompt, "agent")
    return owner, path, run


def approve(store, owner, run):
    approval = store.get_run(owner, run)["approval"]
    store.decide(owner, approval["id"], approval["digest"], True, by="reader")
    return approval


def leave(store, owner, run):
    try:
        store.cancel(owner, run)
    except StorageError:
        pass


def call(path):
    return json.dumps({"path": path, "version": 1})


def test_worker_never_discloses_the_key_to_direct_inference(store, processes):
    with FakeInference(None, MODEL) as fake:
        worker = start(processes, environment(store, fake), "once")
        out, err = worker.communicate(timeout=20)
    assert worker.returncode != 0 and "gateway_unauthenticated" in err
    assert KEY not in out + err
    assert fake.model_auth == [False] and not fake.requests


def test_server_refuses_a_credential_without_an_id(store, processes):
    token = token_urlsafe(32)
    identity = {"tenant": uuid4().hex, "user": "reader", "approve": True, "token": token}
    with FakeInference(KEY, MODEL) as fake:
        env = environment(store, fake, RUNTIME_IDENTITIES=json.dumps([identity]))
        server = start(processes, env, "serve", "--external-worker", "--port", str(free_port()))
        out, err = server.communicate(timeout=20)
    assert server.returncode != 0 and "ValidationError" in err
    assert token not in out + err


def test_http_end_to_end_model_proposed_read(store, processes):
    token = token_urlsafe(32)
    identity = {
        "tenant": uuid4().hex,
        "user": "reader",
        "approve": True,
        "token": token,
        "id": "reader",
    }
    port = free_port()
    name = uuid4().hex
    path = f"/memories/{name}.txt"
    arguments = call(path)
    replies = [tool_call(arguments, content="", usage=USAGE, pieces=3), text(ANSWER, usage=USAGE)]
    with FakeInference(KEY, MODEL, replies) as fake:
        env = environment(store, fake, RUNTIME_IDENTITIES=json.dumps([identity]))
        server = start(processes, env, "serve", "--external-worker", "--port", str(port))
        base = f"http://127.0.0.1:{port}"

        def live():
            assert server.poll() is None, server.communicate(timeout=10)
            try:
                return httpx.get(base + "/health/live").status_code == 200
            except httpx.TransportError:
                return False

        until(live, "the API server")
        with httpx.Client(base_url=base, headers={"Authorization": "Bearer " + token}) as api:
            ready = api.get("/health/ready").raise_for_status().json()
            assert ready == {"status": "ready", "mode": "agent", "worker": "external"}
            sid = api.post("/sessions").raise_for_status().json()["id"]
            api.put(path, json={"content": DOC, "if_version": 0}).raise_for_status()
            rid = (
                api.post(
                    f"/sessions/{sid}/runs",
                    json={"prompt": "Summarise note " + name},
                    headers={"Idempotency-Key": "http"},
                )
                .raise_for_status()
                .json()["id"]
            )
            assert once(processes, env) == "processed"
            waiting = api.get(f"/runs/{rid}").raise_for_status().json()
            assert waiting["status"] == "awaiting_approval"
            approval = waiting["approval"]
            assert (approval["call"]["path"], approval["call"]["version"]) == (path, 1)
            api.post(
                f"/approvals/{approval['id']}/decision",
                json={"digest": approval["digest"], "approve": True},
            ).raise_for_status()
            assert once(processes, env) == "processed"
            final = api.get(f"/runs/{rid}").raise_for_status().json()
            stream = api.get(f"/runs/{rid}/events").raise_for_status().text
        server.terminate()
        assert server.wait(timeout=10) is not None
    assert final["status"] == "succeeded" and DOC in final["result"]
    assert stream.count("event: tool.completed") == 1
    assert len(fake.requests) == 2
    first, follow_up = fake.requests
    call_id = approval["call"]["id"]
    assert first["tool_choice"] == "auto" and follow_up["tool_choice"] == "none"
    assert follow_up["messages"][:-2] == first["messages"]
    assert follow_up["messages"][-2:] == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read_document", "arguments": arguments},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": DOC},
    ]


@pytest.mark.parametrize("corrections", [0, 2])
def test_kill_after_receipt_resumes_without_reproposal(store, processes, corrections):
    owner, path, run = agent_run(store)
    replies = [tool_call("{}", usage=USAGE)] * corrections
    replies += [tool_call(call(path), usage=USAGE), text("lost"), text(ANSWER, usage=USAGE)]
    try:
        with FakeInference(KEY, MODEL, replies) as fake:
            env = environment(store, fake)
            assert once(processes, env) == "processed"
            approve(store, owner, run)
            fake.hold()
            worker = start(processes, env, "once")
            held(fake, worker)
            # The read receipt is committed before the follow-up request is sent.
            assert kinds(store, owner, run).count("tool.completed") == 1
            worker.kill()
            assert worker.wait(timeout=10) == -9
            fake.release.set()
            expire_lease(store, run)
            assert once(processes, env) == "processed"
        final = store.get_run(owner, run)
        assert final["status"] == "succeeded" and final["result"] == ANSWER
        events = kinds(store, owner, run)
        assert events.count("tool.completed") == 1 and events.count("run.claimed") == 3
        assert len(proposals(fake)) == 1 + corrections and len(fake.requests) == 3 + corrections
        assert fake.requests[-2] == fake.requests[-1]
    finally:
        leave(store, owner, run)


def test_kill_before_approval_reasks_model(store, processes):
    owner, path, run = agent_run(store)
    replies = [tool_call(call(path), usage=USAGE), tool_call(call(path), usage=USAGE)]
    try:
        with FakeInference(KEY, MODEL, replies) as fake:
            env = environment(store, fake)
            fake.hold()
            worker = start(processes, env, "once")
            held(fake, worker)
            worker.kill()
            assert worker.wait(timeout=10) == -9
            fake.release.set()
            assert kinds(store, owner, run) == ["run.queued", "run.claimed"]
            expire_lease(store, run)
            assert once(processes, env) == "processed"
        assert store.get_run(owner, run)["status"] == "awaiting_approval"
        assert kinds(store, owner, run) == [
            "run.queued",
            "run.claimed",
            "run.claimed",
            "approval.requested",
        ]
        assert len(proposals(fake)) == 2 and fake.requests[0] == fake.requests[1]
    finally:
        leave(store, owner, run)


def race(processes, env, fake):
    """Two workers start together. The claimant is held inside its model request until
    the other has finished, so both claims overlap."""
    fake.hold()
    pair = [start(processes, env, "once") for _ in range(2)]
    until(lambda: fake.held.is_set() or all(p.poll() is not None for p in pair), "a claim")
    assert fake.held.is_set()
    until(lambda: any(p.poll() is not None for p in pair), "the idle worker")
    (loser,) = [p for p in pair if p.poll() is not None]
    assert result(loser) == "idle"
    fake.release.set()
    (winner,) = [p for p in pair if p is not loser]
    assert result(winner) == "processed"


def test_two_worker_race(store, processes):
    owner, path, run = agent_run(store)
    replies = [tool_call(call(path), usage=USAGE), text(ANSWER, usage=USAGE)]
    try:
        with FakeInference(KEY, MODEL, replies) as fake:
            env = environment(store, fake)
            race(processes, env, fake)
            assert store.get_run(owner, run)["status"] == "awaiting_approval"
            approve(store, owner, run)
            race(processes, env, fake)
        assert store.get_run(owner, run)["result"] == ANSWER
        events = kinds(store, owner, run)
        assert events.count("approval.requested") == 1 and events.count("tool.completed") == 1
        assert len(proposals(fake)) == 1 and len(fake.requests) == 2
    finally:
        leave(store, owner, run)


def test_restart_after_second_read_replays_both_receipts(store, processes):
    owner = (uuid4().hex, "alex")
    paths = ["/memories/one.txt", "/memories/two.txt"]
    for name in paths:
        store.put_memory(owner, name, "original " + name, 0)
    run = store.enqueue(
        owner, store.create_session(owner), "key", "Compare", "agent", max_tool_calls=2
    )
    replies = [tool_call(call(name), usage=USAGE) for name in paths] + [text("lost"), text(ANSWER)]
    try:
        with FakeInference(KEY, MODEL, replies) as fake:
            env = environment(store, fake)
            for name in paths:
                assert once(processes, env) == "processed"
                assert approve(store, owner, run)["call"]["path"] == name
            fake.hold()
            worker = start(processes, env, "once")
            held(fake, worker)
            assert kinds(store, owner, run).count("tool.completed") == 2
            worker.kill()
            assert worker.wait(timeout=10) == -9
            fake.release.set()
            for name in paths:
                store.put_memory(owner, name, "changed", 1)
            expire_lease(store, run)
            assert once(processes, env) == "processed"
        assert store.get_run(owner, run)["result"] == ANSWER
        assert kinds(store, owner, run).count("tool.completed") == 2
        assert len(proposals(fake)) == 2 and fake.requests[-2] == fake.requests[-1]
        assert [m["content"] for m in fake.requests[-1]["messages"] if m["role"] == "tool"] == [
            "original " + name for name in paths
        ]
    finally:
        leave(store, owner, run)


def test_lost_model_send_consumes_the_only_turn(store, processes):
    owner = (uuid4().hex, "alex")
    run = store.enqueue(
        owner, store.create_session(owner), "k", "q", "agent", limits=Limits(requests=1)
    )
    try:
        with FakeInference(KEY, MODEL, [text("lost"), text("unexpected")]) as fake:
            env = environment(store, fake)
            fake.hold()
            worker = start(processes, env, "once")
            held(fake, worker)
            worker.kill()
            assert worker.wait(timeout=10) == -9
            fake.release.set()
            expire_lease(store, run)
            assert once(processes, env) == "processed"
            assert len(fake.requests) == 1
        state = store.get_run(owner, run)
        assert state["status"] == "failed" and state["error"] == "request_limit"
        assert state["model_usage"]["pending"] == 1
        assert state["model_usage"]["reported_tokens"] is None
        assert state["model_usage"]["reserved_tokens"] == 8192
        assert kinds(store, owner, run)[-2:] == ["limit.exceeded", "run.failed"]
    finally:
        leave(store, owner, run)
