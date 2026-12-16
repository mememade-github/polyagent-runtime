"""Deploy a reviewed, stateless Python function to a private KVM target."""

import hmac
import json
import re
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
from fastapi import FastAPI, HTTPException, Request
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import Field

from . import workspace as ws
from .api import FramedRoute, unique_fields
from .executor import payload
from .handoff import _check, _confirm, _git, _message, plan, read_handoff
from .storage import _digest


class Invocation(ws.Arguments):
    value: str = Field(min_length=1, max_length=512)


class Example(Invocation):
    expected_stdout: str = Field(min_length=1, max_length=2048)


class Specification(ws.Arguments):
    entry: str
    include: list[str] = Field(min_length=1, max_length=64)
    checks: list[Example] = Field(min_length=1, max_length=8)


def _sha(value):
    return sha256(value.encode()).hexdigest()


def package(args, token):
    run = read_handoff(args, token)
    local = plan(args.repository, run, run["initial"])
    item = local["review"]
    root = Path(item["root"])
    commit = _confirm(root, item, _message(item, local["digest"]))
    spec = Specification.model_validate(
        json.loads(Path(args.spec).read_text(), object_pairs_hook=unique_fields)
    )
    _check(
        len(set(spec.include)) == len(spec.include)
        and spec.entry in spec.include
        and spec.entry.endswith(".py"),
        "invalid_selection",
    )
    files = {name: run["files"][name] for name in spec.include}
    ws.validate(files)
    for name, content in files.items():
        _check(
            _git(root, "cat-file", "blob", commit + ":" + name) == content.encode(),
            "source_mismatch",
        )
    _check(len({c.value for c in spec.checks}) == len(spec.checks), "duplicate_check")
    for case in spec.checks:
        _check(not ws.SECRET.search(case.value + case.expected_stdout), "private_example")
        payload(files, ["python", "-B", "./" + spec.entry, case.value])
    return {
        "run": run["run_id"],
        "workspace": run["digest"],
        "commit": commit,
        "tree": item["tree"],
        "image": run["image"],
        "files": files,
        "entry": spec.entry,
        "checks": [c.model_dump() for c in spec.checks],
    }


def _key(key):
    _check(re.fullmatch("[a-zA-Z0-9_-]{40,256}", key), "invalid_caller_key")
    return _sha(key)


class Site:
    def __init__(self, dsn, executor):
        self.dsn = dsn
        self.executor = executor

    def connect(self):
        return psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)

    def initialize(self, name, port, key):
        _check(re.fullmatch("[a-z0-9-]{1,48}", name) and 1024 <= port <= 65535, "invalid_site")
        profile = {
            "id": uuid4().hex,
            "name": name,
            "port": port,
            "caller": _key(key),
            "image": self.executor.image,
            "daemon": self.executor.daemon_id(),
            "gid": self.executor.kvm_gid,
            "protocol": "python-argv-v1",
        }
        with self.connect() as db, db.transaction():
            db.execute("""CREATE TABLE release_operation (
                id text PRIMARY KEY, manifest jsonb NOT NULL, state text NOT NULL,
                results jsonb, recorded_at timestamptz NOT NULL DEFAULT now())""")
            db.execute("""CREATE TABLE release_site (
                singleton boolean PRIMARY KEY CHECK(singleton),
                profile jsonb NOT NULL, generation bigint NOT NULL,
                active text REFERENCES release_operation, guest text)""")
            db.execute("INSERT INTO release_site VALUES (true,%s,0,NULL,NULL)", (Jsonb(profile),))
        return profile

    def _current(self, db, lock=False, *, verify=True):
        row = db.execute(
            "SELECT * FROM release_site WHERE singleton" + (" FOR UPDATE" if lock else "")
        ).fetchone()
        profile = row["profile"]
        if verify:
            _check(
                (profile["image"], profile["gid"], profile["daemon"])
                == (self.executor.image, self.executor.kvm_gid, self.executor.daemon_id()),
                "target_changed",
            )
        return {k: row[k] for k in ("profile", "generation", "active")}

    @staticmethod
    def _operation(db, key):
        row = db.execute("SELECT * FROM release_operation WHERE id=%s", (key,)).fetchone()
        _check(row and _digest(row["manifest"]) == key, "missing_or_invalid_operation")
        return row

    def receipt(self, key):
        with self.connect() as db:
            op = self._operation(db, key)
            site = self._current(db, verify=False)
        _check(op["manifest"]["target"]["profile"] == site["profile"], "target_changed")
        return {
            "operation": key,
            "state": op["state"],
            "active": site["active"],
            "generation": site["generation"],
            "results": op["results"],
            "action": op["manifest"]["action"],
        }

    def proposal(self, action, *, bundle=None, previous=None):
        with self.connect() as db:
            target = self._current(db, verify=action != "stop")
            if action == "rollback":
                row = self._operation(db, previous)
                _check(
                    row["state"] == "activated"
                    and previous != target["active"]
                    and row["manifest"]["target"]["profile"] == target["profile"],
                    "invalid_prior_release",
                )
                bundle = row["manifest"]["bundle"]
            elif action == "stop":
                _check(bundle is None, "invalid_action")
            else:
                _check(action == "deploy" and bundle, "invalid_action")
        if bundle:
            _check(bundle["image"] == target["profile"]["image"], "wrong_image")
        manifest = {"action": action, "target": target, "bundle": bundle, "previous": previous}
        return {"review": manifest, "digest": _digest(manifest)}

    def _guard(self, db, target):
        _check(self._current(db) == target, "generation_changed")

    def _reserve(self, db, target):
        # One launcher per target. Only the next lock holder can reap a dead caller.
        _check(db.execute("SELECT pg_try_advisory_lock(447701) AS ok").fetchone()["ok"], "busy")
        self._guard(db, target)
        guest = db.execute("SELECT guest FROM release_site WHERE singleton").fetchone()["guest"]
        if guest:
            self.executor.reclaim(guest, target["profile"]["daemon"])
            db.execute("UPDATE release_site SET guest=NULL WHERE singleton AND guest=%s", (guest,))

    def _call(self, db, target, bundle, value):
        _check(not ws.SECRET.search(value) and "\x00" not in value, "invalid_input")
        argv = ["python", "-B", "./" + bundle["entry"], value]
        digest = sha256(payload(bundle["files"], argv)).hexdigest()

        def register(container, daemon):
            _check(daemon == target["profile"]["daemon"], "target_changed")
            with db.transaction():
                _check(self._current(db, True) == target, "generation_changed")
                db.execute("UPDATE release_site SET guest=%s WHERE singleton", (container,))

            def clear(_reading=None):
                db.execute(
                    "UPDATE release_site SET guest=NULL WHERE singleton AND guest=%s", (container,)
                )

            return clear

        result = self.executor.run(
            bundle["files"], argv, before_start=register, check=lambda: self._guard(db, target)
        )
        self._guard(db, target)
        output = result.get("stdout")
        _check(
            result.get("image") == bundle["image"]
            and result.get("input_sha256") == digest
            and isinstance(output, str)
            and ws.assess(_sha(output), result) == "passed"
            and "\ufffd" not in output
            and not result.get("stderr")
            and not ws.SECRET.search(output),
            "invalid_response",
        )
        return output, digest

    def apply(self, plan, approval):
        item = plan["review"]
        _check(approval == _digest(item) == plan["digest"], "approval_mismatch")
        target = item["target"]
        with self.connect() as db:
            if db.execute("SELECT 1 FROM release_operation WHERE id=%s", (approval,)).fetchone():
                return self.receipt(approval)
            if item["action"] != "stop":
                self._reserve(db, target)
            with db.transaction():
                _check(
                    self._current(db, True, verify=item["action"] != "stop") == target,
                    "generation_changed",
                )
                db.execute(
                    "INSERT INTO release_operation (id,manifest,state) VALUES (%s,%s,'unconfirmed')",
                    (approval, Jsonb(item)),
                )
                if item["action"] == "stop":
                    db.execute(
                        "UPDATE release_site SET active=NULL,generation=generation+1 WHERE singleton"
                    )
                    db.execute(
                        "UPDATE release_operation SET state='stopped' WHERE id=%s", (approval,)
                    )
            if item["action"] == "stop":
                return self.receipt(approval)
            results = []
            for test in item["bundle"]["checks"]:
                output, digest = self._call(db, target, item["bundle"], test["value"])
                passed = output == test["expected_stdout"]
                results.append({"input": digest, "output": _sha(output), "passed": passed})
                if not passed:
                    break
            passed = bool(results) and all(r["passed"] for r in results)
            with db.transaction():
                _check(self._current(db, True) == target, "generation_changed")
                if passed:
                    db.execute(
                        "UPDATE release_site SET active=%s,generation=generation+1 WHERE singleton",
                        (approval,),
                    )
                db.execute(
                    "UPDATE release_operation SET state=%s,results=%s WHERE id=%s",
                    ("activated" if passed else "rejected", Jsonb(results), approval),
                )
        return self.receipt(approval)

    def invoke(self, profile, generation, value):
        with self.connect() as db:
            target = self._current(db)
            _check(
                target["profile"] == profile
                and target["generation"] == generation
                and target["active"],
                "inactive",
            )
            self._reserve(db, target)
            row = self._operation(db, target["active"])
            _check(
                row["state"] == "activated" and row["manifest"]["target"]["profile"] == profile,
                "invalid_activation",
            )
            text, _ = self._call(db, target, row["manifest"]["bundle"], value)
            return {"operation": row["id"], "generation": generation, "text": text}


def application(site, key):
    with site.connect() as db:
        profile = site._current(db)["profile"]
    _check(hmac.compare_digest(profile["caller"], _key(key)), "wrong_caller")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.router.route_class = FramedRoute

    @app.post("/invoke/{generation}")
    def invoke(request: Request, generation: int, body: Invocation):
        tokens = request.headers.getlist("authorization")
        if len(tokens) != 1 or not hmac.compare_digest(
            tokens[0].encode(), ("Bearer " + key).encode()
        ):
            raise HTTPException(401, "unauthorized")
        try:
            return site.invoke(profile, generation, body.value)
        except (ValueError, KeyError, TypeError, psycopg.Error):
            raise HTTPException(409, "execution_unavailable") from None

    return app, profile["port"]
