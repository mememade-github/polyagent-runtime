"""Use isolated databases to exercise restored data, including incomplete pairs."""

import json
from hashlib import sha256
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from polyagent_runtime import artifact_recovery as recovery
from polyagent_runtime.storage import Store


def test_restored_transfers(tmp_path, monkeypatch, capsys):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "pg") as pg:
        dsn = pg.get_uri()
        monkeypatch.setenv("DATABASE_URL", dsn)
        store = Store(dsn)
        store.migrate()
        owner = ("tenant", "author")
        sid = store.create_session(owner)
        run = store.enqueue(owner, sid, "example", "private", "agent")
        data = b"private file"
        digest = {"bytes": len(data), "sha256": sha256(data).hexdigest()}

        def transfer(db, state):
            key = str(uuid4())
            ref = dict(digest, id=key, name="private.txt", format="text/plain")
            command = {"artifact": digest if state == "build" else ref}
            if state == "orphaned":
                command = {}
            event = db.execute(
                """INSERT INTO polyagent.events
                   (session_id,tenant_id,user_id,run_id,seq,kind,data,generation,actor,policy_version)
                   SELECT %s,%s,%s,%s,max(seq)+1,'tool.completed',%s,1,'worker','1'
                   FROM polyagent.events RETURNING id""",
                (sid, *owner, run, Jsonb({"result": {"command": command}})),
            ).fetchone()[0]
            if state in ("build", "missing"):
                return
            if state == "mismatched":
                ref["name"] = "another.txt"
            db.execute(
                """INSERT INTO polyagent.artifacts
                   (id,tenant_id,user_id,session_id,run_id,event_id,ref,size,body,retired_at,expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,
                           now()+CASE WHEN %s THEN interval '-1 minute' ELSE interval '1 hour' END)""",
                (
                    key,
                    *owner,
                    sid,
                    run,
                    event,
                    Jsonb(ref),
                    len(data),
                    None if state == "retired" else data,
                    state == "retired",
                    state == "expired",
                ),
            )

        with psycopg.connect(dsn) as db:
            for state in ("build", "retained", "expired", "retired"):
                transfer(db, state)
        assert recovery.main() == 0
        clean = json.loads(capsys.readouterr().out)
        assert clean == {
            "missing": 0,
            "orphaned": 0,
            "mismatched": 0,
            "retired": 1,
            "awaiting_cleanup": 1,
            "retained": 1,
            "unexpired_grants": 0,
        }
        with psycopg.connect(dsn) as db:
            for state in ("missing", "orphaned", "mismatched"):
                transfer(db, state)
            db.execute("CREATE ROLE restricted LOGIN; GRANT polyagent_api TO restricted")
        assert recovery.main() == 1
        assert json.loads(capsys.readouterr().out) == dict(
            clean, missing=1, orphaned=1, mismatched=1
        )
        monkeypatch.setenv("DATABASE_URL", psycopg.conninfo.make_conninfo(dsn, user="restricted"))
        assert recovery.main() == 2
        assert not capsys.readouterr().out
