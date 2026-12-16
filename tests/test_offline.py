"""Check disconnected startup against PostgreSQL and a keyed HTTP peer."""

import os
import runpy
import sys
from pathlib import Path

import pytest
from test_authorization import instance, rules  # noqa: F401

from polyagent_runtime.gateway import GatewayError


@pytest.mark.parametrize("action", ["work", "serve"])
def test_disconnected_entrypoint(instance, monkeypatch, action):  # noqa: F811
    store, peer, _ = instance
    script = Path(__file__).parents[1] / "deploy" / "guard.py"
    command = [action] if action == "work" else ["serve", "--external-worker"]
    for name in list(os.environ):
        if name.startswith("RUNTIME_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("DATABASE_URL", store.dsn)
    monkeypatch.setenv("RUNTIME_BASE_URL", peer.url)
    monkeypatch.setenv("RUNTIME_MODEL", peer.model)
    monkeypatch.setenv("RUNTIME_GATEWAY_KEY", peer.key)
    monkeypatch.setenv("RUNTIME_MODE", "agent")
    monkeypatch.setenv("RUNTIME_OTLP_ENDPOINT", "http://jaeger:4318/v1/traces")
    monkeypatch.setattr(sys, "argv", [str(script), *command])
    launches = []
    monkeypatch.setattr(os, "execvp", lambda file, argv: launches.append((file, argv)))
    gate = runpy.run_path(str(script))["main"]

    with pytest.raises(SystemExit, match="enrolled offline"):
        gate()
    policy = rules(peer.url)
    policy.network = "hybrid"
    store.install_policy(policy, 0)
    with pytest.raises(SystemExit, match="enrolled offline"):
        gate()
    policy.network = "offline"
    policy.collector = "http://other:4318/v1/traces"
    store.install_policy(policy, 1)
    with pytest.raises(SystemExit, match="enrolled offline"):
        gate()
    assert not peer.model_auth and not peer.discovery and not launches

    policy.collector = os.environ["RUNTIME_OTLP_ENDPOINT"]
    store.install_policy(policy, 2)
    key = peer.key
    peer.key = None
    with pytest.raises(GatewayError, match="gateway_unauthenticated"):
        gate()
    assert peer.model_auth == [False] and not peer.discovery
    peer.key = key
    route = peer.deployments[0]["litellm_params"]
    route["model"] = "unexpected"
    with pytest.raises(SystemExit, match="Unexpected offline deployment"):
        gate()
    assert not launches and peer.discovery == [True]
    route["model"] = "p1"
    gate()
    assert launches == [("polyagent-runtime", ["polyagent-runtime", *command])]
    assert peer.model_auth == [False, False, True, False, True]
    assert peer.discovery == [True, True] and not peer.requests
