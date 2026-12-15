"""Start the API or a worker, bootstrap a database or process a single claim."""

import argparse
import json
import os
import signal
import subprocess
from pathlib import Path
from threading import Event

import httpx
import psycopg
import uvicorn
from pydantic import TypeAdapter

from .api import Principal, create_app, unique_fields
from .desktop import Device
from .evaluation import evaluate
from .executor import Executor
from .gateway import Gateway, GatewayError
from .git_snapshot import SnapshotError, prepare
from .grading import grade
from .handoff import handoff
from .publication import publish_git, status
from .runner import Worker
from .storage import StorageError, Store
from .submissions import Receiver
from .telemetry import configure_tracing
from .workspace import WorkspaceError


def required(name: str) -> str:
    value = os.getenv(name)
    if not value or not value.strip():
        raise SystemExit(f"Set {name}")
    return value


def route() -> tuple[str, Gateway | None]:
    mode = required("RUNTIME_MODE")
    if mode == "demo":
        return mode, None
    if mode not in ("local", "agent"):
        raise SystemExit("RUNTIME_MODE must be demo, local or agent")
    # Only a keyed model gateway. The readiness check refuses an unauthenticated endpoint.
    gateway = Gateway(
        required("RUNTIME_BASE_URL"), required("RUNTIME_MODEL"), required("RUNTIME_GATEWAY_KEY")
    )
    return mode, gateway


def main():
    parser = argparse.ArgumentParser(prog="polyagent-runtime")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("migrate")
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
    snapshot.add_argument("paths", nargs="+")
    snapshot.add_argument("--if-version", required=True, type=int)
    for action, help_text in (
        ("commit-git", "Review or commit a Git-backed run in a new local worktree"),
        ("publish-git", "Review or publish that commit to a registered bare receiver"),
    ):
        transfer = commands.add_parser(action, help=help_text)
        transfer.add_argument("repository")
        transfer.add_argument("run_id")
        transfer.add_argument("--port", type=int, default=8787)
        transfer.add_argument("--approve")
    receipt = commands.add_parser(
        "git-receipt", help="Look up a Git publication without sending anything"
    )
    receipt.add_argument("repository")
    receipt.add_argument("operation")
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
    args = parser.parse_args()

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

    if args.action in ("commit-git", "publish-git", "git-receipt"):
        try:
            if args.action == "git-receipt":
                result = status(Path(args.repository).absolute(), args.operation)
            else:
                operation = handoff if args.action == "commit-git" else publish_git
                result = operation(args, required("RUNTIME_REVIEW_TOKEN"))
            print(json.dumps(result, sort_keys=True))
            if result.get("state") in ("unknown", "moved"):
                raise SystemExit(
                    "Publication is unconfirmed or its branch has moved. Inspect the receiver."
                )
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
                "Git handoff unconfirmed. Inspect the owner checkout, worktree and branch before retrying."
            ) from None
        return

    if args.action == "prepare-git":
        try:
            print(prepare(args.repository, args.commit, args.paths, args.if_version))
        except (WorkspaceError, SnapshotError) as exc:
            raise SystemExit(f"Snapshot refused ({exc})") from None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise SystemExit("Cannot read the selected Git snapshot") from None
        return

    try:
        image = os.getenv("RUNTIME_KVM_IMAGE")
        browser = os.getenv("RUNTIME_KVM_BROWSER", "0")
        if browser not in ("0", "1") or (browser == "1" and not image):
            raise SystemExit("Invalid RUNTIME_KVM_BROWSER or missing RUNTIME_KVM_IMAGE")
        devices = TypeAdapter(list[Device]).validate_python(
            json.loads(os.getenv("RUNTIME_DESKTOPS", "[]"), object_pairs_hook=unique_fields)
        )
        store = Store(
            required("DATABASE_URL"), workspace_image=image, browser=browser == "1", devices=devices
        )
        if args.action == "migrate":
            store.migrate()
            return
        background = args.action == "supervise"
        mode, gateway = ("agent", None) if background else route()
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
                gateway.check()
            except GatewayError as exc:
                raise SystemExit(f"Model gateway check failed ({exc})") from None
        if os.getenv("RUNTIME_TRACE", "off") not in {"off", "loopback", "otlp"}:
            raise SystemExit("RUNTIME_TRACE must be off, loopback or otlp")
        try:
            tracing = configure_tracing()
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
    except (ValueError, StorageError, psycopg.Error) as exc:
        # Pydantic and database exception text can contain credentials.
        raise SystemExit(f"Runtime setup or command failed ({type(exc).__name__})") from None
