"""Observe one prearranged synthetic operation through a local runtime connection."""

import argparse
import asyncio
import json
import os
import time
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .api import unique_fields

Label = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Nonce = Annotated[str, Field(pattern="^[0-9a-f]{32}$")]
Identifier = Annotated[str, Field(pattern="^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
Mode = Literal["agent", "local", "demo"]


class Sample(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    network: Label
    subject: Label
    sample: Nonce


class Ready(Sample):
    operation: Literal["ready"]
    mode: Mode


class Submit(Sample):
    operation: Literal["submit"]
    mode: Mode


class Result(Sample):
    operation: Literal["result"]
    run_id: Identifier
    sha256: Digest


class Approval(Sample):
    operation: Literal["approval"]
    approval_id: Identifier
    digest: Digest
    approve: bool


class Artifact(Sample):
    operation: Literal["artifact"]
    artifact_id: Identifier
    grant_id: Nonce
    sha256: Digest


CASE = TypeAdapter(
    Annotated[Ready | Submit | Result | Approval | Artifact, Field(discriminator="operation")]
)
EXPECTED = {"ready": 200, "submit": 202, "result": 200, "approval": 204, "artifact": 200}


class Observation(Sample):
    operation: Literal["ready", "submit", "result", "approval", "artifact"]
    at_ns: int = Field(gt=0, lt=2**63)
    elapsed_ns: int = Field(ge=0, lt=2**63)
    status: int | None = Field(ge=100, le=599)
    outcome: Literal["confirmed", "http_error", "unconfirmed", "mismatch"]

    @model_validator(mode="after")
    def consistent(self):
        if self.status is None:
            valid = self.outcome == "unconfirmed"
        elif self.status != EXPECTED[self.operation]:
            valid = self.outcome == "http_error"
        else:
            valid = self.outcome in ("confirmed", "mismatch", "unconfirmed")
        if not valid:
            raise ValueError("Inconsistent status")
        return self


def request(case):
    if isinstance(case, Ready):
        return "GET", "/health/ready", {}
    if isinstance(case, Submit):
        return (
            "POST",
            "/runs",
            {
                "headers": {"Idempotency-Key": "probe-" + case.sample},
                "json": {
                    "mode": case.mode,
                    "request": {
                        "prompt": "Return only the word ready.",
                        "limits": {"requests": 1, "tokens": 8192, "seconds": 60},
                    },
                },
            },
        )
    if isinstance(case, Result):
        return "GET", "/runs/" + case.run_id, {}
    if isinstance(case, Approval):
        return (
            "POST",
            f"/approvals/{case.approval_id}/decision",
            {"json": {"approve": case.approve, "digest": case.digest}},
        )
    return "GET", f"/artifacts/{case.artifact_id}/grants/{case.grant_id}", {}


def matches(case, headers, body):
    if isinstance(case, Approval):
        return not body
    if isinstance(case, Artifact):
        return (
            headers.get("x-artifact-sha256") == case.sha256
            and sha256(body).hexdigest() == case.sha256
        )
    data = json.loads(body.decode(), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        return False
    if isinstance(case, Ready):
        return data.get("status") == "ready" and data.get("mode") == case.mode
    if isinstance(case, Submit):
        return all(
            isinstance(data.get(field), str) and str(UUID(data[field])) == data[field]
            for field in ("id", "session_id")
        )
    return (
        data.get("status") == "succeeded"
        and data.get("id") == case.run_id
        and isinstance(data.get("result"), str)
        and sha256(data["result"].encode()).hexdigest() == case.sha256
    )


async def measure(case, port, token):
    if not 0 < port < 65536:
        raise ValueError("Invalid port")
    headers = {"Accept-Encoding": "identity"}
    if not isinstance(case, Ready):
        if (
            not token
            or not 32 <= len(token) <= 256
            or not token.isascii()
            or not token.isprintable()
            or " " in token
        ):
            raise ValueError("Set a single probe credential")
        headers["Authorization"] = "Bearer " + token
    verb, path, options = request(case)
    status = None
    started = time.monotonic_ns()
    try:
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, headers=headers, timeout=8
            ) as client,
            client.stream(verb, path, **options) as response,
        ):
            if not 100 <= response.status_code <= 599:
                raise httpx.ProtocolError("Invalid status")
            status = response.status_code
            if status != EXPECTED[case.operation]:
                outcome = "http_error"
            else:
                raw = bytearray()
                async for chunk in response.aiter_raw():
                    if len(raw) + len(chunk) > 2**20:
                        raise ValueError("Oversized response")
                    raw.extend(chunk)
                outcome = "confirmed" if matches(case, response.headers, raw) else "mismatch"
    except (TimeoutError, httpx.HTTPError):
        outcome = "unconfirmed" if status in (None, EXPECTED[case.operation]) else "http_error"
    except (ValueError, RecursionError):
        outcome = "mismatch"
    return Observation(
        network=case.network,
        subject=case.subject,
        sample=case.sample,
        operation=case.operation,
        at_ns=time.time_ns(),
        elapsed_ns=time.monotonic_ns() - started,
        status=status,
        outcome=outcome,
    )


def summarize(records, max_gap):
    """Apply the last observation only to the next short sample interval."""
    if max_gap <= 0:
        raise ValueError("Expected a positive gap bound")
    seen = set()
    groups = defaultdict(list)
    for item in records:
        if item.sample in seen:
            raise ValueError("Repeated observation")
        seen.add(item.sample)
        groups[item.network, item.subject, item.operation].append(item)
    if not seen:
        raise ValueError("Empty report")
    result = []
    for (network, subject, operation), samples in sorted(groups.items()):
        samples.sort(key=lambda s: s.at_ns)
        failed = unknown = 0
        for left, right in pairwise(samples):
            delta = right.at_ns - left.at_ns
            if not delta:
                raise ValueError("Ambiguous observations")
            if delta > max_gap * 10**9:
                unknown += delta
            elif left.outcome != "confirmed":
                failed += delta
        counts = Counter(s.outcome for s in samples)
        result.append(
            {
                "network": network,
                "subject": subject,
                "operation": operation,
                "first_ns": samples[0].at_ns,
                "last_ns": samples[-1].at_ns,
                "samples": len(samples),
                "outcomes": counts,
                "confirmed_fraction": counts["confirmed"] / len(samples),
                "estimated_unavailable_ns": failed,
                "unobserved_ns": unknown,
                "last_outcome": samples[-1].outcome,
            }
        )
    return {"max_gap_seconds": max_gap, "series": result}


def parse(line):
    return json.loads(line.decode(), object_pairs_hook=unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    single = commands.add_parser("sample")
    single.add_argument("case", type=Path)
    single.add_argument("--port", type=int, default=8787)
    stats = commands.add_parser("summarize")
    stats.add_argument("records", type=Path)
    stats.add_argument("--max-gap", type=int, required=True)
    args = parser.parse_args()
    try:
        if args.command == "sample":
            case = CASE.validate_python(parse(args.case.read_bytes()))
            item = asyncio.run(measure(case, args.port, os.getenv("RUNTIME_PROBE_TOKEN")))
            print(item.model_dump_json())
            if item.outcome != "confirmed":
                raise SystemExit(1)
        else:
            with args.records.open("rb") as source:
                records = (Observation.model_validate(parse(line)) for line in source)
                print(json.dumps(summarize(records, args.max_gap), sort_keys=True))
    except (OSError, ValueError, RecursionError, OverflowError):
        parser.error("Check probe configuration, credential and sample records.")


if __name__ == "__main__":
    main()
