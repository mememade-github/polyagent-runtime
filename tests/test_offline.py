"""Check disconnected startup against PostgreSQL and a keyed HTTP peer."""

import hashlib
import io
import json
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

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


def test_cold_launcher_checks_the_client_inventory_and_each_guest(monkeypatch):
    script = Path(__file__).parents[1] / "deploy" / "guard.py"
    probe = runpy.run_path(str(script))["check_launcher"]
    scope = probe.__globals__
    image = "sha256:" + "1" * 64
    row = "approved:offline " + image
    listings = []
    binary = b"reviewed cli"
    monkeypatch.setitem(scope, "open", lambda *args: io.BytesIO(binary))
    monkeypatch.setenv("RUNTIME_KVM_IMAGE", image)
    monkeypatch.setenv("RUNTIME_KVM_GID", "991")
    monkeypatch.setenv("RUNTIME_COLD_CLI", "invalid")
    monkeypatch.setenv("RUNTIME_COLD_IMAGES", row)
    monkeypatch.setitem(scope, "_docker", lambda *args: listings.pop(0))

    class Launcher:
        def __init__(self, selected, group):
            assert (selected, group) == (image, 991)

        def run(self, files, argv, *, browser=None):
            if browser is None:
                calls.append("command")
                assert files == {"probe.py": scope["PROBE"]}
                assert argv[:2] == ["python", "probe.py"]
                return {"status": "exited", "stdout": argv[-1] + "\n", "code": exit_code}
            calls.append("browser")
            assert browser["files"] == browser["tabs"] == ["index.html"]
            return {
                "status": "observed",
                "observation": {"aria": files["index.html"] if matching else "stale"},
            }

    monkeypatch.setitem(scope, "Executor", Launcher)
    calls = []
    with pytest.raises(SystemExit, match="Docker CLI"):
        probe()
    monkeypatch.setenv("RUNTIME_COLD_CLI", hashlib.sha256(binary).hexdigest())
    for observed in ("", row + "\nother:tag " + image, row.replace("approved", "changed")):
        listings.append(observed)
        with pytest.raises(SystemExit, match="offline images"):
            probe()
    assert not calls
    listings.extend([row] * 4)
    monkeypatch.setenv("RUNTIME_KVM_BROWSER", "0")
    exit_code = 1
    with pytest.raises(SystemExit, match="command probe"):
        probe()
    exit_code = 0
    probe()
    assert calls == ["command"] * 2
    monkeypatch.setenv("RUNTIME_KVM_BROWSER", "1")
    matching = False
    with pytest.raises(SystemExit, match="browser probe"):
        probe()
    matching = True
    probe()
    assert calls[2:] == ["command", "browser"] * 2


def test_cold_optional_launcher_only_grants_the_worker_daemon_access():
    script = Path(__file__).parents[1] / "deploy" / "offline.py"
    configure = runpy.run_path(str(script))["configure_launcher"]
    services = {name: {"environment": {}} for name in ("api", "worker", "migrate", "litellm")}
    images = {
        role: {"id": "sha256:" + str(index) * 64, "tag": role + ":offline"}
        for index, role in enumerate(("runtime", "launcher"))
    }
    services["api"]["depends_on"] = {"db": {"condition": "service_healthy"}}
    key = {"target": "/run/runtime-key", "type": "volume", "read_only": True}
    services["worker"]["volumes"] = [key]
    configure(services, images, "c" * 64, False)
    for name in ("migrate", "litellm"):
        assert services[name] == {"environment": {}}
    visible = {"RUNTIME_KVM_IMAGE": images["launcher"]["id"], "RUNTIME_KVM_BROWSER": "0"}
    assert services["api"] == {
        "environment": visible,
        "depends_on": {name: {"condition": "service_healthy"} for name in ("worker", "db")},
    }
    worker = services["worker"]
    assert visible.items() <= worker["environment"].items()
    assert worker["environment"]["RUNTIME_COLD_IMAGES"].splitlines() == sorted(
        item["tag"] + " " + item["id"] for item in images.values()
    )
    mounted, *binds = worker["volumes"]
    assert mounted == key
    assert [v["target"] for v in binds] == ["/usr/bin/docker", "/var/run/docker.sock"]
    assert all(v["read_only"] and not v["bind"]["create_host_path"] for v in binds)


@pytest.mark.parametrize("mode", [0o755, 0o4555, 0o2555])
def test_reject_changed_client_permissions_before_contacting_daemon(tmp_path, monkeypatch, mode):
    script = Path(__file__).parents[1] / "deploy" / "offline.py"
    unpack = runpy.run_path(str(script))

    def stage(name):
        path = tmp_path / name
        path.write_text("inert fixture")
        return unpack["digest"](path)

    files = {
        name: stage(name) for name in ("stack.json", "uv.lock", "LICENSE", "litellm.yaml", "docker")
    }
    images = {role: {"sha256": stage(role + ".tar")} for role in (*unpack["ROLES"], "launcher")}
    client = tmp_path / "docker"
    client.chmod(mode)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"files": files, "images": images}))
    install = unpack["install"]
    monkeypatch.setitem(
        install.__globals__, "docker", lambda *args: pytest.fail("contacted daemon")
    )
    with pytest.raises(ValueError, match="mode 0555"):
        install(
            SimpleNamespace(directory=tmp_path, sha256=unpack["digest"](manifest), verify=False)
        )
