"""Operator-only checks on a terminal revision. Never submit the suite to the agent."""

import json
import os
import sys
import time
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import Field

from . import workspace as ws
from .api import unique_fields
from .executor import ExecutionError, Executor, payload
from .storage import _digest


class Case(ws.Check):
    include: list[str] = Field(min_length=1, max_length=128)
    fixtures: dict[str, str] = Field(default_factory=dict)
    skip: bool = False

    def select(self, files):
        if len(set(self.include)) != len(self.include) or self.fixtures.keys() & set(self.include):
            raise ValueError("Ambiguous selection")
        selected = {name: files[name] for name in self.include}
        selected.update(self.fixtures)
        ws.validate(selected)
        return selected


def _resolve(run_id, port, token):
    # No redirects, cookies, credentials from the environment or proxy discovery.
    response = httpx.get(
        f"http://127.0.0.1:{port}/runs/{UUID(run_id)}/workspace",
        headers={"Authorization": "Bearer " + token},
        trust_env=False,
        follow_redirects=False,
        timeout=10,
    )
    target = response.raise_for_status().json()
    if set(target) != {
        "run_id",
        "session_id",
        "run_status",
        "model_usage",
        "image",
        "version",
        "digest",
        "files",
    }:
        raise ValueError("Unexpected export")
    if (
        target["run_id"] != run_id
        or target["run_status"] not in ("succeeded", "failed", "cancelled")
        or _digest(target["files"]) != target["digest"]
    ):
        raise ValueError("Unverified target")
    ws.validate(target["files"])
    return target


def _emit(handle, data):
    line = json.dumps(data, sort_keys=True)
    if handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    print(line, flush=True)


def _collect(raw, files, basis):
    tasks = []
    cases = json.loads(raw.decode(), object_pairs_hook=unique_fields)
    if not isinstance(cases, list) or len(cases) > 16:
        raise ValueError("Invalid suite")
    for index, config in enumerate(cases):
        row = {"case": index}
        try:
            case = Case.model_validate(config)
            reference = case.requirement()
            if case.skip:
                row.update(verdict="skipped")
            else:
                selected = case.select(files)
                digest = sha256(payload(selected, case.argv)).hexdigest()
                grant = _digest([basis, index, digest])
                row.update(approval=grant, verdict="pending")
                tasks.append((row, selected, case.argv, reference, digest))
                continue
        except KeyError:
            row.update(verdict="missing_input")
        except (TypeError, ValueError, OverflowError):
            row.update(verdict="collection_error")
        tasks.append((row, None, None, None, None))
    return tasks


def _judge(result, expected, image, digest):
    if (
        result["image"] != image
        or result["input_sha256"] != digest
        or result["status"]
        not in (
            "exited",
            "signalled",
            "timeout",
            "launch_error",
            "dependency_error",
            "artifact_error",
        )
    ):
        return "verifier_error"
    if result["status"] == "exited" and result.get("code") == 77:
        return "skipped"
    verdict = ws.assess(expected["stdout_sha256"], result)
    if (
        verdict == "passed"
        and "artifact_sha256" in expected
        and result.get("artifact", {}).get("sha256") != expected["artifact_sha256"]
    ):
        return "wrong_artifact"
    return verdict


def _run(handle, executor, task):
    row, selected, argv, reference, digest = task
    start = time.monotonic()

    def register(container, daemon):
        _emit(
            handle,
            {"case": row["case"], "event": "dispatch", "container": container, "daemon": daemon},
        )

    try:
        result = executor.run(selected, argv, before_start=register)
        verdict = _judge(result, reference, executor.image, digest)
    except (ExecutionError, KeyError, TypeError, AttributeError):
        verdict = "verifier_error"
    row.update(verdict=verdict, elapsed_ms=round(1000 * (time.monotonic() - start)))
    _emit(handle, {"event": "result", **row})


def grade(args, token, executor: Executor):
    record = Path(args.report).resolve()
    with open(args.suite, "rb") as handle:
        raw = handle.read(262145)
    if len(raw) > 262144:
        raise ValueError("Suite too large")
    target = _resolve(args.run_id, args.port, token)
    if target["image"] != executor.image:
        raise ValueError("Image mismatch")
    files = target.pop("files")
    code = [
        sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
        for name in ("grading.py", "executor.py", "workspace.py")
    ]
    basis = {
        **target,
        "suite_sha256": sha256(raw).hexdigest(),
        "verifier_sha256": _digest([code, sys.version]),
        "report_sha256": _digest(str(record)),
    }
    try:
        tasks = _collect(raw, files, basis)
    except (ValueError, RecursionError):
        _emit(None, {"event": "collection_error", **basis})
        return 2
    rows = [task[0] for task in tasks]
    expected = [row["approval"] for row in rows if "approval" in row]
    if not args.approve:
        _emit(None, {"event": "review" if rows else "empty_suite", **basis, "cases": rows})
        return 0 if expected and len(expected) == len(rows) else 2
    if sorted(args.approve) != sorted(expected):
        raise ValueError("Approval mismatch")
    fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        _emit(handle, {"event": "start", **basis, "cases": rows})
        for task in tasks:
            if task[0]["verdict"] == "pending":
                _run(handle, executor, task)
                if task[0]["verdict"] == "verifier_error":
                    break
        passed = sum(r["verdict"] == "passed" for r in rows)
        _emit(handle, {"event": "summary", "total": len(rows), "passed": passed, "cases": rows})
    return 0 if passed == len(rows) else 1
