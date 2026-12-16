"""Export the Linux amd64 control plane and commission an empty Docker Engine."""

import argparse
import hashlib
import json
import re
import secrets
import subprocess
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROLES = ("db", "jaeger", "runtime", "litellm")
PRICES = """import hashlib, importlib.util, pathlib
base = pathlib.Path(importlib.util.find_spec('litellm').origin).parent
for p in [base/'model_prices_and_context_window_backup.json',pathlib.Path('/etc/litellm/config.yaml')]:
    print(hashlib.sha256(p.read_bytes()).hexdigest())
"""


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def snapshot(out, role, ref):
    path = out / f"{role}.tar"
    print("Staging", role, ref, flush=True)
    # The export tag is unique to this bundle. It will never be used for dispatch.
    tag = "polyagent-" + out.name + "-" + role + ":offline"
    if docker("image", "ls", "--quiet", tag):
        raise ValueError("export tag in use")
    docker("image", "tag", ref, tag)
    try:
        docker("image", "save", "--platform=linux/amd64", "--output", str(path), tag)
    finally:
        docker("image", "rm", tag)
    with tarfile.open(path, "r:") as archive:
        [entry] = json.load(archive.extractfile("manifest.json"))
        if entry["RepoTags"] != [tag]:
            raise ValueError("unexpected exported tags")
        config = archive.extractfile(entry["Config"]).read()
        spec = json.loads(config)
        if (spec["os"], spec["architecture"]) != ("linux", "amd64"):
            raise ValueError("unexpected platform")
        return {
            "id": "sha256:" + hashlib.sha256(config).hexdigest(),
            "tag": tag,
            "sha256": digest(path),
        }


def material(image):
    return docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--pull",
        "never",
        "--entrypoint",
        "python",
        image,
        "-c",
        PRICES,
    ).splitlines()


def pack(args):
    # No resolved service environment or connection credentials in the transfer.
    inventory = json.loads(args.inventory.read_text())
    if (
        set(inventory) != {"upstream", "profile", "model_sha256", "template_sha256", "terms_sha256"}
        or not re.fullmatch(r"http://[a-z][a-z0-9-]*:[1-9][0-9]{0,4}/v1", inventory["upstream"])
        or int(inventory["upstream"].split(":")[-1].split("/")[0]) > 65535
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,255}", inventory["profile"])
        or not all(
            re.fullmatch("[0-9a-f]{64}", v) for k, v in inventory.items() if k.endswith("_sha256")
        )
    ):
        raise ValueError("invalid deployment inventory")
    for source in (args.runtime, args.proxy):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", source):
            raise ValueError("use the reviewed full local image ID")
    spec = json.loads(
        docker(
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            "cold",
            "--profile",
            "traces",
            "-f",
            str(HERE / "compose.yaml"),
            "config",
            "--format",
            "json",
            "--no-interpolate",
        )
    )
    services = spec["services"]
    refs = {
        "db": services["db"]["image"],
        "jaeger": services["jaeger"]["image"],
        "runtime": args.runtime,
        "litellm": args.proxy,
    }
    out = args.directory / ("pr-off-" + secrets.token_hex(6))
    out.mkdir(mode=0o700)
    prices, config = material(args.proxy)
    if config != digest(HERE / "litellm.yaml"):
        raise ValueError("proxy configuration mismatch")
    images = {role: snapshot(out, role, ref) for role, ref in refs.items()}
    for k in list(spec):
        if k.startswith("x-"):
            del spec[k]
    spec["networks"].pop("edge")
    spec["networks"]["model"] = {"internal": True, "name": "cold_model"}
    spec["configs"]["guard"] = {"content": (HERE / "guard.py").read_text()}
    services["api"].pop("ports")
    services["api"]["networks"].pop("edge")
    services["jaeger"].pop("profiles")
    services["litellm"]["environment"].update(
        INFERENCE_MODEL=inventory["profile"], INFERENCE_BASE_URL=inventory["upstream"]
    )
    for role, service in services.items():
        service.pop("build", None)
        service["image"] = images[role if role in images else "runtime"]["id"]
        service["pull_policy"] = "never"
        if role in ("api", "worker"):
            service["environment"].update(RUNTIME_MODE="agent", RUNTIME_TRACE="otlp")
            service["configs"] = [{"source": "guard", "target": "/offline_guard.py"}]
            service["entrypoint"] = ["python", "-I", "/offline_guard.py"]
    (out / "stack.json").write_text(json.dumps(spec, indent=2) + "\n")
    for source in (HERE.parent / "uv.lock", HERE.parent / "LICENSE", HERE / "litellm.yaml"):
        (out / source.name).write_bytes(source.read_bytes())
    record = {
        "inventory": inventory,
        "images": images,
        "prices": prices,
        "files": {n: digest(out / n) for n in ("stack.json", "uv.lock", "LICENSE", "litellm.yaml")},
    }
    manifest = out / "manifest.json"
    manifest.write_text(json.dumps(record, indent=2) + "\n")
    print(out, digest(manifest))


def install(args):
    root = args.directory
    manifest = root / "manifest.json"
    if digest(manifest) != args.sha256:
        raise ValueError("untrusted manifest")
    data = json.loads(manifest.read_text())
    files = data["files"]
    images = data["images"]
    if set(images) != set(ROLES) or set(files) != {
        "stack.json",
        "uv.lock",
        "LICENSE",
        "litellm.yaml",
    }:
        raise ValueError("incomplete manifest")
    expected = {**files, **{name + ".tar": item["sha256"] for name, item in images.items()}}
    if {p.name for p in root.iterdir()} != {*expected, "manifest.json"}:
        raise ValueError("unexpected bundle contents")
    for name, h in expected.items():
        path = root / name
        if path.is_symlink() or not path.is_file() or digest(path) != h:
            raise ValueError(f"invalid file {name}")
    # Exclusive access to a disposable daemon and read-only intake media.
    if docker("image", "ls", "-aq") or docker("ps", "-aq") or docker("volume", "ls", "-q"):
        raise ValueError("target is not empty")
    if set(docker("network", "ls", "--format", "{{.Name}}").splitlines()) - {
        "bridge",
        "host",
        "none",
    }:
        raise ValueError("unexpected networks")
    if docker("info", "--format", "{{.Driver}}") != "overlay2":
        raise ValueError("requires the classic overlay2 image store")
    for role in ROLES:
        docker("load", "--input", str(root / (role + ".tar")))
    actual = set(
        docker(
            "image", "ls", "--no-trunc", "-a", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"
        ).splitlines()
    )
    if actual != {f"{item['tag']} {item['id']}" for item in images.values()}:
        raise ValueError("unexpected loaded images")
    if material(images["litellm"]["id"]) != [data["prices"], files["litellm.yaml"]]:
        raise ValueError("proxy contents changed")
    print("Verified offline images and local pricing data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    build = commands.add_parser("pack")
    build.add_argument("directory", type=Path)
    build.add_argument("--inventory", type=Path, required=True)
    build.add_argument("--runtime", required=True)
    build.add_argument("--proxy", required=True)
    build.set_defaults(run=pack)
    load = commands.add_parser("install")
    load.add_argument("directory", type=Path)
    load.add_argument("--sha256", required=True)
    load.set_defaults(run=install)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
