"""Service events and calendar recovery use the same approved run and result protocol."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from fake_inference import text, tool_call
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance  # noqa: F401
from test_channels import message, system  # noqa: F401
from test_workspace import scripted

from polyagent_runtime import channels
from polyagent_runtime.channels import (
    Event,
    History,
    Query,
    Receipt,
    Resolve,
    Retire,
    Schedule,
    tick,
)
from polyagent_runtime.storage import Store

START = int(datetime(2025, 11, 2, 5, 30, tzinfo=UTC).timestamp())


def plan(revision=1, missed="hold", **kwargs):
    return Schedule(
        kind="schedule",
        revision=revision,
        missed=missed,
        zone="America/New_York",
        start=START,
        interval=3600,
        count=4,
        grace=5,
        ttl=7200,
        prompt="read note.txt",
        **kwargs,
    )


@pytest.fixture
def service(system):  # noqa: F811
    _start, policy, device, _, _, store, _, _ = system
    device.caller.channel.service = "invoices"
    policy.subjects[0].channel = device.caller.channel
    store.install_policy(policy, 0)
    return system


def test_signed_service_event_expiry_and_inbox(service):
    start, _, device, other, _, store, fake, worker = service
    now = int(time.time())
    event = Event(
        kind="event", message="id-77", issued=now - 1, expires=now + 90, prompt="show status"
    )
    with TestClient(start()) as client:
        assert device.send(client, message()).status_code == 403
        assert other.send(client, event).status_code == 403
        assert other.send(client, plan()).status_code == 403
        expired = event.model_copy(update={"issued": now - 150, "expires": now - 100})
        assert device.send(client, expired).status_code == 410
        assert device.send(client, event.model_copy(update={"issued": now + 60})).status_code == 410
        assert not worker.once()
        ack = device.send(client, event).raise_for_status().json()
        assert device.send(client, event).json() == ack
        assert (
            device.send(client, event.model_copy(update={"prompt": "altered"})).status_code == 409
        )
        fake.replies[:] = [text("done")]
        assert worker.once() and not worker.once()
        assert len(fake.requests) == 1
        data = device.send(client, Query(message="id-77")).json()
        assert data["result"] == "done"
        receipt = Receipt(message="id-77", event_id=data["event_id"])
        for _ in range(2):
            assert device.send(client, receipt).json()["acknowledged"]
        assert device.send(client, event).json() == ack
        assert not worker.once()
        assert len(store.events(OWNER, ack["id"])) > 0


def test_text_service_without_tools(service):
    start, policy, device, other, _, store, fake, worker = service
    for label in policy.classes.values():
        label.tools = []
    store.install_policy(policy, 1)
    now = int(time.time())
    event = Event(kind="event", message="total", issued=now, expires=now + 90, prompt="42 * 7")
    with TestClient(start()) as client:
        device.send(client, event).raise_for_status()
        fake.replies[:] = [text("294"), tool_call('{"path":"/memories/a","version":1}')]
        assert worker.once()
        assert device.send(client, Query(message="total")).json()["result"] == "294"
        repeat = event.model_copy(update={"message": "unexpected"})
        run = device.send(client, repeat).raise_for_status().json()["id"]
        assert worker.once()
        assert store.get_run(OWNER, run)["status"] == "failed"
        assert len(fake.requests) == 2
        for request in fake.requests:
            instruction, prompt = request["messages"]
            assert instruction["role"] == "system" and "plain text" in instruction["content"]
            assert prompt == {"role": "user", "content": event.prompt}
            assert not {"tools", "parallel_tool_calls", "tool_choice"} & request.keys()
        attachment = event.model_copy(update={"message": "file", "files": {"a.txt": "7"}})
        direct = channels.Message(kind="direct", message="direct", prompt=event.prompt)
        for sender, item in [(device, attachment), (other, direct)]:
            run = sender.send(client, item).raise_for_status().json()["id"]
            assert worker.once()
            assert store.get_run(OWNER, run)["error"] == "policy_tools"
        assert len(fake.requests) == 2


def test_restart_dst_clock_reversal_and_review(service, monkeypatch):
    start, policy, device, _, reviewer, store, fake, worker = service
    request = plan(files={"note.txt": "512"})
    history = History(kind="history", revision=1)
    with TestClient(start()) as client:
        accepted = device.send(client, request).raise_for_status().json()
        assert device.send(client, request).json() == accepted
        assert device.send(client, plan()).status_code == 409
        assert device.send(client, plan(3)).status_code == 409
        bad = device.signed(request)
        bad["body"]["zone"] = "Asia/Seoul"
        assert (
            client.post(
                "/channel",
                headers={"Authorization": "Bearer " + device.caller.token.get_secret_value()},
                json=bad,
            ).status_code
            == 403
        )
    monkeypatch.setattr(channels, "_now", lambda db: START + 3600 + 30)

    def restart(_):
        return tick(Store(store.dsn, workspace_image=store.workspace_image))

    with ThreadPoolExecutor(2) as pool:
        reports = list(pool.map(restart, [0, 1]))
    assert sorted(r["held"] for r in reports) == [0, 2]
    assert not worker.once()
    with TestClient(start()) as client:
        initial = device.send(client, history).raise_for_status().json()
        assert [entry["decision"] for entry in initial] == ["held", "held", "pending", "pending"]
        assert [entry["local"] for entry in initial[:2]] == [
            "2025-11-02T01:30:00-04:00",
            "2025-11-02T01:30:00-05:00",
        ]
        assert initial[0]["message"] != initial[1]["message"]
        action = Resolve(kind="release", revision=1, slot=1)
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(lambda _: device.send(client, action).raise_for_status().json(), range(2))
            )
        assert results[0] == results[1]
        assert device.send(client, action.model_copy(update={"kind": "skip"})).status_code == 409
        monkeypatch.setattr(channels, "_now", lambda db: START)
        assert not any(tick(store).values())
        fake.replies[:] = [
            scripted("workspace_read", {"path": "note.txt", "offset": 0}),
            text("512"),
        ]
        assert worker.once()
        query = Query(message=initial[1]["message"])
        pending = device.send(client, query).raise_for_status().json()
        assert pending["status"] == "awaiting_approval"
        assert len(fake.requests) == 1 and "512" not in str(fake.requests[0]["messages"])
        assert not worker.once()
        approval = store.get_run(OWNER, pending["id"])["approval"]
        store.decide(OWNER, approval["id"], approval["digest"], True, reviewer.id)
        assert worker.once()
        answer = device.send(client, query).raise_for_status().json()
        assert answer["result"] == "512"
        assert "512" in str(fake.requests[-1]["messages"])
        record = store.events(OWNER, pending["id"])[0]["data"]["channel"]["schedule"]
        assert record["slot"] == 1 and record["operation"] == accepted["operation"]
        monkeypatch.setattr(channels, "_now", lambda db: START + 7200)
        result = tick(store)
        assert result["expired"] == result["queued"] == 1
        assert not any(tick(store).values())
        assert device.send(client, Retire(kind="retire", revision=2)).status_code == 200
        assert [r["decision"] for r in device.send(client, history).json()] == [
            "expired",
            "queued",
            "queued",
            "superseded",
        ]
        assert device.send(client, action).status_code == 409
        assert not any(tick(store).values())
        assert device.send(client, request).status_code == 409
        policy.subjects.pop(0)
        store.install_policy(policy, 1)
        assert device.send(client, history).status_code == 403
        assert worker.once()
        assert len(fake.requests) == 2


def test_skip_catch_up_and_failed_admission(service, monkeypatch):
    start, policy, device, _, _, store, _, _ = service
    monkeypatch.setattr(channels, "_now", lambda db: START + 3600 + 30)
    with TestClient(start()) as client:
        assert device.send(client, plan(1, "skip")).status_code == 200
        assert tick(store)["skipped"] == 2
        assert not any(tick(store).values())
        assert (
            device.send(client, plan(2, "catch_up", files={"note.txt": "512"})).status_code == 200
        )
        assert tick(Store(store.dsn))["errors"] == 1
        history = History(kind="history", revision=2)
        assert [r["decision"] for r in device.send(client, history).json()] == ["pending"] * 4
        assert tick(store)["queued"] == 2
        assert not any(tick(store).values())
        policy.classes["internal"].delivery = []
        store.install_policy(policy, 1)
        assert device.send(client, history).status_code == 403
        with store._transaction("api", OWNER) as db:
            for table in ("runs", "workspace_revisions", "sessions"):
                assert db.execute("SELECT count(*) FROM " + table).fetchone()["count"] == 2


def test_clock_advance_does_not_fork_old_events_or_identical_slots(service, monkeypatch):
    start, _, device, _, _, store, _, _ = service
    recipe = plan(missed="catch_up").model_copy(update={"count": 17, "interval": 10})
    monkeypatch.setattr(channels, "_now", lambda db: START + 170)
    with TestClient(start()) as client:
        registration = device.send(client, recipe).raise_for_status()
        ordinary = store.enqueue
        calls = 0

        def lost(*args, **kwargs):
            nonlocal calls
            calls += 1
            run = ordinary(*args, **kwargs)
            if calls == 2:
                raise channels.StorageError("conflict")
            return run

        with monkeypatch.context() as fault:
            fault.setattr(store, "enqueue", lost)
            assert tick(store)["errors"] == 1
        assert calls == 2
        with store._transaction("api", OWNER) as db:
            assert not db.execute("SELECT id FROM runs").fetchone()
            assert not db.execute("SELECT slot FROM occurrences").fetchone()
        assert tick(store)["queued"] == 16
        assert tick(store)["queued"] == 1
        assert tick(store)["queued"] == 0
        assert device.send(client, recipe).json() == registration.json()
        history = device.send(client, History(kind="history", revision=1)).json()
        assert len({item["message"] for item in history}) == 17
        assert all(item["decision"] == "queued" for item in history)
        with store._transaction("api", OWNER) as db:
            assert (
                db.execute("SELECT count(DISTINCT run_id) FROM occurrences").fetchone()["count"]
                == 17
            )


def test_restoring_a_subject_cannot_reactivate_pending_or_held_slots(service, monkeypatch):
    start, policy, device, _, _, store, _, worker = service
    monkeypatch.setattr(channels, "_now", lambda db: START + 30)
    request = plan()
    with TestClient(start()) as client:
        assert device.send(client, request).status_code == 200
        store.install_policy(policy, 1)
        assert tick(store)["held"] == 1
        missing = policy.subjects.pop(0)
        store.install_policy(policy, 2)
        assert device.send(client, Retire(kind="retire", revision=2)).status_code == 403
        monkeypatch.setattr(channels, "_now", lambda db: START + 3600)
        policy.subjects.insert(0, missing)
        store.install_policy(policy, 3)
        assert not any(tick(store).values())
        assert not worker.once()
        assert device.send(client, Resolve(kind="release", revision=1, slot=0)).status_code == 409
        assert device.send(client, request).status_code == 409
        history = device.send(client, History(kind="history", revision=1)).json()
        assert [r["decision"] for r in history] == ["revoked"] * 4
        assert history[0]["held"]
        assert device.send(client, plan(2)).status_code == 200
        assert tick(store)["queued"] == 1


def test_reserved_message_prefix_and_expired_receipt_retry(service):
    start, _, device, _, _, store, _, _ = service
    with TestClient(start()) as client:
        now = int(time.time())
        event = Event(
            kind="event", message="invoice", issued=now - 10, expires=now + 3, prompt="review"
        )
        invalid = device.signed(event)
        invalid["body"]["message"] = "s.collision"
        assert (
            client.post(
                "/channel",
                headers={"Authorization": "Bearer " + device.caller.token.get_secret_value()},
                json=invalid,
            ).status_code
            == 422
        )
        first = device.send(client, event).raise_for_status().json()
        with store._transaction("api", OWNER) as db:
            db.execute(
                "SELECT pg_sleep(greatest(0,%s-extract(epoch FROM clock_timestamp())))",
                (event.expires,),
            )
        assert device.send(client, event).json() == first
        assert (
            device.send(client, event.model_copy(update={"message": "different"})).status_code
            == 410
        )


def test_due_batch_can_fill_the_last_place(service, monkeypatch):
    import psycopg

    start, _, device, _, _, store, _, _ = service
    with psycopg.connect(store.dsn) as db:
        db.execute("""INSERT INTO polyagent.admission_limits(per_tenant,agent,local_runs,demo)
                     VALUES(1,1,1,1)""")
    monkeypatch.setattr(channels, "_now", lambda db: START + 3600 + 30)
    with TestClient(start()) as client:
        device.send(client, plan(missed="catch_up", files={"note.txt": "test"})).raise_for_status()
        history = History(kind="history", revision=1)
        report = tick(store)
        assert report["queued"] == report["full"] == 1 and report["errors"] == 0
        assert tick(store)["full"] == 1
        assert [item["decision"] for item in device.send(client, history).json()] == ["queued"] + [
            "pending"
        ] * 3
        with store._transaction("api", OWNER) as db:
            for table in ("runs", "sessions", "workspace_revisions", "occurrences"):
                assert db.execute("SELECT count(*) FROM " + table).fetchone()["count"] == 1
            rid = db.execute("SELECT id FROM runs").fetchone()["id"]
        store.cancel(OWNER, rid)
        assert tick(store)["queued"] == 1
        assert not any(tick(store).values())
        assert [item["decision"] for item in device.send(client, history).json()] == [
            "queued"
        ] * 2 + ["pending"] * 2


def test_budget_blocks_only_the_excess_occurrence(service, monkeypatch):
    from test_budgets import allocate, install, usage

    start, _, device, _, _, store, _, _ = service
    install(store)
    allocate(store)
    monkeypatch.setattr(channels, "_now", lambda db: START + 3600 + 30)
    with TestClient(start()) as client:
        device.send(client, plan(missed="catch_up", files={"note.txt": "test"})).raise_for_status()
        report = tick(store)
        assert report["queued"] == report["budget"] == 1 and report["errors"] == report["full"] == 0
        [first] = usage(store)
        assert tick(store)["budget"] == 1
        store.cancel(OWNER, first)
        assert tick(store)["queued"] == 1
        assert len(usage(store)) == 2
        assert not any(tick(store).values())
