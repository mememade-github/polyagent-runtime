"""Session run discovery and workspace policy checks across clients."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from uuid import uuid4

import pgserver
import pytest
from fake_inference import FakeInference, text, tool_call
from fastapi.testclient import TestClient

from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.authorization import Rules
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store

KEY = "test-gateway"
IMAGE = "sha256:" + "a" * 64


class _StubExecutor:
    image = IMAGE

    def daemon_id(self) -> str:
        return "offline-stub"


def _make_policy(url: str, owner: tuple[str, str], *, markers: dict[str, str], low_access=None):
    tenant, user = owner
    base = {
        "tenant": tenant,
        "user": user,
        "purpose": "engineering",
        "initial": "default",
    }
    return Rules.model_validate(
        {
            "network": "offline",
            "workspace": "default",
            "legacy": "default",
            "targets": {
                "local": {
                    "url": url,
                    "model": "local-agent",
                    "deployment": "e" * 64,
                    "upstream": "http://inference/v1",
                    "profile": "p1",
                    "external": False,
                }
            },
            "classes": {
                "default": {
                    "purposes": ["engineering"],
                    "targets": ["local"],
                    "tools": ["workspace_read", "workspace_patch", "run_command", "ask_user"],
                    "delivery": [],
                },
                "internal": {
                    "purposes": ["engineering"],
                    "targets": ["local"],
                    "tools": ["workspace_read", "workspace_patch", "run_command", "ask_user"],
                    "delivery": [],
                },
            },
            "subjects": [
                {**base, "id": "requester", "access": ["default", "internal"]},
                {**base, "id": "low", "access": list(low_access or ["default"])},
                {**base, "id": "reviewer", "access": ["default", "internal"], "approve": True},
            ],
            "documents": {},
            "results": {
                "workspace_read": "default",
                "workspace_patch": "default",
                "run_command": "default",
                "ask_user": "default",
            },
            "markers": markers,
        }
    )


def _auth(p: Principal) -> dict[str, str]:
    return {"Authorization": "Bearer " + p.token.get_secret_value()}


@pytest.fixture
def env(tmp_path):
    with pgserver.get_server(tmp_path / "pg") as pg:
        store = Store(pg.get_uri(), workspace_image=IMAGE)
        store.migrate()
        store.check(worker=True)
        owner = (uuid4().hex, "editor")
        requester = Principal(id="requester", tenant=owner[0], user=owner[1], token=token_urlsafe())
        low = Principal(id="low", tenant=owner[0], user=owner[1], token=token_urlsafe())
        reviewer = Principal(
            id="reviewer",
            tenant=owner[0],
            user=owner[1],
            token=token_urlsafe(),
            approve=True,
            revise=True,
        )
        other_owner = Principal(
            id="outsider", tenant=owner[0], user="someone_else", token=token_urlsafe()
        )
        preview_only = Principal(
            id="viewer", tenant=owner[0], user=owner[1], token=token_urlsafe(), preview_only=True
        )
        artifact_only = Principal(
            id="art", tenant=owner[0], user=owner[1], token=token_urlsafe(), artifact_only=True
        )
        share_viewer = Principal(
            id="member",
            tenant=owner[0],
            user="peer",
            token=token_urlsafe(),
            review_owner=owner[1],
        )
        principals = [
            requester,
            low,
            reviewer,
            other_owner,
            preview_only,
            artifact_only,
            share_viewer,
        ]
        yield {
            "store": store,
            "owner": owner,
            "requester": requester,
            "low": low,
            "reviewer": reviewer,
            "other_owner": other_owner,
            "preview_only": preview_only,
            "artifact_only": artifact_only,
            "share_viewer": share_viewer,
            "principals": principals,
        }


def _setup_fake(fake: FakeInference) -> None:
    fake.route_headers = [
        ("x-litellm-model-id", "e" * 64),
        ("x-litellm-model-api-base", "http://inference/v1"),
        ("x-litellm-attempted-retries", "0"),
        ("x-litellm-attempted-fallbacks", "0"),
    ]
    fake.deployments = [
        {
            "model_name": fake.model,
            "model_info": {"id": "e" * 64, "db_model": False},
            "litellm_params": {
                "api_base": "http://inference/v1",
                "model": "p1",
                "num_retries": 0,
                "custom_llm_provider": "openai",
            },
        }
    ]


def test_session_runs_discovers_pending_revised_paused_completed_and_paginates(env):
    store = env["store"]
    owner = env["owner"]
    requester = env["requester"]
    reviewer = env["reviewer"]

    read_a = tool_call(json.dumps({"path": "a.py", "offset": 0}), name="workspace_read", pieces=2)
    with FakeInference(KEY, replies=[read_a, text("first done"), text("second done")]) as fake:
        _setup_fake(fake)
        store.install_policy(_make_policy(fake.url, owner, markers={}), 0)
        gateway = Gateway(fake.url, fake.model, KEY)
        worker = Worker(store, gateway, "agent", executor=_StubExecutor())
        app = create_app(store, env["principals"], gateway, mode="agent", embedded_worker=False)

        with TestClient(app, headers=_auth(requester)) as client:
            sid = client.post("/sessions", json={}).raise_for_status().json()["id"]
            assert (
                client.put(
                    f"/sessions/{sid}/workspace",
                    json={"if_version": 0, "files": {"a.py": "x = 1\n", "b.py": "y = 2\n"}},
                ).status_code
                == 200
            )
            # Empty session has no runs.
            assert client.get(f"/sessions/{sid}/runs").json() == {"items": [], "next": None}

            # Submit run 1 and pause at awaiting_approval.
            rid1 = (
                client.post(
                    f"/sessions/{sid}/runs",
                    headers={"Idempotency-Key": "r1"},
                    json={"prompt": "read a", "workspace": True, "max_tool_calls": 1},
                )
                .raise_for_status()
                .json()["id"]
            )
            assert worker.once()

            # A brand-new client with only session_id discovers the pending approval.
            listed = client.get(f"/sessions/{sid}/runs?active_only=true").raise_for_status().json()
            assert listed["next"] is None
            assert len(listed["items"]) == 1
            item = listed["items"][0]
            assert item["id"] == rid1
            assert item["status"] == "awaiting_approval"
            assert item["workspace_revision"] == 1
            assert item["delivery"] == {"recipient": "requester", "receipt": None}
            full = client.get(f"/runs/{rid1}").raise_for_status().json()
            assert item["pending_approval"]["id"] == full["approval"]["id"]
            assert item["pending_approval"]["digest"] == full["approval"]["digest"]
            assert item["pending_approval"]["tool"] == "workspace_read"
            assert item["pending_approval"]["version"] == 1

            # Revising the approval updates pending_approval immediately.
            revised = (
                client.post(
                    f"/approvals/{full['approval']['id']}/revise",
                    headers=_auth(reviewer),
                    json={
                        "digest": full["approval"]["digest"],
                        "args": {"path": "b.py", "offset": 0},
                    },
                )
                .raise_for_status()
                .json()
            )
            listed_rev = client.get(f"/sessions/{sid}/runs?active_only=true").json()["items"][0]
            assert listed_rev["pending_approval"]["id"] == revised["id"]
            assert listed_rev["pending_approval"]["digest"] == revised["digest"]

            # Pausing reflects status == 'paused' cleanly.
            pause_id = uuid4().hex
            p_res = client.post(f"/runs/{rid1}/pause", json={"id": pause_id})
            assert p_res.status_code == 200 and p_res.json()["status"] == "paused"
            listed_paused = client.get(f"/sessions/{sid}/runs?active_only=true").json()["items"][0]
            assert listed_paused["status"] == "paused"

            # Resume, approve, complete run 1.
            assert client.post(f"/runs/{rid1}/resume", json={"id": pause_id}).status_code == 204
            assert (
                client.post(
                    f"/approvals/{revised['id']}/decision",
                    headers=_auth(reviewer),
                    json={"digest": revised["digest"], "approve": True},
                ).status_code
                == 204
            )
            assert worker.once()
            done1 = client.get(f"/runs/{rid1}").json()
            assert done1["status"] == "succeeded"

            # No active runs remain, but full session run listing shows run 1 unacknowledged.
            assert client.get(f"/sessions/{sid}/runs?active_only=true").json()["items"] == []
            all_runs = client.get(f"/sessions/{sid}/runs").json()
            assert len(all_runs["items"]) == 1
            assert all_runs["items"][0]["status"] == "succeeded"
            assert all_runs["items"][0]["pending_approval"] is None
            assert all_runs["items"][0]["delivery"]["receipt"] is None

            # Acknowledge delivery receipt and verify listing reflects receipt event_id.
            events = [
                json.loads(line[6:])
                for line in client.get(f"/runs/{rid1}/events").text.splitlines()
                if line.startswith("data: ")
            ]
            succeeded_eid = events[-1]["id"]
            assert (
                client.post(f"/runs/{rid1}/receipt", json={"event_id": succeeded_eid}).status_code
                == 204
            )
            acked = client.get(f"/sessions/{sid}/runs").json()["items"][0]
            assert acked["delivery"]["receipt"]["event_id"] == succeeded_eid

            # Second run verifies newest-first ordering and before/limit pagination.
            rid2 = (
                client.post(
                    f"/sessions/{sid}/runs",
                    headers={"Idempotency-Key": "r2"},
                    json={"prompt": "second", "workspace": True, "max_tool_calls": 1},
                )
                .raise_for_status()
                .json()["id"]
            )
            assert worker.once()
            page1 = client.get(f"/sessions/{sid}/runs?limit=1").raise_for_status().json()
            assert [r["id"] for r in page1["items"]] == [rid2]
            assert page1["next"] == page1["items"][0]["seq"]
            page2 = (
                client.get(f"/sessions/{sid}/runs?limit=1&before={page1['next']}")
                .raise_for_status()
                .json()
            )
            assert [r["id"] for r in page2["items"]] == [rid1]
            assert page2["next"] is None


def test_session_runs_enforces_owner_role_validation_and_policy_recheck(env):
    store = env["store"]
    owner = env["owner"]
    requester = env["requester"]
    low = env["low"]

    with FakeInference(KEY, replies=[text("ok")]) as fake:
        _setup_fake(fake)
        gateway = Gateway(fake.url, fake.model, KEY)
        app = create_app(store, env["principals"], gateway, mode="agent", embedded_worker=False)

        with TestClient(app, headers=_auth(requester)) as client:
            sid = client.post("/sessions", json={}).raise_for_status().json()["id"]
            marker = "restricted-session-marker"
            assert (
                client.put(
                    f"/sessions/{sid}/workspace",
                    json={"if_version": 0, "files": {"secret.txt": marker}},
                ).status_code
                == 200
            )
            # Without policy: unknown or other-owner session returns 404.
            assert client.get(f"/sessions/{uuid4()}/runs").status_code == 404
            assert (
                client.get(f"/sessions/{sid}/runs", headers=_auth(env["other_owner"])).status_code
                == 404
            )
            for restricted in (env["preview_only"], env["artifact_only"], env["share_viewer"]):
                assert (
                    client.get(f"/sessions/{sid}/runs", headers=_auth(restricted)).status_code
                    == 403
                )
            assert client.get(f"/sessions/{sid}/runs?limit=0").status_code == 422
            assert client.get(f"/sessions/{sid}/runs?limit=101").status_code == 422
            assert client.get(f"/sessions/{sid}/runs?before=0").status_code == 422

            # Install policy: unknown/other-owner session returns 403 (no existence oracle).
            store.install_policy(_make_policy(fake.url, owner, markers={}), 0)
            assert client.get(f"/sessions/{uuid4()}/runs").status_code == 403
            assert (
                client.get(f"/sessions/{sid}/runs", headers=_auth(env["other_owner"])).status_code
                == 403
            )

            # Before marker rotation, low can list session runs.
            assert client.get(f"/sessions/{sid}/runs", headers=_auth(low)).status_code == 200

            # Rotate policy to classify workspace content as internal.
            store.install_policy(_make_policy(fake.url, owner, markers={marker: "internal"}), 1)
            assert client.get(f"/sessions/{sid}/runs", headers=_auth(low)).status_code == 403
            assert client.get(f"/sessions/{sid}/runs", headers=_auth(requester)).status_code == 200


@pytest.mark.parametrize("git_only", [False, True])
def test_put_workspace_requires_current_access_after_marker_rotation(env, git_only):
    store = env["store"]
    owner = env["owner"]
    requester = env["requester"]
    low = env["low"]

    with FakeInference(KEY, replies=[text("ok")]) as fake:
        _setup_fake(fake)
        store.install_policy(_make_policy(fake.url, owner, markers={}), 0)
        gateway = Gateway(fake.url, fake.model, KEY)
        app = create_app(store, env["principals"], gateway, mode="agent", embedded_worker=False)

        with TestClient(app, headers=_auth(requester)) as client:
            sid = client.post("/sessions", json={}).raise_for_status().json()["id"]
            marker = "ab" * 20 if git_only else "formerly-ordinary-workspace-text"
            files = {"note.txt": "hello\n" if git_only else marker}
            upload = {"if_version": 0, "files": files}
            if git_only:
                upload["git_source"] = {
                    "commit": marker,
                    "blobs": {"note.txt": "ce013625030ba8dba906f756967f9e9ca394464a"},
                }
            assert (
                client.put(
                    f"/sessions/{sid}/workspace",
                    json=upload,
                ).status_code
                == 200
            )
            assert client.get(f"/sessions/{sid}/workspace", headers=_auth(low)).status_code == 200

            # Rotate marker so v1 becomes 'internal'.
            store.install_policy(_make_policy(fake.url, owner, markers={marker: "internal"}), 1)

            # low is denied GET, PUT at current version, and PUT at stale version (no oracle).
            assert client.get(f"/sessions/{sid}/workspace", headers=_auth(low)).status_code == 403
            assert client.get(f"/sessions/{sid}/runs", headers=_auth(low)).status_code == 403
            assert client.put(f"/sessions/{sid}/workspace", json=upload).status_code == 409
            fresh = client.post("/sessions", json={}).raise_for_status().json()["id"]
            assert (
                client.put(
                    f"/sessions/{fresh}/workspace", headers=_auth(low), json=upload
                ).status_code
                == 403
            )
            request = {"prompt": "Review files", "workspace": True, "max_tool_calls": 1}
            for endpoint, payload in (
                (f"/sessions/{sid}/runs", request),
                ("/runs", {"mode": "agent", "request": request, "initial": upload}),
            ):
                denied = client.post(
                    endpoint,
                    headers={**_auth(low), "Idempotency-Key": str(uuid4())},
                    json=payload,
                )
                assert denied.status_code == 403
                assert marker not in denied.text
            assert client.get(f"/sessions/{sid}/runs").json()["items"] == []
            for stale_or_current in (1, 0):
                denied = client.put(
                    f"/sessions/{sid}/workspace",
                    headers=_auth(low),
                    json={"if_version": stale_or_current, "files": {"note.txt": "clean"}},
                )
                assert denied.status_code == 403
                assert marker not in denied.text

            # Workspace remains untouched at v1.
            snap = client.get(f"/sessions/{sid}/workspace").raise_for_status().json()
            assert snap["version"] == 1 and snap["files"] == files

            # High-clearance principal can overwrite with clean text, preserving session provenance.
            up2 = client.put(
                f"/sessions/{sid}/workspace",
                json={"if_version": 1, "files": {"note.txt": "clean"}},
            )
            assert up2.status_code == 200 and up2.json()["version"] == 2
            # Provenance of the prior restricted body stays monotonic: low still denied.
            assert client.get(f"/sessions/{sid}/workspace", headers=_auth(low)).status_code == 403
            assert (
                client.put(
                    f"/sessions/{sid}/workspace",
                    headers=_auth(low),
                    json={"if_version": 2, "files": {"note.txt": "low edit"}},
                ).status_code
                == 403
            )

            # Once policy grants low 'internal' access, low can read and edit again.
            store.install_policy(
                _make_policy(
                    fake.url,
                    owner,
                    markers={marker: "internal"},
                    low_access=["default", "internal"],
                ),
                2,
            )
            assert client.get(f"/sessions/{sid}/workspace", headers=_auth(low)).status_code == 200
            up3 = client.put(
                f"/sessions/{sid}/workspace",
                headers=_auth(low),
                json={"if_version": 2, "files": {"note.txt": "authorized low edit"}},
            )
            assert up3.status_code == 200 and up3.json()["version"] == 3


def test_concurrent_workspace_put_race_preserves_single_winner_and_409_loser(env):
    store = env["store"]
    owner = env["owner"]
    requester = env["requester"]

    with FakeInference(KEY, replies=[text("ok")]) as fake:
        _setup_fake(fake)
        store.install_policy(_make_policy(fake.url, owner, markers={}), 0)
        gateway = Gateway(fake.url, fake.model, KEY)
        app = create_app(store, env["principals"], gateway, mode="agent", embedded_worker=False)

        with TestClient(app, headers=_auth(requester)) as client:
            sid = client.post("/sessions", json={}).raise_for_status().json()["id"]
            assert (
                client.put(
                    f"/sessions/{sid}/workspace",
                    json={
                        "if_version": 0,
                        "files": {"calc.py": "def add(a, b):\n    return a - b\n"},
                    },
                ).status_code
                == 200
            )

            def save(note: str) -> int:
                return client.put(
                    f"/sessions/{sid}/workspace",
                    json={
                        "if_version": 1,
                        "files": {"calc.py": f"# {note}\ndef add(a, b):\n    return a - b\n"},
                    },
                ).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                codes = list(pool.map(save, ["client-A", "client-B"]))
            assert sorted(codes) == [200, 409]
            snap = client.get(f"/sessions/{sid}/workspace").raise_for_status().json()
            assert snap["version"] == 2
