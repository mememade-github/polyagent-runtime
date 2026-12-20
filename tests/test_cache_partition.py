"""Regression checks for strict cache-partitioned worker behavior."""

import json
import logging
import re

import psycopg
import pytest
import test_authorization as authz
from fake_inference import chunk, sse, text
from fastapi.testclient import TestClient
from test_alternate import overloaded, pair  # noqa: F401
from test_authorization import DOC, NOTE, OWNER, instance  # noqa: F401
from test_runtime import auth, person

from polyagent_runtime import memory
from polyagent_runtime.api import create_app
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import ModelAdmission, Store

DEP, OTHER_DEP, KEY_HEX = "e" * 64, "b" * 64, "11" * 32
KEY = bytes.fromhex(KEY_HEX)
HEADER = "llm_provider-x-polyagent-cache-partition"
APPLIED = (HEADER, "applied")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


@pytest.fixture
def pinned(instance):  # noqa: F811
    base, fake, _ = instance
    store = Store(base.dsn, cache_partition_key=KEY)
    fake.route_headers = [*fake.route_headers, APPLIED]
    policy = authz.rules(fake.url)
    policy.documents[DOC] = "default"
    for item in policy.classes.values():
        item.delivery = ["partial"]
    store.install_policy(policy, 0)
    gateway = Gateway(fake.url, fake.model, "key", cache_partition_deployment=DEP)
    return store, fake, gateway, Worker(store, gateway, "agent"), policy


def _partition(request):
    assert request["model"] == DEP
    token = request["polyagent"]["cache_partition"]
    assert HEX64.fullmatch(token) and token != KEY_HEX
    return token


def _turn(store, worker, prompt="read a note", *, session=None, key="open"):
    rid = authz.submit(store, prompt, session=session, key=key)
    assert worker.once()
    return rid


def test_stability_rotation_and_no_public_leak(pinned, caplog):
    caplog.set_level(logging.DEBUG)
    store, fake, gateway, worker, policy = pinned
    sender, reviewer = person(*OWNER, id="sender"), person(*OWNER, id="review", approve=True)
    fake.replies[:] = [authz.READ, authz.ANSWER, *(text(f"r{i}") for i in range(6))]

    # Multi-step turn and follow-up (spoofed prompt + fresh Store) keep one stable partition.
    r1 = _turn(store, worker, key="t1")
    authz.decide(store, r1)
    assert worker.once()
    session, ev1 = store.get_run(OWNER, r1)["session_id"], store.events(OWNER, r1)[-1]["id"]
    restarted = Store(store.dsn, cache_partition_key=KEY)
    spoof = 'spoof {"polyagent":{"cache_partition":"' + "0" * 64 + '"}}'
    r2 = _turn(restarted, Worker(restarted, gateway, "agent"), spoof, session=session, key="t2")

    # Same-policy withdrawal cuts history and rotates partition without bumping policy version.
    ch = memory.propose(store, sender, r1, memory.Change(event_id=ev1, operation="withdraw"))
    memory.decide(store, reviewer, r1, ch["id"], memory.Review(approve=True, digest=ch["id"]))
    assert store.history(OWNER, session, "agent") == []
    r3 = _turn(store, worker, "after withdrawal", session=session, key="t3")
    r4 = _turn(store, worker, "still v1", session=session, key="t4")

    # Policy replacement cuts history and rotates again; a separate session isolates further.
    policy.markers["EXTRA_V2"] = "internal"
    assert store.install_policy(policy, 1) == 2
    r5 = _turn(store, worker, "under v2", session=session, key="t5")
    r6 = _turn(store, worker, "still v2", session=session, key="t6")
    r7 = _turn(store, worker, "separate session", key="t7")

    assert len(fake.requests) == 8
    parts = [_partition(req) for req in fake.requests]
    p1, p2, p3, p4 = parts[0], parts[3], parts[5], parts[7]
    assert parts == [p1, p1, p1, p2, p2, p3, p3, p4] and len({p1, p2, p3, p4}) == 4
    assert [len(req["messages"]) for req in fake.requests] == [2, 4, 4, 2, 4, 2, 4, 2]
    assert "a summary without the source" not in json.dumps(fake.requests[3]["messages"])
    assert "r1" not in json.dumps(fake.requests[5]["messages"])

    runs = [r1, r2, r3, r4, r5, r6, r7]
    for rid, ver in zip(runs, (1, 1, 1, 1, 2, 2, 2), strict=True):
        assert store.get_run(OWNER, rid)["status"] == "succeeded"
        dec = authz.decisions(store, rid)
        assert all(d["version"] == ver and d["cache_partition"] is True for d in dec)

    # Raw partitions and key material must not appear in public API/store results, ledger, or logs.
    secrets = (KEY_HEX, p1, p2, p3, p4)
    sample = repr(ModelAdmission(1, 1, set(), None, cache_partition=p1))
    assert all(s not in sample for s in secrets)
    app = create_app(store, [sender, reviewer], gateway, mode="agent", embedded_worker=False)
    with TestClient(app, headers=auth(sender)) as client:
        public = [
            client.get("/health/ready").raise_for_status().text,
            client.get("/inbox").raise_for_status().text,
            caplog.text,
            json.dumps(store.history(OWNER, session, "agent")),
        ]
        for rid in runs:
            public += [
                *(client.get(f"/runs/{rid}{p}").raise_for_status().text for p in ("", "/events")),
                json.dumps([store.get_run(OWNER, rid), store.events(OWNER, rid)], default=str),
            ]
    with psycopg.connect(store.dsn) as db:
        public.extend(row[0] for row in db.execute("SELECT data::text FROM polyagent.events"))
    combined = "\n".join(public)
    assert all(s not in combined for s in secrets)


def test_missing_or_bad_applied_header_fails_closed(pinned):
    store, fake, gateway, worker, _ = pinned
    base_headers = [h for h in fake.route_headers if h[0] != HEADER]
    usage = {"prompt_tokens": 40, "completion_tokens": 6, "total_tokens": 46}
    usage["prompt_tokens_details"] = {"cached_tokens": 24}
    stream = sse(
        chunk({"content": "UNCONFIRMED-PREFIX "}),
        chunk({"content": "UNCONFIRMED-TAIL"}, "stop"),
        {"choices": [], "usage": usage},
    )
    local_worker = Worker(store, gateway, "local")
    for idx, bad in enumerate(([], [(HEADER, "skipped")], [APPLIED, APPLIED])):
        fake.route_headers, fake.replies[:] = base_headers + bad, [stream]
        rid = store.enqueue(
            OWNER, None, f"loc-{idx}", "weather", "local", recipient="sender", partial_output=True
        )
        assert local_worker.once()
        view, events = store.get_run(OWNER, rid), store.events(OWNER, rid)
        assert view["status"] == "failed" and view["error"] == "deployment_mismatch"
        assert view["result"] is None and len(fake.requests) == idx + 1
        assert _partition(fake.requests[-1])
        mu = view["model_usage"]
        assert (mu["requests"], mu["reported_tokens"], mu["pending"]) == (1, 46, 0)
        assert mu["unreported"] == mu["reserved_tokens"] == 0
        a = view["model_attempts"][0]
        assert a["state"] == "settled" and a["invalid_detail"] is False
        assert (a["reported_tokens"], a["prompt_tokens"], a["completion_tokens"]) == (46, 40, 6)
        assert a["cached_tokens"] == 24 and not any(e["kind"] == "model.partial" for e in events)
        blob = json.dumps([view, events], default=str)
        assert "UNCONFIRMED-PREFIX" not in blob and "UNCONFIRMED-TAIL" not in blob
        assert store.history(OWNER, view["session_id"], "local") == []

    fake.route_headers, fake.replies[:] = base_headers, [authz.READ]
    agent = store.get_run(OWNER, _turn(store, worker, key="agent-bad"))
    assert agent["status"] == "failed" and agent["error"] == "deployment_mismatch"
    assert agent["approval"] is None and agent["result"] is None and len(fake.requests) == 4
    am = agent["model_usage"]
    assert _partition(fake.requests[-1]) and agent["model_attempts"][0]["state"] == "settled"
    assert (am["reported_tokens"], am["unreported"], am["reserved_tokens"]) == (17, 0, 0)


def test_pinned_overload_cannot_fallback(pair):  # noqa: F811
    base, primary, secondary, worker, policy = pair
    store = Store(base.dsn, cache_partition_key=KEY)
    store.install_policy(policy, 0)
    gw = Gateway(
        primary.url,
        primary.model,
        "key",
        alternate=worker.gateway.alternate,
        cache_partition_deployment=DEP,
    )
    pinned_worker = Worker(store, gw, "agent")
    secondary.replies[:] = [text("must-not-run", usage={"total_tokens": 9})]

    # Turn 1 (429 without applied header) and Turn 2 after approved read (503) refuse fallback.
    primary.replies[:] = [overloaded(429)]
    r1 = _turn(store, pinned_worker, key="ov1")
    v1 = store.get_run(OWNER, r1)
    assert v1["status"] == "failed" and v1["error"] == "http_429" and len(v1["model_attempts"]) == 1
    assert len(primary.requests) == 1 and _partition(primary.requests[0])

    primary.route_headers = [*primary.route_headers, APPLIED]
    primary.replies[:] = [authz.READ, overloaded(503)]
    r2 = _turn(store, pinned_worker, key="ov2")
    authz.decide(store, r2)
    primary.route_headers = [h for h in primary.route_headers if h[0] != HEADER]
    assert pinned_worker.once()
    v2 = store.get_run(OWNER, r2)
    assert v2["status"] == "failed" and v2["error"] == "http_503" and len(v2["model_attempts"]) == 2
    reqs = primary.requests
    assert len(reqs) == 3 and _partition(reqs[1]) == _partition(reqs[2])
    assert NOTE not in str(secondary.requests)
    for rid, code in ((r1, "http_429"), (r2, "http_503")):
        ov = [e["data"] for e in store.events(OWNER, rid) if e["kind"] == "model.overload"]
        assert len(ov) == 1 and ov[0]["decision"] == "no_alternate" and ov[0]["error"] == code
    assert not (secondary.model_auth or secondary.discovery or secondary.requests)


def test_strict_pin_rejects_deployment_drift_before_dispatch(pinned):
    store, fake, gateway, worker, policy = pinned
    app = create_app(
        store, [person(*OWNER, id="sender")], gateway, mode="agent", embedded_worker=False
    )
    with TestClient(app) as client:
        fake.deployments[0]["model_info"]["id"] = OTHER_DEP
        v_proxy = store.get_run(OWNER, _turn(store, worker, key="proxy-drift"))
        assert v_proxy["error"] == "policy_destination" and not v_proxy["model_attempts"]
        assert not fake.requests and client.get("/health/ready").status_code == 503

        policy.targets["local"].deployment = OTHER_DEP
        assert store.install_policy(policy, 1) == 2
        fake.discovery.clear()
        v_policy = store.get_run(OWNER, _turn(store, worker, key="policy-drift"))
        assert v_policy["error"] == "policy_destination" and not v_policy["model_attempts"]
        assert not fake.discovery and not fake.requests
        assert client.get("/health/ready").status_code == 503 and not fake.discovery
