"""Verify checkpoint delivery against the request that crossed the model boundary."""

import json
from uuid import uuid4

import pytest
from fake_inference import text, tool_call
from test_authorization import DOC, NOTE, OWNER, READ, decide, instance  # noqa: F401
from test_guidance import TREE, assert_final_context, configure, start

LABEL = "Keep label VIOLET-49"
LONG = LABEL + " discard-padding" * 260


def next_turn(c, first, prompt="next", key=None, **kwargs):
    return c.post(
        "/sessions/" + first["session_id"] + "/runs",
        headers={"Idempotency-Key": key or uuid4().hex},
        json={"workspace": True, "prompt": prompt, **kwargs},
    )


def checkpoint(store, first):
    event = store.events(OWNER, first["id"])[-1]
    assert event["kind"] == "run.succeeded"
    return {
        "through": event["id"],
        "retain": [{"event": event["id"], "purpose": "decision", "start": 0, "end": len(LABEL)}],
    }


def test_early_decision_survives_recent_pairs_and_an_approved_read(instance):  # noqa: F811
    store, fake, client, work, _ = configure(instance)
    fake.replies[:] = [text(LONG), text("two"), text("three"), text("four"), READ, text("done")]
    with client() as c:
        first = start(c).raise_for_status().json()
        assert work()
        spec = checkpoint(store, first)
        tail = []
        for prompt in ("P2", "P3", "P4"):
            new = next_turn(c, first, prompt).raise_for_status().json()
            assert work()
            tail.append(store.events(OWNER, new["id"])[-1]["id"])
        assert LABEL not in str(
            store.history(OWNER, first["session_id"], "agent", store.workspace_image)
        )
        req = {"prompt": "recall", "key": "again", "continuity": spec, "memory": {}}
        last = next_turn(c, first, **req).raise_for_status().json()["id"]
        assert work()
        assert store.get_run(OWNER, last)["status"] == "awaiting_approval"
        outgoing = fake.requests[-1]["messages"]
        assert "Memory index" in outgoing[3]["content"]
        assert LABEL in outgoing[4]["content"] and "discard-padding" not in str(outgoing)
        assert [m["content"] for m in outgoing[5:]] == [
            "P2",
            "two",
            "P3",
            "three",
            "P4",
            "four",
            "recall",
        ]
        decide(store, last)
    with client() as c:
        assert next_turn(c, first, **req).raise_for_status().json()["id"] == last
        assert work()
        assert store.get_run(OWNER, last)["status"] == "succeeded"
        assert_final_context(outgoing, fake.requests[-1]["messages"])
        summary = [e["data"] for e in store.events(OWNER, last) if e["kind"] == "context.compacted"]
        assert len(summary) == 2 and summary[0]["sha256"] == summary[1]["sha256"]
        assert summary[0]["summary_chars"] < summary[0]["before_chars"]
        assert summary[0]["omitted"] == [
            {"event": spec["through"], "excluded": [[len(LABEL), len(LONG)]]}
        ]
        assert summary[0]["tail"] == tail
        assert LONG in c.get("/runs/" + first["id"] + "/events").text


def test_stale_policy_and_small_window_block_dispatch(instance):  # noqa: F811
    store, fake, client, work, rules = configure(instance)
    fake.replies[:] = [text(LONG)]
    with client() as c:
        first = start(c).raise_for_status().json()
        assert work()
        spec = checkpoint(store, first)
        for invalid in [dict(spec, through=str(uuid4())), dict(spec, retain=spec["retain"] * 2)]:
            assert next_turn(c, first, continuity=invalid).status_code == 409
        small = next_turn(c, first, continuity=dict(spec, max_chars=256)).raise_for_status().json()
        assert work()
        assert store.get_run(OWNER, small["id"])["error"] == "context_limit"
        later = next_turn(c, first, continuity=spec).raise_for_status().json()
        store.install_policy(rules, 1)
        assert work()
        assert store.get_run(OWNER, later["id"])["error"] == "policy_changed"
        assert len(fake.requests) == 1


def test_correction_retires_approved_read_and_compacted_answer(instance):  # noqa: F811
    store, fake, client, work, _ = configure(instance)
    fake.replies[:] = [READ, text(LONG), text("retained answer"), text("fresh")]
    with client() as c:
        first = start(c).raise_for_status().json()
        assert work()
        decide(store, first["id"])
        assert work()
        spec = checkpoint(store, first)
        later = next_turn(c, first, continuity=spec).raise_for_status().json()
        assert work()
        assert store.get_run(OWNER, later["id"])["result"] == "retained answer"
        turn = fake.requests[-1]["messages"][3]
        assert LABEL in turn["content"] and "read_document" in turn["content"]
        store.put_memory(OWNER, DOC, "redacted", 1)
        assert next_turn(c, first, continuity=spec).status_code == 409
        next_turn(c, first).raise_for_status()
        assert work()
        assert all(t not in str(fake.requests[-1]) for t in [LABEL, "retained answer"])


def test_correction_and_rejected_tool_survive_the_summary_boundary(instance):  # noqa: F811
    store, fake, client, work, _ = configure(instance)
    prompt = "Which label is revoked?"
    fake.replies[:] = [
        text(LONG),
        tool_call(json.dumps({"question": prompt}), name="ask_user"),
        text("noted"),
        tool_call(json.dumps({"path": "AGENTS.md", "offset": 0}), name="workspace_read"),
        text("ok"),
    ]
    with client() as c:
        first = start(c).raise_for_status().json()
        assert work()
        spec = checkpoint(store, first)
        ask = (
            next_turn(c, first, prompt="identify the obsolete label", allow_questions=True)
            .raise_for_status()
            .json()
        )
        assert work()
        q = store.get_run(OWNER, ask["id"])["question"]
        correction = "Never use VIOLET-49. Replace it with WHITE-67."
        pending = next_turn(c, first, prompt="recall", continuity=spec)
        assert pending.status_code == 409
        c.post(
            "/questions/" + q["id"] + "/answer", json={"digest": q["digest"], "text": correction}
        ).raise_for_status()
        assert work()
        denied = next_turn(c, first, prompt="unnecessary read").raise_for_status().json()
        assert work()
        approval = store.get_run(OWNER, denied["id"])["approval"]
        store.decide(OWNER, approval["id"], approval["digest"], False, "review")
        run = next_turn(c, first, prompt="recall", continuity=spec).raise_for_status().json()
        assert work()
        assert store.get_run(OWNER, run["id"])["status"] == "succeeded"
        msg = fake.requests[-1]["messages"]

        assert "approval.rejected" in str(msg)
        assert correction in msg[3]["content"] and prompt in msg[3]["content"]
        assert msg[3]["content"].count(correction) == 1


def test_next_worker_carries_summary_and_new_turns(instance):  # noqa: F811
    store, fake, client, work, policy = configure(instance)
    fake.replies[:] = [text(LONG), text("renewed"), text("later"), text("fresh")]
    with client() as c:
        first = start(c).raise_for_status().json()
        assert work()
        spec = checkpoint(store, first)
        second = next_turn(c, first, continuity=spec).raise_for_status().json()
        assert work() and store.get_run(OWNER, second["id"])["status"] == "succeeded"
    with client() as c:
        third = next_turn(c, first, key="later").raise_for_status().json()
        assert work()
        messages = fake.requests[-1]["messages"]
        system = messages[0]["content"]
        assert messages[0]["role"] == "system" and LABEL not in system
        assert "[position, label, text]" in system and "never guess a document path" in system
        assert "use the matching text unless superseded by a later user correction" in system
        msg = str(messages)
        assert LABEL in msg and "discard-padding" not in msg and "renewed" in msg
        assert next_turn(c, first, key="later").raise_for_status().json()["id"] == third["id"]
        newer = store.events(OWNER, second["id"])[-1]["id"]
        new = {"event": newer, "purpose": "open", "start": 0, "end": 4}
        dropped = {"through": newer, "retain": [new]}
        assert next_turn(c, first, continuity=dropped).status_code == 409
        update = {"through": newer, "retain": [*spec["retain"], new]}
        fake.replies.insert(0, text("extension"))
        revision = next_turn(c, first, continuity=update).raise_for_status().json()
        assert work()
        assert store.get_run(OWNER, revision["id"])["result"] == "extension"
        assert LABEL in str(fake.requests[-1]) and "renewed" not in str(
            fake.requests[-1]["messages"]
        )
        store.install_policy(policy, 1)
        next_turn(c, first).raise_for_status()
        assert work()
        assert LABEL not in str(fake.requests[-1]["messages"])
        assert "[position, label, text]" not in fake.requests[-1]["messages"][0]["content"]


@pytest.mark.parametrize("when", ["before", "queued", "after"])
def test_obsolete_document_in_answer_to_failed_turn(instance, when):  # noqa: F811
    store, fake, client, work, _ = configure(instance)
    fake.replies[:] = [
        text(LONG),
        READ,
        tool_call(json.dumps({"question": "was this correct? " + NOTE}), name="ask_user"),
        text("bad"),
        text("derived from summary"),
    ]
    with client() as c:
        first = (
            c.post(
                "/runs",
                headers={"Idempotency-Key": "isolated"},
                json={
                    "mode": "agent",
                    "request": {"workspace": True, "prompt": "keep my decision"},
                    "initial": {"if_version": 0, "files": TREE},
                },
            )
            .raise_for_status()
            .json()
        )
        assert work()
        spec = checkpoint(store, first)
        failed = (
            next_turn(
                c,
                first,
                prompt="check",
                allow_questions=True,
                max_tool_calls=3,
                required_reads=[
                    {"path": DOC, "version": 1},
                    {"path": "/memories/unread.txt", "version": 1},
                ],
            )
            .raise_for_status()
            .json()["id"]
        )
        assert work()
        decide(store, failed)
        assert work()
        q = store.get_run(OWNER, failed)["question"]
        c.post(
            "/questions/" + q["id"] + "/answer", json={"digest": q["digest"], "text": "not sure"}
        ).raise_for_status()
        assert work()
        assert store.get_run(OWNER, failed)["error"] == "required_read_missing"
        if when == "before":
            store.put_memory(OWNER, DOC, "updated", 1)
        r = next_turn(c, first, prompt="recall", continuity=spec)
        if when == "before":
            assert r.status_code == 409
            return
        last = r.raise_for_status().json()["id"]
        if when == "queued":
            store.put_memory(OWNER, DOC, "updated", 1)
        assert work()
        if when == "queued":
            assert (
                len(fake.requests) == 4 and store.get_run(OWNER, last)["error"] == "memory_changed"
            )
            return
        assert NOTE in str(fake.requests[-1]["messages"])
        event = store.events(OWNER, last)[-1]
        store.put_memory(OWNER, DOC, "updated", 1)
        r = c.post(
            "/runs/" + last + "/memory-changes",
            json={"operation": "replace", "event_id": event["id"], "path": DOC, "if_version": 2},
        )

        assert r.status_code == 409


def test_summary_preserves_approved_read_document_definition_and_retry(instance):  # noqa: F811
    from polyagent_runtime.gateway import Gateway, GatewayError
    from polyagent_runtime.harness import TOOL, invoke

    store, fake, client, work, _ = configure(instance)
    fake.replies[:] = [text(LONG), text("recalled")]
    with client() as c:
        first = start(c).raise_for_status().json()
        assert work()
        spec = checkpoint(store, first)
        second = next_turn(c, first, prompt="recall", continuity=spec).raise_for_status().json()
        assert work() and store.get_run(OWNER, second["id"])["status"] == "succeeded"
    sent = fake.requests[-1]
    assert [t for t in sent["tools"] if t["function"]["name"] == "read_document"] == [TOOL]
    system = sent["messages"][0]["content"]
    assert "A document is not a user turn." in system
    assert "use its inline text directly without a document read." in system
    assert 'An "open" item is not a "correction".' in system

    summary_job = {
        "mode": "agent",
        "prompt": "Read a doc",
        "approved": None,
        "previous": [],
        "max_tool_calls": 1,
        "context_chars": 16384,
        "context_summary": {"text": sent["messages"][3]["content"], "recent": []},
    }
    bad = tool_call('{"path": "/etc/passwd", "version": 1}')
    fake.replies[:] = [bad, bad, bad]
    seen_before = len(fake.requests)
    with pytest.raises(GatewayError, match="invalid_arguments"):
        invoke(summary_job, [], Gateway(fake.url, fake.model, "key"), lambda _: None)
    retry_requests = fake.requests[seen_before:]
    assert len(retry_requests) == 3
    assert retry_requests[0]["tools"] == [TOOL]
    assert (
        "corrected read_document call with only path and version."
        in (retry_requests[1]["messages"][-1]["content"])
    )
