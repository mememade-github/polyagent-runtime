"""One claim at a time. No local queue or session data survives a claim."""

import logging
from threading import Event
from uuid import uuid4

from psycopg import Error as DatabaseError
from pydantic import ValidationError

from .gateway import Gateway, GatewayError
from .harness import invoke
from .storage import StorageError, Store
from .telemetry import span

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, store: Store, gateway: Gateway | None):
        self.store = store
        self.gateway = gateway
        self.identity = str(uuid4())

    def once(self) -> bool:
        job = self.store.claim(self.identity, 120)
        if not job:
            return False
        run, generation = job["id"], job["generation"]

        def read(call):
            return self.store.execute_read(run, generation, call)

        try:
            with span(
                "invoke_agent",
                **{
                    "gen_ai.conversation.id": job["session_id"],
                    "runtime.run_id": run,
                    "runtime.generation": generation,
                    "runtime.mode": job["mode"],
                },
            ):
                mode = "local" if self.gateway else "demo"
                if mode != job["mode"]:
                    raise GatewayError("route_changed")
                history = self.store.history(job["owner"], job["session_id"], mode)
                self.store.renew(run, generation, 120)
                response, usage = invoke(job, history, self.gateway, read)
                if isinstance(response, dict):
                    self.store.request_approval(run, generation, response, 300)
                else:
                    self.store.finish(run, generation, response, usage)
        except DatabaseError:
            # A lost acknowledgement may follow a commit. Reclaim via the log.
            raise
        except Exception as exc:  # noqa: BLE001 - never log raw SDK errors or abandon a claim
            if isinstance(exc, (GatewayError, StorageError)):
                code = str(exc)
            elif isinstance(exc, ValidationError):
                code = "invalid_arguments"
            else:
                logger.error("Agent failed (%s)", type(exc).__name__)
                code = "agent_failure"
            try:
                self.store.fail(run, generation, code)
            except StorageError as stale:
                if str(stale) != "conflict":
                    raise
                # The run is already cancelled or the lease is no longer ours.
                logger.warning("Run %s no longer held", run)
        return True

    def serve(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                if not self.once():
                    stop.wait(0.5)
            except (DatabaseError, StorageError) as exc:
                logger.error("Queue unavailable (%s)", type(exc).__name__)
                stop.wait(2)
