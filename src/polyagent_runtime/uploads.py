"""Compare a native file POST in the guest and reconstruct it from the locked revision."""

import re
from hashlib import sha256

from . import artifacts
from . import workspace as ws


def select(tree, args):
    page, name = args["page"], args["name"]
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,48}\.html", page)
        or page not in tree
        or name not in tree
        or not artifacts.NAME.fullmatch(name)
        or not name.endswith((".txt", ".log"))
        or not 0 < len(tree[name].encode()) <= artifacts.MAX_BYTES
        or not all(c.isprintable() or c in "\n\r\t" for c in tree[name])
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,39}", args["target"])
        or any(
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", args[k]) for k in ("recipient", "operation")
        )
    ):
        raise ws.WorkspaceError("invalid_upload")
    return {page: tree[page], name: tree[name]}


def navigation(files, args):
    return {
        "upload": args,
        "classification": "synthetic",
        "endpoint": "https://workspace.invalid/upload",
        "sources": {p: sha256(data.encode()).hexdigest() for p, data in files.items()},
        "file_bytes": len(files[args["name"]].encode()),
        "max_bytes": artifacts.MAX_BYTES,
        "guest_browser_seconds": 18,
    }


def multipart(name, data, boundary):
    if not re.fullmatch(r"[a-zA-Z0-9-]{16,70}", boundary) or boundary.encode() in data:
        raise ValueError()
    prefix = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: text/plain\r\n\r\n'
    return prefix.encode() + data + f"\r\n--{boundary}--\r\n".encode()


def receipt(command, files, args):
    result = {k: command[k] for k in ("image", "input_sha256", "status")}
    if result["status"] in ("browser_error", "timeout"):
        return result
    try:
        name = args["name"]
        raw = files[name].encode()
        observed = command["observation"]
        boundary = observed["upload"]["boundary"]
        digest = sha256(multipart(name, raw, boundary)).hexdigest()
        expected = {
            "version": "160.0.8195.19",
            "upload": {
                "bytes": len(raw),
                "sha256": sha256(raw).hexdigest(),
                "boundary": boundary,
                "multipart_sha256": digest,
            },
        }
        if (
            command["status"] != "observed"
            or observed != expected
            or type(observed["upload"]["bytes"]) is not int
        ):
            raise ValueError()
        return {**result, "observation": expected}
    except (ValueError, KeyError, TypeError):
        raise ws.WorkspaceError("invalid_receipt") from None
