"""One-way transfer of a terminal workstation revision between two trusted services."""

import hmac
import json
import time
from hashlib import sha256

import httpx
from psycopg.types.json import Jsonb
from pydantic import Field, SecretStr

from . import access, authorization
from . import workspace as ws
from .git_snapshot import _paths
from .storage import (
    MAX_TOOL_CALLS,
    StorageError,
    _check_session,
    _digest,
    _event,
    _outstanding,
    _policy_digests,
    _require,
    _run,
    _snapshot,
    _workspace_chain,
)
from .workstation import Model


class Signed(Model):
    body: dict
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")


class Offer(Model):
    target: Signed
    files: list[str] = Field(min_length=1, max_length=128)
    history: list[int] = Field(max_length=32)
    prompt: str = Field(min_length=1, max_length=4096)
    max_tool_calls: int = Field(ge=1, le=MAX_TOOL_CALLS)
    approve: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class Pair(Model):
    source: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    server: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    tenant: str
    user: str
    approver: str
    receiver: str
    secret: SecretStr = Field(min_length=32, max_length=256)

    def check(self, station, people):
        expected = self.approver if station else self.receiver
        if (
            self.source == self.server
            or (station and station != self.source)
            or not any(
                p.owner == (self.tenant, self.user)
                and p.id == expected
                and p.approve == bool(station)
                and not p.restricted
                for p in people
            )
            or any(self.secret.get_secret_value() == p.token.get_secret_value() for p in people)
        ):
            raise ValueError("Invalid transfer pair")

    def authorize(self, caller, sending):
        _require(
            caller.owner == (self.tenant, self.user)
            and caller.id == (self.approver if sending else self.receiver)
            and caller.approve == sending,
            "role_mismatch",
        )

    def sign(self, purpose, body):
        material = _digest(
            [
                "station-v1",
                purpose,
                self.source,
                self.server,
                self.tenant,
                self.user,
                self.approver,
                self.receiver,
                body,
            ]
        )
        signature = hmac.digest(
            self.secret.get_secret_value().encode(), material.encode(), "sha256"
        ).hex()
        return Signed(body=body, signature=signature)

    def verify(self, purpose, envelope):
        expected = self.sign(purpose, envelope.body)
        _require(hmac.compare_digest(envelope.signature, expected.signature), "role_mismatch")
        return envelope.body

    def _source_ref(self, source):
        return self.sign("origin", {"origin": source}).signature

    def target(self, store, gateway, *, prior_digest=None):
        with store._transaction("api", (self.tenant, self.user)) as db:
            version, rules = authorization.current(db)
            digests = _policy_digests(rules)
            digest = prior_digest if prior_digest in digests else digests[0]
            policy = {"policy": digest, "version": version} if rules else {}
        return self.sign(
            "target",
            {
                **policy,
                "server": self.server,
                "tenant": self.tenant,
                "user": self.user,
                "receiver": self.receiver,
                "image": store.workspace_image,
                "destination": gateway.destination,
            },
        )

    def export(self, store, caller, run_id, offer):
        self.authorize(caller, True)
        target = self.verify("target", offer.target)
        try:
            _paths(offer.files)
        except ValueError:
            raise StorageError("invalid_selection") from None
        _require(
            offer.prompt.strip()
            and "\x00" not in offer.prompt
            and not ws.SECRET.search(offer.prompt)
        )
        _require(
            offer.history == sorted(set(offer.history))
            and all(0 < n < 2**63 for n in offer.history)
        )
        with store._transaction("api", caller.owner) as db:
            run = _run(db, run_id)
            sid = run["session_id"]
            session = db.execute(
                "SELECT seq FROM sessions WHERE id=%s FOR UPDATE", (sid,)
            ).fetchone()
            prior = db.execute(
                "SELECT * FROM station_transfers WHERE session_id=%s", (sid,)
            ).fetchone()
            initial = _event(db, run, "run.queued")
            profile = initial.get("workstation", {})
            _require(
                profile.get("name") == self.source
                and run["workspace_image"] == store.workspace_image
                and _digest(initial) == run["request_digest"]
                and run["status"] == "succeeded"
                and not _outstanding(db, run_id),
                "conflict",
            )
            if not prior:
                _check_session(db, sid)
            _require(
                not db.execute(
                    "SELECT 1 FROM guests WHERE session_id=%s AND released_at IS NULL", (sid,)
                ).fetchone(),
                "conflict",
            )
            version, digest, _ = _workspace_chain(db, run, initial, revisions=[])
            current = _snapshot(db, sid)
            _require((current["version"], current["digest"]) == (version, digest), "conflict")
            original = _snapshot(db, sid, initial["input_revision"])
            _require(original["digest"] == initial["input_digest"], "conflict")
            last = db.execute(
                "SELECT seq,kind,run_id FROM events WHERE session_id=%s ORDER BY seq DESC LIMIT 1",
                (sid,),
            ).fetchone()
            _require(
                last == {"seq": session["seq"], "kind": "run.succeeded", "run_id": run_id},
                "conflict",
            )
            history = db.execute(
                """SELECT seq,kind FROM events WHERE run_id=%s AND seq=ANY(%s)
                    AND kind IN ('run.queued','tool.completed','run.succeeded') ORDER BY seq""",
                (run_id, offer.history),
            ).fetchall()
            _require([item["seq"] for item in history] == offer.history, "invalid_history")
            # The result of a mixed-input run can depend on every input.
            mixed = (
                profile["classification"] != "synthetic" or "station" in profile["labels"].values()
            )
            files = {}
            for name in sorted(offer.files):
                _require(
                    profile["labels"].get(name) == "synthetic" and name in current["files"],
                    "role_mismatch",
                )
                data = current["files"][name]
                _require(not mixed or original["files"].get(name) == data, "role_mismatch")
                files[name] = data
            manifest = {
                "source": self.source,
                "session": sid,
                "run": run_id,
                "generation": run["generation"],
                "through": session["seq"],
                "version": version,
                "target": target,
                "history": history,
                "files": {n: sha256(v.encode()).hexdigest() for n, v in files.items()},
                "classification": "synthetic",
                "prompt": offer.prompt,
                "max_tool_calls": offer.max_tool_calls,
            }
            version, rules = authorization.current(db)
            digests = _policy_digests(rules)
            _require(target.get("policy") in digests, "policy_changed")
            if rules:
                labels, origins = authorization.provenance(db, rules, sid)
                approver = rules.subject(caller.owner, caller.id)
                recipient = rules.subject(caller.owner, self.receiver)
                _require(approver and approver.approve and recipient, "policy_access")
                labels.update({rules.workspace, approver.initial, recipient.initial})
                labels.update(rules.classify([files, offer.prompt, history]))
                _require(
                    rules.eligible(approver, labels)
                    and rules.eligible(recipient, labels)
                    and all("transfer" in rules.classes[label].delivery for label in labels),
                    "policy_access",
                )
                manifest["handling"] = {
                    "version": version,
                    "labels": sorted(labels),
                    "origins": sorted(self._source_ref(source) for source in origins),
                }
            operation = _digest(manifest)
            if prior:
                if prior["operation"] != operation and len(digests) == 2:
                    # Recover an existing seal only when the entire operation matches.
                    other = next(d for d in digests if d != target["policy"])
                    manifest["target"] = {**target, "policy": other}
                    operation = _digest(manifest)
                _require(
                    prior["operation"] == operation and prior["approver"] == caller.id, "conflict"
                )
            envelope = self.sign(
                "export", {"manifest": manifest, "files": files, "until": int(time.time()) + 180}
            )
            _require(
                len(json.dumps(envelope.model_dump(), ensure_ascii=False).encode()) <= 100_000,
                "too_large",
            )
            if not offer.approve:
                return {
                    "operation": operation,
                    "manifest": manifest,
                    "sealed": bool(prior),
                    "receipt": prior and prior["receipt"],
                }
            _require(offer.approve == operation, "conflict")
            if not prior:
                db.execute("SET LOCAL ROLE polyagent_approver")
                db.execute(
                    """INSERT INTO station_transfers
                (session_id,run_id,tenant_id,user_id,operation,approver,cursor)
                VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (sid, run_id, *caller.owner, operation, caller.id, session["seq"]),
                )
            return envelope

    def inquiry(self, store, caller, run_id):
        """Carry the sealed reference only, even if the original route has changed."""
        self.authorize(caller, True)
        with store._observe_run(caller.owner, run_id) as (db, run):
            seal = db.execute(
                """SELECT operation,cursor FROM station_transfers
                WHERE run_id=%s AND approver=%s""",
                (run_id, caller.id),
            ).fetchone()
            _require(seal, "not_found")
            return self.sign(
                "inquiry",
                {
                    "session": run["session_id"],
                    "run": run_id,
                    "operation": seal["operation"],
                    "through": seal["cursor"],
                    "until": int(time.time()) + 180,
                },
            )

    def recover(self, store, caller, packet):
        """Attest an existing admission. Never enqueue, even on a lookup miss."""
        self.authorize(caller, False)
        query = self.verify("inquiry", packet)
        _require(query["until"] > int(time.time()), "expired")
        key = "arrival-" + _digest([self.source, query["session"]])
        with store._transaction("api", caller.owner, snapshot=True) as db:
            run = db.execute(
                """SELECT r.id,r.session_id FROM sessions s JOIN runs r ON r.session_id=s.id
                WHERE s.opening=%s AND r.request_key=%s""",
                (_digest([caller.id, key]), key),
            ).fetchone()
            _require(run, "not_found")
            _require(access.permitted(db, sessions=[run["session_id"]]), "policy_access")
            queued = _event(db, run, "run.queued")
            arrival = queued.get("arrival") if queued else None
            _require(
                arrival
                and queued.get("recipient") == caller.id
                and arrival["source"] == self.source
                and arrival["target"]["server"] == self.server
                and arrival["target"]["receiver"] == caller.id
                and all(arrival[k] == query[k] for k in ("run", "session", "through"))
                and _digest(arrival) == query["operation"],
                "not_found",
            )
            return self._receipt(
                query["operation"], arrival["through"], run["session_id"], run["id"]
            )

    def receive(self, store, gateway, caller, packet):
        self.authorize(caller, False)
        body = self.verify("export", packet)
        manifest = body["manifest"]
        _require(body["until"] > int(time.time()), "expired")
        target = manifest["target"]
        _require(
            target == self.target(store, gateway, prior_digest=target.get("policy")).body,
            "conflict",
        )
        files = body["files"]
        _require(
            manifest["classification"] == "synthetic"
            and manifest["files"] == {n: sha256(v.encode()).hexdigest() for n, v in files.items()},
            "conflict",
        )
        operation = _digest(manifest)
        key = "arrival-" + _digest([self.source, manifest["session"]])
        with store._transaction("api", caller.owner) as db:
            _, rules = authorization.current(db)
            sources = set()
            if rules:
                known = {
                    self._source_ref(name): name
                    for name in ("@legacy", "@workspace", *rules.documents, *rules.results)
                }
                refs = manifest.get("handling", {}).get("origins")
                _require(isinstance(refs, list) and set(refs) <= known.keys(), "policy_source")
                sources = {known[ref] for ref in refs}
        rid = store.enqueue(
            caller.owner,
            None,
            key,
            manifest["prompt"],
            "agent",
            recipient=caller.id,
            workspace=True,
            initial_files=files,
            arrival=manifest,
            arrival_sources=sources,
            max_tool_calls=manifest["max_tool_calls"],
        )
        sid = store.get_run(caller.owner, rid)["session_id"]
        return self._receipt(operation, manifest["through"], sid, rid)

    def _receipt(self, operation, through, sid, rid):
        return self.sign(
            "receipt",
            {
                "operation": operation,
                "through": through,
                "server": self.server,
                "session_id": sid,
                "id": rid,
            },
        )

    def confirm(self, store, caller, run_id, packet):
        self.authorize(caller, True)
        receipt = self.verify("receipt", packet)
        with store._transaction("approver", caller.owner) as db:
            row = db.execute(
                """UPDATE station_transfers SET receipt=%s WHERE run_id=%s
                AND operation=%s AND approver=%s AND cursor=%s AND (receipt IS NULL OR receipt=%s)
                RETURNING receipt""",
                (
                    Jsonb(receipt),
                    run_id,
                    receipt["operation"],
                    caller.id,
                    receipt["through"],
                    Jsonb(receipt),
                ),
            ).fetchone()
            _require(row, "conflict")
        return row["receipt"]


def transfer(args, source_token, server_token, prompt):
    if source_token == server_token or args.port == args.target_port:
        raise ValueError("separate_endpoints")

    def connect(port, token):
        return httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": "Bearer " + token},
            follow_redirects=False,
            trust_env=False,
            timeout=20,
        )

    with connect(args.port, source_token) as pc, connect(args.target_port, server_token) as server:
        path = f"/runs/{args.run_id}/transfer"
        if args.action == "station-reconcile":
            inquiry = pc.get(path + "/inquiry").raise_for_status().json()
            receipt = server.post("/arrival/receipt", json=inquiry).raise_for_status().json()
            result = pc.post(path + "/receipt", json=receipt).raise_for_status().json()
            print(json.dumps(result, sort_keys=True))
            return
        target = server.get("/arrival").raise_for_status().json()
        offer = Offer(
            target=Signed.model_validate(target),
            files=args.file,
            history=args.event,
            prompt=prompt,
            max_tool_calls=args.max_tool_calls,
            approve=args.approve,
        )
        body = pc.post(path, json=offer.model_dump()).raise_for_status().json()
        if args.approve:
            receipt = server.post("/arrival", json=body).raise_for_status().json()
            body = pc.post(path + "/receipt", json=receipt).raise_for_status().json()
        print(json.dumps(body, sort_keys=True))
