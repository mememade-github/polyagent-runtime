"""A local folder is client authority. A model receives only a reviewed selection."""

import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_runtime import auth, person

from polyagent_runtime.api import create_app
from polyagent_runtime.executor import Executor
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store
from polyagent_runtime.workstation import Folder, _save, select


def test_folder_binding(tmp_path, capsys):
    root = tmp_path / "active"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    for folder in (root, other):
        (folder / "nested").mkdir()
        (folder / "nested/source.py").write_text("pass")
    (root / "nested/link").symlink_to(other / "nested/source.py")
    (root / "redirect").symlink_to(other / "nested")
    (root / "other").hardlink_to(other / "nested/source.py")
    (root / "excluded").write_text("local")
    (root / "key").write_text("password = test")
    os.mkfifo(root / "pipe")
    policy = Folder(
        root=str(root),
        files={
            name: "synthetic"
            for name in (
                "nested/link",
                "redirect/source.py",
                "other",
                "key",
                "pipe",
                "../escape",
                "nested/source.py",
                "credentials.json",
            )
        }
        | {"excluded": "private"},
        outputs=["result.txt"],
    )

    def read(name="nested/source.py", folder=policy):
        return select({}, folder, [name], "test", "synthetic", 1)

    before = read()
    assert (
        before.files == {"nested/source.py": "pass"} and str(root) not in before.model_dump_json()
    )
    for path in (
        "nested/link",
        "redirect/source.py",
        "other",
        "pipe",
        "key",
        "excluded",
        "../escape",
        "credentials.json",
        "unknown",
    ):
        with pytest.raises((ValueError, OSError)):
            read(path)
    (root / "other").unlink()
    assert read(folder=policy.model_copy(update={"root": str(other)})).binding != before.binding
    (root / "nested/source.py").chmod(0o600)
    assert read().binding != before.binding
    assert select({}, None, [], "test", "synthetic", 1).binding is None
    _save(policy, "result.txt", b"result", {}, None)
    digest = json.loads(capsys.readouterr().out)["digest"]
    with pytest.raises(ValueError):
        _save(policy, "result.txt", b"changed", {}, digest)
    assert not (root / "result.txt").exists()
    (root / "result.txt").symlink_to(root / "excluded")
    with pytest.raises(FileExistsError):
        _save(policy, "result.txt", b"result", {}, digest)
    assert (root / "excluded").read_text() == "local"


def test_only_one_owner_and_reviewed_destination():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Needs PostgreSQL")
    store = Store(dsn, workspace_image="sha256:" + "a" * 64)
    store.migrate()
    tenant = uuid4().hex
    sender = person(tenant)
    approver = person(tenant, approve=True)
    gateway = Gateway("http://127.0.0.1:1/v1", "one", "trial")

    def app(*roles):
        return create_app(
            store, list(roles), gateway, mode="agent", embedded_worker=False, workstation="pc"
        )

    for roles in (
        [sender],
        [approver],
        [sender, approver, person(tenant, user="other")],
        [sender, person("outside", approve=True)],
    ):
        with pytest.raises(ValueError):
            app(*roles)
    with TestClient(app(sender, approver)) as c:
        headers = {**auth(sender), "Idempotency-Key": "start"}
        target = c.get("/workstation", headers=headers).json()
        record = select(target, None, [], "test", "synthetic", 1).model_dump()

        def post(data, who=sender):
            return c.post("/workstation/runs", headers={**headers, **auth(who)}, json=data)

        assert post(record, approver).status_code == 403
        assert post({**record, "classification": "private"}).status_code == 422
        assert post({**record, "files": {"unlisted": "text"}}).status_code == 422
        assert post({**record, "target": "a" * 64}).status_code == 409
        assert c.post("/sessions", headers=headers).status_code == 403
        assert c.post("/runs", headers=headers, json={}).status_code == 403
        receipt = post(record)
        assert receipt.status_code == 202, receipt.text
        assert post(record).json() == receipt.json()
        assert post({**record, "classification": "station"}).status_code == 409
        session = receipt.json()["session_id"]
        assert (
            c.put(
                f"/sessions/{session}/workspace",
                json={"if_version": 1, "files": {}},
                headers=headers,
            ).status_code
            == 403
        )
        other = Gateway("http://127.0.0.1:1/v1", "two", "trial")
        assert Worker(store, other, "agent", executor=Executor(store.workspace_image, 991)).once()
        result = store.get_run(sender.owner, receipt.json()["id"])
        assert result["status"] == "failed" and result["error"] == "destination_changed"
        assert not any(
            event["kind"].startswith("model.") for event in store.events(sender.owner, result["id"])
        )
