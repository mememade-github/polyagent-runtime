"""Hold a real HTTP event stream open across partial delivery and replay."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fake_inference import chunk, sse
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance, rules  # noqa: F401
from test_runtime import auth, person

from polyagent_runtime.api import create_app
from polyagent_runtime.runner import Worker

PREFIX = "눈이 "
SUFFIX = "온다" * 66
FULL = PREFIX + SUFFIX + "!"


@pytest.fixture
def stream(instance):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    for item in policy.classes.values():
        item.delivery = ["partial"]
    store.install_policy(policy, 0)
    sender = person(*OWNER, id="sender")
    review = person(*OWNER, id="review", approve=True)

    def app():
        return TestClient(
            create_app(
                store, [sender, review], worker.gateway, mode="local", embedded_worker=False
            ),
            headers=auth(sender),
        )

    return store, fake, Worker(store, worker.gateway, "local"), app, review, policy


def submit(client, key="one"):
    return client.post(
        "/runs",
        headers={"Idempotency-Key": key},
        json={"mode": "local", "request": {"prompt": "weather", "partial_output": True}},
    )


def rows(client, url, **kwargs):
    response = client.get(url + "/events", **kwargs).raise_for_status()
    return [json.loads(row[6:]) for row in response.text.splitlines() if row.startswith("data: ")]


def hold(fake):
    prefix = sse(chunk({"content": PREFIX}), done=False)
    fake.replies[:] = [
        prefix
        + sse(
            chunk({"content": SUFFIX}),
            chunk({"content": "!"}, "stop"),
            {
                "choices": [],
                "usage": {
                    "total_tokens": 39,
                    "prompt_tokens": 32,
                    "completion_tokens": 7,
                    "prompt_tokens_details": {"cached_tokens": 24},
                },
            },
        )
    ]
    fake.cut = len(prefix.encode())
    fake.hold()


def partial(client, url):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        last = rows(client, url)[-1]
        if last["kind"] == "model.partial":
            return last
        time.sleep(0.02)
    pytest.fail("no prefix before stream completion")


def test_disconnect_and_resume_before_answer(stream):
    _, fake, worker, app, review, _ = stream
    hold(fake)
    with ThreadPoolExecutor(1) as pool:
        try:
            with app() as c:
                rid = submit(c).raise_for_status().json()["id"]
                url = "/runs/" + rid
                active = pool.submit(worker.once)
                assert fake.held.wait(6)
                first = partial(c, url)
                assert first["data"]["text"] == PREFIX
                assert first["data"]["offset"] == 0 and first["data"]["elapsed_ms"] >= 0
                assert not active.done() and c.get(url).json()["status"] == "running"
                assert c.get(url).json()["active_model"]["has_prefix"]
                attempt = c.get(url).json()["model_attempts"][0]
                assert attempt["state"] == "dispatched" and attempt["reported_tokens"] is None
                assert c.post(url + "/receipt", json={"event_id": first["id"]}).status_code == 409
                hidden = rows(c, url, headers=auth(review))[-1]
                assert hidden["kind"] == "model.withheld" and not hidden["data"]
        finally:
            fake.release.set()
        assert active.result()
    with app() as c:
        later = rows(c, url, headers={"Last-Event-ID": str(first["seq"])})
        assert [r["kind"] for r in later] == ["model.partial", "run.succeeded"]
        assert later[0]["data"]["offset"] == len(PREFIX) and later[0]["data"]["text"] == SUFFIX
        assert later[-1]["data"]["result"] == FULL
        assert c.get(url).json()["model_usage"]["reported_tokens"] == 39
        assert len(c.get("/inbox").json()["items"]) == 1
        assert c.get("/inbox/overdue?seconds=0").status_code == 403
        assert not c.get("/inbox/overdue?seconds=60", headers=auth(review)).json()["items"]
        alerts = (
            c.get("/inbox/overdue?seconds=0", headers=auth(review))
            .raise_for_status()
            .json()["items"]
        )
        assert len(alerts) == 1 and alerts[0]["event_id"] == later[-1]["id"]
        assert alerts[0]["recipient"] == "sender" and "result" not in alerts[0]
        assert (
            c.post(
                url + "/receipt", headers=auth(review), json={"event_id": alerts[0]["event_id"]}
            ).status_code
            == 403
        )
        assert c.post(url + "/receipt", json={"event_id": later[-1]["id"]}).status_code == 204
        assert not c.get("/inbox").json()["items"]
        assert not c.get("/inbox/overdue?seconds=0", headers=auth(review)).json()["items"]


@pytest.mark.parametrize("failure", ["cancel", "policy", "truncated"])
def test_provisional_text_is_never_a_receipt(stream, failure):
    store, fake, worker, app, _, policy = stream
    hold(fake)
    if failure == "truncated":
        fake.replies[0] = fake.replies[0].split("data: [DONE]")[0]
    with app() as c, ThreadPoolExecutor(1) as pool:
        rid = submit(c).raise_for_status().json()["id"]
        url = "/runs/" + rid
        try:
            active = pool.submit(worker.once)
            assert fake.held.wait(6)
            partial(c, url)
            if failure == "cancel":
                store.cancel(OWNER, rid)
            elif failure == "policy":
                policy.classes["internal"].delivery = []
                store.install_policy(policy, 1)
                assert rows(c, url)[-1]["kind"] == "model.withheld"
                assert submit(c, "new").status_code == 403
        finally:
            fake.release.set()
        assert active.result()
        state = c.get(url).json()
        assert state["result"] is None and state["status"] == (
            "cancelled" if failure == "cancel" else "failed"
        ), state
        assert state["model_usage"]["reported_tokens"] == 39
        assert state["model_attempts"] == [
            {
                "attempt": 1,
                "generation": 1,
                "state": "settled",
                "prompt_tokens": 32,
                "completion_tokens": 7,
                "cached_tokens": 24,
                "reported_tokens": 39,
                "policy_seq": next(
                    e["seq"] for e in store.events(OWNER, rid) if e["kind"] == "policy.model"
                ),
                "invalid_detail": False,
            }
        ]
        if failure == "cancel":
            assert len([r for r in rows(c, url) if r["kind"] == "model.partial"]) == 1
            assert state["model_usage"]["unreported"] == 0
        if failure == "policy":
            assert state["error"] == "policy_changed"
            assert all(r["kind"] != "model.partial" for r in rows(c, url))
        assert store.history(OWNER, state["session_id"], "local") == []


def test_wrong_route_exposes_no_draft(stream):
    store, fake, worker, app, _, _ = stream
    fake.replies[:] = [
        sse(chunk({"content": FULL}, "stop"), {"choices": [], "usage": {"total_tokens": 24}})
    ]
    fake.route_headers[0] = ("x-litellm-model-id", "d" * 64)
    with app() as c:
        rid = submit(c).raise_for_status().json()["id"]
        assert worker.once()
        state = store.get_run(OWNER, rid)
        assert state["error"] == "deployment_mismatch"
        assert state["model_usage"]["reported_tokens"] == 24
        assert not any(row["kind"] == "model.partial" for row in rows(c, "/runs/" + rid))


def test_first_output_delay_and_failed_overlong_reply(stream):
    _, fake, worker, app, _, _ = stream
    fake.replies[:] = [
        sse(chunk({"content": "A" * 8193}, "stop"), {"choices": [], "usage": {"total_tokens": 51}})
    ]
    fake.hold()
    with app() as c, ThreadPoolExecutor(1) as pool:
        url = "/runs/" + submit(c).raise_for_status().json()["id"]
        try:
            active = pool.submit(worker.once)
            assert fake.held.wait(6)
            before = c.get(url).json()["active_model"]
            assert before["attempt"] == 1 and not before["has_prefix"]
            time.sleep(0.04)
            assert c.get(url).json()["active_model"]["elapsed_ms"] > before["elapsed_ms"]
            assert not any(r["kind"] == "model.partial" for r in rows(c, url))
        finally:
            fake.release.set()
        assert active.result()
        state = c.get(url).json()
        assert state["status"] == "failed" and state["error"] == "response_limit"
        assert "active_model" not in state and state["model_usage"]["reported_tokens"] == 51
        assert not any(r["kind"] == "model.partial" for r in rows(c, url))


def test_frame_parser_boundaries():
    from polyagent_runtime.gateway import _events, _live_events

    stream = sse(chunk({"content": PREFIX}), chunk(finish="stop")).replace("\n", "\r\n")
    payload = stream.encode()
    for cut in range(1, len(payload)):
        received = bytearray()
        events = list(_live_events(iter([payload[:cut], payload[cut:]]), received))
        assert events == list(_events(stream)) and received == payload
    assert list(_live_events(iter(bytes([v]) for v in payload), bytearray())) == list(
        _events(stream)
    )


def test_alerts_require_a_governing_policy(instance):  # noqa: F811
    store, _, _ = instance
    sender = person(*OWNER, id="sender")
    reviewer = person(*OWNER, id="review", approve=True)
    with TestClient(
        create_app(store, [sender, reviewer], embedded_worker=False), headers=auth(sender)
    ) as c:
        request = c.post(
            "/runs",
            json={"mode": "demo", "request": {"prompt": "Hello"}},
            headers={"Idempotency-Key": "demo"},
        )
        rid = request.raise_for_status().json()["id"]
        assert Worker(store, None, "demo").once()
        assert c.get("/inbox").json()["items"][0]["id"] == rid
        response = c.get("/inbox/overdue?seconds=0", headers=auth(reviewer))
        assert response.status_code == 403


@pytest.mark.parametrize(
    "case,finish,done,expect_hash",
    [
        ("cancel", "stop", True, True),
        ("length", "length", True, True),
        ("partial_length", "length", False, False),
    ],
)
def test_partial_cancellation_and_truncation_response_attribution(
    stream, case, finish, done, expect_hash
):
    store, fake, worker, app, _, _ = stream
    rid_raw = "chatcmpl-node-9001"
    expected_sha = hashlib.sha256(rid_raw.encode("ascii")).hexdigest()
    env = {"id": rid_raw, "object": "chat.completion.chunk", "created": 1, "model": "p1"}
    prefix = sse({**env, **chunk({"content": PREFIX})}, done=False)
    tail = sse(
        {**env, **chunk({"content": SUFFIX})},
        {**env, **chunk({"content": "!"}, finish)},
        {
            **env,
            "choices": [],
            "usage": {
                "total_tokens": 39,
                "prompt_tokens": 32,
                "completion_tokens": 7,
                "prompt_tokens_details": {"cached_tokens": 24},
            },
        },
        done=done,
    )
    fake.replies[:] = [prefix + tail]
    fake.cut = len(prefix.encode())
    fake.hold()
    with app() as c, ThreadPoolExecutor(1) as pool:
        rid = submit(c, key=case).raise_for_status().json()["id"]
        url = "/runs/" + rid
        try:
            active = pool.submit(worker.once)
            assert fake.held.wait(6)
            partial(c, url)
            if case == "cancel":
                store.cancel(OWNER, rid)
        finally:
            fake.release.set()
        assert active.result()
        state = c.get(url).json()
        assert state["model_usage"]["reported_tokens"] == 39
        assert all("response_id_sha256" not in a for a in state["model_attempts"])
        assert rid_raw not in c.get(url).text and rid_raw not in c.get(url + "/events").text
    with psycopg.connect(store.dsn) as db:
        stored = db.execute(
            "SELECT response_id_sha256, tokens FROM polyagent.model_attempts WHERE run_id=%s",
            (rid,),
        ).fetchone()
    assert stored == (expected_sha if expect_hash else None, 39)
