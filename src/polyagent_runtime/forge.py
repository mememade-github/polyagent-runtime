"""Owner-only publication and pull requests on a private Gitea service."""

import base64
import json
import re
import tempfile
from pathlib import Path

import httpx

from .handoff import _base, _check, _confirm, _git, _message
from .publication import _create, _ref
from .storage import _digest


def _intent(key):
    _check(re.fullmatch("[a-f0-9]{64}", key), "invalid_operation")
    return "refs/polyagent/forge/" + key


def _load(root, key):
    oid = _ref(root, _intent(key))
    _check(oid, "not_sent")
    item = json.loads(_git(root, "cat-file", "blob", oid))
    _check(_digest(item) == key and item["root"] == str(root), "invalid_intent")
    return item


class Gitea:
    def __init__(self, repository, token):
        # Only the operator supplies this URL and token. No URL from the run or Git config.
        match = re.fullmatch(
            r"(https://[a-zA-Z0-9.-]+(?::[0-9]+)?|http://127\.0\.0\.1:[0-9]+)/"
            r"([a-zA-Z0-9_][a-zA-Z0-9_.-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)",
            repository,
        )
        _check(match and re.fullmatch("[a-zA-Z0-9_-]+", token), "invalid_forge_settings")
        origin, name = match.groups()
        self.repository = repository
        self.name = name
        self.token = token
        self.path = "/repos/" + name
        self.api = httpx.Client(
            base_url=origin + "/api/v1",
            headers={"Authorization": "token " + token},
            timeout=20,
            trust_env=False,
            follow_redirects=False,
        )

    def identity(self):
        user = self.api.get("/user").raise_for_status().json()
        repo = self.api.get(self.path).raise_for_status().json()
        _check(
            repo["full_name"] == self.name
            and repo["html_url"] == self.repository
            and repo["clone_url"] == self.repository + ".git"
            and repo["private"] is True
            and not repo["archived"]
            and not repo["mirror"]
            and not repo["has_actions"]
            and repo["has_pull_requests"]
            and repo["permissions"]["push"],
            "forge_policy",
        )
        return {
            "url": self.repository,
            "repository_id": repo["id"],
            "account": user["login"],
            "account_id": user["id"],
        }

    def _transport(self, root, who, *args):
        # No checkout URL rewrites, follow-tags, credential helper or local hooks.
        auth = base64.b64encode((who["account"] + ":" + self.token).encode()).decode()
        env = {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic " + auth,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(root / ".git/objects"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            _git(tmp, "init", "--bare", "--quiet", "--template=", "--object-format=sha1", env=env)
            protocol = self.repository.split(":")[0]
            return _git(
                tmp,
                "-c",
                f"protocol.{protocol}.allow=always",
                "-c",
                "http.followRedirects=false",
                *args,
                env=env,
            )

    def refs(self, root, item):
        lines = self._transport(
            root,
            item["forge"],
            "ls-remote",
            "--refs",
            self.repository + ".git",
            item["base_ref"],
            item["ref"],
        )
        refs = {
            name: oid for oid, name in (line.split("\t") for line in lines.decode().splitlines())
        }
        return refs.get(item["base_ref"]), refs.get(item["ref"])

    def send(self, root, item, *, expected=""):
        ref = item["ref"]
        # Creation requires absence. A reversal may only append a direct child.
        if expected:
            _check(
                _git(root, "show", "--no-patch", "--format=%P", item["commit"]).decode().strip()
                == expected,
                "unexpected_parent",
            )
        self._transport(
            root,
            item["forge"],
            "push",
            "--porcelain",
            f"--force-with-lease={ref}:{expected}",
            self.repository + ".git",
            item["commit"] + ":" + ref,
        )

    def prepare(self, local, publication=None):
        item = local["review"]
        root = Path(item["root"])
        _check(local["digest"] == _digest(item), "approval_mismatch")
        _base(root, item)
        commit = _confirm(root, item, _message(item, local["digest"]))
        _check(
            len(commit) == 40 and re.fullmatch(r"refs/heads/[a-zA-Z0-9_.-]+", item["base_ref"]),
            "unsupported_base",
        )
        review = {
            "operation": "gitea_push",
            "root": str(root),
            "forge": self.identity(),
            "base_ref": item["base_ref"],
            "base": item["base"],
            "ref": "refs/heads/" + item["branch"],
            "commit": commit,
            "tree": item["tree"],
            "run": item["run"],
            "local_decision": local["digest"],
            "workspace_digest": item["workspace_digest"],
            "commit_record": _git(root, "cat-file", "commit", commit).decode(),
        }
        base, current = self.refs(root, review)
        _check(base == item["base"], "receiver_base_moved")
        if publication is None:
            _check(current is None, "receiver_ref_exists")
        else:
            _check(_load(root, publication) == review and current == commit, "publication_mismatch")
            review.update(
                operation="gitea_pull",
                publication=publication,
                request={
                    "title": "Review runtime change " + item["run"],
                    "head": item["branch"],
                    "base": item["base_ref"].removeprefix("refs/heads/"),
                    "body": f"Proposed commit {commit} on {base}.\n\nPublication {publication}.",
                    "allow_maintainer_edit": False,
                },
            )
        return {"review": review, "digest": _digest(review)}

    def _find(self, item):
        # Query all states so closing a request cannot cause a second submission.
        request = item["request"]
        found = []
        for page in range(1, 101):
            result = self.api.get(
                self.path + "/pulls",
                params={
                    "state": "all",
                    "poster": item["forge"]["account"],
                    "limit": 50,
                    "page": page,
                },
            ).raise_for_status()
            rows = result.json()
            if not rows:
                break
            for row in rows:
                if (
                    row["head"]["ref"] == request["head"]
                    and row["head"]["repo_id"] == item["forge"]["repository_id"]
                ):
                    found.append({"number": row["number"], "id": row["id"]})
            if "next" not in result.links:
                break
        else:
            return None
        if len(found) != 1:
            return None
        return found[0]

    def _pull(self, item, identity):
        request = item["request"]
        pull = (
            self.api.get(self.path + "/pulls/" + str(identity["number"])).raise_for_status().json()
        )
        expected = item["forge"]["repository_id"]
        if not (
            pull["number"] == identity["number"]
            and pull["id"] == identity["id"]
            and pull["user"]["id"] == item["forge"]["account_id"]
            and pull["title"] == request["title"]
            and pull["body"] == request["body"]
            and pull["head"]["ref"] == request["head"]
            and pull["base"]["ref"] == request["base"]
            and pull["head"]["repo_id"] == pull["base"]["repo_id"] == expected
            and pull["head"]["sha"] == item["commit"]
            and pull["merge_base"] == item["base"]
            and not pull["allow_maintainer_edit"]
        ):
            return None
        return {
            "number": pull["number"],
            "id": pull["id"],
            "status": pull["state"],
            "merged": pull["merged"],
        }

    def _review_receipt(self, root, key, item, created):
        # Learn the server ID from the response or one unambiguous prior request.
        # Once observed, neither an edit nor a replacement can change this binding.
        ref = "refs/polyagent/forge-reviews/" + key
        oid = _ref(root, ref)
        if oid:
            identity = json.loads(_git(root, "cat-file", "blob", oid))
        elif created is not None:
            identity = {"number": created["number"], "id": created["id"]}
        else:
            identity = self._find(item)
        if not identity:
            return None, None
        _check(
            all(type(identity[k]) is int and identity[k] > 0 for k in ("number", "id")),
            "invalid_receipt",
        )
        pull = self._pull(item, identity)
        if not oid and (pull or created is not None):
            blob = (
                _git(
                    root,
                    "hash-object",
                    "-w",
                    "--stdin",
                    "--no-filters",
                    data=json.dumps(identity).encode(),
                )
                .decode()
                .strip()
            )
            _create(root, {}, {ref: blob})
        return identity if oid or pull or created is not None else None, pull

    def receipt(self, root, key, created=None):
        item = _load(root, key)
        _check(self.identity() == item["forge"], "forge_changed")
        recorded, pull = (
            self._review_receipt(root, key, item, created) if "request" in item else (None, None)
        )
        base, current = self.refs(root, item)
        state = "unknown"
        if current == item["commit"]:
            if "request" not in item:
                state = "published"
            elif pull:
                state = "review_open" if pull["status"] == "open" else "review_closed"
        if base != item["base"] or current not in (None, item["commit"]):
            state = "moved"
        return {
            "operation": key,
            "state": state,
            "forge": item["forge"],
            "expected": item["commit"],
            "current": current,
            "base": base,
            "ref": item["ref"],
            "recorded_pull": recorded,
            "pull": pull,
        }

    def execute(self, local, approval, publication=None):
        root = Path(local["review"]["root"])
        if approval and _ref(root, _intent(approval)):
            prior = _load(root, approval)
            _check(
                prior["local_decision"] == local["digest"]
                and prior.get("publication") == publication,
                "wrong_operation",
            )
            return self.receipt(root, approval)
        plan = self.prepare(local, publication)
        if approval is None:
            return plan
        _check(approval == plan["digest"], "approval_mismatch")
        item = plan["review"]
        oid = (
            _git(
                root, "hash-object", "-w", "--stdin", "--no-filters", data=json.dumps(item).encode()
            )
            .decode()
            .strip()
        )
        _create(
            root,
            {item["base_ref"]: item["base"], item["ref"]: item["commit"]},
            {_intent(approval): oid},
        )
        _check(self.prepare(local, publication) == plan, "forge_changed")
        created = None
        if publication is None:
            self.send(root, item)
        else:
            created = (
                self.api.post(self.path + "/pulls", json=item["request"]).raise_for_status().json()
            )
        return self.receipt(root, approval, created)
