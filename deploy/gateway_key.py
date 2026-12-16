"""Run inside the single LiteLLM service. Publish only a scoped, expiring key."""

import argparse
import fcntl
import os
import re
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path("/run/runtime-key")
CURRENT = ROOT / "current"
OLD = ROOT / "previous"


def authorization(key):
    return {"Authorization": "Bearer " + key}


def revoke(client, path):
    key = path.read_text("ascii")
    client.post("/key/delete", json={"keys": [key]}).raise_for_status()
    if client.get("/v1/models", headers=authorization(key)).status_code != 401:
        raise ValueError()
    path.unlink()
    print("Revoked", path.name)


def issue(client, minutes):
    if OLD.exists():
        raise SystemExit("Retire the previous key first")
    data = client.get("/v1/model/info").raise_for_status().json()["data"]
    (model,) = data
    params = model["litellm_params"]
    deployment = model["model_info"]["id"]
    if (
        model["model_name"] != "local-model"
        or model["model_info"]["db_model"] is not False
        or not re.fullmatch("[a-f0-9]{64}", deployment)
        or params["api_base"] != os.environ["INFERENCE_BASE_URL"]
        or params["model"] != os.environ["INFERENCE_MODEL"]
    ):
        raise ValueError()
    models = ["local-model", deployment]
    request = {"duration": f"{minutes}m", "models": models, "key_type": "llm_api"}
    result = client.post("/key/generate", json=request).raise_for_status().json()
    key = result["key"]
    if (
        result["models"] != models
        or result["allowed_routes"] != ["llm_api_routes"]
        or not result["expires"]
        or key == os.environ["LITELLM_MASTER_KEY"]
        or not re.fullmatch(r"sk-[!-~]{16,128}", key)
    ):
        raise ValueError()
    # Write fully before publication. Never expose partial credentials to readers.
    with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as staged:
        staged.write(key.encode("ascii"))
        staged.flush()
        os.fsync(staged.fileno())
        os.fchmod(staged.fileno(), 0o640)
    try:
        if CURRENT.exists():
            os.link(CURRENT, OLD)
        os.replace(staged.name, CURRENT)
    finally:
        Path(staged.name).unlink(missing_ok=True)
    print("Issued for", deployment, "expires", result["expires"])
    if OLD.exists():
        print("Confirm the new key and retire the previous one")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("issue").add_argument("minutes", type=int)
    commands.add_parser("retire")
    commands.add_parser("revoke")
    args = parser.parse_args()
    with (
        (ROOT / ".lock").open("a") as lock,
        httpx.Client(
            base_url="http://127.0.0.1:4000",
            headers=authorization(os.environ["LITELLM_MASTER_KEY"]),
            trust_env=False,
            timeout=10,
        ) as client,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == "issue":
            if args.minutes < 1:
                parser.error("Use a positive lifetime in minutes")
            issue(client, args.minutes)
        elif args.action == "retire":
            if not CURRENT.exists() or CURRENT.samefile(OLD):
                raise ValueError()
            revoke(client, OLD)
        else:
            if OLD.exists():
                if CURRENT.exists() and CURRENT.samefile(OLD):
                    OLD.unlink()
                else:
                    revoke(client, OLD)
            revoke(client, CURRENT)


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, OSError, ValueError, TypeError, LookupError):
        sys.exit("Key operation unconfirmed. Reconcile the proxy key inventory before retrying.")
