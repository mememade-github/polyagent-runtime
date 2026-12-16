"""One MCP 2026-07-28 discovery pass and at most one associated call."""

import asyncio
import json
import os
import re
import stat
from contextlib import nullcontext
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from ipaddress import ip_address
from time import monotonic
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .gateway import _internal, _reject_constant, _service_url, _unique_object

VERSION = "2026-07-28"
PREFIX = "io.modelcontextprotocol/"
TASKS = PREFIX + "tasks"
KINDS = {"tools": "name", "resources": "uri", "prompts": "name"}
MAX_BYTES = 262144


class Unavailable(ValueError):
    """Stable codes only. Response bodies and transport errors can contain credentials."""


class PollInterrupted(Unavailable):
    """A read-only status request lost its connection."""


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Entry(Record):
    kind: Literal["tools", "resources", "prompts"]
    name: str = Field(min_length=1, max_length=256)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Interaction(Record):
    """A reviewed, literal prompt. No unrestricted text fields or server-supplied links."""

    tool: str = Field(pattern=r"^[a-zA-Z0-9._:/-]{1,256}$")
    message: str = Field(min_length=1, max_length=256)
    choices: dict[str, list[str]] | None = Field(default=None, max_length=8)
    url: str | None = None

    @model_validator(mode="after")
    def validate_prompt(self):
        if not self.message.isprintable() or (self.choices is None) == (self.url is None):
            raise ValueError("invalid_interaction")
        if self.choices and re.search(
            r"pass[_ -]?(?:word|code)|api[_ -]?key|(?:access|auth|refresh)[_ -]?token|credential|secret|private[_ -]?key|credit[_ -]?card|\b(?:otp|pin|cvv)\b|비밀번호|인증번호|보안코드",
            " ".join([self.message, *self.choices]),
            re.IGNORECASE,
        ):
            raise ValueError("sensitive_form")
        if self.choices is not None and (
            not self.choices
            or any(
                not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,31}", field)
                or not 1 <= len(options) <= 16
                or len(set(options)) != len(options)
                or any(not value.isprintable() or not 1 <= len(value) <= 64 for value in options)
                for field, options in self.choices.items()
            )
        ):
            raise ValueError("invalid_options")
        return self

    def request(self):
        if self.url is not None:
            return {"mode": "url", "message": self.message, "url": self.url}
        return {
            "mode": "form",
            "message": self.message,
            "requestedSchema": {
                "type": "object",
                "required": sorted(self.choices),
                "properties": {
                    key: {"type": "string", "enum": values} for key, values in self.choices.items()
                },
            },
        }


class Roots(Record):
    tool: str = Field(pattern=r"^[a-zA-Z0-9._:/-]{1,256}$")
    paths: list[str] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def local(self):
        if len(set(self.paths)) != len(self.paths) or any(
            len(p) > 128
            or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*", p)
            for p in self.paths
        ):
            raise ValueError("invalid_root")
        return self

    def listed(self, server):
        return any(
            item.tool == self.tool and set(self.paths) <= set(item.paths) for item in server.roots
        )

    def present(self, files):
        return all(any(name.startswith(path + "/") for name in files) for path in self.paths)

    def uris(self):
        return [{"uri": "file:///work/" + path} for path in self.paths]


class Sample(Record):
    tool: str = Field(pattern=r"^[a-zA-Z0-9._:/-]{1,256}$")
    text: str = Field(min_length=1, max_length=1024)
    max_tokens: int = Field(ge=1, le=512)

    def params(self):
        return {
            "messages": [{"role": "user", "content": {"type": "text", "text": self.text}}],
            "maxTokens": self.max_tokens,
        }


class Server(Record):
    sampling: list[Sample] = Field(default_factory=list, max_length=8, exclude_if=lambda v: not v)
    roots: list[Roots] = Field(default_factory=list, max_length=8, exclude_if=lambda v: not v)
    elicitation: list[Interaction] = Field(
        default_factory=list, max_length=8, exclude_if=lambda v: not v
    )
    tasks: bool = Field(default=False, exclude_if=lambda v: not v)
    result: str = Field(min_length=1, max_length=64)
    tenant: str = Field(min_length=1, max_length=64)
    user: str = Field(min_length=1, max_length=64)
    actor: str = Field(min_length=1, max_length=64)
    url: str
    issuer: str
    external: bool
    name: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=128)
    entries: list[Entry] = Field(max_length=64)

    @model_validator(mode="after")
    def validate_server(self):
        for value in (self.url, self.issuer):
            url = _service_url(value)
            if (
                not url
                or str(url) != value
                or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", url.path)
                or value != str(url.copy_with(path=url.path))
                or (url.scheme == "http" and not ip_address(url.host).is_loopback)
                or (not self.external and not _internal(url.host))
                or (self.external and url.scheme != "https")
            ):
                raise ValueError("invalid_mcp_address")
        if self.sampling and (
            not self.tasks
            or len({s.tool for s in self.sampling}) != len(self.sampling)
            or any(not s.text.isprintable() for s in self.sampling)
        ):
            raise ValueError("invalid_sampling")
        if self.roots and (not self.tasks or len({r.tool for r in self.roots}) != len(self.roots)):
            raise ValueError("invalid_roots")
        for prompt in self.elicitation:
            if not self.tasks:
                raise ValueError("tasks_required")
            if prompt.url is not None:
                target = _service_url(prompt.url)
                issuer = _service_url(self.issuer)
                if (
                    not target
                    or target.scheme != "https"
                    or issuer.scheme != "https"
                    or str(target) != prompt.url
                    or (target.host, target.port) != (issuer.host, issuer.port)
                    or not re.fullmatch(r"/[a-zA-Z0-9/_-]{1,256}", target.path)
                ):
                    raise ValueError("invalid_interaction_url")
        if len({(e.kind, e.name) for e in self.entries}) != len(self.entries):
            raise ValueError("duplicate_mcp_entry")
        return self

    def identity(self, alias):
        return fingerprint({"alias": alias, "server": self.model_dump(exclude={"entries"})})


class Credential(Record):
    identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    token: SecretStr = Field(min_length=1, max_length=8192)


def _check(condition):
    if not condition:
        raise Unavailable("mcp_unverified")


def _number(value):
    # Only accept decimals that round-trip through the representation used
    # for the pin and the operator's JSON output.
    parsed = float(value)
    try:
        number = Decimal(value)
        _check(number.is_finite() and number == Decimal(str(parsed)))
    except InvalidOperation:
        raise Unavailable("mcp_unverified") from None
    return parsed


def _parse(raw):
    value = json.loads(
        raw, parse_float=_number, object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )
    _check(isinstance(value, dict))
    return value


def fingerprint(value):
    return sha256(
        json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def credential(alias):
    return load_credential("RUNTIME_MCP_CREDENTIALS", alias)


def load_credential(variable, alias):
    try:
        path = os.environ[variable]
        with open(
            path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)
        ) as stream:
            info = os.fstat(stream.fileno())
            _check(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077
            )
            raw = stream.read(MAX_BYTES + 1)
            _check(len(raw) <= MAX_BYTES)
            return Credential.model_validate(_parse(raw.decode("utf-8"))[alias])
    except (OSError, KeyError, ValueError, RecursionError):
        raise Unavailable("mcp_credentials") from None


class Discovery:
    def __init__(
        self,
        alias: str,
        server: Server,
        credential: Credential,
        network: str,
        authorize,
        *,
        connection=nullcontext,
    ):
        _check(network == "hybrid" or (network == "offline" and not server.external))
        _check(credential.identity == server.identity(alias))
        self.authorize = authorize
        self.connection = connection
        self.server = server
        self._token = credential.token
        self.deadline = monotonic() + 12
        self.input_tool = None
        self.roots = False
        self.sampling = False

    def capabilities(self, method):
        caps = {"extensions": {TASKS: {}}} if self.server.tasks else {}
        if self.sampling and method in ("tools/call", "tasks/get", "tasks/update"):
            caps["sampling"] = {}
        if self.roots and method in ("tools/call", "tasks/get", "tasks/update"):
            caps["roots"] = {}
        if self.input_tool and method in ("tools/call", "tasks/get", "tasks/update"):
            modes = {
                p.request()["mode"]: {}
                for p in self.server.elicitation
                if p.tool == self.input_tool
            }
            if modes:
                caps["elicitation"] = modes
        return caps

    def _request(self, url, method=None, params=None, name=None):
        headers = {"accept": "application/json", "accept-encoding": "identity"}
        data = None
        if method:
            secret = self._token.get_secret_value()
            _check(re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", secret))
            headers.update(
                {
                    "authorization": "Bearer " + secret,
                    "accept": "application/json, text/event-stream",
                    "mcp-protocol-version": VERSION,
                    "mcp-method": method,
                }
            )
            if name is not None:
                headers["mcp-name"] = name
            rid = str(uuid4())
            data = {
                "jsonrpc": "2.0",
                "id": rid,
                "method": method,
                "params": {
                    "_meta": {
                        PREFIX + "protocolVersion": VERSION,
                        PREFIX + "clientInfo": {"name": "polyagent-runtime", "version": "0.1.0"},
                        PREFIX + "clientCapabilities": self.capabilities(method),
                    },
                    **(params or {}),
                },
            }
        self.authorize()
        with self.connection():
            try:
                raw = asyncio.run(self._exchange(method, url, data, headers))
            except TimeoutError:
                raise httpx.ReadTimeout("mcp_timeout") from None
        envelope = _parse(raw.decode("utf-8"))
        _check(self._token.get_secret_value() not in json.dumps(envelope, allow_nan=False))
        if not method:
            return envelope
        _check(
            set(envelope) == {"jsonrpc", "id", "result"}
            and envelope["jsonrpc"] == "2.0"
            and envelope["id"] == rid
        )
        result = envelope["result"]
        _check(
            isinstance(result, dict)
            and (
                result.get("resultType") == "complete"
                or (
                    result.get("resultType") == "task"
                    and method == "tools/call"
                    and self.server.tasks
                )
            )
        )
        metadata = result.get("_meta", {})
        _check(isinstance(metadata, dict))
        if (
            method == "server/discover"
            or PREFIX + "serverInfo" in metadata
            or not self.server.tasks
        ):
            info = metadata[PREFIX + "serverInfo"]
            _check(info["name"] == self.server.name and info["version"] == self.server.version)
        return result

    async def _exchange(self, method, url, data, headers):
        remaining = self.deadline - monotonic()
        _check(remaining > 0)
        async with (
            asyncio.timeout(min(remaining, 3)),
            httpx.AsyncClient(
                follow_redirects=False, trust_env=False, timeout=min(remaining, 3)
            ) as client,
            client.stream("POST" if method else "GET", url, json=data, headers=headers) as response,
        ):
            _check(
                response.status_code == 200
                and response.headers.get("content-type", "").split(";")[0].strip().lower()
                == "application/json"
                and "mcp-session-id" not in response.headers
                and response.headers.get("content-encoding", "identity") == "identity"
            )
            raw = bytearray()
            async for part in response.aiter_raw():
                _check(monotonic() < self.deadline and len(raw) + len(part) <= MAX_BYTES)
                raw.extend(part)
        return raw

    def call(self, method, params, name):
        def send():
            try:
                return self._request(self.server.url, method, params, name)
            except httpx.TransportError:
                if method == "tasks/get":
                    raise PollInterrupted("mcp_poll_interrupted") from None
                raise

        return self._guard(send)

    def inspect(self):
        items = self._guard(self._catalog)
        self.authorize()
        return items

    def _guard(self, operation):
        try:
            return operation()
        except Unavailable:
            raise
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            OSError,
            RecursionError,
        ):
            raise Unavailable("mcp_unavailable") from None

    def review(self, *, candidates=False):
        items = self.inspect()
        if candidates:
            return [
                {"kind": kind, "name": name, "sha256": fingerprint(obj), "definition": obj}
                for (kind, name), obj in items.items()
            ]
        selected = []
        for entry in self.server.entries:
            obj = items.get((entry.kind, entry.name))
            _check(obj is not None and fingerprint(obj) == entry.sha256)
            selected.append({**entry.model_dump(), "definition": obj})
        return selected

    def _catalog(self):
        target = httpx.URL(self.server.url)
        metadata = self._request(
            target.copy_with(path="/.well-known/oauth-protected-resource" + target.path)
        )
        _check(
            metadata.get("resource") == self.server.url
            and metadata.get("authorization_servers") == [self.server.issuer]
        )
        server = self._request(target, "server/discover")
        _check(
            isinstance(server["supportedVersions"], list) and VERSION in server["supportedVersions"]
        )
        caps = server["capabilities"]
        _check(isinstance(caps, dict))
        if self.server.tasks:
            extensions = caps.get("extensions")
            _check(isinstance(extensions, dict) and extensions.get(TASKS) == {})
        items = {}
        for kind, key in KINDS.items():
            if kind not in caps:
                continue
            _check(isinstance(caps[kind], dict))
            params = {}
            for _ in range(8):
                page = self._request(target, kind + "/list", params)
                _check(isinstance(page[kind], list))
                for obj in page[kind]:
                    _check(isinstance(obj, dict))
                    name = obj[key]
                    _check(isinstance(name, str) and 0 < len(name) <= 256 and name.isprintable())
                    _check((kind, name) not in items and len(items) < 128)
                    items[kind, name] = obj
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                _check(isinstance(cursor, str) and 0 < len(cursor) <= 2048)
                params = {"cursor": cursor}
            else:
                raise Unavailable("mcp_catalog_limit")
        return items
