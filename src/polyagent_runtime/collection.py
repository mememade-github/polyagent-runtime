"""Bind a static browser traversal and its one optional download to approved input."""

import json
import re
from hashlib import sha256
from itertools import pairwise
from typing import Literal

from pydantic import Field

from . import artifacts
from . import workspace as ws

PAGES = 6
BLOCKS = 100000
QUERY = 64
PAGE_STEM = 48
HITS = 8
SNIPPET = 160
TITLE = 80
LINKS = 64
RECEIPT_CHARS = 6550


def limits():
    return {
        "pages": PAGES,
        "page_stem_chars": PAGE_STEM,
        "blocks_per_page": BLOCKS,
        "query_chars": QUERY,
        "links_per_page": LINKS,
        "hits": HITS,
        "snippet_chars": SNIPPET,
        "title_chars": TITLE,
        "receipt_chars": RECEIPT_CHARS,
        "file_bytes": artifacts.MAX_BYTES,
        "owner_bytes": artifacts.OWNER_BYTES,
        "guest_browser_seconds": 18,
    }


def select(tree, args):
    pages = args["pages"]
    name = args["download"]
    if (
        not 1 <= len(pages) <= PAGES
        or len(set(pages)) != len(pages)
        or any(
            not re.fullmatch(rf"[A-Za-z0-9_-]{{1,{PAGE_STEM}}}\.html", p) or p not in tree
            for p in pages
        )
        or not 1 <= len(args["query"]) <= QUERY
        or not args["query"].isprintable()
        or not args["query"].strip()
        or name
        and (
            not artifacts.NAME.fullmatch(name)
            or not name.endswith((".txt", ".log"))
            or name not in tree
            or not 0 < len(tree[name].encode()) <= artifacts.MAX_BYTES
        )
    ):
        raise ws.WorkspaceError("invalid_collection")
    return {path: tree[path] for path in [*pages, *([name] if name else [])]}


def navigation(files, args):
    return {
        "collection": args,
        "classification": "synthetic",
        "limits": limits(),
        "origin": "https://workspace.invalid/",
        "sources": {p: sha256(data.encode()).hexdigest() for p, data in files.items()},
    }


class Page(ws.Arguments):
    path: str
    title: str = Field(max_length=TITLE)
    links: list[str] = Field(max_length=PAGES)
    sha256: str
    bytes: int
    count: int = Field(ge=0, le=BLOCKS)


class Hit(ws.Arguments):
    path: str
    position: int = Field(ge=0, lt=BLOCKS)
    tag: Literal["h1", "h2", "h3", "p", "li", "tr"]
    snippet: str = Field(max_length=SNIPPET)


class Collection(ws.Arguments):
    version: Literal["160.0.8195.19"]
    sources: list[Page] = Field(min_length=1, max_length=PAGES)
    hits: list[Hit] = Field(max_length=HITS)
    omitted: int = Field(ge=0)
    excluded: int = Field(ge=0, le=LINKS * PAGES)
    requests: list[str] = Field(max_length=PAGES + 2)
    downloaded_from: str


def receipt(command, files, args):
    """Check visit order, source bytes, result limits and attachment before publication."""
    result = {key: command[key] for key in ("image", "input_sha256", "status")}
    if command["status"] in ("browser_error", "timeout"):
        return result, None
    try:
        if command["status"] != "observed":
            raise ValueError()
        raw = dict(command["observation"])
        transfer = raw.pop("artifact", None)
        doc = Collection.model_validate(raw)
        expected = [args["pages"][0]]
        shown = []
        for index, source in enumerate(doc.sources):
            path = source.path
            if (
                path != expected[index]
                or sha256(files[path].encode()).hexdigest() != source.sha256
                or len(files[path].encode()) != source.bytes
                or len(source.links) != len(set(source.links))
            ):
                raise ValueError()
            for link in source.links:
                if link not in args["pages"]:
                    raise ValueError()
                if link not in expected:
                    expected.append(link)
            shown.extend([path] * min(source.count, HITS - len(shown)))
        hits = doc.hits
        if (
            [p.path for p in doc.sources] != expected
            or [hit.path for hit in hits] != shown
            or any(not hit.snippet.startswith(args["query"]) for hit in hits)
            or any(a.path == b.path and a.position >= b.position for a, b in pairwise(hits))
            or sum(s.count for s in doc.sources) != doc.omitted + len(hits)
        ):
            raise ValueError()
        body = None
        name = args["download"]
        if name:
            if doc.downloaded_from not in expected:
                raise ValueError()
            if doc.downloaded_from != expected[-1]:
                expected.append(doc.downloaded_from)
            expected.append(name)
            ref, body = artifacts.unpack(name, transfer)
            if body != files[name].encode():
                raise ValueError()
            result["artifact"] = ref
        elif transfer is not None or doc.downloaded_from:
            raise ValueError()
        if doc.requests != expected:
            raise ValueError()
        result["collection"] = raw
        detail = json.dumps(result, ensure_ascii=False)
        if len(detail) > RECEIPT_CHARS or "\\u0000" in detail or ws.SECRET.search(detail):
            return {
                "image": command["image"],
                "input_sha256": command["input_sha256"],
                "status": "withheld",
            }, None
        return result, body
    except (ValueError, TypeError, KeyError, IndexError):
        raise ws.WorkspaceError("invalid_receipt") from None
