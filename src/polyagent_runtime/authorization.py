"""Operator-owned classifications. Only the intersection of current grants can be used."""

import json
from hashlib import sha256
from ipaddress import ip_address
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import desktop, guidance, mcp_calls, mcp_client
from . import workspace as ws
from .gateway import _endpoint, _internal, _messages_origin, _service_url

Name = Annotated[str, Field(pattern=r"^[\w.-]{1,64}$")]
APPROVAL_SECONDS = 300
TOOLS = set(ws.TOOLS) | set(desktop.TOOLS) | {"read_document", "ask_user", mcp_calls.NAME}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Alternate(Record):
    target: Name
    evidence: str = Field(pattern="^[0-9a-f]{64}$")
    max_input_bytes: int = Field(ge=1, le=8 << 20)
    contracts: list[Annotated[str, Field(pattern="^[0-9a-f]{64}$")]] = Field(
        min_length=1, max_length=64
    )


class Target(Record):
    region: Name | None = Field(default=None, exclude_if=lambda x: x is None)
    wire: Literal["messages"] | None = Field(default=None, exclude_if=lambda v: v is None)
    vision: bool = Field(default=False, exclude_if=lambda value: not value)
    url: str
    model: str = Field(min_length=1, max_length=128)
    deployment: str = Field(pattern="^[0-9a-f]{64}$")
    upstream: str
    profile: str = Field(min_length=1, max_length=256)
    external: bool

    def proxy(self):
        return {"url": self.url, "model": self.model, **({"wire": self.wire} if self.wire else {})}


class Channel(Record):
    audio_only: bool = Field(default=False, exclude_if=lambda v: not v)
    frames_only: bool = Field(default=False, exclude_if=lambda v: not v)
    service: Name | None = Field(default=None, exclude_if=lambda value: value is None)
    provider: Name
    account: Name
    room: Name
    device: Name
    public_key: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def check_device(self):
        if self.audio_only and self.frames_only:
            raise ValueError("conflicting_capture_modes")
        if (self.frames_only or self.audio_only) and self.service:
            raise ValueError("service_cannot_capture")
        return self


class Peer(Record):
    tenant: Name
    user: Name
    actor: Name
    notifier: Name
    endpoint: str
    callback: str
    external: bool
    skill: Name
    card: str = Field(pattern="^[a-f0-9]{64}$")
    result: Name

    @model_validator(mode="after")
    def valid(self):
        for root in (self.endpoint, self.callback):
            u = _service_url(root)
            if (
                not u
                or str(u.copy_with(path="/")) != root
                or (u.scheme == "http" and not ip_address(u.host).is_loopback)
                or (self.external and u.scheme != "https")
                or (not self.external and not _internal(u.host))
            ):
                raise ValueError("invalid_peer_address")
        if self.notifier == self.actor:
            raise ValueError("invalid_peer_binding")
        return self


class Subject(Record):
    patch_hook: Name | Annotated[list[Name], Field(min_length=2)] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    workspace_guide: guidance.Guide | None = Field(default=None, exclude_if=lambda v: v is None)
    capture: list[Literal["image", "screen", "audio"]] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    channel: Channel | None = Field(default=None, exclude_if=lambda value: value is None)
    tenant: Name
    user: Name
    id: Name
    purpose: Name
    initial: Name
    access: list[Name]
    approve: bool = False

    @property
    def patch_names(self) -> tuple[str, ...]:
        if isinstance(self.patch_hook, str):
            return (self.patch_hook,)
        return tuple(self.patch_hook or ())


class Class(Record):
    peers: list[Name] = Field(default_factory=list, exclude_if=lambda v: not v)
    patch_hooks: list[Name] = Field(default_factory=list, exclude_if=lambda v: not v)
    mcp: list[Name] = Field(default_factory=list, exclude_if=lambda v: not v)
    delivery: list[
        Literal[
            "share",
            "artifact",
            "preview",
            "form",
            "git",
            "transfer",
            "trace",
            "channel",
            "listen",
            "caption_store",
            "caption",
            "speaker",
            "partial",
            "exact",
            "frame_store",
            "image",
            "screen",
        ]
    ] = Field(default_factory=list)
    purposes: list[Name]
    targets: list[Name]
    tools: list[Name]


class Source(Record):
    valid_from_ms: int = Field(default=0, ge=0)
    valid_until_ms: int | None = Field(default=None, gt=0)
    links: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def valid_window(self):
        if self.valid_until_ms is not None and self.valid_until_ms <= self.valid_from_ms:
            raise ValueError("invalid_source_window")
        return self

    def active(self, now):
        return self.valid_from_ms <= now and (
            self.valid_until_ms is None or now < self.valid_until_ms
        )


def qualification(
    primary: Target,
    secondary: Target,
    tools: list,
    choice: str | None,
    limit: int,
    *,
    evidence: str,
    max_input_bytes: int,
):
    """Bind operator qualification to both deployments and the unchanged tool surface."""
    config = [
        primary.model_dump(),
        secondary.model_dump(),
        tools,
        choice,
        limit,
        evidence,
        max_input_bytes,
    ]
    return sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Rules(Record):
    alternates: dict[Name, Alternate] = Field(default_factory=dict, exclude_if=lambda x: not x)
    peers: dict[Name, Peer] = Field(default_factory=dict, exclude_if=lambda v: not v)
    patch_hooks: dict[Name, guidance.PatchHook] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    mcp: dict[Name, mcp_client.Server] = Field(default_factory=dict, exclude_if=lambda v: not v)
    catalog: dict[str, Source] = Field(default_factory=dict, exclude_if=lambda value: not value)
    frames: dict[Literal["image", "screen", "audio", "caption"], Name] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    network: Literal["offline", "hybrid"]
    collector: str | None = None
    subjects: list[Subject]
    targets: dict[Name, Target]
    classes: dict[Name, Class]
    legacy: Name
    workspace: Name
    documents: dict[str, Name]
    document_projects: dict[str, Name] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    results: dict[Name, Name]
    markers: dict[Annotated[str, Field(min_length=1, max_length=256)], Name] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def coherent(self):
        if self.collector is not None:
            url = _service_url(self.collector)
            if url is None or str(url) != self.collector:
                raise ValueError("invalid_collector")
        labels = {
            self.legacy,
            self.workspace,
            *self.frames.values(),
            *self.documents.values(),
            *self.document_projects.values(),
            *self.results.values(),
            *self.markers.values(),
        }
        if len({(s.tenant, s.user, s.id) for s in self.subjects}) != len(self.subjects):
            raise ValueError("duplicate_subject")
        channels = [s.channel for s in self.subjects if s.channel is not None]
        if len({c.public_key for c in channels}) != len(channels) or len(
            {(c.provider, c.account, c.room, c.device) for c in channels}
        ) != len(channels):
            raise ValueError("duplicate_channel")
        if not self.document_projects.keys() <= self.documents.keys():
            raise ValueError("unregistered_document")
        for path, source in self.catalog.items():
            if path not in self.documents or any(
                link not in self.documents
                or self.document_projects.get(link) != self.document_projects.get(path)
                for link in source.links
            ):
                raise ValueError("invalid_catalog")
        projects = set(self.document_projects.values())
        for s in self.subjects:
            names = s.patch_names
            if len(names) != len(set(names)):
                raise ValueError("duplicate_patch_hook")
            if not set(names) <= self.patch_hooks.keys():
                raise ValueError("unknown_patch_hook")
            if 2 * sum(self.patch_hooks[name].seconds for name in names) > APPROVAL_SECONDS:
                raise ValueError("patch_hook_budget")
            if s.workspace_guide and (
                self.workspace not in s.access
                or any(not set(entry.requires) <= TOOLS for entry in s.workspace_guide.skills)
            ):
                raise ValueError("invalid_workspace_guide")
            if len(projects.intersection(s.access)) > 1:
                raise ValueError("multiple_memory_projects")
            if s.capture and (
                not s.channel
                or s.channel.service
                or not set(s.capture) <= self.frames.keys()
                or ("audio" in s.capture and "caption" not in self.frames)
            ):
                raise ValueError("invalid_capture")
            if s.channel and s.approve:
                raise ValueError("channel_cannot_approve")
            if s.initial not in s.access:
                raise ValueError("missing_clearance")
            labels.update(s.access)
        if not labels <= self.classes.keys() or not self.results.keys() <= TOOLS:
            raise ValueError("unknown_source")
        if len({(t.url, t.model) for t in self.targets.values()}) != len(self.targets):
            raise ValueError("ambiguous_destination")
        for target in self.targets.values():
            if (
                str(_endpoint(target.url)) != target.url
                or (target.wire and target.vision)
                or (
                    _messages_origin(target.upstream)
                    if target.wire
                    else str(_endpoint(target.upstream))
                )
                != target.upstream
                or (self.network == "offline" and target.external)
            ):
                raise ValueError("invalid_destination")
        for source, route in self.alternates.items():
            a, b = self.targets.get(source), self.targets.get(route.target)
            if (
                not a
                or not b
                or source == route.target
                or a.model != b.model
                or not a.region
                or a.region != b.region
                or a.vision
                or b.vision
                or a.url == b.url
                or a.deployment == b.deployment
                or a.upstream == b.upstream
            ):
                raise ValueError("invalid_alternate")
        for alias, peer in self.peers.items():
            author = self.subject((peer.tenant, peer.user), peer.actor)
            if (
                not author
                or author.channel
                or peer.result not in self.classes
                or peer.external
                and self.network == "offline"
                or alias not in self.classes[author.initial].peers
                or self.subject((peer.tenant, peer.user), peer.notifier) is not None
            ):
                raise ValueError("invalid_peer")
        for alias, server in self.mcp.items():
            subject = self.subject((server.tenant, server.user), server.actor)
            if (
                alias in TOOLS
                or (self.network == "offline" and server.external)
                or not subject
                or not self.permits_mcp(subject, {subject.initial}, alias)
            ):
                raise ValueError("invalid_mcp_registration")
        for item in self.classes.values():
            if (
                not set(item.peers) <= self.peers.keys()
                or not set(item.patch_hooks) <= self.patch_hooks.keys()
                or not set(item.mcp) <= self.mcp.keys()
                or not set(item.targets) <= self.targets.keys()
                or not set(item.tools) <= self.results.keys()
            ):
                raise ValueError("unknown_permission")
        return self

    def allows_patch(self, subject, labels):
        return subject and all(
            set(subject.patch_names) <= set(self.classes[label].patch_hooks) for label in labels
        )

    def patch_binding(self, subject, version):
        if subject and subject.patch_hook:
            checks = [self.patch_hooks[name].binding(name, version) for name in subject.patch_names]
            if len(checks) == 1:
                return checks[0]
            return {"policy": version, "checks": checks}

    def permits_mcp(self, subject, labels, alias):
        server = self.mcp.get(alias)
        return bool(
            subject
            and server
            and (subject.tenant, subject.user, subject.id)
            == (server.tenant, server.user, server.actor)
            and self.eligible(subject, labels | {server.result})
            and all(alias in self.classes[label].mcp for label in labels)
        )

    def document_labels(self, path):
        labels = {self.documents.get(path, "!unknown")}
        if path in self.document_projects:
            labels.add(self.document_projects[path])
        return labels

    def subject(self, owner, actor):
        return next(
            (s for s in self.subjects if (s.tenant, s.user) == owner and s.id == actor), None
        )

    def classify(self, data):
        labels = set()

        def visit(value):
            if isinstance(value, str):
                for marker, label in self.markers.items():
                    # Corrections echo parsed arguments as a nested JSON string.
                    if marker in value or json.dumps(marker)[1:-1] in value:
                        labels.add(label)
            elif isinstance(value, dict):
                for key, item in value.items():
                    visit(key)
                    visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)

        visit(data)
        return labels

    def eligible(self, subject, labels):
        if (
            not labels
            or not subject
            or not labels <= set(subject.access)
            or not labels <= self.classes.keys()
        ):
            return None
        targets = set(self.targets)
        tools = set(TOOLS)
        for label in labels:
            if subject.purpose not in self.classes[label].purposes:
                return None
            targets.intersection_update(self.classes[label].targets)
            tools.intersection_update(self.classes[label].tools)
        return targets, tools

    def resolve(self, destination):
        return next(
            (
                key
                for key, t in self.targets.items()
                if t.model_dump(exclude={"external", "vision", "region"}) == destination
            ),
            None,
        )


def current(db):
    db.execute("SELECT pg_advisory_xact_lock_shared(hashtext('polyagent.policy'))")
    row = db.execute(
        "SELECT version,body FROM model_policies ORDER BY version DESC LIMIT 1"
    ).fetchone()
    return (row["version"], Rules.model_validate(row["body"])) if row else (0, None)


def unavailable(db, rules):
    if not rules or not rules.catalog:
        return set()
    now = db.execute("SELECT floor(extract(epoch FROM clock_timestamp())*1000) AS ms").fetchone()[
        "ms"
    ]
    return {name for name, entry in rules.catalog.items() if not entry.active(now)}


def provenance(db, rules, session):
    row = db.execute("SELECT seq,handling,origins FROM sessions WHERE id=%s", (session,)).fetchone()
    labels = set(row["handling"] or [])
    sources = set(row["origins"])
    if rules.document_projects:
        # This includes proposals recorded before a path was assigned to a
        # project. A historical rejection still contains the path and version.
        for item in db.execute(
            """SELECT DISTINCT data#>>'{call,path}' AS path FROM events
                 WHERE session_id=%s AND kind IN ('approval.requested','approval.revised')
                   AND data#>>'{call,name}'='read_document'""",
            (session,),
        ):
            if item["path"] in rules.document_projects:
                labels.add(rules.document_projects[item["path"]])
    if row["handling"] is None and row["seq"]:
        sources.add("@legacy")
    for source in sources:
        if source == "@legacy":
            labels.add(rules.legacy)
        elif source == "@workspace":
            labels.add(rules.workspace)
        elif source.startswith("@mcp/"):
            server = rules.mcp.get(source[5:])
            labels.add(server.result if server else "!unknown")
        elif source in ("@image", "@screen", "@audio", "@caption"):
            labels.add(rules.frames.get(source[1:], "!unknown"))
        else:
            # Outside the Name alphabet. Deny until an operator restores the source.
            if source.startswith("/"):
                labels.update(rules.document_labels(source))
            else:
                labels.add(rules.results.get(source, "!unknown"))
    return labels, sources


def remember(db, session, labels, sources=()):
    # Merge under the row lock so simultaneous references cannot drop a label.
    db.execute(
        """UPDATE sessions SET handling=ARRAY(
            SELECT DISTINCT label FROM unnest(coalesce(handling,'{}') || %s::text[]) AS label ORDER BY label),
            origins=ARRAY(SELECT DISTINCT item FROM unnest(origins || %s::text[]) AS item ORDER BY item)
            WHERE id=%s""",
        (sorted(labels - {"!unknown"}), sorted(sources), session),
    )


def inherit(db, source, session):
    _, rules = current(db)
    if rules:
        remember(db, session, *provenance(db, rules, source))


def matches(subject, request):
    source = request.get("channel", {}).get("source")
    return (
        subject is not None
        and (subject.channel.model_dump() if subject.channel else None) == source
    )


def context(db, rules, run, actor, data):
    subject = rules.subject((run["tenant_id"], run["user_id"]), actor)
    labels, origins = provenance(db, rules, run["session_id"])
    labels.update(rules.classify(data))
    if subject:
        labels.add(subject.initial)
    if run["workspace_image"]:
        labels.add(rules.workspace)
        origins.add("@workspace")
    return subject, labels, origins, rules.eligible(subject, labels)
