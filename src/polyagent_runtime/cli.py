"""Start the local API, bootstrap a database or process a single claim."""

import argparse
import json
import os

import psycopg
import uvicorn
from pydantic import TypeAdapter

from .api import Principal, create_app, unique_fields
from .gateway import Gateway
from .runner import Worker
from .storage import StorageError, Store
from .telemetry import configure_tracing


def required(name: str) -> str:
    value = os.getenv(name)
    if not value or not value.strip():
        raise SystemExit(f"Set {name}")
    return value


def route() -> Gateway | None:
    mode = required("RUNTIME_MODE")
    if mode == "demo":
        return None
    if mode != "local":
        raise SystemExit("RUNTIME_MODE must be demo or local")
    return Gateway(
        required("RUNTIME_BASE_URL"),
        required("RUNTIME_MODEL"),
        os.environ.get("RUNTIME_GATEWAY_KEY"),
        loopback_only=True,
    )


def main():
    parser = argparse.ArgumentParser(prog="polyagent-runtime")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("migrate")
    commands.add_parser("once")
    serving = commands.add_parser("serve")
    serving.add_argument("--port", type=int, default=8787)
    serving.add_argument("--external-worker", action="store_true")
    args = parser.parse_args()

    store = Store(required("DATABASE_URL"))
    try:
        if args.action == "migrate":
            store.migrate()
            return
        gateway = route()
        if args.action == "serve":
            store.check(worker=not args.external_worker)
        if os.getenv("RUNTIME_TRACE", "off") not in {"off", "loopback"}:
            raise SystemExit("RUNTIME_TRACE must be off or loopback")
        tracing = configure_tracing()
        try:
            if args.action == "once":
                print("processed" if Worker(store, gateway).once() else "idle")
                return
            principals = TypeAdapter(list[Principal]).validate_python(
                json.loads(required("RUNTIME_IDENTITIES"), object_pairs_hook=unique_fields)
            )
            app = create_app(
                store,
                principals,
                gateway,
                embedded_worker=not args.external_worker,
                tracing=tracing,
            )
            uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
        finally:
            tracing.shutdown()
    except (ValueError, StorageError, psycopg.Error) as exc:
        # Pydantic and database exception text can contain credentials.
        raise SystemExit(f"Runtime setup or command failed ({type(exc).__name__})") from None
