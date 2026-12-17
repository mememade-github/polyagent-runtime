"""A scripted vision endpoint receives only validated and authorized lossless pixels."""

import base64
import json
import struct
import time
import zlib
from hashlib import sha256

import pytest
from fake_inference import text
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance  # noqa: F401
from test_channels import auth, system  # noqa: F401

from polyagent_runtime.channels import Message, Query, Receipt
from polyagent_runtime.vision import Frame, review_and_send
from polyagent_runtime.voice import Listen

RAW = bytes((250, 0, 23, 0, 252, 10)) * 4


def capture(sequence=1, kind="image", **values):
    now = int(time.time() * 1000)
    data = {
        "kind": kind,
        "message": "m" + str(sequence),
        "stream": "display",
        "sequence": sequence,
        "timestamp_ms": now - 100,
        "expires_ms": now + 120000,
        "prompt": "Describe the pixels.",
        "width": 2,
        "height": 4,
        "rgb": base64.b64encode(RAW).decode(),
    }
    return Frame.model_validate({**data, **values})


@pytest.fixture
def visual(system):  # noqa: F811
    _, policy, _, _, _, store, _, _ = system
    policy.frames = {"image": "internal", "screen": "internal"}
    policy.subjects[0].capture = ["image", "screen"]
    policy.targets["local"].vision = True
    for item in policy.classes.values():
        item.delivery = ["image", "screen", "frame_store", "channel"]
    store.install_policy(policy, 0)
    return system


def pixels(store, run):
    with store._transaction("worker", OWNER) as db:
        return db.execute("SELECT pixels FROM visual_inputs WHERE run_id=%s", (run,)).fetchone()[
            "pixels"
        ]


def test_dedicated_device_only_submits_frames_and_confirms_its_own_result(system):  # noqa: F811
    start, policy, sender, other, _, store, fake, worker = system
    channel = sender.caller.channel
    assert "frames_only" not in channel.model_dump()
    channel.frames_only = True
    with pytest.raises(ValueError, match="service_cannot_capture"):
        type(channel)(**channel.model_dump(), service="jobs")
    policy.frames = {"image": "internal"}
    policy.subjects[0].capture = ["image"]
    policy.targets["local"].vision = True
    for item in policy.classes.values():
        item.delivery = ["image", "frame_store", "channel"]
    store.install_policy(policy, 0)
    fake.replies[:] = [text("blue")]
    with TestClient(start()) as client:
        for files in ({}, {"note.txt": "private"}):
            message = Message(kind="direct", message="m1", prompt="Return 11", files=files)
            assert sender.send(client, message).status_code == 403
        assert sender.send(client, Listen()).status_code == 403
        assert sender.send(client, capture(kind="screen")).status_code == 403
        accepted = sender.send(client, capture()).raise_for_status().json()
        assert worker.once()
        assert len(fake.requests) == 1
        query = Query(message="m1")
        assert other.send(client, query).status_code == 404
        reply = sender.send(client, query).raise_for_status().json()
        assert reply["id"] == accepted["id"] and reply["result"] == "blue"
        ack = Receipt(message="m1", event_id=reply["event_id"])
        assert sender.send(client, ack).raise_for_status().json()["acknowledged"]
        assert "result" not in sender.send(client, query).json()


def test_pixel_integrity_sequence_and_purge(visual):
    start, _, sender, other, _, store, fake, worker = visual
    fake.replies[:] = [text("pixels", usage={"total_tokens": 49})]
    first = capture()
    with TestClient(start()) as client:
        assert other.send(client, first).status_code == 403
        assert sender.send(client, capture(2)).status_code == 409
        altered = sender.signed(first)
        altered["body"]["rgb"] = "data:image/png;base64,no"
        assert client.post("/channel", json=altered, headers=auth(sender.caller)).status_code == 422
        info = sender.send(client, first).raise_for_status().json()
        run = info["id"]
        assert info["sha256"] == sha256(RAW).hexdigest()
        assert pixels(store, run) == RAW
        assert sender.send(client, first).json() == info
        assert sender.send(client, capture(1, message="different")).status_code == 409
        assert (
            sender.send(client, capture(2, timestamp_ms=first.timestamp_ms - 10)).status_code == 409
        )
        assert worker.once()
        assert pixels(store, run) is None
        final = store.get_run(OWNER, run)
        assert final["result"] == "pixels", final
        assert store.history(OWNER, store.events(OWNER, run)[0]["session_id"], "agent") == []
        assert final["model_usage"]["reported_tokens"] == 49
        assert sender.send(client, first).json() == info
        assert pixels(store, run) is None
        assert sender.send(client, Query(message=first.message)).json()["result"] == "pixels"
        assert other.send(client, Query(message=first.message)).status_code == 404
        assert len(fake.requests) == 1
        sent = fake.requests[0]
        assert "tools" not in sent and len(sent["messages"]) == 1
        parts = sent["messages"][0]["content"]
        assert parts[0] == {"type": "text", "text": first.prompt}
        url = parts[1]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
        png = base64.b64decode(url.split(",")[1], validate=True)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">IIBBBBB", png[16:29]) == (2, 4, 8, 2, 0, 0, 0)
        size = int.from_bytes(png[33:37], "big")
        assert zlib.decompress(png[41 : 41 + size]) == (b"\0" + RAW[:6]) * 4
        log = json.dumps(store.events(OWNER, run))
        assert first.rgb not in log and url not in log
        assert info["sha256"] in log
        second = sender.send(client, capture(2, "screen")).raise_for_status().json()["id"]
        store.cancel(OWNER, second)
        assert pixels(store, second) is None
        assert not worker.once()


def test_policy_and_capabilities_rechecked_before_dispatch(visual):
    start, policy, sender, _, _, store, fake, worker = visual
    with TestClient(start()) as client:
        for index in range(1, 5):
            frame = capture(index, "screen")
            run = sender.send(client, frame).raise_for_status().json()["id"]
            denial = policy.model_copy(deep=True)
            if index == 1:
                denial.targets["local"].vision = False
            elif index == 2:
                denial.subjects[0].capture = ["image"]
            elif index == 3:
                denial.classes["internal"].delivery.remove("screen")
            else:
                denial.classes["internal"].delivery.remove("frame_store")
            store.install_policy(denial, 2 * index - 1)
            assert worker.once()
            assert not fake.requests and pixels(store, run) is None
            state = store.get_run(OWNER, run)
            assert state["error"] == "policy_capture", state
            assert state["model_usage"]["requests"] == 0
            if index in (2, 4):
                assert sender.send(client, capture(index + 1, "screen")).status_code == 403
            store.install_policy(policy, 2 * index)
        end = int(time.time() * 1000) - 100
        expired = capture(5, timestamp_ms=end - 5, expires_ms=end)
        assert sender.send(client, expired).status_code == 410
        assert not worker.once()


def test_frame_lost_after_take_is_not_reissued(visual):
    start, _, sender, _, _, store, fake, worker = visual
    first = capture()
    with TestClient(start()) as client:
        run = sender.send(client, first).raise_for_status().json()["id"]
        claim = store.claim("lost", 60, "agent")
        assert claim["id"] == run and claim["frame"]
        _, _, _, taken = store.begin_model(
            run,
            claim["generation"],
            worker.gateway.deployment(),
            [{"role": "user", "content": first.prompt}],
            set(),
        )
        assert taken[1] == RAW and pixels(store, run) is None
        with store._transaction("worker", OWNER) as db:
            db.execute("UPDATE runs SET lease_until=clock_timestamp() WHERE id=%s", (run,))
        assert worker.once()
        state = store.get_run(OWNER, run)
        assert state["status"] == "failed", state
        assert state["model_usage"]["requests"] == 1 and not fake.requests
        assert sender.send(client, first).json()["id"] == run
        assert pixels(store, run) is None and not worker.once()


def test_frame_refuses_damaged_or_expired_payload(visual):
    start, _, sender, _, _, store, fake, worker = visual
    with TestClient(start()) as client:
        end = int(time.time() * 1000) + 3000
        first = capture(expires_ms=end)
        run = sender.send(client, first).raise_for_status().json()["id"]
        with store._transaction("worker", OWNER) as db:
            db.execute(
                "SELECT pg_sleep(greatest(0,%s/1000.0-extract(epoch FROM clock_timestamp())))",
                (end,),
            )
        assert worker.once()
        assert store.get_run(OWNER, run)["error"] == "frame_expired"
        assert pixels(store, run) is None
        second = sender.send(client, capture(2)).raise_for_status().json()["id"]
        with store._transaction("worker", OWNER) as db:
            db.execute("UPDATE visual_inputs SET pixels=%s WHERE run_id=%s", (RAW[::-1], second))
        assert worker.once()
        assert store.get_run(OWNER, second)["error"] == "frame_unavailable"
        assert pixels(store, second) is None and not fake.requests


def test_local_review_before_screen_signature(visual):
    start, _, sender, _, _, store, fake, worker = visual
    frame = capture(kind="screen")
    sent = []
    with TestClient(start()) as client:

        def exchange(body):
            sent.append(body)
            return sender.send(client, body).raise_for_status().json()

        with pytest.raises(PermissionError):
            review_and_send(exchange, frame, lambda *args: False, lambda: True)
        checks = iter((True, False))
        with pytest.raises(PermissionError):
            review_and_send(exchange, frame, lambda *args: True, lambda: next(checks))
        assert not sent and not worker.once() and not fake.requests

        def display(kind, prompt, width, height, raw):
            assert (kind, prompt, width, height, raw) == ("screen", frame.prompt, 2, 4, RAW)
            frame.rgb = base64.b64encode(raw[::-1]).decode()
            return True

        accepted = review_and_send(exchange, frame, display, lambda: True)
        assert len(sent) == 1 and pixels(store, accepted["id"]) == RAW
        store.cancel(OWNER, accepted["id"])
