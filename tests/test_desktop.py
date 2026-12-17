"""PostgreSQL, API and agent loop with a synthetic device and scripted inference."""

import json
import os
from secrets import token_urlsafe
from uuid import uuid4

import psycopg
import pytest
from fake_inference import FakeInference, text
from fastapi.testclient import TestClient
from test_workspace import KEY, scripted

from polyagent_runtime import desktop
from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import StorageError, Store


@pytest.fixture
def device():
    return desktop.Device(
        tenant=uuid4().hex,
        user="operator",
        requester="client",
        approver="review",
        device="panel",
        instance="1" * 64,
        application="counter",
        window=25,
        revision="fixed",
        socket="/run/devices/panel",
        screens={"ready": "a" * 64, "edited": "b" * 64, "saved": "c" * 64},
        controls={
            "edit": {"source": "ready", "target": "edited", "event": {"key": "a"}},
            "save": {"source": "edited", "target": "saved", "event": {"x": 100, "y": 130}},
        },
    )


@pytest.fixture
def store(device):
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires an isolated PostgreSQL test database")
    store = Store(dsn, devices=(device,))
    store.migrate()
    owner = device.tenant, device.user
    yield store
    with store._transaction("api", owner) as db:
        pending = db.execute(
            "select id from runs where status in ('queued','running','awaiting_approval')"
        ).fetchall()
    for row in pending:
        store.cancel(owner, row["id"])


def frame(n=0):
    return {"serial": n, "window": 25, "held": False, "sha256": "abc"[n] * 64}


def receipt(request, n):
    after = frame(n)
    return {
        "operation": desktop.digest(request),
        "instance": "1" * 64,
        "before": request["before"] or after,
        "after": after,
        "current": after,
    }


@pytest.mark.parametrize(
    "field",
    ["held", "window", "serial", "sha256", "operation", "instance", "before", "extra", "current"],
)
def test_no_receipt_for_another_target_or_effect(device, field):
    request = {"before": frame(), "control": "edit", "expected": "b" * 64, "approval": str(uuid4())}
    reply = receipt(request, 1)
    if field in frame():
        reply["after"] = {
            **frame(1),
            field: {"held": True, "window": 26, "serial": 2, "sha256": "c" * 64}[field],
        }
        reply["current"] = reply["after"]
    else:
        reply[field] = frame(2) if field in ("current", "before") else "2" * 64
    with pytest.raises(ValueError):
        desktop.verify(device, request, reply)


@pytest.mark.parametrize(
    "event",
    [
        {"key": "Return"},
        {"key": "A"},
        {"key": "a", "ctrl": True},
        {"x": -1, "y": 0},
        {"paste": "a"},
    ],
)
def test_no_free_input(device, event):
    with pytest.raises(ValueError):
        desktop.Control(source="ready", target="edited", event=event)


def test_agent_device_chain(store, device, monkeypatch):
    calls = []

    def send(route, request, *, lookup):
        assert route == device
        calls.append((request, lookup))
        control = request["control"]
        if control and control["target"] == "edited" and not lookup:
            raise ConnectionError
        return receipt(request, 0 if not control else 1 if control["target"] == "edited" else 2)

    monkeypatch.setattr(desktop, "exchange", send)
    people = [
        Principal(
            token=token_urlsafe(),
            tenant=device.tenant,
            user=device.user,
            id=key,
            approve=key != "client",
        )
        for key in ("client", "review", "other")
    ]
    auth = [{"Authorization": "Bearer " + p.token.get_secret_value()} for p in people]
    with FakeInference(KEY) as model:
        gateway = Gateway(model.url, "local-agent", KEY)
        app = create_app(store, people, gateway, mode="agent", embedded_worker=False)
        worker = Worker(store, gateway, "agent")
        with TestClient(app, headers=auth[0]) as api:
            path = "/sessions/" + api.post("/sessions", json={}).json()["id"] + "/runs"
            body = {"prompt": "press and save", "desktop": "panel", "max_tool_calls": 3}
            key = {"Idempotency-Key": "case"}
            assert api.post(path, json=body, headers={**key, **auth[1]}).status_code == 422
            rid = api.post(path, json=body, headers=key).raise_for_status().json()["id"]
            assert not Store(store.dsn).claim("other", 60, "agent")
            url = "/runs/" + rid
            model.replies.append(scripted("desktop_observe", {"target": "screen"}))
            for step, action in enumerate(("edit", "save", None)):
                assert worker.once()
                status = api.get(url).json()
                assert status["status"] == "awaiting_approval", status
                a = status["approval"]
                assert a["call"]["history"] == ["edit"][: max(0, step - 1)]
                assert a["call"]["display"] == device.scope()
                if step:
                    assert a["call"]["before"] == frame(step - 1)
                approve = "/approvals/" + a["id"] + "/decision"
                args = {"approve": True, "digest": a["digest"]}
                assert api.post(approve, json=args, headers=auth[2]).status_code == 403
                assert api.post(approve, json=args, headers=auth[1]).status_code == 204
                model.replies.append(
                    scripted("desktop_input", {"reference": a["id"], "action": action})
                    if action
                    else text("done")
                )
            assert worker.once()
            assert api.get(url).json()["result"] == "done"
            assert store.history((device.tenant, device.user), path.split("/")[2], "agent") == []
            assert [lookup for _, lookup in calls] == [False, False, True, False]
            assert calls[1][0] == calls[2][0]
            result = [
                e["data"]["result"]
                for e in store.events((device.tenant, device.user), rid)
                if e["kind"] == "tool.completed"
            ]
            assert [r["reconciled"] for r in result] == [False, True, False]
            assert result[-1]["after"] == frame(2)
            first, observed, edited, saved = model.requests
            assert "latest reference" not in first["messages"][-1]["content"]
            for request in (observed, edited, saved):
                hint = request["messages"][-1]
                assert hint["role"] == "user" and "Controls are options only" in hint["content"]
                assert ("latest reference" in hint["content"]) == (request is not saved)
            wire = json.dumps(model.requests)
            assert "edited" in wire and "saved" in wire and "read_document" not in wire
            for private in [
                *device.screens.values(),
                device.socket,
                device.instance,
                "workspace_browser",
                "window",
            ]:
                assert private not in wire


def test_scope_and_stale_control(store, device):
    owner = device.tenant, device.user
    sid = store.create_session(owner)
    for other in [{"workspace": True}, {"planning": True}, {"allow_questions": True}]:
        with pytest.raises(StorageError):
            store.enqueue(
                owner,
                sid,
                "key",
                "observe",
                "agent",
                desktop_name="panel",
                recipient="client",
                **other,
            )
    run = store.enqueue(
        owner, sid, "key", "observe", "agent", desktop_name="panel", recipient="client"
    )
    job = store.claim("worker", 60, "agent")
    for name, args in [
        ("desktop_input", {"reference": str(uuid4()), "action": "edit"}),
        ("workspace_list", {}),
    ]:
        with pytest.raises(StorageError):
            store.request_approval(
                run,
                job["generation"],
                {"id": "a", "name": name, "args": args, "policy": desktop.POLICY},
                30,
            )
    store.request_approval(
        run,
        job["generation"],
        {
            "id": "a",
            "name": "desktop_observe",
            "args": {"target": "screen"},
            "policy": desktop.POLICY,
        },
        30,
    )
    approval = store.get_run(owner, run)["approval"]
    changed = Store(store.dsn, devices=(device.model_copy(update={"window": 29}),))
    with pytest.raises(StorageError):
        changed.decide(owner, approval["id"], approval["digest"], True, "review")
    changed.decide(owner, approval["id"], approval["digest"], False, "review")
    assert store.get_run(owner, run)["status"] == "cancelled"


def test_crash_before_reply_queries_only(store, device, monkeypatch):
    owner = device.tenant, device.user
    run = store.enqueue(
        owner,
        store.create_session(owner),
        "x",
        "observe",
        "agent",
        desktop_name="panel",
        recipient="client",
    )
    job = store.claim("first", 60, "agent")
    store.request_approval(
        run,
        job["generation"],
        {
            "id": "o",
            "name": "desktop_observe",
            "args": {"target": "screen"},
            "policy": desktop.POLICY,
        },
        30,
    )
    approval = store.get_run(owner, run)["approval"]
    store.decide(owner, approval["id"], approval["digest"], True, "review")
    job = store.claim("second", 60, "agent")
    calls = []

    def lost(route, request, *, lookup):
        calls.append((request, lookup))
        if not lookup:
            raise SystemExit
        raise ConnectionError

    monkeypatch.setattr(desktop, "exchange", lost)
    with pytest.raises(SystemExit):
        store.execute_desktop(run, job["generation"], job["approved"])
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.runs SET lease_until=clock_timestamp() WHERE id=%s", (run,))
    new = store.claim("replacement", 60, "agent")
    with pytest.raises(StorageError, match="desktop_unresolved"):
        store.execute_desktop(run, new["generation"], new["approved"])
    assert calls == [(calls[0][0], False), (calls[0][0], True)]
    assert store.get_run(owner, run)["unconfirmed_command"]["approval_id"] == approval["id"]
