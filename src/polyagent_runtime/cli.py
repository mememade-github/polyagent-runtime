"""Start the API or a worker, bootstrap a database or process a single claim."""

import argparse
import hmac
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path
from threading import Event
from uuid import UUID

import httpx
import psycopg
import uvicorn
from pydantic import TypeAdapter

from . import channels, mcp_client
from .api import Principal, Submission, create_app, unique_fields
from .authorization import Rules
from .desktop import Device
from .evaluation import evaluate
from .executor import Executor
from .forge import Gitea
from .gateway import Gateway, GatewayError, _read_key
from .git_snapshot import SnapshotError, prepare
from .grading import grade
from .handoff import handoff, resolve
from .publication import publish_git, status
from .release import Site, application, package
from .relocation import Pair
from .relocation import transfer as transfer_session
from .restoration import restore
from .reversal import reverse
from .runner import Worker
from .storage import StorageError, Store
from .submissions import Receiver
from .telemetry import configure_tracing
from .workspace import Control, WorkspaceError
from .workstation import Folder, operate

_CACHE_PARTITION_ENV = (
    "RUNTIME_CACHE_PARTITION_DEPLOYMENT",
    "RUNTIME_CACHE_PARTITION_KEY_FILE",
)


def required(name: str) -> str:
    value = os.getenv(name)
    if not value or not value.strip():
        raise SystemExit(f"Set {name}")
    return value


def _read_cache_partition_key(path: str) -> tuple[bytes, os.stat_result]:
    """Read a persistent 32-byte lowercase hex private key from a protected regular file."""
    if not isinstance(path, str) or not os.path.isabs(path):
        raise SystemExit("Invalid RUNTIME_CACHE_PARTITION_KEY_FILE")
    try:
        with open(
            path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)
        ) as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            ):
                raise ValueError
            raw = stream.read(66)
            if len(raw) > 65:
                raise ValueError
            text = raw.decode("ascii").removesuffix("\n")
            if not re.fullmatch(r"[0-9a-f]{64}", text, re.ASCII):
                raise ValueError
            return bytes.fromhex(text), info
    except (OSError, ValueError):
        raise SystemExit("Invalid RUNTIME_CACHE_PARTITION_KEY_FILE") from None


def _same_file(first: str, first_info: os.stat_result, second: str) -> bool:
    if os.path.abspath(first) == os.path.abspath(second):
        return True
    try:
        second_info = os.lstat(second)
    except (OSError, ValueError):
        return False
    return (first_info.st_dev, first_info.st_ino) == (second_info.st_dev, second_info.st_ino)


def _same_secret(key: bytes, key_hex: bytes, secret: str) -> bool:
    encoded = secret.encode("utf-8")
    return hmac.compare_digest(key_hex, encoded.lower()) or hmac.compare_digest(key, encoded)


def _cache_partition_config(mode: str, wire: str) -> tuple[str | None, bytes | None]:
    deployment = os.getenv("RUNTIME_CACHE_PARTITION_DEPLOYMENT")
    key_file = os.getenv("RUNTIME_CACHE_PARTITION_KEY_FILE")
    if deployment is None and key_file is None:
        return None, None
    if mode not in ("local", "agent"):
        raise SystemExit("Cache partition settings require local or agent mode")
    if deployment is None or key_file is None:
        raise SystemExit(
            "Set both RUNTIME_CACHE_PARTITION_DEPLOYMENT and RUNTIME_CACHE_PARTITION_KEY_FILE"
        )
    if wire not in ("chat", "messages"):
        raise GatewayError("invalid_gateway_wire")
    if wire != "chat" or not re.fullmatch(r"[0-9a-f]{64}", deployment, re.ASCII):
        raise GatewayError("invalid_deployment")
    key, info = _read_cache_partition_key(key_file)
    key_hex = key.hex().encode("ascii")
    gateway_key = os.getenv("RUNTIME_GATEWAY_KEY")
    alternate_key = os.getenv("RUNTIME_ALTERNATE_KEY")
    gateway_key_file = os.getenv("RUNTIME_GATEWAY_KEY_FILE")
    if hmac.compare_digest(key_hex, deployment.encode("ascii")) or any(
        secret is not None and _same_secret(key, key_hex, secret)
        for secret in (gateway_key, alternate_key)
    ):
        raise SystemExit("Invalid RUNTIME_CACHE_PARTITION_KEY_FILE")
    if gateway_key_file is not None:
        if gateway_key is not None or not os.path.isabs(gateway_key_file):
            raise GatewayError("invalid_api_key")
        if _same_file(key_file, info, gateway_key_file) or _same_secret(
            key, key_hex, _read_key(gateway_key_file)
        ):
            raise SystemExit("Invalid RUNTIME_CACHE_PARTITION_KEY_FILE")
    return deployment, key


def _route() -> tuple[str, Gateway | None, bytes | None]:
    mode = required("RUNTIME_MODE")
    if mode not in ("demo", "local", "agent"):
        raise SystemExit("RUNTIME_MODE must be demo, local or agent")
    wire = os.getenv("RUNTIME_WIRE", "chat")
    cache_partition_deployment, cache_partition_key = _cache_partition_config(mode, wire)
    if mode == "demo":
        return mode, None, None
    # Only a keyed model gateway. The readiness check refuses an unauthenticated endpoint.
    alternate = None
    if any(
        k in os.environ
        for k in ("RUNTIME_ALTERNATE_URL", "RUNTIME_ALTERNATE_KEY", "RUNTIME_ALTERNATE_WIRE")
    ):
        alternate = Gateway(
            required("RUNTIME_ALTERNATE_URL"),
            required("RUNTIME_MODEL"),
            required("RUNTIME_ALTERNATE_KEY"),
            wire=os.getenv("RUNTIME_ALTERNATE_WIRE", "chat"),
        )
    key_file = os.getenv("RUNTIME_GATEWAY_KEY_FILE")
    gateway = Gateway(
        required("RUNTIME_BASE_URL"),
        required("RUNTIME_MODEL"),
        required("RUNTIME_GATEWAY_KEY") if key_file is None else os.getenv("RUNTIME_GATEWAY_KEY"),
        key_file=key_file,
        alternate=alternate,
        wire=wire,
        auto_zero_deployment=os.getenv("RUNTIME_AUTO_ZERO_DEPLOYMENT") if mode == "agent" else None,
        cache_partition_deployment=cache_partition_deployment,
    )
    return mode, gateway, cache_partition_key


def route() -> tuple[str, Gateway | None]:
    mode, gateway, _ = _route()
    return mode, gateway


def _run_cell(client, run_id, cell, seconds):
    """Wait for one reviewed input. A timeout may interrupt only that pending cell."""
    if cell.action != "cell" or not 1 <= seconds <= 90:
        raise ValueError
    path = f"/runs/{run_id}"
    accepted = client.post(path + "/terminal", json=cell.message()).raise_for_status()
    if accepted.status_code != 202 or accepted.json() != {"id": cell.id}:
        raise ValueError

    deadline = time.monotonic() + seconds
    cursor = 0
    applied = False
    interrupt = None
    conflict = False
    while True:
        response = client.get(path + "/events", params={"after": cursor}).raise_for_status()
        for line in response.text.split("\n"):
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:], object_pairs_hook=unique_fields)
            if event["run_id"] != str(run_id) or event["seq"] <= cursor:
                raise ValueError
            cursor = event["seq"]
            kind, data = event["kind"], event["data"]
            if kind in ("run.cancelled", "run.failed", "run.succeeded"):
                raise ValueError
            if kind not in ("terminal.ack", "terminal.cell", "terminal.withheld"):
                continue
            if data["id"] != cell.id:
                continue
            if event["generation"] != cell.generation or data["call_id"] != cell.call_id:
                raise ValueError
            if kind == "terminal.cell" and applied:
                return {"cell": data, "interrupt_requested": interrupt}
            if kind != "terminal.ack" or data["status"] != "applied":
                raise ValueError
            applied = True

        now = time.monotonic()
        if conflict or now >= deadline + 5:
            raise ValueError
        if now >= deadline and applied and interrupt is None:
            # Stable across retries. The API checks the original target under the
            # run lock. If completion won the race, fetch its receipt once more.
            key = sha256(("interrupt:" + cell.id).encode()).hexdigest()[:32]
            request = Control(
                id=key,
                action="interrupt",
                generation=cell.generation,
                call_id=cell.call_id,
                target=cell.id,
            )
            result = client.post(path + "/terminal", json=request.message())
            if result.status_code == 409:
                conflict = True
            elif result.status_code == 202 and result.json() == {"id": key}:
                interrupt = key
                deadline = now
            else:
                raise ValueError
            continue
        time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser(prog="polyagent-runtime")
    commands = parser.add_subparsers(dest="action", required=True)
    submit = commands.add_parser(
        "submit", help="Open a session and submit the first request on loopback"
    )
    submit.add_argument("request")
    submit.add_argument("--key", required=True)
    submit.add_argument("--port", type=int, default=8787)
    lookup = commands.add_parser("run-status", help="Read one run from the loopback API")
    lookup.add_argument("run_id", type=UUID)
    lookup.add_argument("--port", type=int, default=8787)
    view = lookup.add_mutually_exclusive_group()
    view.add_argument("--observations", action="store_true", help="Include browser receipts")
    view.add_argument(
        "--summary", action="store_true", help="Read only status and the link for a transferred run"
    )
    cell = commands.add_parser("run-cell", help="Submit one reviewed Python cell on loopback")
    cell.add_argument("run_id", type=UUID)
    cell.add_argument("input", type=Path)
    cell.add_argument("--interrupt-after", type=int, required=True, metavar="SECONDS")
    cell.add_argument("--port", type=int, default=8787)
    commands.add_parser("migrate")
    emergency = commands.add_parser("emergency-stop")
    emergency.add_argument("tenant")
    emergency.add_argument("user")
    emergency.add_argument("session", type=UUID)
    emergency.add_argument("--incident", required=True)
    commands.add_parser("tick", help="Admit due service schedules and report missed occurrences")
    commands.add_parser("inspect-deployment")
    inspect = commands.add_parser("inspect-mcp", help="Check a registered server for the operator")
    inspect.add_argument("alias")
    selection = inspect.add_mutually_exclusive_group()
    selection.add_argument("--identity-only", action="store_true")
    selection.add_argument("--candidates", action="store_true")
    policy = commands.add_parser("install-policy")
    policy.add_argument("file", type=Path)
    policy.add_argument("--if-version", type=int, required=True)
    commands.add_parser("once")
    commands.add_parser("work")
    supervisor = commands.add_parser(
        "supervise", help="Run only commands approved for background execution"
    )
    supervisor.add_argument("--once", action="store_true")
    snapshot = commands.add_parser(
        "prepare-git", help="Print a reviewed selection for workspace PUT"
    )
    snapshot.add_argument("repository")
    snapshot.add_argument("commit")
    snapshot.add_argument("paths", nargs="*")
    snapshot.add_argument(
        "--tree", action="append", default=[], help="Include every file under this commit directory"
    )
    snapshot.add_argument("--if-version", required=True, type=int)
    for action, help_text in (
        ("commit-git", "Review or commit a Git-backed run in a new local worktree"),
        ("push-gitea", "Review or publish the approved commit to private Gitea"),
        ("review-gitea", "Open a pull request for a separately approved Gitea push"),
        ("publish-git", "Review or publish that commit to a registered bare receiver"),
    ):
        transfer = commands.add_parser(action, help=help_text)
        transfer.add_argument("repository")
        transfer.add_argument("run_id")
        transfer.add_argument("--port", type=int, default=8787)
        transfer.add_argument("--approve")
        if action == "review-gitea":
            transfer.add_argument("--publication", required=True)
    rollback = commands.add_parser(
        "restore-git", help="Restore only the owner's worktree to the reviewed baseline"
    )
    rollback.add_argument("repository")
    rollback.add_argument("run_id")
    rollback.add_argument("--approve")
    for action in ("reverse-git", "reverse-gitea"):
        inverse = commands.add_parser(
            action, help="Review or append an inverse commit to an unchanged publication"
        )
        inverse.add_argument("repository")
        inverse.add_argument("publication")
        inverse.add_argument("--approve")
    for action in ("git-receipt", "gitea-receipt"):
        receipt = commands.add_parser(action, help="Look up a Git operation without resubmitting")
        receipt.add_argument("repository")
        receipt.add_argument("operation")
    init = commands.add_parser("init-release", help="Initialize one empty private release database")
    init.add_argument("name")
    init.add_argument("--port", required=True, type=int)
    commands.add_parser("serve-release", help="Serve the active private function on loopback")
    for action in ("deploy-run", "rollback-release", "stop-release"):
        decision = commands.add_parser(action)
        decision.add_argument("--approve")
        if action == "deploy-run":
            decision.add_argument("repository")
            decision.add_argument("run_id")
            decision.add_argument("spec")
            decision.add_argument("--port", type=int, default=8787)
        if action == "rollback-release":
            decision.add_argument("previous")
    commands.add_parser("release-receipt").add_argument("operation")
    verify = commands.add_parser(
        "grade", help="Review or grade a terminal revision on the control host"
    )
    verify.add_argument("run_id")
    verify.add_argument("suite")
    verify.add_argument("report")
    verify.add_argument("--port", type=int, default=8787)
    verify.add_argument("--approve", action="append")
    compare = commands.add_parser("evaluate", help="Compare fixed tasks with recorded runs")
    compare.add_argument("suite")
    compare.add_argument("attempts")
    compare.add_argument("report")
    compare.add_argument("--port", type=int, default=8787)
    serving = commands.add_parser("serve")
    serving.add_argument("--host", default="127.0.0.1")
    serving.add_argument("--port", type=int, default=8787)
    serving.add_argument("--external-worker", action="store_true")
    serving.add_argument("--workstation", metavar="NAME")
    station = commands.add_parser(
        "station-run",
        help="Read the prompt from stdin and review a selection for a single-user runtime",
    )
    station.add_argument("--key", required=True)
    station.add_argument("--classification", choices=["synthetic", "station"], required=True)
    station.add_argument("--max-tool-calls", type=int, default=1)
    source = station.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", action="append", default=[])
    source.add_argument("--session-only", action="store_true")
    save = commands.add_parser(
        "station-save", help="Save one successful file under a new approved text name"
    )
    save.add_argument("run_id", type=UUID)
    save.add_argument("source")
    save.add_argument("output")
    decide = commands.add_parser(
        "station-decide", help="Decide one proposal from run-status by ID and digest"
    )
    decide.add_argument("approval", type=UUID)
    decide.add_argument("digest")
    decision = decide.add_mutually_exclusive_group(required=True)
    decision.add_argument("--allow", action="store_true")
    decision.add_argument("--deny", action="store_true")
    for command in (station, save, decide):
        command.add_argument("--port", type=int, default=8787)
        if command is not decide:
            command.add_argument("--approve")
    relocate = commands.add_parser(
        "station-transfer",
        help="Review or send selected files and event labels to one paired server",
    )
    reconcile = commands.add_parser(
        "station-reconcile", help="Recover a sealed transfer receipt without sending files again"
    )
    for command in (relocate, reconcile):
        command.add_argument("run_id", type=UUID)
        command.add_argument("--port", type=int, default=8787)
        command.add_argument("--target-port", type=int, required=True)
    relocate.add_argument("--file", action="append", required=True)
    relocate.add_argument("--event", type=int, action="append", default=[])
    relocate.add_argument("--approve")
    relocate.add_argument("--max-tool-calls", type=int, default=1)
    args = parser.parse_args()
    if args.action == "serve" and args.workstation is not None and args.host != "127.0.0.1":
        raise SystemExit("Workstations require IPv4 loopback")
    if (
        args.action == "serve"
        and "RUNTIME_ADMISSION_KEY" in os.environ
        and args.host != "127.0.0.1"
    ):
        raise SystemExit("Admission monitoring requires IPv4 loopback")
    if (args.action == "supervise" or (args.action == "serve" and args.external_worker)) and any(
        k in os.environ for k in _CACHE_PARTITION_ENV
    ):
        raise SystemExit("Cache partition settings apply only to model workers")
    if args.action.startswith("station-"):
        try:
            if args.action in ("station-transfer", "station-reconcile"):
                transfer_session(
                    args,
                    required("RUNTIME_CLIENT_TOKEN"),
                    required("RUNTIME_RECEIVER_TOKEN"),
                    sys.stdin.read(4097) if args.action == "station-transfer" else None,
                )
                return
            folder = None
            if args.action == "station-save" or (args.action == "station-run" and args.file):
                folder = Folder.model_validate(
                    json.loads(required("RUNTIME_FOLDER_POLICY"), object_pairs_hook=unique_fields)
                )
            prompt = sys.stdin.read(4097) if args.action == "station-run" else None
            operate(args, required("RUNTIME_CLIENT_TOKEN"), folder, prompt)
        except httpx.HTTPStatusError as exc:
            raise SystemExit(f"Station request returned HTTP {exc.response.status_code}.") from None
        except (
            ValueError,
            OSError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
            httpx.HTTPError,
        ):
            raise SystemExit(
                "Station action unconfirmed. Check policy, inputs and outcome before retrying."
            ) from None
        return

    if args.action == "run-cell":
        try:
            with args.input.open("rb") as source:
                raw = source.read(8193)
            if len(raw) > 8192:
                raise ValueError
            body = Control.model_validate(json.loads(raw.decode(), object_pairs_hook=unique_fields))
            with httpx.Client(
                base_url=f"http://127.0.0.1:{args.port}",
                headers={"Authorization": "Bearer " + required("RUNTIME_CLIENT_TOKEN")},
                trust_env=False,
                timeout=5,
            ) as client:
                outcome = _run_cell(client, args.run_id, body, args.interrupt_after)
            returned = outcome["cell"]["reply"]["status"] == "returned"
        except (ValueError, OSError, RecursionError, TypeError, KeyError, httpx.HTTPError):
            raise SystemExit(
                "Cell result unconfirmed. Review terminal events before issuing another control."
            ) from None
        print(json.dumps(outcome, sort_keys=True))
        if not returned:
            raise SystemExit(1)
        return

    if args.action == "run-status":
        try:
            response = httpx.get(
                f"http://127.0.0.1:{args.port}/runs/{args.run_id}"
                + (
                    "/summary"
                    if args.summary
                    else "?observations=true"
                    if args.observations
                    else ""
                ),
                headers={"Authorization": "Bearer " + required("RUNTIME_CLIENT_TOKEN")},
                follow_redirects=False,
                trust_env=False,
                timeout=20,
            )
            if response.status_code != 200:
                raise SystemExit(f"Run lookup returned HTTP {response.status_code}.")
            result = response.json()
            if not isinstance(result, dict) or result.get("id") != str(args.run_id):
                raise ValueError
            print(json.dumps(result, sort_keys=True))
        except (ValueError, OSError, RecursionError, httpx.HTTPError):
            raise SystemExit("Run lookup unconfirmed. Retry the lookup with the same ID.") from None
        return

    if args.action == "submit":
        try:
            content = Path(args.request).read_bytes()
            if len(content) > 100_000:
                raise ValueError
            Submission.model_validate(json.loads(content.decode(), object_pairs_hook=unique_fields))
            response = httpx.post(
                f"http://127.0.0.1:{args.port}/runs",
                content=content,
                headers={
                    "Authorization": "Bearer " + required("RUNTIME_CLIENT_TOKEN"),
                    "Content-Type": "application/json",
                    "Idempotency-Key": args.key,
                },
                follow_redirects=False,
                trust_env=False,
                timeout=20,
            )
            if response.status_code == 429 and response.headers.get("Retry-After") != "1":
                raise SystemExit(
                    "Submission returned HTTP 429. Check the tenant budget before retrying."
                )
            if response.status_code == 429:
                raise SystemExit(
                    "Submission returned HTTP 429. Wait at least one second and retry with the same key and content."
                )
            if response.status_code != 202:
                raise SystemExit(
                    f"Submission returned HTTP {response.status_code}. Check the original request before retrying."
                )
            result = response.json()
            print(
                json.dumps(
                    {key: str(UUID(result[key])) for key in ("id", "session_id")}, sort_keys=True
                )
            )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            httpx.HTTPError,
        ):
            raise SystemExit(
                "Submission unconfirmed. Check the file and retry with the same key and content."
            ) from None
        return

    if args.action in (
        "init-release",
        "serve-release",
        "deploy-run",
        "rollback-release",
        "stop-release",
        "release-receipt",
    ):
        try:
            site = Site(
                required("RUNTIME_RELEASE_DATABASE_URL"),
                Executor(required("RUNTIME_KVM_IMAGE"), int(required("RUNTIME_KVM_GID"))),
            )
            if args.action == "serve-release":
                app, port = application(site, required("RUNTIME_RELEASE_KEY"))
                uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, proxy_headers=False)
                return
            if args.action == "init-release":
                result = site.initialize(args.name, args.port, required("RUNTIME_RELEASE_KEY"))
            elif args.action == "release-receipt":
                result = site.receipt(args.operation)
            else:
                if args.action == "deploy-run":
                    proposal = site.proposal(
                        "deploy", bundle=package(args, required("RUNTIME_REVIEW_TOKEN"))
                    )
                elif args.action == "rollback-release":
                    proposal = site.proposal("rollback", previous=args.previous)
                else:
                    proposal = site.proposal("stop")
                result = proposal if args.approve is None else site.apply(proposal, args.approve)
            print(json.dumps(result, sort_keys=True))
            if result.get("state") in ("unconfirmed", "rejected") or (
                result.get("state") == "activated" and result["operation"] != result["active"]
            ):
                raise SystemExit("Release is unconfirmed, rejected or no longer active.")
        except SnapshotError as exc:
            raise SystemExit(f"Release refused ({exc}). Inspect the release receipt.") from None
        except (
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            OSError,
            subprocess.SubprocessError,
            psycopg.Error,
            httpx.HTTPError,
        ):
            raise SystemExit(
                "Release unavailable. Check the target and operation receipt."
            ) from None
        return

    if args.action == "evaluate":
        try:
            raise SystemExit(evaluate(args, required("RUNTIME_REVIEW_TOKEN")))
        except (OSError, ValueError, TypeError, RecursionError, httpx.HTTPError):
            raise SystemExit("Evaluation failed. Check the suite, attempts and report.") from None

    if args.action == "grade":
        try:
            launcher = Executor(required("RUNTIME_KVM_IMAGE"), int(required("RUNTIME_KVM_GID")))
            raise SystemExit(grade(args, required("RUNTIME_REVIEW_TOKEN"), launcher))
        except (OSError, ValueError, KeyError, TypeError, RecursionError, httpx.HTTPError):
            raise SystemExit(
                "Review failed. Check the target, suite, approvals and report."
            ) from None

    if args.action in (
        "commit-git",
        "publish-git",
        "git-receipt",
        "push-gitea",
        "review-gitea",
        "gitea-receipt",
        "restore-git",
        "reverse-git",
        "reverse-gitea",
    ):
        try:
            if args.action in ("push-gitea", "review-gitea", "gitea-receipt", "reverse-gitea"):
                forge = Gitea(required("RUNTIME_GITEA_REPOSITORY"), required("RUNTIME_GITEA_TOKEN"))
                with forge.api:
                    if args.action == "reverse-gitea":
                        result = reverse(
                            Path(args.repository).absolute(), args.publication, args.approve, forge
                        )
                    elif args.action == "gitea-receipt":
                        result = forge.receipt(Path(args.repository).absolute(), args.operation)
                    else:
                        local = resolve(args, required("RUNTIME_REVIEW_TOKEN"))
                        result = forge.execute(
                            local, args.approve, getattr(args, "publication", None)
                        )
            elif args.action == "reverse-git":
                result = reverse(Path(args.repository).absolute(), args.publication, args.approve)
            elif args.action == "restore-git":
                result = restore(Path(args.repository).absolute(), args.run_id, args.approve)
            elif args.action == "git-receipt":
                result = status(Path(args.repository).absolute(), args.operation)
            else:
                operation = handoff if args.action == "commit-git" else publish_git
                result = operation(args, required("RUNTIME_REVIEW_TOKEN"))
            print(json.dumps(result, sort_keys=True))
            if result.get("state") in ("unknown", "moved", "review_closed"):
                raise SystemExit("Git effect unavailable, changed or closed. Inspect the receiver.")
        except SnapshotError as exc:
            raise SystemExit(f"Git handoff refused ({exc})") from None
        except (
            httpx.HTTPError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
            KeyError,
            IndexError,
            TypeError,
            RecursionError,
        ):
            raise SystemExit(
                "Git handoff unconfirmed. Inspect the owner and receiver. Check any intent before retrying."
            ) from None
        return

    if args.action == "prepare-git":
        try:
            print(
                prepare(args.repository, args.commit, args.paths, args.if_version, trees=args.tree)
            )
        except (WorkspaceError, SnapshotError) as exc:
            raise SystemExit(f"Snapshot refused ({exc})") from None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise SystemExit("Cannot read the selected Git snapshot") from None
        return

    try:
        if args.action == "emergency-stop":
            # The logical stop must survive missing or invalid KVM settings.
            try:
                executor = Executor(
                    os.getenv("RUNTIME_KVM_IMAGE", ""), int(os.getenv("RUNTIME_KVM_GID", ""))
                )
            except ValueError:
                executor = None
            outcome = Store(required("DATABASE_URL")).emergency_stop(
                (args.tenant, args.user), str(args.session), args.incident, executor
            )
            print(json.dumps(outcome))
            if outcome["guest"] == "unconfirmed" or outcome["worker"] == "unconfirmed":
                raise SystemExit(2)
            return
        if args.action == "inspect-deployment":
            _, gateway = route()
            if not gateway:
                raise SystemExit("Select a model route")
            deployed = gateway.check() or gateway.deployment()
            print(json.dumps(deployed))
            return
        image = os.getenv("RUNTIME_KVM_IMAGE")
        browser = os.getenv("RUNTIME_KVM_BROWSER", "0")
        if browser not in ("0", "1") or (browser == "1" and not image):
            raise SystemExit("Invalid RUNTIME_KVM_BROWSER or missing RUNTIME_KVM_IMAGE")
        devices = TypeAdapter(list[Device]).validate_python(
            json.loads(os.getenv("RUNTIME_DESKTOPS", "[]"), object_pairs_hook=unique_fields)
        )
        if args.action in ("migrate", "tick", "inspect-mcp", "install-policy"):
            store = Store(
                required("DATABASE_URL"),
                workspace_image=image,
                browser=browser == "1",
                devices=devices,
            )
            if args.action == "migrate":
                store.migrate()
                return
            if args.action == "tick":
                if required("RUNTIME_MODE") != "agent":
                    raise SystemExit("Schedules require agent mode")
                report = channels.tick(store)
                print(json.dumps(report))
                if report["errors"]:
                    raise SystemExit(1)
                return
            if args.action == "inspect-mcp":
                print(
                    json.dumps(
                        store.inspect_mcp(
                            args.alias,
                            identity_only=args.identity_only,
                            candidates=args.candidates,
                        )
                    )
                )
                return
            try:
                rules = Rules.model_validate(
                    json.loads(
                        args.file.read_text(encoding="utf-8"), object_pairs_hook=unique_fields
                    )
                )
            except (OSError, ValueError, RecursionError):
                raise SystemExit("Invalid policy file") from None
            print(store.install_policy(rules, args.if_version))
            return
        background = args.action == "supervise"
        mode, gateway, cache_partition_key = ("agent", None, None) if background else _route()
        store = Store(
            required("DATABASE_URL"),
            workspace_image=image,
            browser=browser == "1",
            devices=devices,
            cache_partition_key=cache_partition_key,
        )
        executor = None
        if background and not image:
            raise SystemExit("Set RUNTIME_KVM_IMAGE")
        if image and args.action in ("work", "once", "supervise"):
            executor = Executor(image, int(required("RUNTIME_KVM_GID")))
        embedded = args.action == "serve" and not args.external_worker
        if args.action in ("serve", "work", "supervise"):
            store.check(
                worker=args.action in ("work", "supervise") or embedded, api=args.action == "serve"
            )
        if gateway and (args.action in ("once", "work") or embedded):
            try:
                store.check_gateway(gateway)
            except GatewayError as exc:
                raise SystemExit(f"Model gateway check failed ({exc})") from None
        if os.getenv("RUNTIME_TRACE", "off") not in {"off", "loopback", "otlp"}:
            raise SystemExit("RUNTIME_TRACE must be off, loopback or otlp")
        try:
            tracing = configure_tracing(store)
        except ValueError as exc:
            raise SystemExit(f"Tracing setup failed ({exc})") from None
        try:
            if args.action in ("once", "work", "supervise"):
                worker = Worker(store, gateway, mode, executor=executor, background=background)
                if args.action == "once" or (background and args.once):
                    print("processed" if worker.once() else "idle")
                    return
                stop = Event()
                for number in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(number, lambda *_: stop.set())
                worker.serve(stop)
                return
            principals = TypeAdapter(list[Principal]).validate_python(
                json.loads(required("RUNTIME_IDENTITIES"), object_pairs_hook=unique_fields)
            )
            app = create_app(
                store,
                principals,
                gateway,
                mode=mode,
                workstation=args.workstation,
                admission_key=os.getenv("RUNTIME_ADMISSION_KEY"),
                pair=Pair.model_validate(
                    json.loads(required("RUNTIME_TRANSFER_PAIR"), object_pairs_hook=unique_fields)
                )
                if "RUNTIME_TRANSFER_PAIR" in os.environ
                else None,
                embedded_worker=not args.external_worker,
                tracing=tracing,
                receivers=tuple(
                    TypeAdapter(list[Receiver]).validate_python(
                        json.loads(
                            os.getenv("RUNTIME_RECEIVERS", "[]"), object_pairs_hook=unique_fields
                        )
                    )
                ),
            )
            uvicorn.run(app, host=args.host, port=args.port, access_log=False)
        finally:
            tracing.shutdown()
    except mcp_client.Unavailable as exc:
        raise SystemExit(str(exc)) from None
    except GatewayError as exc:
        raise SystemExit(f"Runtime setup or command failed ({exc})") from None
    except (ValueError, StorageError, psycopg.Error) as exc:
        # Pydantic and database exception text can contain credentials.
        raise SystemExit(f"Runtime setup or command failed ({type(exc).__name__})") from None
