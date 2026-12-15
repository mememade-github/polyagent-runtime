"""The browser reports observations. The worker enforces the approved scope."""

import base64
from hashlib import sha256

import pytest

from polyagent_runtime import collection
from polyagent_runtime.workspace import WorkspaceError


def test_collection_checks_exact_sources_and_received_bytes():
    args = {"query": "ok", "pages": ["a.html", "b.html"], "download": "doc.txt"}
    tree = {
        "a.html": "<p>ok</p>",
        "b.html": "<a href='doc.txt' download='doc.txt'>read</a>",
        "doc.txt": "abc",
    }

    def response():
        raw = tree["doc.txt"].encode()
        return {
            "status": "observed",
            "image": "fixture",
            "input_sha256": "fixture",
            "observation": {
                "version": "160.0.8195.19",
                "sources": [
                    {
                        "path": name,
                        "title": "",
                        "bytes": len(tree[name]),
                        "sha256": sha256(tree[name].encode()).hexdigest(),
                        "count": int(i == 0),
                        "links": ["b.html"] if not i else [],
                    }
                    for i, name in enumerate(args["pages"])
                ],
                "hits": [{"path": "a.html", "snippet": "ok", "tag": "p", "position": 0}],
                "requests": ["a.html", "b.html", "doc.txt"],
                "omitted": 0,
                "excluded": 0,
                "downloaded_from": "b.html",
                "artifact": {
                    "bytes": len(raw),
                    "data": base64.b64encode(raw).decode(),
                    "sha256": sha256(raw).hexdigest(),
                },
            },
        }

    files = collection.select(tree, args)
    result, body = collection.receipt(response(), files, args)
    assert body == b"abc" and "data" not in result["artifact"]
    for change in (
        lambda o: o["sources"].reverse(),
        lambda o: o["sources"][0].update(links=[]),
        lambda o: o["sources"][0].update(links=["other.html"]),
        lambda o: o["sources"][0].update(sha256="0" * 64),
        lambda o: o["sources"][1].update(bytes=1),
        lambda o: o["hits"][0].update(snippet="no"),
        lambda o: o["requests"].append("extra.html"),
        lambda o: o.update(downloaded_from="extra.html"),
        lambda o: o["artifact"].update(data="YQ=="),
        lambda o: o["artifact"].update(bytes=1, data="YQ==", sha256=sha256(b"a").hexdigest()),
        lambda o: o.pop("artifact"),
    ):
        cmd = response()
        change(cmd["observation"])
        with pytest.raises(WorkspaceError, match="invalid_receipt"):
            collection.receipt(cmd, files, args)
    for extra in (
        {"pages": ["a.html", "a.html"]},
        {"pages": ["a.html", "hidden.html"]},
        {"download": "../doc.txt"},
        {"query": " "},
        {"download": "a.html"},
    ):
        with pytest.raises(WorkspaceError, match="invalid_collection"):
            collection.select(files, {**args, **extra})
