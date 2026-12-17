"""Signed speech, policy checks, interruption and reconnect using synthetic PCM."""

import json
import time
from hashlib import sha256

import pytest
from fake_inference import text
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance  # noqa: F401
from test_channels import system  # noqa: F401

from polyagent_runtime.channels import Message, Query, Receipt
from polyagent_runtime.voice import BLOCK, Playback, capture, play

PCM = b"\x82\x21\x88\x55" * BLOCK
OUTPUT = b"\x32\x44" * BLOCK * 3


@pytest.fixture
def speech(system):  # noqa: F811
    _, policy, _, _, _, store, fake, _ = system
    policy.frames = {"audio": "internal", "caption": "default"}
    policy.subjects[0].capture = ["audio"]
    for entry in policy.classes.values():
        entry.delivery = ["listen", "caption_store", "caption", "speaker", "channel"]
    store.install_policy(policy, 0)
    fake.replies[:] = [text("response", usage={"total_tokens": 5})] * 5
    return system


def device(api, sender):
    def send(body):
        response = sender.send(api, body)
        if response.status_code == 403:
            raise PermissionError("403")
        return response.raise_for_status().json()

    return send


def record(exchange, seq=1, read=None, review=None, permitted=lambda: True):
    raw = iter((PCM[: 2 * BLOCK], PCM[2 * BLOCK :], b""))
    return capture(
        exchange,
        f"say{seq}",
        "in",
        seq,
        int(time.time() * 1000) + 60000,
        read or (lambda count: next(raw)),
        review or (lambda data, rate: "reviewed words"),
        permitted,
    )


def ready(exchange, worker, seq=1):
    caption = record(exchange, seq)
    info = caption.submit()
    assert info == caption.submit() and info["samples"] == 2 * BLOCK
    assert worker.once()
    reply = exchange(Query(message=caption.message))
    assert reply["status"] == "succeeded", reply
    return reply


def render(answer, rate):
    assert answer == "response" and rate == 16000
    return OUTPUT


def test_audio_device_rejects_other_submissions(speech):
    start, policy, sender, _, _, store, fake, worker = speech
    channel = sender.caller.channel
    assert "audio_only" not in channel.model_dump()
    channel.audio_only = True
    with pytest.raises(ValueError, match="conflicting_capture_modes"):
        type(channel)(**channel.model_dump(), frames_only=True)
    with pytest.raises(ValueError, match="service_cannot_capture"):
        type(channel)(**channel.model_dump(), service="calendar")
    store.install_policy(policy, 1)
    with TestClient(start()) as api:
        for files in ({}, {"a.txt": "private"}):
            direct = Message(kind="direct", message="other", prompt="test", files=files)
            assert sender.send(api, direct).status_code == 403
        assert not worker.once() and not fake.requests
        exchange = device(api, sender)
        reply = ready(exchange, worker)
        state = play(exchange, reply, render, lambda b, s: 0, lambda: True)
        assert state["status"] == "interrupted" and state["played"] == 0
        assert exchange(Receipt(message=reply["message"], event_id=reply["event_id"]))[
            "acknowledged"
        ]


def test_interrupt_and_confirm_once(speech):
    start, _, sender, other, _, store, fake, worker = speech
    blocks = []

    def output(block, stopped):
        n = BLOCK if not blocks else 97
        blocks.append(block[: 2 * n])
        return n

    with TestClient(start()) as api:
        exchange = device(api, sender)
        reply = ready(exchange, worker)
        log = store.events(OWNER, reply["id"])
        assert log[0]["data"]["channel"]["speech"]["digest"] == sha256(PCM).hexdigest()
        assert len(fake.requests) == 1 and "tools" not in fake.requests[0]
        assert fake.requests[0]["messages"] == [{"role": "user", "content": "reviewed words"}]
        assert "pcm_s16le" not in json.dumps(fake.requests)
        with pytest.raises(ValueError, match="wrong_answer"):
            play(exchange, {**reply, "result": "swapped"}, render, output, lambda: False)
        result = play(exchange, reply, render, output, lambda: False)
        assert store.history(OWNER, log[0]["session_id"], "agent") == []
        assert result["played"] == BLOCK + 97 and result["generated"] == BLOCK * 3
        assert result["status"] == "interrupted" and b"".join(blocks) == OUTPUT[: 2 * (BLOCK + 97)]
        key = {"message": reply["message"], "event_id": reply["event_id"]}
        assert other.send(api, Playback(kind="inspect", **key)).status_code == 404
        assert (
            sender.send(
                api,
                Playback(
                    kind="start", digest=result["digest"], generated=result["generated"], **key
                ),
            ).status_code
            == 409
        )
        exchange(Receipt(**key))
    with TestClient(start()) as api:
        exchange = device(api, sender)
        assert play(exchange, reply, render, output, lambda: False) == result
        assert len(blocks) == 2
        second = ready(exchange, worker, 2)
        delivered = play(exchange, second, render, lambda b, s: len(b) // 2, lambda: False)
        assert delivered["played"] == 3 * BLOCK and delivered["status"] == "complete"
        third = ready(exchange, worker, 3)
        discarded = play(exchange, third, render, output, lambda: True)
        assert discarded["status"] == "interrupted" and discarded["played"] == 0
        assert (
            play(exchange, third, render, output, lambda: False) == discarded and len(blocks) == 2
        )


def test_capture_stops_and_caption_permissions(speech):
    start, policy, sender, _, _, store, fake, worker = speech
    with TestClient(start()) as api:
        exchange = device(api, sender)
        with pytest.raises(ValueError, match="bad_pcm"):
            record(exchange, read=lambda _: b"x")
        reads = []

        def revoke(count):
            reads.append(count)
            denied = policy.model_copy(deep=True)
            denied.subjects[0].capture = []
            store.install_policy(denied, 1)
            return PCM[: count * 2]

        with pytest.raises(PermissionError, match="403"):
            record(exchange, read=revoke)
        assert reads == [BLOCK] and not worker.once()
        store.install_policy(policy, 2)
        view = []

        def review(data, rate):
            assert bytes(data) == PCM
            view.append(data)
            return "allowed"

        one = record(exchange, review=review)
        assert not any(view[0])
        blocked = policy.model_copy(deep=True)
        blocked.classes["internal"].delivery.remove("caption_store")
        store.install_policy(blocked, 3)
        with pytest.raises(PermissionError, match="capture_stopped"):
            one.submit()
        with pytest.raises(PermissionError, match="403"):
            record(exchange).submit()
        assert not worker.once()
        blocked = policy.model_copy(deep=True)
        blocked.classes["default"].delivery.remove("caption")
        store.install_policy(blocked, 4)
        run = record(exchange).submit()["id"]
        assert worker.once() and store.get_run(OWNER, run)["error"] == "policy_capture"
        assert not fake.requests


def test_policy_and_connection_loss_during_playback(speech):
    start, policy, sender, _, _, store, _, worker = speech
    with TestClient(start()) as api:
        exchange = device(api, sender)
        reply = ready(exchange, worker)
        hits = []

        def revoke(block, stopped):
            hits.append(block)
            blocked = policy.model_copy(deep=True)
            blocked.classes["internal"].delivery.remove("speaker")
            store.install_policy(blocked, 1)
            return BLOCK

        with pytest.raises(PermissionError, match="403"):
            play(exchange, reply, render, revoke, lambda: False)
        store.install_policy(policy, 2)
        prior = play(exchange, reply, render, revoke, lambda: False)
        assert prior["played"] == 0 and prior["status"] == "playing" and len(hits) == 1
        second = ready(exchange, worker, 2)

        def lose(body):
            value = exchange(body)
            if body.kind == "progress":
                raise ConnectionError
            return value

        with pytest.raises(ConnectionError):
            play(lose, second, render, lambda b, s: BLOCK, lambda: False)
    with TestClient(start()) as api:
        prior = play(device(api, sender), second, render, revoke, lambda: False)
        assert len(hits) == 1 and prior["played"] == BLOCK and prior["status"] == "playing"


@pytest.mark.parametrize("lost_request", [False, True])
def test_revoked_caption_cannot_be_submitted_or_retried(speech, lost_request):
    start, _, sender, _, _, _, fake, worker = speech
    permitted = True
    calls = []
    with TestClient(start()) as api:
        send = device(api, sender)

        def exchange(body):
            if body.kind == "caption":
                calls.append(body.message)
                if lost_request:
                    raise ConnectionError
            return send(body)

        pending = record(exchange, permitted=lambda: permitted)
        if lost_request:
            with pytest.raises(ConnectionError):
                pending.submit()
        permitted = False
        with pytest.raises(PermissionError):
            pending.submit()
        permitted = True
        with pytest.raises(PermissionError):
            pending.submit()
        assert len(calls) == int(lost_request) and not worker.once() and not fake.requests
