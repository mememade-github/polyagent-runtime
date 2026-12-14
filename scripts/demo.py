"""Run a local synthetic example or the test suite on a fresh Unix socket."""

import argparse
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import pgserver
from fastapi.testclient import TestClient

from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store


def demo(db):
    db.migrate()
    key = secrets.token_urlsafe(32)
    owner = Principal(token=key, tenant="example", user="reader", approve=True, id="demo-reader")
    app = create_app(db, [owner], embedded_worker=False)
    with TestClient(app, headers={"Authorization": "Bearer " + key}) as api:
        sid = api.post("/sessions").raise_for_status().json()["id"]
        path = "/memories/note.txt"
        api.put(path, json={"if_version": 0, "content": "Meeting at 10:30."}).raise_for_status()
        response = api.post(
            f"/sessions/{sid}/runs",
            headers={"Idempotency-Key": "one"},
            json={"prompt": f"read {path}@1"},
        )
        url = "/runs/" + response.raise_for_status().json()["id"]
        Worker(db, None).once()
        waiting = api.get(url).raise_for_status().json()
        if waiting["status"] != "awaiting_approval":
            raise RuntimeError(waiting["status"])
        request = waiting["approval"]
        print("Proposed read", request["call"])
        agree = input("Type approve to read this synthetic document, or press Enter to reject. ")
        accepted = agree.strip() == "approve"
        api.post(
            f"/approvals/{request['id']}/decision",
            json={"digest": request["digest"], "approve": accepted},
        ).raise_for_status()
        if accepted:
            Worker(Store(db.dsn), None).once()
        result = api.get(url).raise_for_status().json()
        print(result["status"], result["result"] or "")
        if result["status"] != ("succeeded" if accepted else "cancelled"):
            raise RuntimeError("Unexpected final state")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="run the test suite instead")
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or os.geteuid() == 0:
        raise SystemExit("Use an unprivileged Linux account for the disposable database.")
    with (
        tempfile.TemporaryDirectory(prefix="polyagent-", dir="/tmp") as folder,
        pgserver.get_server(Path(folder) / "db") as db,
    ):
        if args.test:
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "-q"],
                check=False,
                env={**os.environ, "TEST_DATABASE_URL": db.get_uri()},
            )
            raise SystemExit(result.returncode)
        demo(Store(db.get_uri()))


if __name__ == "__main__":
    main()
