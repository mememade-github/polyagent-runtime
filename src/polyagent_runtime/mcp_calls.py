"""Bounded text and structured data for an approved MCP operation."""

import json
import re
from typing import Literal

from jsonschema import Draft202012Validator, SchemaError
from pydantic import Field

from . import mcp_client as mcp
from . import mcp_tasks
from .workspace import SECRET

NAME = "mcp_request"
POLICY = "mcp-v1"
METHODS = {"tools": "tools/call", "prompts": "prompts/get", "resources": "resources/read"}


class Request(mcp.Record):
    """Request one listed MCP entry. Encode its arguments as a JSON object string. Use {} for a resource."""

    kind: Literal["tools", "resources", "prompts"]
    name: str = Field(min_length=1, max_length=256)
    arguments_json: str = Field(min_length=2, max_length=2048)

    def arguments(self):
        try:
            obj = mcp._parse(self.arguments_json)
            value = json.dumps(obj, ensure_ascii=False, allow_nan=False)
            value.encode()
            require(not SECRET.search(value) and "\\u0000" not in value)
            if self.kind == "resources":
                require(not obj)
            return obj
        except (ValueError, RecursionError):
            raise mcp.Unavailable("invalid_arguments") from None


def require(condition):
    if not condition:
        raise mcp.Unavailable("mcp_incompatible")


def _properties(schema):
    # A deliberately small, local schema vocabulary. Never resolve remote references.
    require(isinstance(schema, dict) and schema.get("type") == "object")
    if "$schema" in schema:
        require(schema["$schema"] == "https://json-schema.org/draft/2020-12/schema")
    require(
        set(schema)
        <= {
            "$schema",
            "title",
            "type",
            "properties",
            "required",
            "additionalProperties",
            "description",
        }
    )
    props = schema.get("properties", {})
    require(
        isinstance(props, dict)
        and len(props) <= 32
        and type(schema.get("additionalProperties", True)) is bool
    )
    for key, item in props.items():
        require(re.fullmatch(r"[a-zA-Z_][\w-]{0,63}", key, re.ASCII) and isinstance(item, dict))
        require(
            set(item)
            <= {
                "title",
                "type",
                "description",
                "minLength",
                "maxLength",
                "minimum",
                "maximum",
                "enum",
                "default",
            }
        )
        require(item.get("type") in ("string", "number", "integer", "boolean"))
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError, RecursionError):
        raise mcp.Unavailable("mcp_incompatible") from None
    require(set(schema.get("required", [])) <= props.keys())
    return props


def _inputs(entry):
    kind, obj = entry["kind"], entry["definition"]
    if kind == "tools":
        if "outputSchema" in obj:
            _properties(obj["outputSchema"])
        schema = obj.get("inputSchema")
        _properties(schema)
        return schema
    props = {}
    required = []
    if kind == "prompts":
        args = obj.get("arguments", [])
        require(isinstance(args, list))
        for param in args:
            require(isinstance(param, dict) and isinstance(param.get("name"), str))
            key = param["name"]
            require(key not in props and type(param.get("required", False)) is bool)
            props[key] = {"type": "string"}
            if param.get("required"):
                required.append(key)
    schema = {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }
    _properties(schema)
    return schema


def menu(entries):
    # Publish only identifiers and the argument shape, never server prose.
    options = []
    for entry in entries:
        require(re.fullmatch(r"[a-zA-Z0-9._:/-]{1,256}", entry["name"]))
        schema = _inputs(entry)
        options.append(
            {
                "kind": entry["kind"],
                "name": entry["name"],
                "arguments": {k: v["type"] for k, v in schema.get("properties", {}).items()},
                "required": schema.get("required", []),
            }
        )
    text = json.dumps(options, separators=(",", ":"))
    require(options and len(text) <= 4096)
    return text


def select(entries, request):
    for entry in entries:
        if (entry["kind"], entry["name"]) == (request.kind, request.name):
            args = request.arguments()
            schema = _inputs(entry)
            require(
                args.keys() <= schema.get("properties", {}).keys()
                and Draft202012Validator(schema).is_valid(args)
            )
            return entry
    raise mcp.Unavailable("mcp_not_registered")


def check_field(entry, field):
    """Reject a selector the pinned output definition cannot supply before dispatch."""
    schema = entry["definition"].get("outputSchema")
    if schema:
        require(
            isinstance(field, str) and _properties(schema).get(field, {}).get("type") == "string"
        )
        return
    require(type(field) is int)


def selected_text(data, field):
    if isinstance(field, str) and isinstance(data, dict):
        return data.get(field)
    if type(field) is int and isinstance(data, list) and 0 <= field < len(data):
        return data[field]
    return None


def _text(item):
    require(
        isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    )
    return item["text"]


def decode(request, entry, result):
    require(result.get("resultType", "complete") == "complete" and "error" not in result)
    if request.kind == "tools":
        require(result.get("isError", False) is False)
        parts = result.get("content")
        require(isinstance(parts, list))
        texts = [_text(p) for p in parts]
        schema = entry["definition"].get("outputSchema")
        if schema:
            data = result.get("structuredContent")
            require(
                isinstance(data, dict)
                and data.keys() <= schema.get("properties", {}).keys()
                and Draft202012Validator(schema).is_valid(data)
            )
        else:
            require("structuredContent" not in result and texts)
            data = texts
    elif request.kind == "resources":
        items = result.get("contents")
        require(isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict))
        resource = items[0]
        require(resource.get("uri") == request.name and "blob" not in resource)
        data = resource.get("text")
        require(isinstance(data, str))
    else:
        messages = result.get("messages")
        require(isinstance(messages, list) and messages)
        data = []
        for msg in messages:
            require(isinstance(msg, dict) and msg.get("role") in ("user", "assistant"))
            data.append(_text(msg.get("content")))
    content = json.dumps(
        {"untrusted": True, "kind": request.kind, "name": request.name, "data": data},
        ensure_ascii=False,
        allow_nan=False,
    )
    require(len(content) <= 4096 and "\\u0000" not in content and not SECRET.search(content))
    content.encode()
    return {"content": content, "data": data}


def dispatch(client, request, entry, admit):
    params = {mcp.KINDS[request.kind]: request.name}
    if request.kind != "resources":
        params["arguments"] = request.arguments()
    # Commit the dispatch identity after discovery, before the only effectful send.
    admit()
    try:
        result = client.call(METHODS[request.kind], params, request.name)
        if result["resultType"] == "task":
            return {"task": mcp_tasks.progress(result)}
        return decode(request, entry, result)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise mcp.Unavailable("mcp_unresolved") from None
