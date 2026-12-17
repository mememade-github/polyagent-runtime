"""First-failure notification to a trusted, separate Linux process on this host."""

import argparse
import json
import os
import select
import socket
import sqlite3
import stat
import struct
import time
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field


class Notice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: UUID
    raised_ns: int = Field(ge=0, lt=2**63)
    fault: Literal[
        "database_unavailable",
        "transaction_failed",
        "event_write_failed",
        "event_commit_unconfirmed",
        "unsafe_executor",
        "wrong_container",
        "wrong_executor_host",
        "invalid_container",
    ]
    run_id: UUID | None = None
    event_id: UUID | None = None
    container: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


def _directory(directory=None):
    if directory is None:
        directory = Path(os.environ["RUNTIME_ALERT_DIRECTORY"])
    info = directory.lstat()
    if (
        directory.resolve(strict=True) != directory
        or info.st_uid != os.geteuid()
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("private directory required")
    return directory


def _peer(sock):
    pid, uid, _ = struct.unpack("iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.geteuid():
        raise ValueError("wrong peer")
    return pid


def _signal(reason, body):
    # Keep the original exception even if no supervisor is listening.
    try:
        # A readiness check cannot reserve space in a shared pipe. Do not
        # change flags on the file description inherited from the supervisor.
        line = b"runtime_alert " + reason + b" " + body + b"\n"
        mode = os.fstat(2).st_mode
        if stat.S_ISFIFO(mode):
            pipe = os.open("/proc/self/fd/2", os.O_NONBLOCK | os.O_WRONLY)
            try:
                os.write(pipe, line)
            finally:
                os.close(pipe)
        elif stat.S_ISSOCK(mode):
            with socket.socket(fileno=os.dup(2)) as stream:
                stream.send(line, socket.MSG_DONTWAIT)
        elif select.select([], [2], [], 0)[1]:
            os.write(2, line)
    except (OSError, ValueError):
        pass


def report(fault, *, run_id=None, event_id=None, container=None):
    """Make one bounded socket attempt. Never log arbitrary exception data."""
    try:
        notice = Notice(
            id=uuid4(),
            raised_ns=time.time_ns(),
            fault=fault,
            run_id=UUID(run_id) if run_id else None,
            event_id=event_id,
            container=container,
        )
        data = notice.model_dump_json(exclude_none=True).encode()
    except (ValueError, AttributeError, TypeError):
        _signal(b"invalid_reference", b"{}")
        return
    if "RUNTIME_ALERT_DIRECTORY" not in os.environ:
        _signal(b"local_only", data)
        return
    try:
        address = str(_directory() / "alerts.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(0.2)
            client.connect(address)
            _peer(client)
            if client.send(data) != len(data) or client.recv(17) != notice.id.bytes:
                raise ValueError("missing receipt")
    except (OSError, ValueError, RuntimeError, AttributeError, KeyError):
        _signal(b"unconfirmed", data)


def receive(socket_directory: Path | None = None):
    """Commit each notice before acknowledging. One listener per private directory."""
    import fcntl

    root = _directory()
    endpoint = _directory(socket_directory) if socket_directory is not None else root
    address = endpoint / "alerts.sock"
    with (
        ExitStack() as locks,
        closing(sqlite3.connect(root / "alerts.db", timeout=0.1)) as ledger,
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server,
    ):
        for directory in dict.fromkeys((root, endpoint)):
            lock = locks.enter_context((directory / "receiver.lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if ledger.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("local alert WAL required")
        ledger.execute("PRAGMA synchronous=FULL")
        ledger.execute("""CREATE TABLE IF NOT EXISTS alerts(
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, received_ns INTEGER NOT NULL, pid INTEGER NOT NULL,
            record TEXT NOT NULL)""")
        if address.is_socket() and not address.is_symlink():
            address.unlink()
        server.bind(str(address))
        server.listen(64)
        try:
            waiting = None
            while True:
                with ExitStack() as peers:
                    # Never wait for a new packet to fill a batch. Amortize sync
                    # only over senders that are already waiting for receipts.
                    connection = waiting or server.accept()[0]
                    waiting = None
                    received = []
                    for index in range(16):
                        if index:
                            if not select.select([server], [], [], 0)[0]:
                                break
                            connection = server.accept()[0]
                            if not select.select([connection], [], [], 0)[0]:
                                waiting = connection
                                break
                        peers.enter_context(connection)
                        connection.settimeout(0.2)
                        try:
                            pid = _peer(connection)
                            data = connection.recv(1025)
                            if len(data) > 1024:
                                raise ValueError("oversize")
                            notice = Notice.model_validate_json(data)
                            received.append((connection, pid, notice))
                        except (ValueError, OSError):
                            _signal(b"rejected", b"{}")
                    _record(ledger, received)
        finally:
            address.unlink(missing_ok=True)


def _record(ledger, received):
    receipts = []
    with ledger:
        for connection, pid, notice in received:
            record = notice.model_dump_json(exclude_none=True)
            try:
                ledger.execute(
                    "INSERT INTO alerts(id,received_ns,pid,record) VALUES(?,?,?,?)",
                    (str(notice.id), time.time_ns(), pid, record),
                )
            except sqlite3.IntegrityError:
                _signal(b"rejected", b"{}")
                continue
            receipts.append((connection, notice.id.bytes, record.encode()))
    for connection, ack, record in receipts:
        try:
            connection.sendall(ack)
        except OSError:
            _signal(b"ack_unconfirmed", record)
        else:
            _signal(b"recorded", record)


def _receipts():
    path = (_directory() / "alerts.db").as_uri()
    return closing(sqlite3.connect(path + "?mode=ro", uri=True))


def _read(row):
    identifier, body, received, pid = row
    notice = Notice.model_validate_json(body)
    if identifier != str(notice.id):
        raise ValueError("receipt mismatch")
    return {
        **notice.model_dump(mode="json", exclude_none=True),
        "received_ns": received,
        "pid": pid,
    }


def pending(after=None):
    """Recover missed notifications even if the primary ledger is unavailable."""
    with _receipts() as db:
        seq = 0
        if after:
            marker = db.execute("SELECT seq FROM alerts WHERE id=?", (str(after),)).fetchone()
            if not marker:
                raise ValueError("missing cursor")
            seq = marker[0]
        return [
            _read(row)
            for row in db.execute(
                "SELECT id,record,received_ns,pid FROM alerts WHERE seq>? ORDER BY seq LIMIT 100",
                (seq,),
            )
        ]


def inspect(identifier):
    """Read one local receipt. Compare the exact event against the live ledger if applicable."""
    with _receipts() as db:
        row = db.execute(
            "SELECT id,record,received_ns,pid FROM alerts WHERE id=?", (str(identifier),)
        ).fetchone()
    if row is None:
        raise ValueError("no receipt")
    result = _read(row)
    if "run_id" in result and "event_id" in result:
        from .storage import Store, _scope

        with Store(os.environ["DATABASE_URL"])._transaction("worker") as db:
            run = db.execute(
                "SELECT tenant_id,user_id FROM runs WHERE id=%s", (result["run_id"],)
            ).fetchone()
            seen = False
            if run:
                _scope(db, (run["tenant_id"], run["user_id"]))
                seen = bool(
                    db.execute(
                        "SELECT 1 FROM events WHERE run_id=%s AND id=%s",
                        (result["run_id"], result["event_id"]),
                    ).fetchone()
                )
            result["event"] = "present" if seen else "not_observed"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("receive").add_argument("--socket-directory", type=Path)
    actions.add_parser("pending").add_argument("--after", type=UUID)
    actions.add_parser("inspect").add_argument("id", type=UUID)
    args = parser.parse_args()
    import psycopg

    try:
        if args.action == "receive":
            receive(args.socket_directory)
        elif args.action == "pending":
            print(json.dumps(pending(args.after)))
        else:
            print(json.dumps(inspect(args.id)))
    except (OSError, ValueError, KeyError, sqlite3.Error, RuntimeError, psycopg.Error) as exc:
        raise SystemExit(f"Alert command failed ({type(exc).__name__})") from None
