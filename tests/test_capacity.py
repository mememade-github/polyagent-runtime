"""Compare capacity records with retained snapshots and confirmed pause boundaries."""

import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from test_workspace import IMAGE, grant, proposal, setup_run

from polyagent_runtime.capacity import report
from polyagent_runtime.executor import Executor
from polyagent_runtime.storage import Store


@pytest.fixture
def db(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "pg") as pg:
        store = Store(pg.get_uri(), workspace_image=os.getenv("RUNTIME_TEST_KVM_IMAGE", IMAGE))
        store.migrate()
        owner = (uuid4().hex, "private")
        yield store, owner, store.create_session(owner)


def read(store):
    return report(store.dsn, datetime.now(UTC).isoformat())


def test_pauses_versions_and_resumption(db):
    store, owner, sid = db
    store.put_workspace(owner, sid, {"a": "private", "b": "초"}, 0)
    store.put_workspace(owner, sid, {"b": "hi", "c": "X"}, 1)
    run = store.enqueue(owner, sid, "first", "never disclose", "agent", workspace=True)
    assert store.pause(owner, run, "blocked", "op") == "paused"
    assert store.claim("blocked", 60, "agent") is None
    point = read(store)
    files = point["versions"]
    assert files["retained_bytes"] == 13
    assert (files["added"], files["modified"], files["removed"]) == (3, 1, 1)
    assert (files["changed_before_bytes"], files["changed_after_bytes"]) == (10, 13)
    assert point["pauses"]["open_pause_age_ms"]["n"] == 1
    assert point["pauses"]["open_checkpoint_bytes"] == 3
    for marker in (sid, run, "private", owner[0], "never disclose"):
        assert marker not in json.dumps(point)
    store.resume(owner, run, "blocked", "op")
    store.pause(owner, run, "again", "op")
    store.resume(owner, run, "again", "op")
    job = store.claim("other", 60, "agent")
    assert job["id"] == run
    point = read(store)["pauses"]
    assert point["confirmed"] == 2 and point["peak_paused"] == 1
    assert point["resumed_without_claim"] == 1 and point["resume_to_claim_ms"]["n"] == 1
    store.finish(run, job["generation"], "done", None)
    final = store.enqueue(owner, sid, "end", "anything", "agent", workspace=True)
    store.pause(owner, final, "last", "op")
    store.cancel(owner, final)
    point = read(store)["pauses"]
    assert point["open_checkpoint_bytes"] == 0
    assert point["open_pause_age_ms"]["n"] == 0 and point["completed_pause_ms"]["n"] == 3
    print("two consecutive pauses, one claim, third closed on cancel, 13 retained UTF-8 bytes")


def test_missing_input_or_partial_access_withholds_report(db):
    store, owner, sid = db
    store.put_workspace(owner, sid, {"a": "ok"}, 0)
    with pytest.raises(ValueError):
        report(store.dsn, "2000-01-01T00:00:00+00:00")
    account = "reader_" + uuid4().hex
    with psycopg.connect(store.dsn) as cx:
        cx.execute("CREATE ROLE " + account + " LOGIN")
        cx.execute("GRANT polyagent_worker TO " + account)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        report(
            psycopg.conninfo.make_conninfo(store.dsn, user=account), datetime.now(UTC).isoformat()
        )
    with psycopg.connect(store.dsn) as cx:
        cx.execute("UPDATE polyagent.workspace_revisions SET version=2 WHERE session_id=%s", (sid,))
    with pytest.raises(ValueError, match="Invalid workspace revision"):
        read(store)


@pytest.mark.parametrize(
    ("argv", "status"),
    [(["python", "-c", "print(42)"], "exited"), (["not-installed"], "launch_error")],
)
def test_guest_missing_and_measured(db, argv, status):
    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("Requires KVM")
    store, _owner, _ = db
    rid, g = setup_run(db)
    job = grant(db, rid, g, proposal("run_command", {"argv": argv}))
    executor = Executor(store.workspace_image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    response = store.execute_workspace(rid, job["generation"], job["approved"], executor)
    assert response["command"]["status"] == status
    print("observed", status)
    with psycopg.connect(store.dsn) as cx:
        sample = cx.execute(
            "SELECT reading FROM polyagent.guests WHERE run_id=%s", (rid,)
        ).fetchone()[0]
    slots = read(store)["guests"]
    assert slots["slots"] == slots["peak_registered"] == 1
    assert slots["outcomes"] == {status: 1}
    if sample["resources"]:
        assert slots["samples"]["child_cpu_us"]["max"] == sample["resources"]["child_cpu_us"]
        assert slots["unknown_resources"] == 0
    else:
        assert slots["unknown_resources"] == 1
    with psycopg.connect(store.dsn) as cx:
        cx.execute(
            "UPDATE polyagent.guests SET reading=NULL,registered_at=NULL WHERE run_id=%s", (rid,)
        )
    gaps = read(store)["guests"]
    assert gaps["missing_registration_times"] == gaps["unknown_resources"] == 1
    with psycopg.connect(store.dsn) as cx:
        cx.execute("UPDATE polyagent.guests SET generation=generation+1 WHERE run_id=%s", (rid,))
    with pytest.raises(ValueError, match="Invalid guest registration"):
        read(store)


def test_overlap_with_a_later_pause_request_is_invalid(db):
    store, owner, session = db
    run = store.enqueue(owner, session, "a", "test", "agent")
    for label in ("one", "two"):
        store.pause(owner, run, label, "op")
        store.resume(owner, run, label, "op")
    assert read(store)["pauses"]["peak_paused"] == 1
    with psycopg.connect(store.dsn) as cx:
        cx.execute("""UPDATE polyagent.pauses SET resumed_at=(
                     SELECT confirmed_at FROM polyagent.pauses WHERE id='two')
                     +interval '1 microsecond' WHERE id='one'""")
    with pytest.raises(ValueError, match="Invalid pause"):
        read(store)


def test_cancel_during_pause_request(db):
    store, owner, _ = db
    run, _ = setup_run(db)
    assert store.pause(owner, run, "test", "op") == "pausing"
    assert read(store)["pauses"]["pending"] == 1
    store.cancel(owner, run)
    point = read(store)["pauses"]
    assert point["ended_before_pause"] == 1 and point["pending"] == 0
    assert point["confirmed"] == point["peak_paused"] == 0
    print("cancelled before confirmation, no confirmed pause")
