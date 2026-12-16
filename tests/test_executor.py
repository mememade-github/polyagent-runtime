"""Opt in to KVM on a dedicated Linux Docker host. No fallback to host execution."""

import json
import os
from uuid import uuid4

import pytest

from polyagent_runtime.executor import DOCKER, ExecutionError, Executor, payload


@pytest.fixture(scope="module")
def executor():
    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("RUNTIME_TEST_KVM_IMAGE requires the trusted KVM launcher image ID")
    return Executor(image, int(os.environ["RUNTIME_TEST_KVM_GID"]))


@pytest.mark.parametrize(
    "name", ["../escape", "a/../../escape", ".git/config", "/etc/file", "a//b", "a\n"]
)
def test_job_rejects_paths_before_launch(name):
    with pytest.raises(ExecutionError, match="invalid_job"):
        payload({name: "data"}, ["true"])


def test_job_rejects_unpinned_images_and_large_inputs():
    with pytest.raises(ExecutionError, match="invalid_executor"):
        Executor("example:latest", 123)
    with pytest.raises(ExecutionError, match="job_too_large"):
        payload({"data": "a" * 262144}, ["cat", "data"])


def test_guest_denies_parent_data_and_network(executor, tmp_path, monkeypatch):
    canary = uuid4().hex
    private = tmp_path / "private"
    private.write_text(canary)
    monkeypatch.setenv("RUNTIME_GATEWAY_KEY", canary)
    monkeypatch.setenv("DATABASE_URL", canary)
    script = """
import errno,json,os,platform,socket,sys
import pathlib
assert os.getuid()==10001
assert 'RUNTIME_GATEWAY_KEY' not in os.environ and 'DATABASE_URL' not in os.environ
for name in (sys.argv[1],'/run/docker.sock','/var/run/docker.sock','/dev/kvm','/job','/run/containerd/containerd.sock'):
    try: pathlib.Path(name).read_bytes()
    except FileNotFoundError: pass
    else: raise AssertionError(name)
for host in ('litellm','db'):
    try: socket.getaddrinfo(host, 5432)
    except socket.gaierror: pass
    else: raise AssertionError(host)
with socket.socket() as s:
    s.settimeout(1)
    assert s.connect_ex(('192.0.2.1', 5432)) == errno.ENETUNREACH
print(json.dumps([platform.release(),os.getuid(),socket.if_nameindex()]))
"""
    result = executor.run({"probe.py": script}, ["python", "probe.py", str(private)])
    assert result["status"] == "exited" and result["code"] == 0, result
    assert canary not in json.dumps(result)
    kernel, uid, interfaces = json.loads(result["stdout"])
    assert kernel and uid == 10001 and interfaces == [[1, "lo"]]


def test_guest_runs_a_failing_test_then_a_fix(executor):
    test = """import unittest
from arithmetic import add
class Arithmetic(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2,3),5)
"""
    files = {"test_math.py": test, "arithmetic.py": "def add(a,b): return a-b"}
    command = ["python", "-m", "unittest", "-v"]
    failed = executor.run(files, command)
    assert failed["code"] == 1 and "AssertionError: -1 != 5" in failed["stderr"]
    fixed = executor.run({**files, "arithmetic.py": "def add(a,b): return a+b"}, command)
    assert fixed["code"] == 0 and "Ran 1 test" in fixed["stderr"]
    assert fixed["input_sha256"] != failed["input_sha256"]
    assert fixed["image"] == failed["image"] == executor.image


def test_guest_is_disposable_and_streams_are_bounded(executor):
    write = executor.run({}, ["python", "-c", "open('state','w').write('data'); print('x'*9000)"])
    assert write["code"] == 0 and write["stdout_truncated"] and len(write["stdout"]) == 8192
    check = executor.run({}, ["python", "-c", "import os;assert not os.path.exists('state')"])
    assert check["code"] == 0
    missing = executor.run({}, ["not-installed"])
    assert missing["status"] == "launch_error" and missing["errno"] == 2


def test_guest_timeout(executor):
    result = executor.run({}, ["sleep", "60"])
    assert result["status"] == "timeout" and result["code"] < 0


@pytest.mark.parametrize(
    "condition", ["socket", "network", "privileged", "gpu", "tmpfs", "mount", "volumes"]
)
def test_refuse_unsafe_inspection_before_boot(executor, monkeypatch, condition):
    from polyagent_runtime import executor as backend

    command = backend._docker

    def altered(*args):
        reply = command(*args)
        if args[0] != "inspect":
            return reply
        # Substitute one unsafe field on a real, stopped trial container.
        spec = json.loads(reply)
        if condition == "socket":
            spec[0]["Mounts"].append({"Destination": "/var/run/docker.sock"})
        elif condition == "mount":
            spec[0]["HostConfig"]["Mounts"] = [{"Target": "/extra"}]
        elif condition == "volumes":
            spec[0]["HostConfig"]["VolumesFrom"] = ["another"]
        elif condition == "network":
            spec[0]["HostConfig"]["NetworkMode"] = "bridge"
        elif condition == "gpu":
            spec[0]["HostConfig"]["DeviceRequests"] = [{"Driver": "nvidia"}]
        elif condition == "tmpfs":
            spec[0]["HostConfig"]["Tmpfs"]["/extra"] = "rw"
        else:
            spec[0]["HostConfig"]["Privileged"] = True
        return json.dumps(spec)

    monkeypatch.setattr(backend, "_docker", altered)
    monkeypatch.setattr(backend, "_exchange", lambda *args: pytest.fail("unsafe guest started"))
    with pytest.raises(ExecutionError, match="unsafe_executor"):
        executor.run({}, ["true"])


def test_invalid_utf8_and_binary_streams_stay_bounded(executor):
    source = "import os;os.write(1,bytes([255])*8192);os.write(2,bytes([0])*8192)"
    result = executor.run({}, ["python", "-c", source])
    assert result["code"] == 0
    for key in ("stdout", "stderr"):
        assert 0 < len(result[key].encode()) <= 8192
        assert result[key + "_truncated"] and "\x00" not in result[key]


def test_guest_receives_exact_bytes_and_reports_a_signal(executor):
    from hashlib import sha256

    data = "Hello 안녕\r\n" * 1024
    source = "import hashlib;print(hashlib.sha256(open('d/f','rb').read()).hexdigest())"
    result = executor.run({"d/f": data}, ["python", "-c", source])
    assert result["stdout"].strip() == sha256(data.encode()).hexdigest()
    signal = executor.run(
        {}, ["python", "-c", "import os,signal;os.kill(os.getpid(),signal.SIGTERM)"]
    )
    assert signal["status"] == "signalled" and signal["code"] == -15


def test_changed_daemon_cannot_confirm_an_absent_container(monkeypatch):
    from polyagent_runtime import executor as backend

    identities = iter(["original", "replacement"])
    monkeypatch.setattr(backend, "_daemon", lambda: next(identities))
    monkeypatch.setattr(backend, "_present", lambda cid: "")
    with pytest.raises(ExecutionError, match="wrong_executor_host"):
        Executor("sha256:" + "a" * 64, 991).reclaim("c" * 64, "original")


def test_reclaim_leaves_an_unlabelled_control_untouched(executor):
    from polyagent_runtime import executor as backend

    # This test owns the stopped control. No device, command input or boot.
    cid = backend._docker("create", "--pull=never", "--network=none", "--read-only", executor.image)
    try:
        with pytest.raises(ExecutionError, match="wrong_container"):
            executor.reclaim(cid, executor.daemon_id())
        assert backend._present(cid) == cid
    finally:
        backend._docker("rm", cid)


@pytest.mark.parametrize(
    "tree,reason",
    [
        ({}, "missing_lock"),
        ({"wheels.lock": "https://example.invalid/x.whl"}, "invalid_lock"),
        ({"wheels.lock": "a" * 64 + "  ../x-1-py3-none-any.whl"}, "invalid_lock"),
        ({"wheels.lock": "a" * 64 + "  unavailable-1-py3-none-any.whl"}, "missing_wheel"),
    ],
)
def test_dependency_error_prevents_launch(executor, tree, reason):
    result = executor.run(tree, ["python-locked", "-c", "print('must not run')"])
    assert result["status"] == "dependency_error" and result["reason"] == reason
    assert "stdout" not in result and "code" not in result


def test_locked_python_and_build_refusals(executor):
    if os.getenv("RUNTIME_TEST_KVM_PACKAGING") != "1":
        pytest.skip("Requires the packaging wheel fixture")
    lock = (
        "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2"
        "  packaging-26.4-py3-none-any.whl\n"
    )
    tree = {"wheels.lock": lock}
    command = ["python-locked", "-c", "import packaging;print(packaging.__version__)"]
    assert executor.run(tree, command)["stdout"] == "26.4\n"
    result = executor.run({"wheels.lock": "0" + lock[1:]}, command)
    assert result["status"] == "dependency_error" and result["reason"] == "wheel_mismatch"
    duplicate = executor.run({"wheels.lock": lock + lock}, command)
    assert duplicate["reason"] == "invalid_lock"
    failed = executor.run(tree, ["python-build", "-c", "raise RuntimeError('build failed')"])
    assert failed["code"] == 1 and "build failed" in failed["stderr"] and "artifact" not in failed
    for script in (
        "pass",
        "open('build.out','wb').close()",
        "import os;os.symlink('wheels.lock','build.out')",
        "import os;os.mkfifo('build.out')",
        "import os;os.link('wheels.lock','build.out')",
    ):
        output = executor.run(tree, ["python-build", "-c", script])
        assert output["status"] == "artifact_error" and "artifact" not in output
    existing = executor.run({**tree, "build.out": "old"}, ["python-build", "-c", "pass"])
    assert existing["reason"] == "preexisting_output" and "code" not in existing


def test_pty_interrupt_resize_unicode_and_stop(executor):
    source = """import os,signal,time
assert not os.access('/dev/ttyS0',os.R_OK|os.W_OK)
assert os.getpgrp()==os.tcgetpgrp(0)
assert os.getuid()==10001 and os.isatty(2)
assert not os.path.exists('/run/docker.sock')
signal.signal(signal.SIGINT,lambda *args:print('interrupted'))
data='한'.encode()
os.write(1,data[:1])
time.sleep(.6)
os.write(1,data[1:])
while True: time.sleep(.1)
"""
    sent = []

    def handle(frame):
        assert "�" not in frame["stdout"]
        if "한" in frame["stdout"] and not sent:
            sent.append("interrupt")
            return {"id": 1, "action": "interrupt"}
        if "interrupted" in frame["stdout"] and sent == ["interrupt"]:
            sent.append("stop")
            return {"id": 2, "action": "stop"}

    result = executor.run(
        {"term.py": source}, ["python", "term.py"], screen=(32, 100), handle=handle
    )
    assert sent == ["interrupt", "stop"], result
    assert result["status"] == "signalled" and result["code"] == -9
    assert result["ack"] == {"id": 2, "status": "applied"}


def test_terminal_rechecks_inspection_before_writing(executor, monkeypatch):
    from polyagent_runtime import executor as module

    docker = module._docker
    seen = []

    def changed(*args):
        raw = docker(*args)
        if args[0] == "inspect":
            seen.append(args[1])
            if len(seen) > 1:
                parsed = json.loads(raw)
                parsed[0]["Mounts"] = [{"Destination": "/run/docker.sock"}]
                return json.dumps(parsed)
        return raw

    monkeypatch.setattr(module, "_docker", changed)
    with pytest.raises(ExecutionError, match="unsafe_executor"):
        executor.run(
            {},
            ["python", "-c", "input()"],
            screen=(20, 40),
            handle=lambda frame: {"id": 1, "action": "write", "text": "no\n"},
        )
    assert len(seen) == 2 and seen[0] == seen[1]
    assert not docker("ps", "-aq", "--filter", "id=" + seen[0])


def test_terminal_bounded_output_and_launch_failure(executor):
    with pytest.raises(ExecutionError, match="invalid_screen"):
        executor.run({}, ["python"], screen=(0, 40), handle=lambda f: None)
    cmd = ["python", "-c", "import os; os.write(2,b'a'*9000)"]
    launched = executor.run({}, cmd, screen=(40, 120), handle=lambda f: None)
    assert launched["code"] == 0 and launched["stdout_truncated"]
    assert launched["stdout"] == "a" * 8192
    error = executor.run({}, ["missing"], screen=(40, 120), handle=lambda f: None)
    assert error["status"] == "launch_error" and error["errno"] == 2


def test_terminal_private_paths_and_descendant_listener(executor, tmp_path):
    import subprocess

    secret = tmp_path / "outside"
    canary = uuid4().hex
    secret.write_text(canary)
    code = """import os,socket,subprocess,sys,time
from pathlib import Path
link=Path('link')
link.symlink_to(sys.argv[1])
for name in (sys.argv[1],link):
    try: print(Path(name).read_bytes())
    except FileNotFoundError: continue
    raise AssertionError('private path visible')
child=subprocess.Popen(['python','-c', '''
import socket,time
sock=socket.socket()
sock.bind(("", 28080))
sock.listen(1)
print("listening",flush=True)
time.sleep(150)
''','old-pty-child'],start_new_session=True)
print('descendant',child.pid)
time.sleep(150)
"""
    containers = []

    def stop(frame):
        if "listening" in frame["stdout"]:
            return {"id": 1, "action": "stop"}

    result = executor.run(
        {"term.py": code},
        ["python", "term.py", str(secret)],
        screen=(24, 80),
        handle=stop,
        before_start=lambda cid, daemon: containers.append(cid),
    )
    assert result["status"] == "signalled" and result["ack"]["status"] == "applied", result
    assert "descendant" in result["stdout"] and canary not in json.dumps(result)
    assert len(containers) == 1
    assert not subprocess.check_output(
        [*DOCKER, "ps", "-aq", "--no-trunc", "--filter", "id=" + containers[0]]
    )
    # The new VM must have neither the old command line nor its listener.
    probe = """import socket
from pathlib import Path
assert not any(b'old-pty-child' in f.read_bytes() for f in Path('/proc').glob('[0-9]*/cmdline'))
with socket.socket() as s: s.bind(('',28080))
"""
    assert executor.run({"probe.py": probe}, ["python", "probe.py"])["code"] == 0


def test_loopback_previews_recheck_foreground_listener_and_limit_each_read(executor):
    # A child provides an unrelated service. The original PID later reuses
    # its own port. Neither listener can take over an existing grant.
    server = r"""import os, socket, time
def listen(port):
    s=socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('127.0.0.1',port))
    s.listen()
    return s
if not os.fork():
    child=listen(8021)
    print("child",flush=True)
    sock,_=child.accept()
    print("unexpected child",flush=True)
    time.sleep(60)
    os._exit(1)
s=listen(8020)
print("started",flush=True)
for n in range(9):
    with s.accept()[0] as client:
        raw=b''
        while not raw.endswith(b'\r\n\r\n'):
            chunk=client.recv(1024)
            assert chunk
            raw+=chunk
        assert raw==b'GET / HTTP/1.0\r\nHost: 127.0.0.1:8020\r\nConnection: close\r\n\r\n'
        body=('page '+str(n)+' 한').encode()
        if n == 2: body=b'x'*2049
        if n == 3:
            client.sendall(b'HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:8021/\r\n\r\n')
            continue
        if n == 4:
            client.sendall(b'HTTP/1.1 200 OK\r\nUpgrade: websocket\r\n')
        if n == 5:
            for _ in range(30):
                try: client.sendall(b'x')
                except OSError: break
                time.sleep(.1)
            continue
        header=b'HTTP/1.0 200 OK\r\nContent-Type: text/html; charset=UTF-8\r\nSet-Cookie: a=b\r\n'
        if n != 4: client.sendall(header)
        else: client.sendall(header.split(b'\r\n',1)[1])
        client.sendall(b'Content-Length: %d\r\n\r\n'%len(body)+body)
    if n==7:
        input()
        s.close()
        s=listen(8020)
        print('replaced',flush=True)
time.sleep(90)
"""
    controls = iter(
        [
            ("probe", 0, 8021),
            ("probe", 1, 8022),
            ("probe", 2, 8020),
            ("preview", 2, 8020),
            ("preview", 2, 8021),
            ("probe", 5, 8020),
            ("probe", 6, 8020),
            ("probe", 7, 8020),
            ("probe", 8, 8020),
            ("probe", 9, 8020),
            ("preview", 9, 8020),
            ("write", 0, 0),
            ("preview", 9, 8020),
            ("probe", 13, 8020),
            ("stop", 0, 0),
        ]
    )
    replies = {}
    counter = 0

    def handle(frame):
        nonlocal counter
        assert "unexpected child" not in frame["stdout"]
        if "started" not in frame["stdout"] or "child" not in frame["stdout"]:
            return
        if page := frame.get("preview"):
            assert frame["ack"] is None
            replies[page["id"]] = page
        if counter == 12 and "replaced" not in frame["stdout"]:
            return
        action, grant, port = next(controls)
        item = {"action": action, "id": counter}
        counter += 1
        if action == "write":
            return {**item, "text": "\n"}
        if action == "stop":
            return item
        return {**item, "port": port, "grant": grant}

    result = executor.run(
        {"web.py": server}, ["python", "-u", "web.py"], screen=(24, 80), handle=handle
    )
    assert result["status"] == "signalled" and "replaced" in result["stdout"], result
    assert "preview" not in result and "page" not in str(result)
    assert replies[3] == {"id": 3, "status": "ok", "text": "page 1 한"}
    assert replies[10]["text"] == "page 7 한"
    assert {i for i, r in replies.items() if r["status"] == "ready"} == {2, 9, 13}
    assert {i for i, r in replies.items() if r["status"] == "unavailable"} == {
        0,
        1,
        4,
        5,
        6,
        7,
        8,
        12,
    }


def test_browser_requires_an_extension_without_exposing_it_to_commands():
    image = os.getenv("RUNTIME_TEST_BROWSER_IMAGE")
    if not image:
        pytest.skip("Requires the optional browser KVM image")
    gid = int(os.environ["RUNTIME_TEST_KVM_GID"])
    files = {"index.html": "<h1>Cart</h1>"}
    args = {
        "files": list(files),
        "tabs": list(files),
        "tab": 0,
        "visit": "",
        "back": False,
        "frame": "",
    }
    plain = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if plain and plain != image:
        with pytest.raises(ExecutionError, match="unsafe_executor"):
            Executor(plain, gid).run(files, None, browser=args)
    extended = Executor(image, gid)
    result = extended.run({}, ["python", "-c", "import os;print(os.path.exists('/browser'))"])
    assert result["code"] == 0 and result["stdout"] == "False\n"
    files["index.html"] = '<iframe src="p.html"></iframe><iframe src="p.html"></iframe>'
    files["p.html"] = "<p>Ambiguous</p>"
    rejected = extended.run(files, None, browser={**args, "files": list(files), "frame": "p.html"})
    assert rejected["status"] == "browser_error" and "observation" not in rejected


def test_guest_export_selection_and_size(executor):
    if os.getenv("RUNTIME_TEST_KVM_PACKAGING") != "1":
        pytest.skip("Requires the packaging wheel fixture")
    from polyagent_runtime.artifacts import MAX_BYTES, extract

    tree = {
        "wheels.lock": (
            "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2"
            "  packaging-26.4-py3-none-any.whl\n"
        )
    }
    for script in (
        "import os;os.symlink('wheels.lock','r.txt')",
        "import os;os.mkfifo('r.txt')",
        "import os;os.link('wheels.lock','r.txt')",
        "open('r.txt','wb').truncate(49153)",
    ):
        result = executor.run(tree, ["python-export", "r.txt", "-c", script])
        assert result["status"] == "artifact_error" and "artifact" not in result
    script = "open('r.txt','wb').write(b'a'*49152)"
    maximum = executor.run(tree, ["python-export", "r.txt", "-c", script])
    assert extract("r.txt", maximum) == b"a" * MAX_BYTES
    existing = executor.run({**tree, "r.txt": "old"}, ["python-export", "r.txt", "-c", script])
    assert existing["reason"] == "preexisting_output" and "code" not in existing


def test_resource_reading_requires_a_closed_set_of_counts():
    from polyagent_runtime.executor import _resources

    sample = dict.fromkeys(("child_cpu_us", "child_max_rss_kib", "staged_bytes", "boot_ns"), 1000)
    sample.update(memory_peak_bytes=None, read_bytes=None, written_bytes=None)
    assert _resources(sample) == sample
    for wrong in (
        {"staged_bytes": -1},
        {"read_bytes": 3},
        {"boot_ns": None},
        {"child_cpu_us": True},
        {"child_max_rss_kib": 2**63},
        {"memory_peak_bytes": "raw"},
        {"extra": 1},
    ):
        with pytest.raises(ExecutionError, match="invalid_receipt"):
            _resources({**sample, **wrong})
