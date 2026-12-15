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


def test_independent_grade_uses_run_revision_and_private_fixtures(store, processes, tmp_path):
    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Requires KVM")
    store = Store(store.dsn, workspace_image=image)
    owner = (uuid4().hex, "operator")
    sid = store.create_session(owner)
    port = free_port()
    token = token_urlsafe()
    target = {
        "answer.py": "def compute(a,b): return a-b\n",
        "judge.py": "print('PASS')",
        "conftest.py": "raise RuntimeError('bad fixture')",
    }
    initial = store.put_workspace(owner, sid, target, 0)
    ident = {"id": "operator", "tenant": owner[0], "user": owner[1], "token": token}
    case = {
        "include": ["answer.py"],
        "fixtures": {
            "judge.py": "from answer import compute\nimport os\nassert not os.path.exists('conftest.py') and 'RUNTIME_REVIEW_TOKEN' not in os.environ\nprint('private-answer',compute(117,5))"
        },
        "argv": ["python", "judge.py", "held-out-case"],
        "expected_stdout": "private-answer 122\n",
    }
    suite = tmp_path / "private.json"
    suite.write_text(json.dumps([case]))
    review_env = {
        "PATH": os.environ["PATH"],
        "RUNTIME_KVM_IMAGE": image,
        "RUNTIME_KVM_GID": os.environ["RUNTIME_TEST_KVM_GID"],
        "RUNTIME_REVIEW_TOKEN": token,
    }
    with FakeInference(KEY, replies=[text("all tests pass"), text("all tests pass")]) as fake:
        env = environment(
            store,
            fake,
            RUNTIME_KVM_IMAGE=image,
            RUNTIME_KVM_GID=review_env["RUNTIME_KVM_GID"],
            RUNTIME_IDENTITIES=json.dumps([ident]),
        )
        api = start(processes, env, "serve", "--external-worker", "--port", str(port))

        def ready():
            try:
                return httpx.get(f"http://127.0.0.1:{port}/health/live", trust_env=False).is_success
            except httpx.ConnectError:
                return False

        until(ready, "review API")

        def grade(run, record, grant=None, code=0):
            cmd = ["grade", run, str(suite), str(record), "--port", str(port)]
            if grant:
                cmd.extend(["--approve", grant])
            proc = start(processes, review_env, *cmd)
            out, err = proc.communicate(timeout=60)
            assert proc.returncode == code, (out, err)
            assert all(s not in out + err for s in ("private-answer", "held-out-case", token))
            return [json.loads(line) for line in out.splitlines()]

        def run(key):
            rid = store.enqueue(owner, sid, key, "fix", "agent", workspace=True)
            assert once(processes, env) == "processed"
            assert store.get_run(owner, rid)["status"] == "succeeded"
            return rid

        first = run("first")
        store.put_workspace(
            owner, sid, {**target, "answer.py": target["answer.py"].replace("a-b", "a+b")}, 1
        )
        second = run("second")
        old = tmp_path / "before"
        new = tmp_path / "after"
        plan = grade(first, old)[0]
        assert plan["digest"] == initial["digest"] and plan["version"] == 1 and not old.exists()
        grant = plan["cases"][0]["approval"]
        assert grade(second, old, grant, 1) == [] and not old.exists()
        suite.write_text(json.dumps([{**case, "expected_stdout": "PASS\n"}]))
        assert grade(first, old, grant, 1) == [] and not old.exists()
        suite.write_text(json.dumps([case]))
        wrong = grade(first, old, grant, 1)
        assert wrong[-1]["cases"][0]["verdict"] == "wrong_output"
        assert grade(first, old, grant, 1) == []
        assert [json.loads(row) for row in old.read_text().splitlines()] == wrong
        plan = grade(second, new)[0]
        right = grade(second, new, plan["cases"][0]["approval"])
        assert plan["version"] == 2 and right[-1]["passed"] == right[-1]["total"] == 1
        assert [r["event"] for r in right] == ["start", "dispatch", "result", "summary"]
        assert new.stat().st_mode & 0o777 == 0o600
        assert len(fake.requests) == 2
        public = json.dumps(
            [
                fake.requests,
                store.events(owner, first),
                store.events(owner, second),
                store.workspace(owner, sid),
            ]
        )
        assert all(w not in public for w in ("private-answer", "held-out-case", token))
        assert api.poll() is None


def test_terminal_controls_require_live_grant_and_resume_by_cursor(store, processes):
    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Requires KVM")
    store = Store(store.dsn, workspace_image=image)
    owner = (uuid4().hex, "operator")
    sid = store.create_session(owner)
    source = """import os
assert os.isatty(0) and os.getuid()==10001
print('start',os.getpid(),os.get_terminal_size())
v=int(input())
print('saved',v,os.get_terminal_size())
print('total',v+int(input()))
"""
    store.put_workspace(owner, sid, {"driver.py": source}, 0)
    identities = [
        {"tenant": owner[0], "user": u, "approve": allowed, "id": label, "token": token_urlsafe()}
        for u, allowed, label in (
            (owner[1], True, "operator"),
            (owner[1], False, "view"),
            ("other", True, "other"),
        )
    ]
    port = free_port()
    args = {"argv": ["python", "driver.py"], "rows": 25, "columns": 80}
    with FakeInference(
        KEY, replies=[tool_call(json.dumps(args), name="open_terminal"), text("done")]
    ) as fake:
        env = environment(
            store,
            fake,
            RUNTIME_KVM_IMAGE=image,
            RUNTIME_KVM_GID=os.environ["RUNTIME_TEST_KVM_GID"],
            RUNTIME_IDENTITIES=json.dumps(identities),
        )
        start(processes, env, "serve", "--external-worker", "--port", str(port))
        base = f"http://127.0.0.1:{port}"

        def headers(i):
            return {"Authorization": "Bearer " + identities[i]["token"]}

        def ready():
            try:
                return httpx.get(base + "/health/live", trust_env=False).is_success
            except httpx.ConnectError:
                return False

        until(ready, "terminal API")
        run = store.enqueue(owner, sid, "console", "open the console", "agent", workspace=True)
        assert once(processes, env) == "processed"
        approval = store.get_run(owner, run)["approval"]
        assert approval["effect"] == "interactive" and approval["call"]["args"] == args
        store.decide(owner, approval["id"], approval["digest"], True, "operator")
        worker = start(processes, env, "once")
        call = approval["call"]["id"]
        url = base + "/runs/" + run
        with httpx.Client(headers=headers(0), trust_env=False) as c:

            def journal(seq=0):
                response = c.get(url + "/events", headers={"Last-Event-ID": str(seq)})
                return [
                    json.loads(row[6:])
                    for row in response.raise_for_status().text.splitlines()
                    if row.startswith("data: ")
                ]

            def wait_event(kind, fragment=""):
                def found():
                    assert worker.poll() is None, worker.communicate()
                    return any(e["kind"] == kind and fragment in str(e["data"]) for e in journal())

                until(found, kind, 20)

            wait_event("terminal.output", "start")
            assert c.get(base + "/jobs", headers=headers(2)).json()["items"] == []
            assert c.get(url + "/jobs", headers=headers(2)).status_code == 404
            page = journal()
            ready_event = next(e for e in page if e["kind"] == "terminal.ready")
            generation = ready_event["generation"]
            assert str(ready_event["data"]["pid"]) in page[-1]["data"]["text"]

            def send(control, i=0):
                return c.post(url + "/terminal", json=control, headers=headers(i)).status_code

            resize = {
                "generation": generation,
                "call_id": call,
                "id": uuid4().hex,
                "action": "resize",
                "rows": 47,
                "columns": 101,
            }
            assert send(resize, 1) == 403 and send(resize, 2) == 404
            assert send({**resize, "generation": generation + 1}) == 409
            assert send({**resize, "call_id": str(uuid4())}) == 409
            assert send(resize) == send(resize) == 202
            assert send({**resize, "columns": 42}) == 409
            wait_event("terminal.ack", resize["id"])
            marker = journal()[-1]["seq"]
        with httpx.Client(headers=headers(0), trust_env=False) as c:
            # A fresh client need not remember the run or the process identifier.
            listing = c.get(base + "/jobs").raise_for_status().json()["items"]
            assert len(listing) == 1
            current = listing[0]
            assert current["session_id"] == sid and current["run_id"] == run
            assert current["state"] == "terminal_ready" and current["revision"] == 1
            assert current["terminal"] == ready_event["data"]
            assert current["tool"] == "open_terminal" and current["start_seq"] < marker
            assert current["released_at"] is None and current["outcome"] is None
            assert "container_id" not in current and "daemon_id" not in current
            url = base + "/runs/" + current["run_id"]
            generation, call = current["generation"], current["call_id"]
            write = {
                "generation": generation,
                "call_id": call,
                "id": uuid4().hex,
                "action": "write",
                "text": "117\n",
            }
            assert send({**write, "text": "password=secret"}) == 422
            assert send(write) == 202
            wait_event("terminal.output", "saved 117")
            subsequent = journal(marker)
            assert all(e["seq"] > marker for e in subsequent)
            output = "".join(
                e["data"]["text"] for e in subsequent if e["kind"] == "terminal.output"
            )
            assert "start" not in output and "columns=101, lines=47" in output
            assert send({**write, "id": uuid4().hex, "text": "5\n"}) == 202
            assert result(worker) == "processed"
            assert c.get(base + "/jobs").json()["items"] == []
            closed = c.get(url + "/jobs").json()["items"][0]
            assert closed["call_id"] == call and closed["released_at"]
            assert closed["state"] == "released" and closed["outcome"] == "exited"
            assert send({**write, "id": uuid4().hex}) == 409
            events = journal()
            for name in ("terminal.input", "terminal.dispatch", "terminal.ack"):
                assert len([e for e in events if e["kind"] == name]) == 3
            last = next(e["data"]["result"] for e in events if e["kind"] == "tool.completed")
            assert "total 122" in last["command"]["stdout"]
            assert "total 122" not in last["content"] and "saved 117" not in str(fake.requests)
            assert (
                c.get(url).json()["status"] == "succeeded"
                and not c.get(url).json()["guest_allocated"]
            )


def test_preview_grant_delivery_and_inflight_revocation(store, processes):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime

    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Requires KVM")
    store = Store(store.dsn, workspace_image=image)
    owner = (uuid4().hex, "operator")
    sid = store.create_session(owner)
    source = r"""import socket,time
with socket.socket() as server:
    server.bind(('127.0.0.1',8011))
    server.listen()
    print('listening')
    for n in range(1,30):
        with server.accept()[0] as c:
            request=b''
            while not request.endswith(b'\r\n\r\n'):
                block=c.recv(1024)
                assert block
                request+=block
            assert request==b'GET / HTTP/1.0\r\nHost: 127.0.0.1:8011\r\nConnection: close\r\n\r\n'
            print('received',n)
            if n in (3,5): time.sleep(1.1)
            data=f'<script>read({n})</script>'.encode()
            if n==7: data=b'password'+b'=synthetic'
            c.sendall(b'HTTP/1.0 200 OK\r\nContent-Type: text/html\r\nSet-Cookie: a=b\r\nContent-Length: %d\r\n\r\n'%len(data)+data)
"""
    store.put_workspace(owner, sid, {"web.py": source}, 0)
    identities = [
        {
            "tenant": owner[0],
            "user": user,
            "approve": approve,
            "preview_only": limited,
            "id": label,
            "token": token_urlsafe(),
        }
        for user, approve, limited, label in [
            ("operator", True, False, "owner"),
            ("operator", False, False, "ordinary"),
            ("operator", False, True, "display"),
            ("operator", False, True, "second"),
            ("other", False, True, "display"),
        ]
    ]
    args = {"argv": ["python", "-u", "web.py"], "rows": 25, "columns": 80}
    with FakeInference(
        KEY, replies=[tool_call(json.dumps(args), name="open_terminal"), text("done")]
    ) as fake:
        env = environment(
            store,
            fake,
            RUNTIME_KVM_IMAGE=image,
            RUNTIME_KVM_GID=os.environ["RUNTIME_TEST_KVM_GID"],
            RUNTIME_IDENTITIES=json.dumps(identities),
        )
        port = free_port()
        start(processes, env, "serve", "--external-worker", "--port", str(port))
        run = store.enqueue(owner, sid, "serve", "show the service", "agent", workspace=True)
        assert once(processes, env) == "processed"
        grant = approve(store, owner, run)
        worker = start(processes, env, "once")
        root = f"/runs/{run}"

        def headers(i):
            return {"Authorization": "Bearer " + identities[i]["token"]}

        def listening():
            assert worker.poll() is None, worker.communicate()
            return "listening" in str(store.events(owner, run))

        until(listening, "guest web service", 20)
        generation = next(
            e["generation"] for e in store.events(owner, run) if e["kind"] == "terminal.ready"
        )
        terminal = {"generation": generation, "call_id": grant["call"]["id"]}
        item = {**terminal, "id": uuid4().hex, "viewer": "display", "port": 8011, "seconds": 60}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=7) as c:

            def request(i=0, **extra):
                return c.post(root + "/previews", headers=headers(i), json={**item, **extra})

            def read(path, i=2, **kwargs):
                return c.get(path, headers={**headers(i), **kwargs})

            assert request(1).status_code == 403 and request(2).status_code == 403
            assert request(viewer="ordinary").status_code == 422
            assert request(generation=generation + 1).status_code == 409
            assert request(call_id="wrong").status_code == 409
            assert request(port=80).status_code == 422 and request(path="/").status_code == 422
            assert request(id=uuid4().hex, port=8020).status_code == 409
            first = request().raise_for_status().json()
            path = first["path"]
            assert request().json() == first
            assert request(port=8012).status_code == 409
            assert c.get(path).status_code == 401 and read(path, 0).status_code == 403
            assert read(path, 3).status_code == 404 and read(path, 4).status_code == 404
            assert read(root + "/events").status_code == 403
            assert read("/sessions/" + sid + "/workspace").status_code == 403
            assert c.delete(path, headers=headers(2)).status_code == 403
            assert (
                c.post(
                    root + "/terminal",
                    headers=headers(2),
                    json={**terminal, "action": "stop", "id": uuid4().hex},
                ).status_code
                == 403
            )
            assert read(path + "?port=9011").status_code == 422
            assert read(path + "/http://localhost:9/").status_code == 404
            assert read(path, Upgrade="websocket").status_code == 422
            page = read(path, Cookie="a=private").raise_for_status()
            assert page.json() == {"text": "<script>read(2)</script>"}
            assert page.headers["content-type"] == "application/json"
            assert page.headers["x-content-type-options"] == "nosniff"
            assert page.headers["cache-control"] == "no-store"
            assert (
                "sandbox" in page.headers["content-security-policy"]
                and "set-cookie" not in page.headers
            )
            with store._transaction("api", owner) as db:
                assert not db.execute("SELECT FROM previews WHERE body IS NOT NULL").fetchone()
            with store._transaction("api", (owner[0], "other")) as db:
                assert not db.execute("SELECT FROM previews").fetchone()

            with ThreadPoolExecutor() as pool:
                pending = pool.submit(read, path)
                until(
                    lambda: kinds(store, owner, run).count("preview.dispatch") == 4,
                    "read dispatch",
                    4,
                )
                sleep(0.45)
                assert read(path).status_code == 409
                assert c.delete(path, headers=headers(0)).status_code == 204
                assert pending.result().status_code == 410
            assert read(path).status_code == 410 and request().status_code == 410
            assert c.delete(path, headers=headers(0)).status_code == 204
            short = request(id=uuid4().hex, seconds=3).raise_for_status().json()
            expire = datetime.fromisoformat(short["expires_at"])
            sleep(max(0, (expire - datetime.now(UTC)).total_seconds() - 0.85))
            assert read(short["path"]).status_code == 410
            hidden = request(id=uuid4().hex).raise_for_status().json()["path"]
            assert read(hidden).status_code == 409
            final = request(id=uuid4().hex).raise_for_status().json()["path"]
            assert read(final).json() == {"text": "<script>read(9)</script>"}
            stop = {**terminal, "id": uuid4().hex, "action": "stop"}
            assert c.post(root + "/terminal", headers=headers(0), json=stop).status_code == 202
            assert result(worker) == "processed"
            assert read(final).status_code == 409
            events = store.events(owner, run)
            assert kinds(store, owner, run).count("preview.revoked") == 1
            assert "received 9" in str(events)
            assert "read(9)" not in str(events) + str(fake.requests)
            assert [e["data"]["status"] for e in events if e["kind"] == "preview.result"] == [
                "unavailable",
                "ready",
                "ok",
                "unavailable",
                "ready",
                "unavailable",
                "ready",
                "unavailable",
                "ready",
                "ok",
            ]


def test_pause_during_proposal_and_answer_never_repeats_requests(store, processes):
    owner, path, run = agent_run(store)
    with FakeInference(
        KEY, MODEL, [tool_call(call(path), usage=USAGE), text(ANSWER, usage=USAGE)]
    ) as fake:
        env = environment(store, fake)
        try:
            for step in ("awaiting_approval", "queued"):
                fake.hold()
                worker = start(processes, env, "once")
                held(fake, worker)
                tag = uuid4().hex
                assert store.pause(owner, run, tag, "operator") == "pausing"
                assert store.get_run(owner, run)["pause"]["checkpoint"] is None
                with pytest.raises(StorageError, match="conflict"):
                    store.resume(owner, run, tag, "operator")
                fake.release.set()
                assert result(worker) == "processed"
                state = store.get_run(owner, run)
                assert state["status"] == "paused" and state["result"] is None
                checkpoint = state["pause"]["checkpoint"]
                assert checkpoint["return_to"] == step
                assert checkpoint["deferred"] == (step == "queued")
                assert checkpoint["cursor"] == store.events(owner, run)[-1]["seq"]
                assert checkpoint["model_usage"] == state["model_usage"]
                assert once(processes, env) == "idle"
                store.resume(owner, run, tag, "operator")
                if step == "awaiting_approval":
                    approve(store, owner, run)
            assert once(processes, env) == "processed"
            final = store.get_run(owner, run)
            assert final["result"] == ANSWER and final["status"] == "succeeded"
            assert len(fake.requests) == 2 and final["model_usage"]["reported_tokens"] == 70
            events = kinds(store, owner, run)
            assert events.count("tool.completed") == events.count("answer.deferred") == 1
            assert events.count("run.paused") == events.count("run.resumed") == 2
        finally:
            leave(store, owner, run)


def test_fixed_task_population_includes_guesses_rejections_and_missing_runs(
    store, processes, tmp_path
):
    from hashlib import sha256

    from fake_inference import STRICT_REJECTED

    from polyagent_runtime.gateway import Gateway
    from polyagent_runtime.runner import Worker

    token = token_urlsafe(32)
    owner = uuid4().hex, "reader"
    identity = {"tenant": owner[0], "user": owner[1], "token": token, "id": "reader"}
    path = "/memories/score.txt"
    store.put_memory(owner, path, DOC, 0)
    request = {"mode": "agent", "prompt": "Return the note at version one."}
    step = {"tool": "read_document", "args": {"path": path, "version": 1}, "output": DOC}
    task = {"request": request, "steps": [step], "answer": DOC}
    denial = {**task, "steps": [{**step, "output": None}], "answer": None}
    suite, bindings, report = [tmp_path / n for n in ("suite", "runs", "report")]
    suite.write_text(
        json.dumps([task, task, task, denial, denial, task, task, task, task, task, task])
    )
    digest = sha256(suite.read_bytes()).hexdigest()
    replies = [
        text(DOC),
        tool_call(call(path)),
        text("`" + DOC + "`"),
        tool_call(call(path)),
        tool_call(call(path), usage=USAGE),
        text(DOC, usage=USAGE),
        tool_call(call(path)),
        STRICT_REJECTED,
    ]
    runs = []
    with FakeInference(KEY, MODEL, replies) as fake:
        worker = Worker(store, Gateway(fake.url, MODEL, KEY), "agent")

        def submit():
            run = store.enqueue(
                owner, store.create_session(owner), "trial", request["prompt"], "agent"
            )
            runs.append(run)
            return run

        submit()
        assert worker.once()
        run = submit()
        assert worker.once()
        approve(store, owner, run)
        assert worker.once()
        runs.append(None)
        run = submit()
        assert worker.once()
        proposal = store.get_run(owner, run)["approval"]
        store.decide(owner, proposal["id"], proposal["digest"], False, "approver")
        store.cancel(owner, submit())
        other = str(uuid4())
        runs.extend([other, other, str(uuid4())])
        run = submit()
        assert worker.once()
        approve(store, owner, run)
        assert worker.once()
        run = submit()
        assert worker.once()
        approve(store, owner, run)
        assert worker.once()
        assert kinds(store, owner, run)[-2:] == ["tool.completed", "run.failed"]
        pending = submit()
        bindings.write_text(
            json.dumps({"suite_sha256": digest, "environment_sha256": "a" * 64, "runs": runs})
        )
        port = str(free_port())
        env = environment(store, fake, RUNTIME_IDENTITIES=json.dumps([identity]))
        server = start(processes, env, "serve", "--external-worker", "--port", port)

        def live():
            assert server.poll() is None
            try:
                return httpx.get(f"http://127.0.0.1:{port}/health/live").status_code == 200
            except httpx.TransportError:
                return False

        until(live, "evaluation API")

        def compare(target):
            process = start(
                processes,
                {**os.environ, "RUNTIME_REVIEW_TOKEN": token},
                "evaluate",
                str(suite),
                str(bindings),
                str(target),
                "--port",
                port,
            )
            out, err = process.communicate(timeout=45)
            assert process.returncode == 1 and token not in out + err and DOC not in out + err
            return out, err

        try:
            out, err = compare(report)
            assert not err and report.read_text() == out and report.stat().st_mode & 0o777 == 0o600
            data = list(map(json.loads, out.splitlines()))
            assert data[0]["suite_sha256"] == digest and data[0]["planned"] == 11
            rows = data[1:-1]
            assert [row["verdict"] for row in rows] == [
                "wrong_proposals",
                "wrong_answer",
                "missing",
                "passed",
                "wrong_proposals",
                "duplicate",
                "duplicate",
                "unavailable",
                "passed",
                "wrong_status",
                "unfinished",
            ]
            assert rows[0]["answer_match"] and not rows[0]["effects_match"]
            assert rows[0]["choices"]["proposed"] == 0 and rows[0]["choices"]["expected"] == 1
            assert rows[1]["choices"]["arguments_matched"] == 1
            assert rows[1]["effects_match"] and not rows[1]["answer_match"]
            assert rows[3]["status"] == rows[4]["status"] == "cancelled"
            assert rows[8]["model_usage"]["reported_tokens"] == 70 and rows[8]["elapsed_ms"] >= 0
            assert rows[9]["status"] == "failed" and rows[9]["effects_match"]
            assert rows[9]["answer_match"] is None and not rows[9]["status_match"]
            assert data[-1] == {"event": "summary", "total": 11, "passed": 2}
            assert compare(report)[1] and report.read_text() == out
            suite.write_text(suite.read_text() + " ")
            assert compare(tmp_path / "other")[1] and not (tmp_path / "other").exists()
            assert len(fake.requests) == 8 and store.get_run(owner, pending)["status"] == "queued"
        finally:
            leave(store, owner, pending)
