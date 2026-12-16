"""Cross-session file review with real PostgreSQL and seeded completion records."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_authorization import OWNER, instance, rules  # noqa: F401

from polyagent_runtime.api import Principal, create_app


def test_reviewed_file_sets(instance):  # noqa: F811
    store, fake, worker = instance
    first, second = [store.create_session(OWNER) for _ in range(2)]
    foreign = ("other", OWNER[1])
    other = store.create_session(foreign)
    name = "report.txt"

    def seed(sid, filename=name, owner=OWNER):
        run = store.enqueue(owner, sid, uuid4().hex, "seed", "agent")
        store.cancel(owner, run)
        key = str(uuid4())
        data = b"identical"
        ref = {
            "id": key,
            "name": filename,
            "format": "text/plain",
            "bytes": len(data),
            "sha256": sha256(data).hexdigest(),
        }
        with psycopg.connect(store.dsn) as db:
            event = db.execute(
                """INSERT INTO polyagent.events
                   (session_id,tenant_id,user_id,run_id,seq,kind,data,generation,actor,policy_version)
                   SELECT %s,%s,%s,%s,max(seq)+1,'tool.completed',%s,1,'worker','1'
                   FROM polyagent.events WHERE session_id=%s RETURNING id,seq""",
                (
                    sid,
                    *owner,
                    run,
                    Jsonb({"result": {"command": {"artifact": ref}, "version": 1}}),
                    sid,
                ),
            ).fetchone()
            db.execute("UPDATE polyagent.sessions SET seq=%s WHERE id=%s", (event[1], sid))
            db.execute(
                """INSERT INTO polyagent.artifacts
                  (id,tenant_id,user_id,session_id,run_id,event_id,ref,size,body)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (key, *owner, sid, run, event[0], Jsonb(ref), len(data), data),
            )
        return key

    def decision(scope, *ids):
        raw = json.dumps([scope, name, sorted(ids)], separators=(",", ":")).encode()
        return {"scope": scope, "name": name, "digest": sha256(raw).hexdigest()}

    def principal(key, **flags):
        return Principal(id=key, tenant=OWNER[0], user=OWNER[1], token=token_urlsafe(), **flags)

    def auth(person):
        return {"Authorization": "Bearer " + person.token.get_secret_value()}

    a, b = seed(first), seed(second)
    c = seed(second)
    d = seed(first, "other.txt")
    unrelated = seed(other, owner=foreign)
    sender = principal("sender")
    reviewer = principal("review", approve=True)
    viewer = principal("view", artifact_only=True)
    settings = rules(fake.url)
    for label in settings.classes.values():
        label.delivery = ["artifact"]
    store.install_policy(settings, 0)
    app = create_app(
        store, [sender, reviewer, viewer], worker.gateway, mode="agent", embedded_worker=False
    )
    url = "/artifacts?name=report.txt"
    retire = "/artifacts/retire"
    with TestClient(app, headers=auth(reviewer)) as api:
        one = api.get(url + "&limit=1").raise_for_status().json()
        assert one["next"] == c and one["items"][0]["session_id"] == second
        older = api.get(url + "&before=" + c).raise_for_status().json()
        assert [r["ref"]["id"] for r in older["items"]] == [b, a]
        for key in (unrelated, d):
            assert api.get(url + "&before=" + key).status_code == 404
        assert api.get(url, headers=auth(viewer)).status_code == 403
        group = decision("owner", a, b, c)
        assert api.post(retire, json=group, headers=auth(sender)).status_code == 403
        assert api.post(retire, json={**group, "scope": first}).status_code == 409
        assert api.post(retire, json=decision("owner", a, b)).status_code == 409
        assert api.post(retire, json=decision("owner", a, b, c, unrelated)).status_code == 409
        assert all(r["state"] == "retained" for r in api.get(url).json()["items"])
        settings.classes["internal"].delivery = []
        store.install_policy(settings, 1)
        assert api.get(url).status_code == 403
        assert api.post(retire, json=group).status_code == 403
        settings.classes["internal"].delivery = ["artifact"]
        settings.subjects[1].approve = False
        store.install_policy(settings, 2)
        assert api.post(retire, json=group).status_code == 403
        settings.subjects[1].approve = True
        store.install_policy(settings, 3)
        assert api.post(retire, json=decision(first, a)).status_code == 204
        assert api.post(retire, json=group).status_code == 409
        assert [r["state"] for r in api.get(url).json()["items"]] == [
            "retained",
            "retained",
            "retired",
        ]
        with ThreadPoolExecutor(2) as workers:
            attempts = list(
                workers.map(
                    lambda _: api.post(retire, json=decision("owner", b, c)).status_code, range(2)
                )
            )
        assert sorted(attempts) == [204, 409]
        assert [r["state"] for r in api.get(url).json()["items"]] == ["retired"] * 3
        with psycopg.connect(store.dsn) as db:
            records = db.execute("SELECT id,body,retired_by FROM polyagent.artifacts").fetchall()
            assert {key for key, body, by in records if body is None and by == "review"} == {
                a,
                b,
                c,
            }
            assert {key for key, body, by in records if body == b"identical" and not by} == {
                d,
                unrelated,
            }
