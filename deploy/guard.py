"""Entrypoint for the disconnected Compose stack, including ordinary restarts."""

import os
import sys

from polyagent_runtime import authorization
from polyagent_runtime.cli import route
from polyagent_runtime.storage import Store


def main():
    role = {"serve": "api", "work": "worker"}[sys.argv[1]]
    store = Store(os.environ["DATABASE_URL"])
    mode, gateway = route()
    # Refuse ungoverned startup even on a newly initialized database.
    with store._transaction(role) as db:
        _, rules = authorization.current(db)
        if (
            mode != "agent"
            or not rules
            or rules.network != "offline"
            or len(rules.targets) != 1
            or rules.collector not in (None, os.environ["RUNTIME_OTLP_ENDPOINT"])
            or next(iter(rules.targets.values())).proxy() != gateway.destination
        ):
            raise SystemExit("Expected an enrolled offline deployment")
        gateway.check()
        if not rules.resolve(gateway.deployment()):
            raise SystemExit("Unexpected offline deployment")
    os.execvp("polyagent-runtime", ["polyagent-runtime", *sys.argv[1:]])


if __name__ == "__main__":
    main()
