"""Rank scoped passages and check citations against actual approved HTTP tool messages."""

import json
import time

import pytest
from fake_inference import text, tool_call
from test_authorization import DOC, OWNER, decide, instance  # noqa: F401
from test_memory_index import HIDDEN, OTHER, PRIVATE, SECOND, libraries  # noqa: F401
from test_runtime import auth

from polyagent_runtime import retrieval
from polyagent_runtime.authorization import Rules, Source


def page(text, method="keyword", **options):
    return {"project": "red", "search": {"text": text, "method": method, **options}}


def search(c, params, **kwargs):
    return c.post("/memories/search", json=params, **kwargs).raise_for_status().json()["items"]


def start(c, params, key="key"):
    return (
        c.post(
            "/runs",
            headers={"Idempotency-Key": key},
            json={"mode": "agent", "request": {"prompt": "cite the record", "memory": params}},
        )
        .raise_for_status()
        .json()["id"]
    )


def replace(c, value, path=DOC):
    assert (
        c.put(path, json={"if_version": 1, "content": value}).raise_for_status().json()["version"]
        == 2
    )


def test_rank_scope_and_rebuild(libraries):  # noqa: F811
    db, _, _, client, actors, policy = libraries
    policy.catalog = {DOC: Source(links=[SECOND, HIDDEN]), SECOND: Source(links=[DOC])}
    db.install_policy(policy, 1)
    with client() as c:
        replace(c, "장비 " * 135 + " coral opening in November")
        query = page("coral")
        hits = search(c, query)
        assert len(hits) == 1 and hits[0]["path"] == DOC
        assert (
            hits[0]["start"] == 256
            and hits[0]["keyword_rank"] == 1
            and hits[0]["vector_rank"] is None
        )
        assert not search(c, page("coralline"))
        similar = search(c, page("coralline", "vector"))
        assert similar[0]["path"] == DOC and similar[0]["keyword_rank"] is None
        related = search(c, page("coral", related=True))
        assert [e["path"] for e in related] == [DOC, SECOND] and related[1]["via"] == 1
        assert not search(c, page("SENSITIVE".lower()))
        assert not search(c, page("choice")) and not search(c, page("blue"))
        assert c.post("/memories/search", json=page("SENSITIVE")).status_code == 403
        assert c.post("/memories/search", json=page("password=example")).status_code == 422
        assert (
            c.post("/memories/search", json=query, headers=auth(actors["alternate"])).status_code
            == 403
        )
        for name in ("another", "outside"):
            assert search(c, query, headers=auth(actors[name])) == []
        assert not search(c, {"search": {"text": "coral"}})
        assert c.post("/memories/search", json={**query, "after": DOC}).status_code == 422
        c.put(DOC, json={"if_version": 2, "content": "new ORCHID"}).raise_for_status()
        assert not search(c, query)
        assert search(c, page("orchid"))[0]["version"] == 3
        policy.catalog[DOC] = Source(links=[OTHER])
        with pytest.raises(ValueError, match="invalid_catalog"):
            Rules.model_validate(policy.model_dump())


def test_model_sees_only_references_and_citations_need_an_exact_read(libraries):  # noqa: F811
    db, fake, worker, client, actors, policy = libraries
    policy.catalog = {DOC: Source(links=[SECOND])}
    db.install_policy(policy, 1)
    with client() as c:
        value = "INTRO only " + "한글 " * 120 + "coral code SHELL-92"
        replace(c, value)
        request = page("coral", related=True)
        result = "[[1|SHELL-92]] [[1|INTRO]] [[2|second body]] [[8|made up]] [[1]]"
        fake.replies[:] = [tool_call(json.dumps({"path": DOC, "version": 2})), text(result)]
        rid = start(c, request)
        route = "/runs/" + rid + "/citations"
        assert worker.once()
        assert DOC in str(fake.requests[0]) and SECOND in str(fake.requests[0])
        assert all(
            v not in str(fake.requests[0])
            for v in ("SHELL-92", "second body", OTHER, PRIVATE, HIDDEN)
        )
        assert c.get(route).status_code == 404
        decide(db, rid)
        assert worker.once()
        assert fake.requests[1]["messages"][-1]["content"] == value
        assert "second body" not in str(fake.requests[1])
        items = c.get(route).raise_for_status().json()["citations"]
        assert [r["status"] for r in items] == [
            "matched",
            "mismatch",
            "unread",
            "unknown",
            "malformed",
        ]
        ref = items[0]
        assert (
            ref["version"] == 2
            and ref["path"] == DOC
            and value[ref["start"] : ref["end"]] == "SHELL-92"
        )
        assert c.get(route, headers=auth(actors["alternate"])).status_code == 403
        assert c.get(route, headers=auth(actors["outside"])).status_code == 404
        c.put(DOC, json={"if_version": 2, "content": "new coral"}).raise_for_status()
        assert c.get(route).json()["detail"] == "memory_changed"
        assert len(fake.requests) == 2


def test_expiration_during_ranking_and_before_dispatch(libraries, monkeypatch):  # noqa: F811
    db, fake, worker, client, _, policy = libraries
    with client() as c:
        query = page("specimen")
        policy.catalog = {
            SECOND: Source(valid_from_ms=4102444800000),
            DOC: Source(valid_until_ms=int(time.time() * 1000) + 2500),
        }
        db.install_policy(policy, 1)
        assert search(c, query)[0]["path"] == DOC
        assert not search(c, page("second"))
        rid = start(c, query)
        rank = retrieval.rank

        def delayed(*args):
            entries = rank(*args)
            assert entries
            time.sleep(max(0, (policy.catalog[DOC].valid_until_ms / 1000 - time.time()) + 0.05))
            return entries

        monkeypatch.setattr(retrieval, "rank", delayed)
        assert c.post("/memories/search", json=query).json()["detail"] == "memory_changed"
        monkeypatch.setattr(retrieval, "rank", rank)
        assert search(c, query) == []
        assert c.get(DOC).status_code == c.get(DOC + "/origin").status_code == 404
        assert worker.once()
        assert db.get_run(OWNER, rid)["error"] == "memory_changed" and not fake.requests


def test_hybrid_reranking_and_zero_matches():
    documents = {
        DOC: {"content": "gate gate harbour harbour", "version": 1},
        SECOND: {"content": " ".join(["other"] * 35) + " harbour gate", "version": 1},
    }

    def run(rerank):
        return retrieval.rank(
            documents, retrieval.Search(text="harbour gate", rerank=rerank), {}, 2
        )

    ordered = run(True)
    assert ordered[0]["path"] == SECOND and ordered[0]["keyword_rank"] == 2
    assert run(False)[0]["path"] == DOC
    assert retrieval.rank(documents, retrieval.Search(text="한글"), {}, 2) == []


def test_concurrent_replacement_serializes_with_lookup(libraries, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, _, _, client, _, _ = libraries
    rank = retrieval.rank
    start_write = Event()
    started = Event()
    completed = Event()

    def concurrent(*args):
        hits = rank(*args)
        assert hits
        start_write.set()
        assert started.wait(10)
        assert not completed.wait(0.7), "replacement committed while the old index was being ranked"
        return hits

    def write():
        assert start_write.wait(10)
        with client() as other:
            started.set()
            replace(other, "modified")
            completed.set()

    with client() as c, ThreadPoolExecutor() as pool:
        monkeypatch.setattr(retrieval, "rank", concurrent)
        changed = pool.submit(write)
        assert search(c, page("specimen"))[0]["version"] == 1
        changed.result(timeout=10)
        monkeypatch.setattr(retrieval, "rank", rank)
        assert search(c, page("specimen")) == []


@pytest.mark.parametrize("restricted", [True, False])
def test_new_corpus_with_same_top_hit_checks_current_handling(libraries, restricted):  # noqa: F811
    db, fake, worker, client, _, policy = libraries
    policy.subjects[0].access.append("internal")
    db.install_policy(policy, 1)
    with client() as c:
        replace(c, "visible", HIDDEN)
        query = page("specimen")
        rid = start(c, query)
        before = search(c, query)
        replace(c, "SENSITIVE distractor" if restricted else "new distractor", SECOND)
        assert search(c, query) == before
        fake.replies[:] = [text("allowed")]
        assert worker.once()
        state = db.get_run(OWNER, rid)
        if restricted:
            assert state["error"] in ("policy_destination", "memory_changed")
            assert not fake.requests
        else:
            assert state["result"] == "allowed"
            assert len(fake.requests) == 1
