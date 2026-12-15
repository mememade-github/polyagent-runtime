"""Exercise corrected source documents through real worker admissions and HTTP requests."""

import json

from fake_inference import text
from test_authorization import DOC, NOTE, OWNER, decide, instance, rules, submit  # noqa: F401

from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store


def remember(fixture):
    store, fake, worker = fixture
    policy = rules(fake.url)
    policy.documents[DOC] = "default"
    store.install_policy(policy, 0)
    run = submit(store)
    assert worker.once()
    decide(store, run)
    assert worker.once()
    state = store.get_run(OWNER, run)
    assert state["status"] == "succeeded"
    assert NOTE in str(fake.requests[1]["messages"])
    return run, state["session_id"]


def test_correction_retires_automatic_history_even_after_read_falls_out_of_window(instance):  # noqa: F811
    store, fake, worker = instance
    run, sid = remember(instance)
    other = submit(store, "independent", key="independent")
    fake.replies.append(text("separate answer"))
    assert worker.once()
    for index in range(4):
        fake.replies.append(text(f"derived summary {index}"))
        again = submit(store, "what did that say?", session=sid, key=str(index))
        assert worker.once()
        assert store.get_run(OWNER, again)["status"] == "succeeded"
    assert "derived summary 2" in str(fake.requests[-1]["messages"])
    assert "a summary without" not in str(fake.requests[-1]["messages"])
    store.put_memory(OWNER, DOC, "corrected text", 1)
    store = Store(store.dsn)
    store.migrate()
    worker = Worker(store, worker.gateway, "agent")
    fake.replies.append(text("clean response"))
    current = submit(store, "new question", session=sid, key="current")
    assert worker.once() and store.get_run(OWNER, current)["status"] == "succeeded"
    sent = json.dumps(fake.requests[-1]["messages"])
    assert (
        "new question" in sent
        and "derived summary" not in sent
        and "what did that say?" not in sent
    )
    assert store.get_run(OWNER, run)["result"] == "a summary without the source"
    assert store.history(OWNER, sid, "agent") == [
        {"role": "user", "content": "new question"},
        {"role": "assistant", "content": "clean response"},
    ]
    untouched = store.get_run(OWNER, other)["session_id"]
    assert "separate answer" in str(store.history(OWNER, untouched, "agent"))
    store.put_memory(OWNER, DOC, "third edition", 2)
    assert "clean response" in str(store.history(OWNER, sid, "agent"))


def test_correction_after_context_build_blocks_dispatch(instance, monkeypatch):  # noqa: F811
    store, fake, worker = instance
    _, sid = remember(instance)
    start = store.begin_model

    def correct(*args, **kwargs):
        assert "a summary without" in str(args[3])
        store.put_memory(OWNER, DOC, "revised", 1)
        return start(*args, **kwargs)

    monkeypatch.setattr(store, "begin_model", correct)
    fake.replies.append(text("would trust old output"))
    again = submit(store, "question", session=sid, key="second")
    assert worker.once()
    assert len(fake.requests) == 2
    state = store.get_run(OWNER, again)
    assert state["error"] == "memory_changed" and state["model_usage"]["requests"] == 0
    monkeypatch.setattr(store, "begin_model", start)
    retry = submit(store, "try again", session=sid, key="third")
    assert worker.once() and store.get_run(OWNER, retry)["status"] == "succeeded"
    assert "a summary without" not in str(fake.requests[-1]["messages"])
