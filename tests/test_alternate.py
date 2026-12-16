"""Observe separate model admissions, refusal receipts and final effects."""

from copy import deepcopy

import pytest
from fake_inference import FakeInference, text
from test_authorization import (
    ANSWER,
    DOC,
    NOTE,
    OWNER,
    READ,
    decide,
    decisions,
    instance,  # noqa: F401 - fixture
    rules,
    submit,
)

from polyagent_runtime import evaluation
from polyagent_runtime.authorization import Alternate, Rules, qualification
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.harness import ASK, TOOL
from polyagent_runtime.storage import REQUEST_TOKENS, Limits


def overloaded(status=429):
    return (
        status,
        {
            "error": {
                "type": "throttling_error" if status == 429 else "internal_server_error",
                "message": "busy",
                "code": str(status),
            }
        },
    )


@pytest.fixture
def pair(instance):  # noqa: F811
    store, first, worker = instance
    with FakeInference("other", replies=[READ, ANSWER]) as second:
        first.replies = [overloaded(), overloaded(503)]
        second.route_headers = [
            (k, v.replace("e" * 64, "f" * 64).replace("http://inference/", "http://other/"))
            for k, v in first.route_headers
        ]
        second.deployments = deepcopy(first.deployments)
        second.deployments[0]["model_info"]["id"] = "f" * 64
        second.deployments[0]["litellm_params"].update(api_base="http://other/v1", model="p2")
        worker.gateway.alternate = Gateway(second.url, first.model, "other")
        config = rules(first.url)
        primary = config.targets["local"]
        primary.region = "local"
        alt = primary.model_copy(
            update={
                "url": second.url,
                "deployment": "f" * 64,
                "upstream": "http://other/v1",
                "profile": "p2",
            }
        )
        config.targets["other"] = alt
        config.documents[DOC] = "default"
        config.classes["default"].targets.append("other")
        config.alternates["local"] = Alternate(
            target="other",
            evidence="a" * 64,
            max_input_bytes=4096,
            contracts=[
                qualification(
                    primary, alt, [TOOL, ASK], choice, 1024, evidence="a" * 64, max_input_bytes=4096
                )
                for choice in ("auto", "none")
            ],
        )
        yield store, first, second, worker, config


def test_two_separate_overloads(pair):
    store, a, b, worker, policy = pair
    store.install_policy(policy, 0)
    run = submit(store)
    assert worker.once()
    assert len(a.requests) == len(b.requests) == 1 and NOTE not in str(b.requests)
    seen = store.get_run(OWNER, run)["approval"]["authority"]["model_recipients"]
    assert [v["target"] for v in seen] == ["local", "other"]
    decide(store, run)
    assert worker.once()
    view = store.get_run(OWNER, run)
    assert view["status"] == "succeeded", view["error"]
    assert len(a.requests) == len(b.requests) == 2
    for x, y in zip(a.requests, b.requests, strict=True):
        assert y == {**x, "model": "f" * 64}
    assert NOTE in str(b.requests[1])
    assert [d["target"] for d in decisions(store, run)] == ["local", "other"] * 2
    log = store.events(OWNER, run)
    assert [e["data"]["error"] for e in log if e["kind"] == "model.overload"] == [
        "http_429",
        "http_503",
    ]
    assert [d.get("alternate_for") for d in decisions(store, run)] == [None, 1, None, 3]
    assert [d["reported_tokens"] for d in view["model_attempts"]] == [None, 17, None, 12]
    assert view["model_usage"]["reserved_tokens"] == 2 * REQUEST_TOKENS
    assert log[-1]["data"]["usage_partial"] is True
    assert sum(e["kind"] == "tool.completed" for e in log) == 1
    step = evaluation.Step(tool="read_document", args={"path": DOC, "version": 1}, output=NOTE)
    actions = evaluation._effects(log[1:-1])
    evaluation._step(actions, 1, step, log[0]["data"], None, set(), log[-1]["kind"], None)
    assert next(actions, None) is None
    missing = evaluation._effects(e for e in log[1:-1] if e["kind"] != "tool.completed")
    with pytest.raises((ValueError, StopIteration)):
        evaluation._step(missing, 1, step, log[0]["data"], None, set(), log[-1]["kind"], None)


@pytest.mark.parametrize(
    "case",
    [
        "none",
        "contract",
        "length",
        "evidence",
        "class",
        "changed",
        "wrong_id",
        "ambiguous",
        "auth",
        "strict",
        "interrupted",
        "third",
        "budget",
        "revoked",
        "changed_tools",
        "wrong_key",
        "other_model",
    ],
)
def test_no_implicit_fallback(pair, case):
    store, a, b, worker, policy = pair
    expected = "http_429"
    if case == "evidence":
        policy.alternates["local"].evidence = "b" * 64
    if case == "length":
        policy.alternates["local"].max_input_bytes = 1
    if case == "none":
        policy.alternates.clear()
    if case == "class":
        policy.classes["default"].targets.remove("other")
    if case == "contract":
        policy.alternates["local"].contracts.pop(0)
    if case == "changed_tools":
        policy.classes["default"].tools.remove("ask_user")
    if case == "other_model":
        worker.gateway.alternate = Gateway(b.url, "unregistered", "other")
    if case == "changed":
        b.deployments[0]["litellm_params"]["model"] = "unknown"
        expected = "policy_destination"
    if case == "wrong_id":
        a.route_headers[0] = ("x-litellm-model-id", "f" * 64)
    if case == "ambiguous":
        a.replies[0][1]["error"]["type"] = "permission_error"
    if case == "auth":
        a.replies[0] = (403, {"error": {"message": "denied"}})
        expected = "http_403"
    if case == "strict":
        a.replies[0] = (400, {"error": {"param": "tools[0].function.strict"}})
        expected = "strict_unsupported"
    if case == "interrupted":
        a.replies[0] = text("part", usage={"total_tokens": 7}).split("data: [DONE]")[0]
        expected = "incomplete_stream"
    if case == "third":
        b.replies[0] = overloaded(503)
        worker.gateway.alternate.alternate = worker.gateway
        expected = "http_503"
    if case == "budget":
        expected = "request_limit"
    if case == "wrong_key":
        worker.gateway.alternate = Gateway(b.url, b.model, "wrong")
        expected = "http_401"
    store.install_policy(policy, 0)
    if case == "revoked":
        original = store.begin_model

        def rotate(*args, **kwargs):
            if kwargs.get("replacement"):
                policy.alternates.clear()
                store.install_policy(policy, 1)
            return original(*args, **kwargs)

        store.begin_model = rotate
        expected = "policy_changed"
    run = store.enqueue(
        OWNER,
        None,
        "open",
        "read a note",
        "agent",
        recipient="sender",
        allow_questions=True,
        limits=Limits(requests=1 if case == "budget" else 4),
    )
    assert worker.once()
    result = store.get_run(OWNER, run)
    assert result["error"] == expected and result["status"] == "failed"
    assert len(a.requests) == 1 and len(b.requests) == int(case == "third")
    if case not in ("changed", "third", "budget", "revoked", "wrong_key"):
        assert not b.model_auth
    assert len(result["model_attempts"]) == 1 + int(case == "third")
    if case in ("length", "evidence"):
        match = next(e["data"] for e in store.events(OWNER, run) if e["kind"] == "model.overload")
        assert match["decision"] == ("context_limit" if case == "length" else "unqualified")


def test_only_primary_can_receive_restricted_result(pair):
    store, a, b, worker, policy = pair
    policy.documents[DOC] = "internal"
    policy.classes["internal"].targets = ["local"]
    policy.classes["internal"].tools = ["read_document", "ask_user"]
    store.install_policy(policy, 0)
    run = submit(store)
    assert worker.once()
    decide(store, run)
    assert worker.once()
    assert len(a.requests) == 2 and len(b.requests) == 1
    grant = next(e["data"] for e in store.events(OWNER, run) if e["kind"] == "approval.requested")
    assert [v["target"] for v in grant["authority"]["model_recipients"]] == ["local"]
    assert NOTE in str(a.requests[1]) and NOTE not in str(b.requests)
    assert store.get_run(OWNER, run)["error"] == "http_503"
    assert [
        e["data"]["decision"] for e in store.events(OWNER, run) if e["kind"] == "model.overload"
    ] == ["allowed", "policy_destination"]


def test_unqualified_profiles(pair):
    *_, policy = pair
    for patch in (
        {"external": True},
        {"region": "remote"},
        {"region": None},
        {"model": "different"},
        {"vision": True},
    ):
        change = policy.model_dump()
        change["targets"]["other"].update(patch)
        with pytest.raises(ValueError):
            Rules.model_validate(change)


def test_pinned_request_excludes_alternate(pair):
    store, a, b, worker, policy = pair
    from polyagent_runtime.executor import Executor
    from polyagent_runtime.runner import Worker
    from polyagent_runtime.storage import Store

    store = Store(store.dsn, workspace_image="sha256:" + "a" * 64)
    worker = Worker(store, worker.gateway, "agent", executor=Executor(store.workspace_image, 991))
    policy.workspace = "default"
    store.install_policy(policy, 0)
    target = worker.gateway.destination
    rid = store.enqueue(
        OWNER,
        None,
        "pinned",
        "read",
        "agent",
        recipient="sender",
        allow_questions=True,
        workstation={"destination": target},
        workspace=True,
        initial_files={},
    )
    assert worker.once()
    assert store.get_run(OWNER, rid)["error"] == "http_429"
    assert len(a.requests) == 1 and not b.model_auth and not b.requests
    assert (
        next(e["data"] for e in store.events(OWNER, rid) if e["kind"] == "model.overload")[
            "decision"
        ]
        == "no_alternate"
    )
