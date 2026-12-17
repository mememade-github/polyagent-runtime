"""Observe the independent Linux alarm receiver, the SQL outcome and the KVM gate."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import psycopg
import pytest

from polyagent_runtime import alerts, executor
from polyagent_runtime.storage import StorageError, Store

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="local Linux receiver")
COMMAND = [sys.executable, "-m", "polyagent_runtime.alerts"]


@pytest.fixture
def directory(monkeypatch):
    with TemporaryDirectory() as root:
        monkeypatch.setenv("RUNTIME_ALERT_DIRECTORY", root)
        yield Path(root)


@contextmanager
def listening(root, *args):
    sock = root / "alerts.sock"
    prior = sock.stat().st_ctime_ns if sock.is_socket() else None
    proc = subprocess.Popen([*COMMAND, "receive", *args], stderr=subprocess.PIPE, text=True)
    try:
        end = time.monotonic() + 12
        while proc.poll() is None and time.monotonic() < end:
            if sock.is_socket() and sock.stat().st_ctime_ns != prior:
                break
            time.sleep(0.02)
        else:
            pytest.fail("no receiver")
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
        _, errors = proc.communicate(timeout=4)
        assert "private value" not in errors
        print(errors.strip())


def records(root):
    with closing(sqlite3.connect(root / "alerts.db")) as db:
        return [json.loads(r[0]) for r in db.execute("SELECT record FROM alerts ORDER BY rowid")]


def test_private_receipts_with_shared_socket(directory, tmp_path, monkeypatch):
    endpoint = directory / "socket"
    endpoint.mkdir(mode=0o700)
    args = ("--socket-directory", str(endpoint))
    with listening(endpoint, *args):
        with monkeypatch.context() as sender:
            sender.setenv("RUNTIME_ALERT_DIRECTORY", str(endpoint))
            alerts.report("database_unavailable")
        (first,) = alerts.pending()
        assert first["fault"] == "database_unavailable"
        assert not (endpoint / "alerts.db").exists()
        # A second ledger must not take over a live endpoint.
        tmp_path.chmod(0o700)
        duplicate = subprocess.run(
            [*COMMAND, "receive", *args],
            check=False,
            env={**os.environ, "RUNTIME_ALERT_DIRECTORY": str(tmp_path)},
            timeout=5,
        )
        assert duplicate.returncode != 0
        with monkeypatch.context() as sender:
            sender.setenv("RUNTIME_ALERT_DIRECTORY", str(endpoint))
            alerts.report("transaction_failed")
    with listening(endpoint, *args):
        assert [r["fault"] for r in alerts.pending()] == [
            "database_unavailable",
            "transaction_failed",
        ]


def test_outage_restart_and_refusal(directory, capfd):
    store = Store(f"host={directory} dbname=absent connect_timeout=1")

    def fail():
        with pytest.raises(psycopg.OperationalError):
            store.check()

    with listening(directory):
        fail()
        (first,) = records(directory)
        assert first["fault"] == "database_unavailable"
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
            peer.settimeout(2)
            peer.connect(str(directory / "alerts.sock"))
            peer.sendall(json.dumps({**first, "content": "private value"}).encode())
            assert not peer.recv(17)
        assert records(directory) == [first]
    fail()
    line = capfd.readouterr().err.splitlines()[-1]
    assert line.startswith("runtime_alert unconfirmed ") and "database_unavailable" in line
    print("stopped receiver", line)
    with listening(directory):
        fail()
        saved = records(directory)
        assert len(saved) == 2 and saved[0] == first
        rows = alerts.pending(UUID(first["id"]))
        assert [row["id"] for row in rows] == [saved[-1]["id"]]
        assert not alerts.pending(UUID(rows[0]["id"]))
        with pytest.raises(ValueError, match="missing cursor"):
            alerts.pending(UUID(int=1))
        directory.chmod(0o755)
        try:
            fail()
            assert "runtime_alert unconfirmed" in capfd.readouterr().err
            assert len(records(directory)) == 2
        finally:
            directory.chmod(0o700)


def test_write_abort_and_lost_ack(directory, tmp_path, monkeypatch):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "db") as pg, listening(directory):
        store = Store(pg.get_uri())
        store.migrate()
        owner = ("org", "operator")
        sid = store.create_session(owner)
        monkeypatch.setenv("DATABASE_URL", store.dsn)
        with psycopg.connect(store.dsn) as db:
            db.execute("""CREATE FUNCTION fail_insert() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                  IF NEW.data->>'prompt'='quiet' THEN RETURN NULL; END IF;
                  RAISE EXCEPTION 'private value';
                END $$;
                CREATE TRIGGER refuse BEFORE INSERT ON polyagent.events
                 FOR EACH ROW WHEN (NEW.data->>'prompt' IN ('early','quiet')) EXECUTE FUNCTION fail_insert();
                CREATE CONSTRAINT TRIGGER on_commit AFTER INSERT ON polyagent.events
                 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                 WHEN (NEW.data->>'prompt'='late') EXECUTE FUNCTION fail_insert()""")

        def admit(prompt):
            return store.enqueue(owner, sid, prompt, prompt, "demo")

        for index, (prompt, error, reason) in enumerate(
            [
                ("early", psycopg.errors.RaiseException, "event_write_failed"),
                ("quiet", StorageError, "event_write_failed"),
                ("late", psycopg.errors.RaiseException, "event_commit_unconfirmed"),
            ],
            1,
        ):
            with pytest.raises(error):
                admit(prompt)
            data = records(directory)
            assert len(data) == index and data[-1]["fault"] == reason
            receipt = alerts.inspect(UUID(data[-1]["id"]))
            assert receipt["event"] == "not_observed"
            print(prompt, receipt)
        direct = psycopg.connect

        @contextmanager
        def missing_ack(*args, **kwargs):
            with direct(*args, **kwargs) as db:
                yield db
            raise psycopg.OperationalError("private value")

        with monkeypatch.context() as m:
            m.setattr(psycopg, "connect", missing_ack)
            with pytest.raises(psycopg.OperationalError):
                admit("recorded")
        data = records(directory)
        assert len(data) == 4 and data[-1]["fault"] == "event_commit_unconfirmed"
        record = alerts.inspect(UUID(data[-1]["id"]))
        print("synthetic ack loss after actual commit", record)
        assert record["event"] == "present"
        assert admit("recorded") == record["run_id"]
        assert [e["id"] for e in store.events(owner, record["run_id"])] == [record["event_id"]]
        assert data == records(directory)
        broken = store.create_session(owner)
        with store._transaction("api", owner) as tx:
            tx.execute("UPDATE sessions SET seq=3 WHERE id=%s", (broken,))
        with pytest.raises(StorageError, match="conflict"):
            store.enqueue(owner, broken, "gap", "cursor", "demo")
        with pytest.raises(psycopg.errors.DivisionByZero), store._transaction("worker") as tx:
            tx.execute("SELECT 1/0")
        observed = alerts.pending(UUID(data[-1]["id"]))
        print("cursor conflict and transaction error", observed)
        assert [r["fault"] for r in observed] == ["event_write_failed", "transaction_failed"]


def test_reject_mismatched_guest_before_boot(directory, monkeypatch):
    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("KVM launcher image needed")
    host = executor.Executor(image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    original = executor._docker
    created = []

    def smaller_limit(*args):
        if args[0] != "create":
            return original(*args)
        container = original(*("--cpus=0.5" if arg == "--cpus=1" else arg for arg in args))
        created.append(container)
        return container

    monkeypatch.setattr(executor, "_docker", smaller_limit)
    with listening(directory):
        launched = []
        with pytest.raises(executor.ExecutionError, match="unsafe_executor"):
            host.run({}, ["true"], before_start=lambda *args: launched.append(args))
        assert not launched and len(created) == 1 and not executor._present(created[0])
        (row,) = records(directory)
        print("refused before dispatch and removed", alerts.inspect(UUID(row["id"])))
        assert row["fault"] == "unsafe_executor" and row["container"] == created[0]
