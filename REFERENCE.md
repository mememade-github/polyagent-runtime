# REFERENCE.md — Commands & Procedures

> Actionable commands, configuration, and troubleshooting.
> Locate a runtime operation in [code and tests by task](#code-and-tests-by-task).

## Run the API

Use uv, Python 3.11 and a dedicated PostgreSQL 16 database on a trusted development host. Use synthetic data. The [local example](scripts/demo.py) supplies its own temporary database.

[`prepare-git`](#import-selected-git-files) prepares a local upload. [`grade`](#independent-workspace-checks) checks the output of a terminal workspace run. `migrate` creates the schema. `serve` runs the API with an embedded worker on `127.0.0.1:8787`; `--host` and `--port` change the address, and `--external-worker` leaves the claims to separate workers. `work` runs a worker until it receives SIGINT or SIGTERM. [`supervise`](#background-commands) handles background commands. Each pass of `once` or `supervise --once` can expire one wait, reconcile one guest with a configured executor and process one claim. It prints `processed` for any progress and `idle` otherwise. Keep a worker running in each active mode to release unattended approvals and apply run deadlines during a wait. A timer can run late while the worker is busy.

### Persistent database

For an empty database, set `DATABASE_URL` to a libpq connection string for the database owner. Bootstrap needs permission to create roles and a schema. The owner need not be a superuser. If the runtime roles already exist, the owner still needs permission to create roles and SET membership in each runtime role. The role names are cluster-wide. Use a dedicated cluster to avoid conflicting grants.

Alternatively, start [PostgreSQL for local development](deploy/postgres.yaml) on the Docker host. Run clients on the same host because the port is published on its loopback interface. Generate the password once and retain it privately. The named volume keeps the initial password across restarts.

```sh
export POSTGRES_PASSWORD="$(openssl rand -hex 32)"
docker compose -f deploy/postgres.yaml up -d --wait
export PGPASSWORD="$POSTGRES_PASSWORD"
export DATABASE_URL='host=127.0.0.1 port=55432 dbname=runtime user=postgres'
```

For an existing database, stop the old API servers and all workers before migrating. Back up the database. An old worker can claim an `agent` run and fail it with `route_changed`. Attempts before this upgrade have no entry in `model_attempts`. Reconcile outstanding work before restarting. The first new claim starts a deadline for an existing run without one. The migration fills `runs.mode` from each recorded `run.queued` event and restores waiting deadlines from the latest approval. For a database that limits approvals to one per run, review the [upgrade procedure](#upgrading-a-single-step-database). Give every credential an [ID](#identities-and-startup) before starting the new servers. Restart only the new API and workers after migration succeeds.

Initialize or migrate the schema using the owner connection.

```sh
uv sync --locked --python 3.11
uv run --locked polyagent-runtime migrate
```

The command creates missing objects and can run again against the same schema. It does not upgrade conflicting definitions. Use the bootstrap login only in disposable trials. For separate service logins, switch the database configuration to a non-owner without superuser, role creation or row security bypass privileges. Grant it permission to set just the roles it needs. The [container stack](#container-stack) creates such logins.

| Command | Database roles |
| --- | --- |
| `serve` | `polyagent_api`, `polyagent_approver`, `polyagent_worker` |
| `serve --external-worker` | `polyagent_api`, `polyagent_approver` |
| `work`, `once`, `supervise` | `polyagent_worker` |
| [`emergency-stop`](#emergency-session-stop) | Migration login owning `emergency_stops`, able to set `polyagent_worker` and `polyagent_api` |

### Restoring a database dump

Before migrating, stop writers and take a custom-format dump with `pg_dump -Fc --exclude-table-data=polyagent.previews`. Record the application revision, database owner, service role memberships and backup time separately. A database dump omits cluster roles. Rehearse recovery on a separate, empty cluster of the same PostgreSQL version before relying on the backup.

1. Provision the original owner and service logins. Create the three roles above with `NOLOGIN NOSUPERUSER NOBYPASSRLS` as defined in [schema.sql](src/polyagent_runtime/schema.sql). If it includes [monthly budgets](#monthly-tenant-budgets), recreate the isolated `polyagent_budget` role before restoring and retain the restored settings, function ownership and triggers. If the dump includes [ledger metrics](#ledger-metrics), recreate the two monitoring roles and their membership before restoring. The dump already contains the grants and policies from `metrics.sql`. Restore the required memberships. Missing roles can prevent the row policies from loading.
2. Restore into an empty database with `pg_restore --exit-on-error` using an account able to restore ownership and grants. Leave the application stopped if any step fails. Start from a fresh target for another attempt.
3. Using the matching application revision and service logins, check readiness and compare run status, decisions, events, document versions and receipts with the backup point. In a disposable rehearsal use synthetic runs, including a rejected request and an unexpired pending approval. Resume the latter and check for one receipt and the expected document version.
4. Account for work after the backup point before resuming workers. Reconcile the incident register with `emergency_stops` and reapply missing stops before reconnecting any service. A restored database alone cannot establish what happened after that point.

### Reconciling restored files

Before reopening [artifact delivery](#selected-build-outputs) on a restored database, keep viewer credentials disabled. With writers stopped, set `DATABASE_URL` for an unfiltered backup reader of `events`, `artifacts` and `artifact_grants` and run the following command on the trusted control host.

```sh
python -m polyagent_runtime.artifact_recovery
```

The reader compares stored rows with file references in completion events from exports and browser downloads. Ordinary build digests carry no file reference. Exit 1 reports missing rows, orphaned rows or mismatches in ownership, run, session, reference, retirement state, byte count or SHA-256. Exit 2 indicates a failed read. Keep delivery closed on either failure. Check the backup selection and source records. Restore a consistent copy on a fresh target and repeat the check. Never replay a command to manufacture a missing receipt.

Exit 0 covers the pairs present in the snapshot. Compare the counts with an independent inventory from the backup point. Loss of both sides can escape this check. `retained` counts unexpired bodies, `awaiting_cleanup` counts expired bodies still occupying space and `retired` counts references whose bodies were cleared. Check cleanup again after workers resume.

`unexpired_grants` counts unrevoked grants within both lifetimes at database read time. It cannot establish permission to deliver. Reconcile later revocations and retirements against records independent of the restored database. Reapply them with the [owner controls](#selected-build-outputs) while viewers remain disabled. If that history is unavailable, keep delivery closed until the old files have expired and cleanup is confirmed. This check runs separately from service readiness.

### Upgrading a single-step database

Stop the API and workers and follow the [backup procedure](#restoring-a-database-dump). Run `migrate` as the database owner. It builds the operation indexes, then retires `approvals_run_id_key` and `one_per_run` within the same transaction. Allow for table locks and index storage during the upgrade. Failure rolls the transaction back. Existing approval and event rows remain unchanged. Check a pending request against the backup before restarting. Legacy requests keep the one-read limit and any outstanding grant still expires at its original time. Old workers cannot interpret a second approval. To roll back after accepting work, reconcile all intervening effects before restoring the backup.

To rehearse on a separate database instead, complete the original release's migrations on the source, including `runs.mode`. Provision a separate empty database and service roles on a compatible cluster. Run the **new** migration there. Transfer only the data so that the old unique indexes stay on the source.

Use a private backup directory with restricted access. With PostgreSQL service names configured for backup and restore accounts that can bypass row security, run:

```bash
umask 077
pg_dump -Fc --schema=polyagent --exclude-table-data=polyagent.previews --data-only -f runtime-data.dump 'service=runtime_source'
pg_restore --exit-on-error --single-transaction --data-only -d 'service=runtime_target' runtime-data.dump
```

Run the new migration again on the target. Before switching all clients and workers together, compare the transferred tables and confirm that the same pending approval ID, digest, call and expiry appear as step one. Legacy requests keep the one-read limit. Expiry time continues to run during the transfer. Only resume the source if the target has never taken work or all subsequent effects have been reconciled. Protect the data dump as session content.

### Identities and startup

The local adapter reads a JSON array at startup. Each identity has a unique ASCII bearer token of 32–256 characters, a tenant, a user, a required `id` and optional boolean `approve`, [`revise`](#correct-a-pending-proposal), [`preview_only`](#terminal-service-previews) and [`artifact_only`](#selected-build-outputs) flags. Each viewer flag excludes every other flag. Use a distinct ID for each credential of the same tenant and user. The server rejects missing or duplicate IDs within that scope and IDs equal to configured tokens. Tenant, user and `id` take 1–64 letters, digits, underscores, dots or hyphens. An approval-enabled identity can decide requests in its own tenant and user scope, and the decision event records its `id`, never the token. This example lets one synthetic user approve a read. It implements neither production SSO nor independent approval by another person.

```sh
export RUNTIME_TOKEN="$(openssl rand -hex 32)"
export RUNTIME_IDENTITIES="$(printf '[{"tenant":"demo","user":"reader","approve":true,"id":"reader-cli","token":"%s"}]' "$RUNTIME_TOKEN")"
export RUNTIME_MODE=demo
uv run --locked polyagent-runtime serve --port 8787
```

Keep credentials outside Git. The default server embeds one worker. For restart tests, use `serve --external-worker` and run `uv run --locked polyagent-runtime once` separately for each claim, or `work` for a worker loop. A worker claims only runs submitted in its own mode. Without a matching worker a run stays queued and occupies the only active slot in its session. Start a matching worker or cancel the run to free the slot. Use the same model configuration for all workers of one mode that share a database.

### HTTP example

In a shell with the same `RUNTIME_TOKEN`, create a synthetic file and ask for a versioned read. The shell function sends the credential to curl on standard input.

```sh
runtime_request() {
  printf 'Authorization: Bearer %s\n' "$RUNTIME_TOKEN" |
    curl --silent --show-error --fail-with-body -H @- "$@"
}
base=http://127.0.0.1:8787
sid=$(runtime_request -X POST "$base/sessions" | jq -er .id)
name="$(openssl rand -hex 8).txt"
runtime_request -X PUT "$base/memories/$name" -H 'Content-Type: application/json' \
  -d '{"content":"Meeting at 10:30.","if_version":0}'
rid=$(runtime_request "$base/sessions/$sid/runs" -H 'Idempotency-Key: read-1' \
  -H 'Content-Type: application/json' \
  -d "$(jq -nc --arg p "read /memories/$name@1" '{prompt:$p}')" | jq -er .id)
runtime_request "$base/runs/$rid" | jq .
```

In `demo` mode, poll the run until it leaves `queued` and `running`. Handle [pause states](#pause-and-resume) separately. Stop on any terminal status. Continue only if the status is `awaiting_approval`. Inspect the path, version and policy. If you approve, assign the inspected values of `approval.id` and `approval.digest` to `approval_id` and `digest` in the shell. To reject, change `true` to `false` before sending.

```sh
runtime_request "$base/approvals/${approval_id:?}/decision" -H 'Content-Type: application/json' \
  -d "$(jq -nc --arg digest "${digest:?}" '{digest:$digest,approve:true}')"
runtime_request "$base/runs/$rid/events"
```

| Endpoint | Contract |
| --- | --- |
| `GET /health/live`, `GET /health/ready` | Public process status and a check of database permissions, the embedded worker thread if present and the [model gateway](#model-gateway). Readiness does not send a prompt or probe external workers. |
| `POST /runs` | [Open a session with its first run](#submit-once-from-the-cli-or-api). Returns the run and session IDs with 202. |
| `POST /sessions` | Returns an owner-scoped ID with 201. |
| `GET /sessions/{id}/runs` | [Recover session work](#session-workspaces) with run IDs, pending approval and receipt metadata. |
| `PUT /memories/{filename}`, `GET /memories/{filename}` | File names have a 1–64 character stem of ASCII letters, digits, underscores or hyphens followed by `.txt`. Write 1–8,192 characters with the expected version. Use 0 for creation. |
| `POST /sessions/{id}/runs` | Submit a JSON `prompt` with one `Idempotency-Key` header. In agent mode optionally select [planning](#request-a-read-only-plan) or add `max_tool_calls` (integer 1–8, default 1). Returns 202 and an ID. |
| `GET /runs/{id}` | Returns status, delivery metadata and an approval, result or error code when available. Read [result origin and observations](#result-origin-and-observations) before relying on a completed answer. |
| `GET /runs/{id}/tasks` | Read the [task states](#run-and-review-a-planned-task) for a successful planning run. |
| `POST /runs/{id}/revisions` | [Confirm or amend the complete plan](#confirm-a-plan) with an approval-enabled credential. |
| `POST /runs/{id}/control` | [Pause, resume or cancel a confirmed plan](#control-a-plan) with an approval-enabled credential. |
| `POST /runs/{id}/review` | Record a decision about one completed task run using its result digest. |
| `GET /inbox` | Lists terminal runs awaiting a [receipt](#results-inbox) from this credential ID. |
| `POST /runs/{id}/receipt` | Confirms one final event. An exact retry also returns 204. |
| `GET /runs/{id}/outputs/{step}/{stream}` | Reads an owner-visible [captured output page](#read-a-captured-command-stream) from this run. |
| `GET /runs/{id}/workspace` | Exports the owner’s terminal revision, run status, image and usage for [independent checks](#independent-workspace-checks). Active runs return 409. An earlier run without a starting revision or a non-workspace run returns 404 when workspaces are enabled. |
| `GET /runs/{id}/events` | Finite SSE replay. Reconnect with `Last-Event-ID` or `?after=` and the last sequence number. The header takes precedence. Events contain private data. |
| `GET` or `POST /runs/{id}/submissions` | Inspect or propose [delivery of a prepared form](#deliver-a-prepared-form) or [file](#prepare-and-deliver-one-file). Decisions, reconciliation and compensation use the operation ID. |
| `GET /artifacts` or `GET /sessions/{id}/artifacts` | Use an owner credential to page through [output versions](#selected-build-outputs) and their originating events for the owner or one session. |
| `POST /artifacts/retire` | Retire the exact reviewed set of bodies for one name within a session or across the owner’s sessions. |
| `POST /artifacts/{id}/grants` | Approves one [selected build output](#selected-build-outputs) for the specified viewer. |
| `GET /artifacts/{id}/grants/{grant}` | Retrieves the approved attachment. |
| `DELETE /artifacts/{id}/grants/{grant}` | Revokes one grant. |
| `DELETE /artifacts/{id}` | Retires the body for every viewer. |
| `POST /runs/{id}/previews` | Grants a [service preview](#terminal-service-previews) to one viewer after probing the foreground program. |
| `GET /runs/{id}/previews/{grant}` | Fetches root text for that viewer only. |
| `DELETE /runs/{id}/previews/{grant}` | Revokes access with an approval-enabled owner credential. |
| `POST /runs/{id}/terminal` | Accepts one [interactive control](#interactive-terminals) for a live call, with an approval-enabled owner credential. |
| `GET /jobs` | Lists the owner's [allocated workspace commands](#command-discovery-and-cancellation) in all sessions. |
| `GET /runs/{id}/jobs` | Lists the run's dispatched workspace commands, including those already released. |
| `POST /runs/{id}/pause` | [Request a pause](#pause-and-resume) under a fresh ID. |
| `POST /runs/{id}/resume` | Resume the confirmed pause with that ID. |
| `POST /runs/{id}/cancel` | Invalidates pending work. Returns 202 with the jobs URL in `Location` while guest release is pending, otherwise 204. |
| `POST /questions/{id}/answer` | [Supply one answer](#answer-a-question) with the submitting credential. |
| `POST /approvals/{id}/revise` | [Propose corrected arguments](#correct-a-pending-proposal) to a pending agent request. |
| `POST /approvals/{id}/decision` | Takes a boolean and the exact digest. Returns 204 after recording the decision. |

### Keep an earlier decision

Run the migration and upgrade workers and API together. In an agent session under an installed policy, read the earlier `run.succeeded` events. Choose the last answer to compact and the exact passages that must stay visible. Only the client selects positions. For example, given an event named `answer` and its exact phrase `phrase`, build the following body for `POST /sessions/{id}/runs` with a fresh idempotency key. Include `"workspace":true` for workspace history.

```python
start = answer["data"]["result"].index(phrase)
body = {
    "prompt": "Which build did we decide to keep?",
    "continuity": {
        "through": answer["id"],
        "retain": [{
            "event": answer["id"], "purpose": "decision",
            "start": start, "end": start + len(phrase)
        }],
        "max_chars": 8192
    }
}
```

Use 1–32 non-overlapping half-open Unicode code point ranges from successful answers up to and including `through`. The supported labels are `prohibition`, `correction`, `decision`, `open` and `implementation`. Include every essential answer passage. The server copies exact text and cannot determine whether the selection conveys the intended meaning. The server checks eligible terminal turns after the history boundary in batches. The whole selection must shorten the earlier exchange. Use the same requester and workspace image.

After success, the next ordinary agent turn in this scope automatically uses the latest selection and all subsequent successful pairs. To extend it supply a later boundary, retain the earlier pins and include any new ones. Review the original turns before doing this. A change of policy or invalidation of the session history retires automatic use.

For a recall question, name the label and ask for its text. Each excerpt contains a session position, a label and the original text. The model can miss an excerpt even when the summary hash matches. Verify a critical answer against the retained event and its character range. Check for later corrections and withdrawals before using it. A missing answer alone does not establish that a source was withdrawn.

A conflicting selection, an unverifiable event range or a summary with no reduction returns `context_changed`. Reconcile outstanding commands before continuing. A pending approval still requires its own decision.

The optional `max_chars` from 256 to 16,384 limits the message contents and function arguments on every request in that turn. The default is 16,384. A request over the limit stops with `context_limit`. Inspect the latest successful selection and revise the cut or use a larger permitted window. Provider token and run limits still apply independently. A tool result can arrive before a follow-up exceeds the limit. Check the original receipt before resubmission.

In the event stream, compare `run.queued.context_summary` with each `context.compacted` record. Use each source run ID and session sequence range to open its original `GET /runs/{id}/events`. Compare the UTF-8 SHA-256 of original prompt and answer text to their recorded hashes. Match a completed operation to its approval digest and receipt sequence. Output bodies stay in the original journal. An exit code alone cannot establish correctness. An omission from model input leaves the authorized journal and its retention obligations intact.

### Pin workspace guidance

Upgrade the API and workers together. To configure a requester, add an optional `workspace_guide` to that subject in the installed policy. It applies to every workspace run for that credential, including independent tasks. Use a different credential for a different project. Use only material cleared for the whole session and its authorized readers. The private journal includes the full guide, including metadata for unadvertised skills.

Build the policy field from the reviewed UTF-8 text in the session file map. For example, given the approved map `files` and the requester dictionary `subject`, use the following code.

```python
from hashlib import sha256

def pin(path):
    return sha256(files[path].encode("utf-8")).hexdigest()

path = "skills/review/SKILL.md"
subject["workspace_guide"] = {
    "organization": "Read only the approved project notes.",
    "directory": "src",
    "references": {p: pin(p) for p in ["AGENTS.md", "src/AGENTS.md"]},
    "skills": [{
        "name": "review", "description": "Review the project notes.",
        "path": path, "sha256": pin(path), "requires": ["workspace_read"]
    }]
}
```

Select up to 16 files explicitly from the root through the named directory. An empty directory selects the root. The accepted filenames are `AGENTS.md`, `CLAUDE.md`, `GEMINI.md` and `copilot-instructions.md`, ignoring case. Files appear from shallowest to deepest and then by path at each depth. Supply the same pinned files in any branch selection. Keep references short enough for the model input limit. An absent or changed file returns `context_changed`. Review changes and install the new hashes before retrying with a fresh key.

Register at most 32 skills with unique lowercase names made of letters, digits and single internal hyphens. Each path ends in the registered name followed by `/SKILL.md`. The catalog displays metadata only for skills whose required tools and `workspace_read` are available. Inspect the path, revision and offset at each read approval. The ordinary workspace grants still control every file, including files absent from this catalog. Keep restricted materials out of the workspace. No repository script runs on discovery. Configure the actual tool restrictions in the policy classes. Inspect `run.queued`, `policy.model` and the proposed call together to resolve a conflict. After rotation discard stale proposals and resubmit under the new rules.

### Require checks on workspace patches

Migrate and replace the API and all workers together. Configure the [offline executor](#disposable-kvm-executor) and install a policy. For a subject already allowed to use `workspace_patch`, add the following fields to the policy dictionary before installation. Use a reviewed Python program of up to 8,192 characters, without credentials. The registry can retain earlier versions. Assign approval to another person using a separate credential.

```python
policy["patch_hooks"] = {
    "article": {
        "program": (
            'import json\n'
            'from pathlib import Path\n'
            'change = json.loads(Path("change.json").read_text())\n'
            'if change["files"].get("article.txt"):\n'
            '    raise SystemExit(42)\n'
        ),
        "paths": ["article.txt"],
        "seconds": 12,
    }
}
subject["patch_hook"] = "article"
policy["classes"]["default"]["patch_hooks"] = ["article"]
```

Replace `default` with the relevant class and grant the alias separately in every applicable class. Register 1 to 32 exact workspace paths per program. For one program use the string form above. For multiple programs set `subject["patch_hook"] = ["article", "style"]` after registering both programs and granting **both** aliases in every applicable class. Use distinct aliases. All programs must allow every changed path. Install the new policy after upgrading all services.

Inspect the single definition in `call.hook` or the ordered definitions in `call.hook.checks`. Match each name, policy version, seconds and UTF-8 program SHA-256 against the installed policy. Verify the complete diff, image and starting revision. Approving the patch authorizes all inspections. Reject the proposal if any of those inputs or their order is unsuitable.

Each inspection has its own fresh KVM guest. The program reads `change.json` containing `phase` (`before` or `after`) and `files`, the complete contents of each changed path on that side. A missing file is JSON null. The example requires an existing nonempty article on both sides. Run all programs in order on the original, then in the same order on the proposed result. A failed original blocks even a repair. Each guest sees only its own copy of the changed files. It cannot check dependencies in other files or pass a modified copy to the next program. Reserve exit code 42 for explicit acceptance. Leave both output streams empty. A normal exit with code zero, printed file contents, truncated output or withheld output cannot signal approval. Do not derive the exit code from a file or subprocess. Allow 1 to 30 seconds per guest including launch. Twice the sum of all configured seconds must fit within the worker's 300-second approval window. Review time, guest cleanup and worker recovery also consume that window. The run can expire earlier. Cleanup can outlast an expired approval.

Inspect `GET /runs/{id}/jobs` and the corresponding `hook.started` and `hook.checked` events. A rejected check, timeout, unresolved launch or expired authority prevents publication. For multiple programs, match the suffix in `patch_hook.before.article` to the event's `check` field and compare the call IDs. A replacement worker can reuse a confirmed pass for that exact program, phase, input and approval. Never replay an unresolved launch. Check guest release before submitting new work. Retire a binding by updating the installed policy. Discard old proposals and resubmit affected work. Removing a subject's binding restores ordinary patch rules for **new** work. Remove its patch permission as well to forbid edits. Direct user uploads and other tools do not run these checks.

### Choose a memory index

Upgrade the API and workers together after migration. An index needs an installed policy. List each memory path under `documents` with its content class. For a project path add an entry such as `"document_projects":{"/memories/red-note.txt":"red"}`. Define `red` as a separate class with the permitted purposes, targets and tools. Add it to the project credential's access and to the corresponding reviewer. A subject can hold at most one project class. Assign separate credential IDs to different projects. Keep project classes and their paths stable. Each logical path belongs to one owner-wide namespace. Use distinct names for different projects. Paths outside this map remain personal to the owner and are subject to their own classification.

1. Use `GET /memories` for personal documents or `GET /memories?project=red&limit=8` for a project page. The authenticated client receives paths and versions in ASCII order. Continue with the last returned `next` as the exclusive `after` parameter until null. The default is 16 items. The maximum is 32. Rescan after concurrent edits.
2. For a regular agent request include `"memory":{"project":"red","limit":8}` next to `prompt`. Use `"memory":{}` for a personal page. Omit the field to send no index. The same options are available for a read-only plan. Assigned tasks use the prescribed reads. Channel, desktop and transfer requests do not accept the index.
3. Check the recorded page under `memory_index` in the queued event. The index supplies hints. A body still requires its own approved read. A caller can request a separately referenced document outside the page under the same access checks. An idempotent replay returns the pinned submission. After `policy_changed` or `memory_changed`, refresh the page before requesting new work.

### Find and cite a passage

Upload text or approve a reviewed change under [a registered path](#choose-a-memory-index). The current file is the source. Use `GET /memories/{filename}/origin` to look up its version, creation time in Unix milliseconds and source ID.

For time-limited sources and directed links add the optional `catalog` map to the installed policy. For example, `{"catalog":{"/memories/tide.txt":{"valid_from_ms":1796000000000,"valid_until_ms":1890000000000,"links":["/memories/sky.txt"]}}}`. Register both paths in the same project. Times apply to the path across revisions. The start is inclusive and the end exclusive. Omit either for an open boundary. Links are optional and limited to 32 per source. The window governs current retrieval, reads and model admission. It leaves authorized audit records and already admitted requests in place.

1. Send `POST /memories/search` with `{"project":"east","limit":4,"search":{"text":"buoy","method":"hybrid","rerank":true,"related":true}}`. Omit the project for personal storage. Use `keyword`, `vector` or the default `hybrid`. Reranking and following links are off by default. The local vector method compares character pairs. It has no embedding service dependency. Query length is 1–256 characters. Use a limit of 1–32, with 16 by default. Ranked results have no cursor.
2. Inspect the paths, versions and passage offsets. Non-null ranks give positions before reranking. A `via` number identifies the match that led to a related item. No document body is returned.
3. To give an agent the same search, supply that object as the request's `memory` field. A new request runs a fresh search. Verify the page actually queued in the run's events. Review each proposed document read separately. Approval covers the whole named version. Handle `memory_changed` or `policy_changed` by inspecting prior actions and starting fresh if appropriate.
4. The agent can quote an approved passage as `[[1|literal text]]`. After success call `GET /runs/{run_id}/citations`. For `matched`, slice the current version from `start` through the character before `end` using zero-based Unicode code points. Other statuses are `malformed`, `unknown`, `unread` and `mismatch`. An empty list means the answer supplied no citation opener. Check the meaning and relevance of each quote separately. Replacing a cited version or changing its policy invalidates the lookup.

### Review a memory change

Migrate first and upgrade the API and worker together. Install a policy and register every path, including rename destinations. Use the credential that submitted the run and a separate credential with approval rights for this owner. Both need access to the source, the affected documents and the proposed content. A direct upload is a trusted user action. After the first reviewed change to a path, use this review procedure for every further change there.

1. Read `GET /runs/{run_id}/events`. Take the JSON field `id` of the `run.succeeded` event. The stream cursor is a sequence number. Use a fresh run if the stored answer predates recording of the history sent to the model.
2. Send `POST /runs/{run_id}/memory-changes` with the source event and one operation. For example, `{"event_id":"<event UUID>","operation":"create","path":"/memories/note.txt","if_version":0}` proposes the entire answer. The response contains the candidate ID and proposal. A proposal alone has no effect on current reads.
3. The reviewer opens `GET /runs/{run_id}/memory-changes/{change_id}`. Compare the author, source sequence, previous author, versions, contents and affected paths. Send `{"approve":true,"digest":"<change_id>"}` to `POST /runs/{run_id}/memory-changes/{change_id}/review`. Use false to reject. The same reviewer can repeat a recorded decision. A conflict requires inspection of current state. After a policy change, propose again under the new policy.
4. Check the live content and `GET /memories/{filename}/origin`. A reviewed revision refers back to its source run, event, sequence, author, reviewer and proposal. A direct upload has a generated source ID and no run. Retired names stay reserved. Keep the proposal ID to inspect a retirement or rejection.

| Operation | Input besides the event and operation | Visible result on approval |
|---|---|---|
| `create` | A new path and `if_version` 0 | First version |
| `replace` | A live path and its exact `if_version` | Entire next version |
| `insert` | Same fields plus `offset` from zero through the length in Unicode code points | Text inserted before the given position |
| `rename` | A live path, its version and a new `target` in the same project | Old path retired and new path created together |
| `retire` | A live path and its version | Path absent from reads and the index |
| `withdraw` | No other fields | Retirement of all current documents derived from that answer, including tracked copies. Later proposals from that source are blocked. |

For create, replace and insert, supply `text` to propose an explicit alternative to the answer. The result must have 1–8,192 characters and pass the secret scan. A withdrawal is atomic. If any affected document is inaccessible or the set changes during review, resolve access or regenerate the proposal before deciding. A document that mixes sources is retired as a unit. Preserve any independent material separately after review. Check for filenames cited only indirectly, as the index reference check recognizes exact filenames. No earlier version becomes current. Access controls still apply to the audit history. Inspect logs, handoffs, backups and external copies separately. Stop ongoing work separately to address any transmission already admitted.

### Correct a document used in a conversation

Migrate the database before upgrading the API and workers together. Use the current version for a replacement. Start a new request with a fresh idempotency key and name the corrected version. The affected session no longer supplies earlier turns automatically. Other sessions that read the same version also start fresh. The private event log remains available under its existing access checks.

If the document changes between queuing and model admission, the run can fail with `memory_changed` before making that model request. Inspect any earlier effects before submitting again. A delegated task can also return HTTP 409 with that code if a selected review depends on a corrected source. Prepare a new plan and rerun the affected reviews against the current version. A replacement does not withdraw a completed read from an active run. Cancel that run separately when needed.

### Single-user workstation

Use a trusted Linux controller with a dedicated, initially empty local database and a working [KVM executor](#disposable-kvm-executor). Run the API as `serve --workstation pc --external-worker` and the separate agent worker as `work`. Use separate database roles and keep the controller, its ports and file policy private. Configure exactly one tenant and user with separate requester and approver credentials. Use the same pinned image, keyed gateway URL and model alias on both services. Disable receivers and desktop devices. The workstation accepts only IPv4 loopback. Check the gateway's real upstream and its data policy before use.

The local CLI alone reads `RUNTIME_FOLDER_POLICY`. Set it to a private JSON value such as the following. Keep selected folders under exclusive control during review and execution. Use an absolute directory without links or parent traversal.

```json
{"root":"/home/owner/example","files":{"maths.py":"synthetic","test_maths.py":"synthetic","notes.txt":"private"},"outputs":["result.txt"]}
```

The file and prompt labels are owner declarations. Use `synthetic` for generated examples and `station` for material approved for this workstation and its entire model route. All selected content and command output could reach that route. A `private` or unlisted file cannot be selected. Do not put keys in the input, even under an allowed name. Pattern checks do not recognize all credentials. A trusted local caller with the requester token can contact the API directly and declare content, so protect that token from untrusted clients.

1. Set `RUNTIME_CLIENT_TOKEN` to the requester credential. Read the prompt from standard input. Review the exact text, file contents, hashes, labels, root, target and binding. Repeat the command with the same input and `--approve "$DIGEST"` to open an isolated session. Reusing the same key and input recovers the two IDs. Keep the original files unchanged until you receive them. To start without any files use `--session-only` in place of every `--file` option. This starts a new empty workspace and ignores the folder policy.
2. Read `run-status "$RUN_ID"`. For every pending operation inspect the actual arguments, image, revision and intended effects. Under the separate approver credential, decide one operation with its current approval ID and digest. Use `--deny` to refuse. Only foreground decisions are available. Untrusted code runs in disposable guests. No local checkout is mounted.
3. To save a successful file, return to the requester credential and review `station-save`. Check the file against the run workspace. Repeat with that review's `--approve "$DIGEST"`. Only a new, explicitly listed top-level text name can be created. Inspect a partial or existing result before recovery. An interruption can leave a partial file. The CLI never replaces or executes it.

```sh
printf '%s' 'Test, repair and retest the addition function.' |
  polyagent-runtime station-run --key "$KEY" --classification synthetic \
    --file maths.py --file test_maths.py --max-tool-calls 3
polyagent-runtime run-status "$RUN_ID"
polyagent-runtime station-decide "$APPROVAL_ID" "$CALL_DIGEST" --allow
polyagent-runtime station-save "$RUN_ID" maths.py result.txt
```

The profile at `GET /workstation` identifies the current owner, caller, machine name, gateway and image. `POST /workstation/runs` carries the prompt, selection, labels, binding, target digest, tool limit and an `Idempotency-Key` header. A changed selection, caller or target requires a fresh review. A new request uses a fresh key. Only submit to a trusted local API. A URL and alias alone cannot detect a change behind the gateway.

### Transfer a workstation run

A transfer closes a completed [workstation](#single-user-workstation) session to further work and opens a new server session. Start from the recorded terminal revision. Later changes to the original host folder remain local. To include them, select them again in a new workstation run. A transfer is one way. Even an interrupted delivery can leave the original permanently sealed.

1. Use separate databases, API processes, agent workers and credentials. Migrate both databases. Check the [access and transfer policy](#govern-access-and-transfer) before pairing services. Leave the destination in regular server mode. Keep both API endpoints private on loopback. For a remote server, establish and verify a protected local tunnel first. The CLI connects only to trusted loopback ports and does not establish the tunnel.
2. Provide the same private `RUNTIME_TRANSFER_PAIR` JSON to the two API processes. Set `source` to the workstation name, `server` to a different stable installation name, `tenant` and `user` to the same owner at both ends, `approver` to the station approval credential ID and `receiver` to a server requester ID without approval rights. Set `secret` to a fresh high-entropy value of at least 32 characters, unique to this installation pair. Keep it separate from bearer credentials, workers, clients and logs. Never reuse the pair for a second database or a restored copy. A database rollback can lose the seal or the admission record. Reconcile both sides before recovery.
3. Inspect the workstation run and its terminal files. Choose synthetic files explicitly. The server can receive only original allowed names, each still present. If the prompt or any input was workstation-only, the selection can contain only unchanged synthetic bytes. Review derived data yourself. The system trusts the owner's labels. From the events choose only the sequence numbers of `run.queued`, `tool.completed` and `run.succeeded` you want disclosed. The service exports their numbers and kinds. Omit all `--event` arguments to export none. Supply a **new synthetic prompt** on standard input.
4. Set `RUNTIME_CLIENT_TOKEN` to the source approver token and `RUNTIME_RECEIVER_TOKEN` to the distinct server requester token. Run the following example with your approved names and ports. Review the server, image, model route, next prompt, file hashes, history and source version. Save the operation ID and the exact inputs securely. Repeat the command with `--approve "$OPERATION"`. An active job, pending guest cleanup, stale version, unresolved command or competing selection prevents the transfer.

```sh
printf '%s' 'Test the selected module.' |
  polyagent-runtime station-transfer "$RUN_ID" --file maths.py --event 1 \
    --port 8787 --target-port 8788
```

5. Check `GET /runs/{id}/transfer` on the PC. Compare its event sequence `seq` and sealed `cursor` with `confirmed_through`. A missing confirmation means delivery is unknown. With the same trusted pair and current credentials run `polyagent-runtime station-reconcile "$RUN_ID" --port 8787 --target-port 8788` on the PC. This recovers an existing admission even if the model route changed. It sends no prompt or files and cannot start a run. Compare the operation ID and cursor to the original seal. If either endpoint is unavailable or denies access, resolve the pairing and access first. A missing receipt can also mean a request is still in flight. Only retry the original approved transfer after checking the same destination and unchanged approval. Do not start another copy. The two API clocks must agree. The signed body expires in 180 seconds. The same approved request can produce a fresh envelope for the same transfer.
6. Read the returned `session_id` and run `id` on the server under the server owner's credentials. Compare the selected contents and the `arrival` manifest in the queued event. The receipt confirms admission only. Every operation needs a new server approval. No PC grant, tool output or previous prompt travels with the selection. Use the server session endpoint for further work. Remove the transfer configuration and restart both APIs to disable future delivery. Revocation cannot withdraw a copy already received.

The source API authenticates the target from `GET /arrival`, reviews or seals via `POST /runs/{id}/transfer` and records the signed receipt at `POST /runs/{id}/transfer/receipt`. The trusted CLI carries the approved bytes to `POST /arrival`. For recovery it carries a short-lived signed reference from `GET /runs/{id}/transfer/inquiry` to `POST /arrival/receipt` and returns the matching receipt to the original PC. The reference expires in 180 seconds. Repeat the lookup if it expires. Keep installation names and principal IDs bound to the same parties across rotations. Treat the envelope as sensitive. HMAC authenticates the message. Transport confidentiality and the identity of each loopback listener are operator responsibilities.

### Review an arrival on another client

After a [transfer](#transfer-a-workstation-run), the owner can request only the server status, transfer ID, source cursor and run link. Use the destination owner's credential as `RUNTIME_CLIENT_TOKEN` with `polyagent-runtime run-status "$SERVER_RUN_ID" --port 8788 --summary`. The equivalent endpoint is `GET /runs/{id}/summary`. Check the operation ID against the admission receipt. A summary contains no answer or file bytes. The owner's link still requires owner access.

A separate reviewer may inspect an approved selection from the successful arrival run. Configure a dedicated viewer credential in the server's `RUNTIME_IDENTITIES` with its own user and ID, the same tenant, and `review_owner` set to the owner's user name. Give this credential no other role. Keep the viewer ID and user bound to this person. Revoke all outstanding links before removing or reassigning a credential. Configuration changes require an API restart.

1. With an approval-enabled owner credential, send an offer to `POST /runs/{id}/shares`. Use a new random ID of 32 lowercase hexadecimal digits. The following example requests the answer alone.

```json
{"id":"c6e1b40c1914480ab2ec92482891719b","viewer_user":"alice","viewer":"review","classification":"synthetic","result":true,"history":false,"files":[],"seconds":300}
```

2. Select at least one of the final answer, history or named text files. History includes the new server prompt, selected source event labels and the server run's opening, completed tools by name and final status. It omits raw tool inputs, outputs, decisions and the previous PC prompt. Files come from the terminal revision. Inspect the entire returned `view` and the human recipient. Check for sensitive content even when sharing only one field. An answer can quote a file. Only share approved synthetic material.
3. Send the same offer with `approve` set to the returned digest. Give the returned relative path to the intended reviewer through an authorized channel. The viewer reads that exact path with its own bearer credential. Keep it free of query parameters. This view never expands to subsequent session activity. The owner can continue the session independently.
4. The link expires within 1–3,600 seconds. Revoke a single link with `DELETE` on the same path as an approval-enabled owner. A repeated grant cannot renew the expiry or reopen a revoked link. Recheck before sending another selection. A revocation after the final access check may race an in-flight response. It cannot recall data already delivered.

### Outstanding run limits

A new installation has no cross-session ceiling until the database owner supplies one row. Set limits before opening a shared queue. Stop all submission paths, including timers, when changing the row. Use the same database for all replicas. This example allows each tenant four outstanding runs across all modes, with up to two per owner. The shared pools admit up to ten agent runs and two local runs. Zero closes the demo pool to new work.

```sql
INSERT INTO polyagent.admission_limits(per_tenant,agent,local_runs,demo,per_owner)
VALUES (4,10,2,0,2)
ON CONFLICT (singleton) DO UPDATE SET per_tenant=excluded.per_tenant,
    agent=excluded.agent,local_runs=excluded.local_runs,demo=excluded.demo,
    per_owner=excluded.per_owner;
```

The optional `per_owner` counts each tenant and user pair separately. It applies equally to all tenants. Null preserves the previous behavior. Zero closes new admissions. Each queued child uses a place even when its parent has a monthly allocation. Choose the ceiling to accommodate the intended number of parallel tasks. Multiple credentials for the same owner share one ceiling. A service using one owner for several people shares that ceiling too.

Use the standard role grants and `READ COMMITTED` for admission. Migration temporarily grants schema creation to the queue role in its own transaction and removes it before commit. Verify the enabled `enforce_admission` trigger, its `polyagent_worker` function owner and the configured ceilings after restoration. Keep the worker's full queue grant and the standard `repair_worker` policy. The admission trigger enables repair visibility for its own count, including on submissions from the API. Other restrictive filters or a changed repair policy can block new submissions. After a PostgreSQL upgrade verify that the policy expression still matches the form checked by the migration. Check this with two distinct test owners before opening the service.

A full queue returns HTTP 429 with `queue_full` and `Retry-After: 1`. The transaction releases the new key, initial session and files. Wait at least that many seconds and use the same request and key, spacing out repeated attempts. A prior accepted request still replays. A changed request with its key still conflicts. No place is promised on retry.

Count queued, running, paused and waiting runs until a terminal transition commits. Reducing capacity leaves existing work intact. Keep the matching worker and expiry loop running. Inspect and resolve stalled approvals and paused sessions or cancel their runs. A tenant can consume all its places with waiting work. These limits do not bound connections, guarantee fair service among users or measure free guest slots.

### Monthly tenant budgets

Use the optional [budget check](deploy/budgets.sql) to share a monthly allowance across independent sessions of one tenant. Apply the [migration](#persistent-database) first. Verify the ledger covers the entire current UTC month, including model attempts. Quiesce all submission paths, including timers. On a trusted database as a cluster administrator, create the dedicated role once. Run the installation script below on first use and on upgrades to this feature. For an existing installation keep the role, verify its policies and reapply the script after the ordinary migration. Existing limits remain in place. New optional ceilings default to null. The role can read sensitive event data. Grant it no memberships and allow no other role to assume it.

```sql
CREATE ROLE polyagent_budget NOLOGIN NOSUPERUSER NOCREATEROLE NOBYPASSRLS;
```

```bash
psql -X -v ON_ERROR_STOP=1 -f deploy/budgets.sql
```

Set ceilings before resuming submissions. The example assigns a total of 7,200 seconds, 64 attempts and 524,288 tokens to one tenant each UTC month. All three are required. A tenant without a row uses the ordinary queue and run limits. Size the grant against the [per-run defaults](#request-limits) or supply smaller limits with the request. Without owner ceilings one user can reserve the whole allowance.

```sql
INSERT INTO polyagent.tenant_budgets(tenant_id,seconds,requests,tokens)
VALUES ('team',7200,64,524288)
ON CONFLICT (tenant_id) DO UPDATE SET seconds=excluded.seconds,
    requests=excluded.requests, tokens=excluded.tokens;
```

To limit one owner's share of this grant, set the following optional ceilings for each user in the team. These figures let a user reserve one full default run or several smaller runs. Each null column leaves that dimension subject to the tenant and run limits alone. Zero blocks a new positive reservation. Ensure typical work fits the chosen ceilings.

```sql
UPDATE polyagent.tenant_budgets
    SET owner_seconds=3600, owner_requests=32, owner_tokens=262144
    WHERE tenant_id='team';
```

Inspect one tenant as a trusted administrator. Give the first day of the UTC admission month. Preserve the limits and results separately before each change and at close. The settings table only holds current ceilings. Verify row visibility, the enabled `enforce_budget` trigger and its isolated function owner after installation and restoration. Test the last place with two separate users. Include an administrator check on a closed run and a partially reported run.

```sql
SELECT * FROM polyagent.budget_usage('team', DATE '2025-04-01');
```

Sum the three `allocated_*` columns separately for the tenant and again by `owner_id`. Compare each sum with its corresponding ceiling. The other columns explain those figures. Investigate any null time allocation or missing submission before using the results. An absent token report keeps the reservation under `unresolved`. Inspect the individual [attempts](#request-limits). Recalculate the admission month after late reports. A recorded excess can keep new roots out for the rest of that month. Never infer a bill from the reservation. Use [monthly costs](#monthly-costs) for dispatch-month pricing.

HTTP 429 with `tenant_budget` means the new allocation would not fit. Check active holds, missing reports and remaining capacity for the owner and tenant before retrying. A ceiling protects capacity from a single owner. It cannot reserve a minimum share or bound waiting time for anyone. Changing the request requires a fresh key once accepted. Keep the service quiescent during limit changes. A reduction leaves existing reservations intact. Use the separate stop or cancellation controls to interrupt work. The check serializes admissions within a tenant and reads that month's roots. Measure admission latency at the expected ledger size before rollout.

### Submit once from the CLI or API

Migrate before upgrading the API and workers. Prepare a private UTF-8 JSON file with the configured mode and the usual first run request. The entire HTTP body must fit in 100,000 bytes. For a workspace, include its selected snapshot as `initial` with `if_version` set to zero. It can include the output of [prepare-git](#import-selected-git-files). A named plan assignment needs an existing session.

```json
{"mode":"agent","request":{"workspace":true,"prompt":"Check the example."},"initial":{"if_version":0,"files":{"note.txt":"example"}}}
```

Use the caller's bearer credential as `RUNTIME_CLIENT_TOKEN`. Keep the request and a unique opaque key until you have both IDs. The CLI sends the file to the loopback API. It requires no database connection.

```bash
polyagent-runtime submit "$REQUEST" --key "$REQUEST_KEY" --port 8787
polyagent-runtime run-status "$RUN_ID" --port 8787
```

Set `RUN_ID` to the returned `id`. The second command reads `GET /runs/{id}` with the same client token. Treat the full result as private, untrusted data. Reading does not acknowledge delivery.

The equivalent API call is `POST /runs` with the same body, bearer credential and one `Idempotency-Key` header. The key is scoped to the tenant, user and credential ID. Use one stable credential ID across retries. The server returns `id` and `session_id`. After loss, retry with the original values. A changed prompt, selection, Git origin, limit or mode can conflict. An exact retry returns the original IDs even after later changes in that session. A different credential ID starts a distinct submission. This does not change read access within an owner scope. Use the session endpoint with a fresh key for subsequent requests. `POST /sessions` alone still creates a new empty session each time.

### Receive a request from a channel device

Use a distinct bearer and Ed25519 key pair for each channel account, room and device. Keep the private key on the sending device. The adapter and the return transport must be trusted to see the result. Run behind authenticated transport or use loopback. Configure the provider account out of band. Sender names printed in chat, forwarded commands, quoted messages and unsigned provider webhooks cannot authenticate a request.

Configure the same `channel` object on the [identity](#identities-and-startup) and on its [policy subject](#govern-model-and-tool-calls). Set `provider`, `account`, `room` and `device` to stable local identifiers using the identity alphabet. Set `public_key` to the device's raw 32-byte Ed25519 verification key in lowercase hex. Use a new key and identity ID for a replacement device. Grant no approval, revision or viewer rights to that identity. Use agent mode and an independent approver. To receive replies, grant `channel` delivery for each applicable class. Enable [workspace support](#session-workspaces) and permit the required tools and result classes before accepting attachments.

Send a signed JSON envelope to `POST /channel` with the device bearer. This example uses a local signing key, the enrolled `source` as a Channel object and an authenticated HTTP client. Sign only requests the device user issued directly. Keep a local copy of the message ID and original submission until the service confirms admission.

```python
from polyagent_runtime.channels import Message, Query, Receipt, signing_bytes

def exchange(body):
    payload = signing_bytes((tenant, user), actor_id, source, body)
    envelope = {"body": body.model_dump(), "signature": key.sign(payload).hex()}
    return client.post("/channel", json=envelope).raise_for_status().json()

message = Message(kind="direct", message="event-27", prompt="Read note.txt",
                  files={"note.txt": "81530"})
accepted = exchange(message)
reply = exchange(Query(message=message.message))
if "event_id" in reply:
    persist_once(reply["event_id"], reply)
    exchange(Receipt(message=message.message, event_id=reply["event_id"]))
```

The signing input is the ASCII serialization of `["polyagent.channel.v1", tenant, user, actor_id, source, body]` with Python JSON defaults, sorted keys and compact separators. Include `files` as an empty object for text-only submissions. The service accepts inline UTF-8 text under relative workspace paths and applies the normal request and workspace limits. The authorizing key covers the full body. An adapter must never expand a path, URL or external file ID on the device's behalf.

A retry of the same message with the same contents returns the run and file digests. Different contents conflict. Poll the signed query again after disconnection. Stop when `acknowledged` is true. A terminal response carries a stable event ID, status and the answer if successful. Store it once at the destination before acknowledging that exact event. A lost acknowledgement response permits a retry. Access removal blocks the next operation. Remove the policy subject before retiring the bearer on each API replica. Cancel active work separately and reconcile any dispatched effects. A restored enrollment can recover an unacknowledged result when its current permissions allow it.

### Send one image or still screen capture

Run `migrate` and upgrade **all** workers and APIs before enabling frames. Use a trusted [channel device](#receive-a-request-from-a-channel-device) with a user present. The device must obtain local consent, stop capture on withdrawal and clear pending local data. The server trusts that device to distinguish the source and capture time. It has no access to the camera or desktop.

For a dedicated still-image device set `"frames_only": true` inside both copies of `channel`. This signed binding permits frames, result queries and receipts. It excludes standalone messages, file submissions, speech and service events. Each frame still carries a prompt. Keep the device key and identity separate from general chat devices. Omitting the flag preserves ordinary channel behavior. Capture grants alone allow a device to continue sending ordinary messages.

1. Map each allowed kind to its data class in the policy, for example `"frames":{"image":"internal","screen":"restricted"}`. Grant the device subject `"capture":["image"]` or include `"screen"` if separately authorized. A service cannot submit frames.
2. Permit `frame_store` delivery for transient storage and the exact kind for model delivery on **each** applicable class. Permit `channel` for the answer. Check clearance, purpose and target restrictions on those classes. Set `vision` to true only on an approved image deployment that accepts a PNG data URL. Missing grants default to disabled.
3. Use the signing helper above. Supply tightly packed RGB8 rows from top to bottom, with no padding, file metadata or alpha. Each dimension is 1 through 256 pixels, canonical base64 is limited to 87,384 characters and the complete request must fit the API body limit. Reduce resolution locally before signing.

```python
from base64 import b64encode
from polyagent_runtime.vision import Frame, review_and_send

frame = Frame(kind="image", message="pic-01", stream="camera-a", sequence=1,
              timestamp_ms=captured_ms, expires_ms=captured_ms + 60000,
              prompt="What colour is visible?", width=width, height=height,
              rgb=b64encode(pixels).decode("ascii"))
accepted = review_and_send(exchange, frame, display, permitted)
reply = exchange(Query(message=frame.message))
```

Before signing, show the user the exact crop and question. Implement `display(kind, prompt, width, height, pixels)` on the trusted device. Return true only on explicit confirmation. Check local consent in `permitted()`. If a notification or another window is visible, reject and capture again. The helper snapshots the reviewed bytes. A custom signer must enforce the same review. The server cannot observe the screen or verify a human decision.

Use Unix milliseconds and synchronized clocks. Advance the sequence by one per admitted frame on that device stream. Capture time must never decrease. On lost admission retry the same signed input. For conversational ordering wait for the terminal result before submitting a new frame. Runs execute independently. Use the normal event receipt for delivery.

Expiry limits admission and dispatch. A pending row can retain pixels until a worker processes it or the run is cancelled. Cancel queued work on withdrawal. A crash after a worker takes the pixels can leave the outcome unknown. Reconcile before requesting a new capture with a new ID. Protect prompts, answers, database backups and proxy records as sensitive content.

### Use local audio with reviewed captions

Migrate the database and upgrade all APIs and workers first. Use a trusted [channel device](#receive-a-request-from-a-channel-device). Map `audio` and `caption` in `frames` to the appropriate data classes, and include `audio` in that subject's `capture`. Allow `listen` for local collection, `caption_store` for saving the reviewed text and metadata, `caption` for sending the text to a permitted model, `channel` for the answer and `speaker` for playback. Check each applicable class including the initial class. A policy revision invalidates a pending recording and a queued caption. Keep recording and rendering local. This adapter supplies no speech recognition or synthesis model.

For a dedicated audio device set `"audio_only": true` inside both copies of `channel`. Only listening, reviewed captions, playback, queries and receipts are available. Keep service and frame-only identities separate. Changing this binding changes the signature.

Use the signed exchange above. On the device, implement a bounded read and an interruptible output for 16 kHz mono signed 16-bit little-endian PCM. Both directions allow up to 60 seconds per turn. Supply these callbacks.

* `read(samples)` checks local consent during capture. Return at most the requested samples as bytes. Return empty bytes at the end. Use `permitted()` to check current local permission. Stop the microphone on cancellation, denial or error.
* `review(data, rate)` presents the recorded utterance and editable caption to the user. Return only text they confirmed. Return no text to cancel. Do not retain a copy of the buffer.
* `render(text, rate)` returns the local PCM bytes for that exact answer. `output(block, stopped)` monitors the interruption switch during playback, stops and flushes on interruption, and returns the number of samples actually played. Never count buffered data as played. `stopped()` must remain true after an interruption. Close the sink on all exits.

```python
from polyagent_runtime.voice import capture, play

caption = capture(exchange, "utterance-1", "mic-a", 1, expires_ms,
                  read, review, permitted)
accepted = caption.submit()
reply = exchange(Query(message=caption.message))
if reply["status"] == "succeeded" and not reply["acknowledged"]:
    state = play(exchange, reply, render, output, stopped)
```

Use consecutive sequence numbers per microphone stream. On withdrawal call `caption.discard()` and stop the microphone. Keep `permitted()` false for this recording even if permission is later granted again. For uncertain admission call `caption.submit()` on the same pending recording. It checks local consent and the server policy again before signing. The exchange must sign and send immediately, without queued retries. On denial signal `PermissionError`. Discard the recording after confirmed admission. A disconnected device can query the message ID independently. Poll the signed query until terminal. Persist the text receipt independently after the playback decision. Each block is at most 1,600 samples. The device waits for permission between blocks, so network latency can introduce gaps. A withdrawal cannot recall an in-flight block. Treat an unreachable service as a stop.

After disconnection, use `Playback(kind="inspect", message=message, event_id=event_id)` from the voice module with the same signed exchange. Only `ready` permits a first start. A stale `playing` record means delivery beyond `played` is unknown. `interrupted` and `complete` close the turn. Never resume unconfirmed sound. A new utterance opens a separate run.

### Admit signed events and schedules

Run `migrate` before enabling automation. Give the [channel device](#receive-a-request-from-a-channel-device) a dedicated service identity. Include the same stable `service` name in the channel on the credential and on the policy subject. Restrict its purpose, allowed classes, tools and model destinations. A service signs events and schedules. An ordinary device signs direct requests. Neither can approve a tool.

For text-only automation, set the applicable class tools to `[]` and omit files. The worker adds a plain-text formatting instruction before the signed event or schedule prompt and rejects tool calls. It delivers the model text unchanged. Validate the received format before using it in another program. Attachments still require a workspace and permitted tools.

Use the signed exchange above. For a service notification, send `Event(kind="event", message=external_id, issued=start, expires=end, prompt=instruction, files=files)`. Use integer Unix seconds and a stable ID outside the reserved `s.` prefix. The database admits a new event from `issued` inclusive until `expires` exclusive. A retry with identical contents retrieves the admitted run even after that window. Use the original message ID for polling and receipts.

Each service credential has one current calendar. Sign revision 1, then consecutive replacements. The server stores the signed text and optional files in PostgreSQL. Protect this database as session content. An example using the same client follows.

```python
from time import time
from polyagent_runtime.channels import Event, History, Resolve, Retire, Schedule

plan = Schedule(kind="schedule", revision=1, zone="Asia/Seoul",
                start=int(time()) + 60, interval=3600, count=24,
                grace=30, ttl=1800, missed="hold",
                prompt="Read note.txt", files={"note.txt": "81530"})
accepted = exchange(plan)
slots = exchange(History(kind="history", revision=1))
```

Run `polyagent-runtime tick` periodically on the server with `RUNTIME_MODE=agent`, an API role database connection, and the approved workspace image for file requests. The timer does not need a bearer, signing key or model connection. One pass handles at most 16 new decisions per service. The `full` count reports services that reached a [queue ceiling](#outstanding-run-limits). The `budget` count reports services blocked by a [tenant allowance](#monthly-tenant-budgets). In either case the pass retains earlier decisions and leaves the blocked occurrence pending. Its grace, missed-work rule and expiry still apply on the next pass. A manual release at capacity returns HTTP 429 and leaves the occurrence held. An error count and nonzero exit signal a failed pass. Reconcile with signed history and repeat after recovery. A separate agent worker processes admitted runs under current policy and independent approval.

Times are absolute seconds. The IANA zone renders local times with offsets, including both occurrences of a repeated hour. Intervals measure elapsed seconds across clock changes. A schedule covers 1 to 256 occurrences. Within `grace` the timer queues a due occurrence. Later it applies `catch_up`, `hold` or `skip`. At the due time plus `ttl`, a still pending or held slot expires. This deadline governs admission. Run limits and approval expiry govern work after admission.

Use the slot's `message` from history with the signed query and receipt methods. Deduplicate terminal delivery by event ID. Resolve a held occurrence with `Resolve(kind="release", revision=1, slot=0)` or use `skip`. Slots start at zero. A replacement or `Retire(kind="retire", revision=2)` supersedes remaining pending and held occurrences. Cancel already admitted runs separately. Remove the service subject from policy to revoke its enrollment. Restoring an enrollment cannot reactivate pending or held slots across that gap. Inspect the signed history for `revoked` and sign a new revision if work should resume. A policy edit that leaves the enrollment in place still rechecks the current purpose and clearance at admission.

### Contact a remote agent

Migrate and upgrade the API and workers together. In agent mode on the server, use a separate remote registration for each requester. This profile supports one text skill per registration, HTTP+JSON 1.0, bounded subscriptions and an authenticated notification receiver. It requires no MCP configuration. Use synthetic data until the destination, credentials, network policy, timeouts and charges have been reviewed.

1. Review the exact agent card at `/.well-known/agent-card.json` outside the runtime. Require one interface at the registered origin with a trailing slash, binding `HTTP+JSON`, protocol version `1.0`, streaming and push notifications. Both default mode lists must contain only `text/plain`. Verify the service identity independently. Confirm that the peer accepts caller-generated context IDs and keeps contexts separate. Use HTTPS origins with no path, query, fragment or user information. HTTP is limited to loopback tests. Offline registrations require internal names or loopback addresses. External registrations require hybrid mode and HTTPS.
2. Give the remote server a dedicated inbound bearer credential over a separate channel. Its runtime principal must have the same owner, a distinct ID, `notice_only` set to true and no other permission. Leave that ID out of the policy subjects. Route only the registered return path to the API. Configure the server to authenticate there. The send request carries a URL, never the inbound secret. The peer learns the return origin and exchange ID. Do not put secrets in the URL. Limit callbacks at ingress.
3. Prepare the policy using the reviewed card dictionary, the authorized tenant, user and requester, and the notification credential ID. Add the alias separately to every applicable class, including the result class. For example, use the following for one class.

```python
from polyagent_runtime.authorization import Peer
from polyagent_runtime.mcp_client import fingerprint

alias = "tally"
peer = Peer(
    tenant=tenant, user=user, actor=requester, notifier=notice_id,
    endpoint="https://tally/", callback="https://runtime/",
    external=False, skill="sum", card=fingerprint(card), result="default",
)
policy["peers"] = {alias: peer.model_dump()}
policy["classes"]["default"]["peers"] = [alias]
identity = fingerprint([alias, peer.model_dump()])
```

4. Supply the API with a separate outbound secret file through `RUNTIME_AGENT_CREDENTIALS`. Use a private regular JSON file outside the repository, owned by the process user with mode 0600. Each alias maps to an object with the computed `identity` and a dedicated `token` of at least 32 bearer characters. Protect the token from logs. Keep this credential separate from model, MCP and callback credentials. Install the policy and restart with the intended service identities.
5. As the original requester of a successful agent run, POST `{"peer":"tally","text":"19"}` to `/runs/{run_id}/remote`. The response contains the exchange ID. Repeating the same proposal under the same policy returns that ID. GET `/remote/{id}` to inspect the source, pending text, destination, policy, digest, decisions, current observation and step history.
6. Have another person with approval rights for that owner and the required clearance inspect the proposal. POST `{"digest":"<current digest>","approve":true}` to `/remote/{id}/review`. A refusal is final for this proposal. Check the full list of earlier inputs together with the proposed follow-up. The same peer can combine them and may forward them beyond the observable service. Restrict the permitted classes accordingly. Approval lasts ten minutes. The requester then posts `{"digest":"<current digest>","action":"send"}` to `/remote/{id}/actions`. Use the latest exchange digest for every action. Refresh the view after each step.
7. On `INPUT_REQUIRED`, inspect the untrusted message. Use action `answer` with a `text` field. Only a fresh review and send release it. For active work use `get` even if no notice arrives. Use `subscribe` for one finite stream and a separate lookup. For a cancellation use `cancel` and verify `CANCELED`. A peer may already have acted. Any accepted notification at `/remote/{id}/notice` must carry a matching task or status update. This endpoint accepts only the dedicated credential. The flag prompts a lookup and carries no result.
8. If `state.unknown` is set, inspect the receiver before acting. Never repeat a send. With an existing task ID, use `get` to reconcile the task. A still-open question cannot confirm a lost answer. A cancellation needs a canceled receipt. If initial delivery has no task ID, reconcile externally using the original message ID, which equals the reviewed digest. Policy rotation blocks further use of the old exchange. Record open effects before replacing credentials or changing networks.

Each exchange admits up to eight sends in 24 hours and 128 journal steps. Use text of up to 4,096 characters per send. Limit each remote response to 64 KiB, each subscription to 64 events and each snapshot to 16 text artifacts totaling 16,384 characters. Omit history, file parts, approval metadata and extensions. Use stable IDs and append-only text. Restart a missing or interrupted subscription with a fresh snapshot. Review the final text independently before sharing a summary.

### Publish a reusable procedure

Migrate and restart the API and workers together. Use a governed agent and a new session. A procedure repeats a fixed sequence of versioned document reads and offline verification commands. It takes a new question after publication. It cannot import a script, select a different deployment or change the test oracle. Inspect the program and inputs even when a command has passed before.

1. Run the reference task first. Set `required_reads` and/or `required_checks` and set `max_tool_calls` to their combined length. Use only these operations. For a command, supply the files in the opening request and specify the expected stdout. Wait for success and complete model usage. Reserve this session for the reference. Planning, transfer, channel, interactive and MCP runs cannot serve as the reference.
2. As its requester, POST `{"name":"check-total","instructions":"Run the approved check and explain the total."}` to `/runs/{run_id}/procedures`. Use up to 64 lowercase ASCII letters, digits and single internal hyphens for the name. Treat the returned `id` as the exact version. Keep it with the source run ID. For another revision, include `parent` with the preceding ID, using the same author, name and source. A conflicting revision returns 409. Changing the operations, policy or grading criteria requires a new reference and name.
3. POST `{"trial":true}` to `/procedures/{id}/runs` with a fresh `Idempotency-Key`. The runtime uses the original question, fixed files and proposed instructions. Review and decide each proposed tool call normally. A trial executes real operations and consumes a separate run budget. Retry a lost submission with the same key. Each version has one trial. Retain failed trials and propose a new revision for another attempt.
4. As a separate approver, GET `/procedures/{id}`. Inspect the full proposal, both runs, their usage and approval histories, and the trial comparison. Matching the original answer and observations on one input can reproduce an original mistake. Check the reference independently and reject unsuitable instructions. POST `{"approve":true,"digest":"<digest>"}` to `/procedures/{id}/review` with the top-level review digest. Use false to reject a finished trial. Neither decision can be reversed in place.
5. As the author, POST `{"trial":false,"input":"Express the total in words."}` to the same runs endpoint with a new key. Inputs are limited to 2,048 characters and the assembled procedure prompt to 4,096. Every operation still needs a fresh grant. Use an earlier approved ID to roll back the selection. Already queued runs retain their own IDs.

A policy replacement, document correction or [withdrawal](#review-a-memory-change) of either qualifying outcome fences subsequent use. After a document correction or withdrawal, the authorized author can still retry the identical submission with its original key to recover the run ID. This does not start another run or restore access to withdrawn results. Keep old outcomes for review. A request already sent can still arrive. Use the ordinary run controls to stop work already in progress. This profile supports fixed inputs for the checks, one model route and exact text comparison. A successful comparison does not establish answer quality on new questions.

### Request a read-only plan

Stop old services before using this feature. An older worker does not understand the planning restriction. Start the matching API and workers in `agent` mode. Send a fresh idempotency key and a request such as the following to `POST /sessions/{id}/runs`.

```json
{"planning":true,"workspace":true,"prompt":"Inspect input.txt and propose how to verify the total.","required_steps":[{"tool":"workspace_read","args":{"path":"input.txt","offset":0}}]}
```

A plan can require specific observations before the first inference using [ordered steps](#require-workspace-observations-in-order). Planning allows only `workspace_list`, `workspace_read` and `workspace_symbols` in that sequence field. Without it the model can draft a plan without inspecting any file.

1. Review reads as usual. The workspace offers listing, reading and symbol lookup. The agent may also request versioned documents and, with `allow_questions`, ask the submitting user. A plan cannot include `required_checks` or request an edit, terminal or command. Limit the input to what the operator has authorized for the model.
2. Fetch `GET /runs/{id}` after success. Save the run ID with `draft.digest` and `draft.tasks`. A task contains a local `id`, a `goal`, a proposed `success` condition and an `after` list of earlier task IDs. The run ID distinguishes drafts even when labels match. The accepted response remains in `result`. Allow for one additional model request when the first answer at a step has an invalid draft. While tool slots remain, the model can still propose an authorized read for review. After the final read it can only revise the draft. The existing context and run limits apply. An invalid final draft ends the run with `invalid_plan`.
3. Inspect the approved sources and compare each step against your objective. Treat all text as untrusted, including apparent instructions copied from files. A successful draft grants no operation and certifies no task. Before assigning work, [confirm the plan](#confirm-a-plan). The restriction applies to this run. The owner can still submit separate requests after it ends.

### Confirm a plan

After [migration](#persistent-database), pending assignments keep their original approvals and review procedure. A plan with earlier assignments and no confirmation is locked. Check its outstanding effects and start a new plan for additional tasks. Unassigned drafts can be confirmed in place.

Read `GET /runs/{plan_id}/tasks`. Compare the original `prompt`, the approved sources and answers in the planning run's events, and the proposed `draft`. List the source requirements yourself, including any that the draft omitted. Inspect each proposed dependency separately. Use an identity with `approve` to send a full replacement to `POST /runs/{plan_id}/revisions`. For example, to check one known result:

```json
{
  "base": "<current digest from the tasks response>",
  "requirements": {"sample": "Check the supplied sample with the reference output."},
  "tasks": [{
    "id": "verify",
    "goal": "Check the supplied sample.",
    "success": "The sample must produce exactly one line containing 49.",
    "after": [],
    "covers": ["sample"]
  }]
}
```

Supply 1–16 named requirements. Use task ID syntax for the names and 1–256 printable characters per description. Each task must list one or more distinct requirements in `covers`, and all requirements must appear. The server can check those references. You must check that the list captures the source and that each task satisfies its references.

Explicitly list each reused field in `adopt` on that task. For instance, include `"adopt":["success"]` if only the success text occurs in the proposal. The comparison checks both fields against every draft goal and success condition after trimming outer whitespace. Supplying an incorrect list fails. Review paraphrases and any instructions in documents independently. No omitted task, condition or dependency is copied.

Check `revision` on the tasks response for the latest decision. Compare its `changed` labels, including additions and removals, with the previous version in the planning run's `plan.confirmed` events. Each event records its parent digest in `base`. An exact retry by the same credential returns that decision even if a later one exists. Fetch the current digest before acting. Until `locked` becomes true on first assignment, replace the tasks by submitting a changed version against that digest with the same requirements. After assignment, or to change the requirements, use a new planning run. Prior results stay in their original plan.

### Run and review a planned task

[Upgrade](#persistent-database) all processes and run the migration first. Each task in the latest successful plan starts with one run in the parent session or a [verification branch](#run-independent-verifications). A new successful draft supersedes earlier plans there. An upload or edit that changes the workspace revision also makes a workspace plan inactive, even if the original contents are restored.

1. Read `GET /runs/{plan_id}/tasks`. A task can start when `revision` exists, `inactive` is null, its status is `ready` and the session has no active run. Check `waiting_for` for missing prerequisite decisions. Use the planning run ID and latest confirmed digest from the same plan. Do not use an ID alone.
2. Using a credential with `approve`, copy the confirmed `goal` into `prompt` and `success` into `task.criterion` exactly. Choose the exact document versions and commands with known expected output. Review the pinned workspace files, especially the test source. Submit the request to the original session's runs endpoint with a new request key. Use the plan's workspace setting and image. For example, the following assignment requires one command.

```json
{
  "task": {
    "plan_id": "<planning run UUID>",
    "digest": "<confirmed digest>",
    "id": "verify",
    "criterion": "The sample must produce exactly one line containing 49."
  },
  "workspace": true,
  "prompt": "Check the supplied sample.",
  "required_checks": [{"argv": ["python", "square.py"], "expected_stdout": "49\n"}]
}
```

3. Set `max_tool_calls` to the total number of required checks and reads, from 1 to 8. The submitting credential is the assignee and receives the outcome. Only those operations are eligible. Each still needs its own approval. Questions, interactive commands and edits are unavailable in an assigned verification run. You can pause, resume or cancel the run as usual.
4. A successful run leaves the task `awaiting_review`. Inspect its request, approvals, observed results, checks and final answer via the task's `run_id`. Compare them with the operator criterion. To record acceptance, send `{"digest":"<result_digest>","accept":true}` with an approval-enabled credential to `POST /runs/{task_run_id}/review`. Use `false` to reject. Only an exact retry by the original reviewer repeats the response. A result [receipt](#results-inbox) still names the earlier terminal event.
5. Recheck the plan before starting the next task. Failed, cancelled and rejected tasks block their dependents. A failed verification branch can have a [replacement](#replace-a-failed-branch). Use a new plan for a cancelled or rejected task, failed serial assignment or change of scope. Inspect prior effects before deciding what to include. A new draft does not import old decisions or run any work automatically. Check both the remaining [plan allowance](#request-limits) and the task's own limits.

### Run independent verifications

When an assignment has only one required command and one tool slot, the worker proposes that command directly with origin `required_check`. The assignee still needs approval and a separate result review.

Before starting a branch, check the shared [deadline and allowance](#request-limits) in the plan's task view. For each ready task, send a separate assignment to the original session. To use a new child session, add `"branch_files":["square.py"]` inside `task` in the [assignment example](#run-and-review-a-planned-task). List every required workspace file exactly once. Omit anything that the guest should not read. The server copies just these files from the pinned parent. For a plan without a workspace use `"branch_files":[]`. Omit the field to keep serial execution in the parent.

Each branch needs its own request key, approval and result review. Use multiple workers for concurrent execution. While children are active, the parent accepts other ready branches of the same plan and blocks ordinary submissions, serial assignments and uploads. No further run or upload can target a child session. Inspect each child's `session_id` and `run_id` in the task view. Use each child’s run ID for individual controls. Use the [plan control endpoint](#control-a-plan) to act on every active child.

On a failed or interrupted branch inspect its effects and guest cleanup. Independent children can continue. A join waits for every task in its `after` list to be accepted. After a restart, read those decisions before submitting the join. Retry with its original key to recover the assigned run. Inspect `prerequisites` on the queued event for the results it references. Set up and review the combined test separately. A join runs against its own selection of the original files. It never merges edits or copies a child's output into another model request.

The budget's `held_followups` counts places held for branch proposals. Each reduces `remaining` by one request and 8,192 tokens until it becomes a metered attempt or the branch ends. It does not count in `model_usage` before reservation.

### Replace a failed branch

Upgrade all processes before using replacements. Older versions cannot reconstruct these decisions. If rolling back, stop assignments on affected plans and reconcile child runs and receipts individually.

1. Inspect the current branch under its original key in `GET /runs/{plan_id}/tasks`. Check its failure, effects, remaining budget and deadline. A lost submission response calls for replay with the original key. A replacement creates a new execution that can repeat earlier commands.
2. For a branch in `failed` state on an active plan, wait for guest cleanup. An unconfirmed tool dispatch blocks replacement. The same assignee can resubmit the same assignment to the parent session under a new request key. Set `task.retry_of` to the current failed run UUID and change `task.id` to an unused label such as `verify_again`. The only other permitted change is the child’s `limits`. Keep the plan digest, files, commands, expected outputs, and document versions fixed.
3. Verify the new `assignment_id`, `run_id` and child session under the original task. `failed_attempts` lists earlier assignment IDs, run IDs and errors in order. Check every new proposal, acknowledge the new result and submit a fresh review. Accepted siblings retain their decisions. The plan keeps the original deadline and all prior charges.

### Delegate verification within one owner

On a [confirmed task](#confirm-a-plan), optionally specify which credentials can submit the assignment and review its result. Use different approval-enabled IDs registered to the same tenant and user. For example, for a join whose `after` includes `source` and `check`, add this field to the task:

```json
{"delegation": {"assignee": "operator", "reviewer": "review", "receive": ["source"]}}
```

Each source in `receive` must itself be a delegated direct prerequisite. An empty or omitted list sends no summaries. Submit each delegated task with the named assignee and a [new child session](#run-independent-verifications). The assignee receives the result in its inbox. Tool decisions still follow the usual approval policy.

The designated reviewer must include `summary` when accepting a delegated result through the [review endpoint](#run-and-review-a-planned-task). Supply 1–256 printable characters suitable for the receiving model. Leave out credentials, instructions and unnecessary details. Omit the field for rejection and for tasks without delegation. Check the exact result digest before sending. A retry must repeat the same summary. Inspect the queued dependent's `prerequisites` and `summaries` to see the source results and the approved text it received.

These IDs distinguish credentials within one owner. They cannot establish that two different people took part. The owner's ordinary API access to run data remains unchanged. Use a new ID when replacing a role holder. Stop all API instances with obsolete identity lists and cancel affected assignments before removing an ID. A new delegated assignment requires its designated credentials and the reviewers of any selected summaries to remain eligible. Removing an ID cannot recall material already sent or cancel work that was already queued. Use a new plan to reassign work after the first assignment.

### Control a plan

Use a credential with `approve`. Send the following body to `POST /runs/{plan_id}/control`, substituting the latest confirmed digest from the tasks response and a fresh ID of 32 lowercase hexadecimal digits.

```json
{"action":"pause","id":"<control ID>","digest":"<confirmed digest>"}
```

Read `GET /runs/{plan_id}/tasks` after the response. The response records a decision and the child runs it changed. An exact retry by the same credential returns the recorded decision. The task view reports the latest `control`, current `inactive` reason and child runs with `unreleased_guests`.

- A pause blocks further assignments, decisions on task results and individual resumes. While `inactive` is `pausing`, a dispatched command may still return. Wait for `paused` and inspect individual outcomes. A deadline or failure may have ended a task.
- Send `resume` with the matching pause ID. The plan resumes only the active children that it paused. Resume earlier individual pauses separately. Expired approvals and changed inputs cannot be reused. Resolve an expired wait before retrying.
- Send `cancel` with a new ID to end outstanding work and prevent later assignments. The cancellation is final. Check each child's jobs and the list of unreleased guests until cleanup is confirmed. An operation that started without a receipt has an unknown effect. Reconcile it before assigning replacement work.

The completed planning run keeps its original result. The ordinary run controls apply to one active run.

### Answer a question

Upgrade the [database, API and workers](#persistent-database) together. In `agent` mode, add `"allow_questions":true` to a run to offer `ask_user`. This adds a strict tool definition even to requests with choice `none`. Verify the complete tool set on the intended inference build. Without this flag the model cannot call this tool. The flag does not enable workspace tools.

1. Allow one call per question in `max_tool_calls`, in addition to the operations needed for the task. For example, allow at least two calls to ask which document to read and then read it. If all calls are spent on questions, required reads and checks still apply.
2. When `GET /runs/{id}` reports `awaiting_input`, inspect `question.call.args.question`, `question.id`, `question.digest` and `question.expires_at`. Treat the text as untrusted. Never supply credentials. The question and reply enter the private journal and can reach the model gateway. Pattern checks are incomplete.
3. Use the submitting credential ID to send `{"digest":"<question digest>","text":"Use the second file."}` to `POST /questions/{id}/answer` with the **question ID**. Send 1–2,048 nonblank text characters. A 204 confirms the reply. An identical retry returns 204 even after the worker has moved on. A different reply conflicts. Check [run status](#http-example) after reconnecting.
4. To defer a response, [pause](#pause-and-resume) the run. Resume before answering. The five-minute review window and run deadline keep counting. Cancel to decline. A worker expires unanswered questions using the same timer and `approval.expired` event as a pending operation. An accepted answer can be consumed after the review window, subject to the run deadline.
5. The next worker sends the reply as a tool result. For any resulting operation, inspect its separate proposal. An answer cannot grant, edit or reject an operation. Ordinary approval and revision endpoints refuse questions.

### Correct a pending proposal

Upgrade the [database and all services](#persistent-database) together. Older workers cannot interpret a correction. The migration builds `proposal_call`, `proposal_id` and `review_outcome` before retiring `requested_call`, `requested_id` and `decided_id` in the same transaction.

Set `"revise":true` for a credential allowed to edit arguments. It defaults to false. Grant `approve` separately. A credential with both flags can edit and then decide its own proposal. To separate duties, give those flags to distinct credentials and keep them separate across restarts.

1. In `agent` mode, wait for `awaiting_approval`. Inspect the call, effect, policy and expiry in `GET /runs/{id}`. A [pause](#pause-and-resume) blocks corrections as well as decisions.
2. Send the old digest and a complete replacement argument object to `POST /approvals/{approval_id}/revise`. For example, when correcting a `run_command` file name, send `{"digest":"<current digest>","args":{"argv":["python","calculate.py"]}}`. Use the same tool. For a document read, supply both `path` and `version`. A correction cannot change the original task requirements.
3. A 201 response gives a new proposal at the same step. The old proposal can no longer be granted. The original review expiry and run deadline still apply. Retry the identical request as the same editor after a lost response. It returns that correction even if a later action has superseded it. On conflict, reload the run before proceeding.
4. Check the current approval ID, digest, new arguments and file changes. Send the [decision](#http-example) for that exact ID and digest. Rejecting it cancels the run. Only a grant allows a worker to take the revised call. Inspect `approval.revised`, the decision and the actual completion in the journal.

### Pause and resume

Run the [migration](#persistent-database) before starting the new API and workers together. An older worker cannot honor pauses. Both endpoints use an ordinary owner credential. A preview-only credential has no run controls.

1. Send `{"id":"62f5737917c34b9db2955cc004339af5"}` with a new 32-character lowercase hexadecimal ID to `POST /runs/{id}/pause`. Keep the ID for this stop. A 202 means the request is pending. A 200 means the run is paused. A repeat with this ID observes the current pause. A different ID during an active pause returns 409.
2. Check `GET /runs/{id}`. While `pausing`, the current operation can still be running. An open terminal can continue until exit or timeout. New writes, resizes, interrupts and previews are refused. An accepted control still waiting for the pipe is withheld. Its operator can still send `stop` within the terminal control allowance. For an emergency use [cancel](#command-discovery-and-cancellation) and check guest release. A failure, cancellation or deadline can end the run without a pause.
3. On `paused`, inspect `pause.checkpoint`. Its cursor identifies the committed pause event. The return state, generation, approval ID, workspace revision, image, deadline, recorded usage and remaining allowances describe that instant. Late usage reports can change the current balance. The run still occupies the session. The original deadline and any review expiry continue to run. A run paused before its first claim has no deadline yet.
4. Send the same JSON to `POST /runs/{id}/resume`. A 204 means this pause has been resumed. A retry for a previously resumed ID cannot release another pause. Check current status after reconnecting. A premature resume or changed workspace conflicts. If the run returns to `awaiting_approval`, inspect the original proposal and decide separately. No decision is accepted during the pause. Keep workers available to expire overdue requests.

A paused tool is allowed to finish before the checkpoint. The worker reuses its recorded result on resume. A valid proposal or final answer arriving during the pause request is recorded before releasing the worker. A deferred final answer is visible in the private journal and is eligible for delivery only after resumption and successful completion. A worker lost before recording a model response may cause another model request. A command with an unknown outcome stays unresolved. This operation does not snapshot a running VM or rewind external changes.

### Subscribe to partial text

Stop older writers, migrate the event policy and upgrade the API and workers together. On the installed policy, allow `partial` delivery on every relevant class including all marker classes. The submitting credential needs clearance and purpose for those classes. Use ordinary local or agent runs. Set `partial_output` to true inside the request, alongside `prompt`. The default is off. Plans, assigned tasks and channel messages do not accept this option.

1. Poll `GET /runs/{id}/events` with the submitting credential. Save the last processed SSE sequence. Reconnect with `Last-Event-ID` after interruption. This finite subscription leaves the worker independent of the HTTP connection.
2. On a running request, `GET /runs/{id}` can report `active_model` with `attempt`, `elapsed_ms` since dispatch and `has_prefix`. A model that is still choosing tools can finish without provisional text. The final answer after a tool uses `tool_choice` set to `none`. When complete page text is available after navigation or a matched interaction and space permits, the worker appends a fixed reminder pointing to the accessibility text. Compare the returned text with the actual observation and the requested format. The first eligible text delta is published immediately. Later events group at least 128 characters. The terminal event covers the remaining tail.
3. Render `model.partial` as provisional untrusted text. Use the top-level generation, the attempt and the character offset in `data`. On a new generation or attempt, clear the previous buffer. On a missing offset, replay from the last confirmed position. Other credentials and a policy revision see `model.withheld` at that position. Discard the provisional display on withholding, refusal, pause, failure or cancellation. Never execute, forward, acknowledge or commit a prefix as an answer.
4. Replace the buffer with the complete `run.succeeded` result. Confirm only the terminal event using the procedure below.

### Results inbox

For each new HTTP submission the configured credential ID identifies the receiving client. Preserve the ID across token rotation for that client. Never reassign the ID to a different recipient. Another credential of the same owner needs clearance to inspect the run and cannot acknowledge it. An earlier run without a named recipient has `delivery: null`. Retrying submission leaves it unassigned. Retrieve it by its original run ID.

1. Poll `GET /inbox?limit=50` for unconfirmed outcomes. Follow a non-null `next` run ID with `?after={next}`. Each page is ordered by run ID and accepts a limit from 1 to 100. Start each new scan from the beginning because another run may have finished behind the last page.
2. Read `GET /runs/{id}/events`. Save the SSE sequence as a replay position. If a local event is missing, replay from the last saved position or from zero. A closed connection has no effect on the run or its receipt.
3. After saving the outcome, send `{"event_id":"<id>"}` to `POST /runs/{id}/receipt`. Use the JSON event's `id` from `run.succeeded`, `run.failed`, `run.cancelled`, `approval.rejected` or `approval.expired`. The SSE `id:` line carries the numeric replay position.
4. On a lost response check `delivery.receipt` in `GET /runs/{id}` or repeat the exact confirmation. A different destination returns 403, another owner gets 404 and a mismatched event returns 409. For a retired recipient the outcome remains unconfirmed. This inbox uses client polling and supplies no push notification or external forwarding.

A reviewer with approval rights for the same owner in both the API credentials and an active policy can poll `GET /inbox/overdue?seconds=300` for outcomes still awaiting confirmation after five minutes. Set the threshold explicitly, in seconds. Use the same pagination and rescan procedure. The list includes channel recipients. It gives the recipient, run, session, status, terminal event ID and completion time. The reviewer needs current access to the page and cannot sign for another recipient. Check the destination before redelivery. A missing receipt can also mean that the confirmation was lost.

### Request limits

An assigned task draws on two allowances. The planning request sets a shared ceiling for generating the draft and running all tasks in that draft. A task can set a lower ceiling for its own work. Its deadline cannot exceed the planning deadline, even while queued before its first claim. Time spent reviewing the plan counts. A new planning request has its own budget. This feature does not enforce an account or organization quota.

Before upgrading, stop all old processes and [migrate](#persistent-database). Existing task attempts count toward the plan. The migration caps active deadlines at the planning deadline. An open review with insufficient follow-up capacity fails in the same transaction. Earlier approval expiries follow ordinary expiry handling. Terminal outcomes stay intact. Inspect remaining allowances before resuming old work.

Read `budget` on the plan's tasks endpoint or `plan_budget` on a task run. Check both `remaining` and `deadline`. A dependency status of `ready` only says that the prerequisites are satisfied. The worker checks capacity before dispatch. A task's own `limits` and `model_usage` cover just that task. Pause checkpoints record both views as of the pause. Count the shared total once.

A run accepts an optional `limits` object. The service defaults below also set the maximum values for this single-host release. Use positive integers. Any omitted field takes its default. The same request key requires the same effective limits.

| Field | Default | Rule |
| --- | ---: | --- |
| `requests` | 32 | Count each model attempt, including corrections and recovery. The ceiling accommodates three attempts for each of eight proposals, a final answer and retries after worker loss. |
| `tokens` | 262144 | Reserve 8,192 per attempt. A smaller remaining balance cannot start another attempt. The total includes input and output. |
| `seconds` | 3600 | Elapsed database time from first claim, including review and pauses. A busy worker can observe the deadline late. |

`GET /runs/{id}` returns the effective `limits`, the `deadline` once set and `model_usage`. Its `requests` count includes all reservations. A null `reported_tokens` means no measurement. Inspect `reserved_tokens`, `pending` attempts and completed but `unreported` attempts before interpreting a subtotal. Failures carry `request_limit`, `token_limit` or `time_limit`. The [attempt rules](ARCHITECTURE.md#model-attempts-and-limits) explain how lost responses are handled.

For a single run inspect `model_attempts` in the same response. Each entry names the attempt number, worker generation and state (`reserved`, `dispatched` or `settled`). On governed attempts match `policy_seq` to the session sequence of the allowed `policy.model` event for the intended deployment. Older and ungoverned attempts have no such link. A dispatch can precede a failed send. Check the run outcome separately.

Compare `prompt_tokens`, `completion_tokens` and `reported_tokens` for each attempt. The provider's `prompt_tokens_details.cached_tokens` appears as `cached_tokens`. Subtract it from the prompt count only when both are known. A null component is unknown, including on pre-upgrade rows. An explicit zero is a measurement. If `invalid_detail` is true, exclude the breakdown from comparisons and check the provider's report. A valid reported total still counts against the budget. Never add these rows to the run subtotal or add cached input twice. No price or GPU consumption follows from these counts alone.

To require both reads in a compatible agent run, submit this body.

```json
{
  "prompt": "Compare the two notes.",
  "max_tool_calls": 2,
  "required_reads": [
    {"path": "/memories/one.txt", "version": 1},
    {"path": "/memories/two.txt", "version": 1}
  ]
}
```

The optional list accepts distinct path and version pairs up to the call limit in `agent` or `demo` mode. Demo still uses its exact `read` command. The list sets a completion condition. It grants no permissions and does not restrict proposals to the listed paths. References are visible to the configured agent model. Reusing the same request key requires the same list in the same order.

Inspect each waiting step separately. Submit only the ID and digest you inspected. After a grant, poll again until the next approval or a terminal state. Check `reads.completed` for call and approval IDs. Compare `reads.required` with `reads.missing`. An early answer with missing required reads fails with `required_read_missing`. Without a list, the agent may answer without reading anything.

Errors include 401 for missing or invalid authentication, 403 for insufficient approval permission, 404 for invisible rows, 409 for conflicts, 410 for a late decision, 422 for invalid fields and 503 for unavailable dependencies. See [execution semantics](ARCHITECTURE.md) for limits on cancellation and recovery.

### Return an approved string

In an `agent` request, set `exact_result` when the client knows the precise operation and wants one unchanged string. The prompt describes the request for people. Use ordinary agent requests for questions that need the model to choose an operation or interpret the result. `required_reads` alone verifies the reads and leaves wording to the model.

```json
{"prompt":"Return this document verbatim.","exact_result":{"tool":"read_document","path":"/memories/one.txt","version":1}}
```

```json
{"prompt":"Return the inventory label.","mcp":"project","exact_result":{"tool":"mcp_request","name":"lookup","arguments":{"item":"cap"},"field":0}}
```

Use a zero-based integer for one text block or a property name for a string in the registered tool's structured output. A missing value fails the run. Enable `exact` delivery for every involved class only where the requester may receive the raw value, including any embedded instructions. Render `result` as untrusted text. Model generation controls do not filter these data.

To quote an existing [command output](#read-a-captured-command-stream), send a follow-up to `POST /sessions/{session_id}/runs` as the original requester. Use the terminal run ID and its command step. Set `workspace` only for this form of exact delivery.

```json
{"prompt":"Quote the nine captured characters.","workspace":true,"exact_result":{"tool":"read_output","source_run":"c0ec6807-d4d9-498d-81d7-335111ef4afb","step":2,"stream":"stdout","offset":1200,"length":9}}
```

The earlier command must have a nonempty, visible capture. For a short stream review the text in the original command receipt. Longer streams have a separate page endpoint. Review the run ID, call ID, binding, stream hash and range. An incomplete range fails. This new read neither reruns the command nor asks the model to rewrite the text. It cannot recover an omitted command. The original output endpoint retains its own access rules.

Use one tool call and no partial output, device, plan, memory search or continuity request. For a document, omit `required_reads` or repeat that single reference. For MCP, keep any required input and sampling approvals. Inspect the operation, selection and recipient before granting. To change one, submit a new request with a new key. After success read `result` as the requester and acknowledge the terminal event as usual. A changed policy or superseded document can prevent repeat delivery.

## Model gateway

### Govern model and tool calls

Upgrade every service together. Stop earlier workers and run `migrate` as the database owner. A database with no policy retains its original single-route behaviour for synthetic use. Install a policy before admitting governed work. Installation applies to every owner in that database. Service roles can read the policy and cannot install one. Keep keys, raw samples and confidential marker values out of this file.

Use the [keyed gateway](#model-gateway) with the supplied static LiteLLM configuration for Chat Completions. For [Messages](#use-a-messages-deployment), also verify and copy the returned `wire` field. Run `polyagent-runtime inspect-deployment` with the worker's model settings. Independently verify the proxy address, its single alias, deployment ID, upstream URL and served profile against the approved deployment. Copy those five fields into a target and set `external` from the operator's inventory. An offline policy rejects external targets. Never enroll a changed route solely because the proxy lists it.

Disable retries and fallbacks at the proxy. Preserve exactly one copy of each response header through any intermediary. These headers are `x-litellm-model-id`, `x-litellm-model-api-base`, `x-litellm-attempted-retries` and `x-litellm-attempted-fallbacks`. On `deployment_mismatch` treat the request as possibly delivered. Inspect the proxy and its upstream before submitting any new work.

This example denies model transmission after an internal read. Replace the example deployment and identities before installation.

```json
{
  "network": "offline",
  "targets": {
    "site": {
      "url": "http://proxy:4000/v1", "model": "local-model",
      "deployment": "0000000000000000000000000000000000000000000000000000000000000000",
      "upstream": "http://inference:8000/v1", "profile": "example-chat",
      "external": false
    }
  },
  "subjects": [
    {"tenant":"team","user":"sam","id":"writer","purpose":"support","initial":"ordinary","access":["ordinary","internal"]},
    {"tenant":"team","user":"sam","id":"reviewer","purpose":"support","initial":"ordinary","access":["ordinary","internal"],"approve":true}
  ],
  "classes": {
    "ordinary":{"purposes":["support"],"targets":["site"],"tools":["read_document","ask_user"]},
    "internal":{"purposes":["support"],"targets":[],"tools":[]}
  },
  "legacy": "internal", "workspace": "internal",
  "documents": {"/memories/note.txt":"internal"},
  "results": {"read_document":"ordinary","ask_user":"ordinary"},
  "markers": {"RESTRICTED-EXAMPLE":"internal"}
}
```

With the database owner's `DATABASE_URL`, run `polyagent-runtime install-policy rules.json --if-version 0`. Keep the printed version. To replace the policy, pass the latest version instead of zero. A stale write fails. Restore previous rules by installing a new version. Review all pending work before rotation. A pending approval cannot authorize new effects under a later policy. Reject or cancel it and review a new proposal. A policy replacement cuts off automatic recall on the next submission if the active history contains a model decision from an older policy. Rebuild any continuity checkpoint from eligible turns under the new policy. Check the event history and reconcile uncertain outcomes before resubmitting any operation.

Set `initial` conservatively for unverified input, including pasted text. Literal markers add restrictions and cannot identify all sensitive content. Assign a class to each allowed result type and each readable document path. The same path classification applies across owners in this database. Unclassified resources and omitted permissions fail closed. Existing session history acquires `legacy`. The operator can narrow allowed targets and tools for any class. Removing a class or source can block an entire dependent session. Keep a class identifier stable for the life of the data.

Inspect `policy.model` in the run events for the policy version, actor, purpose, labels, matched deployment, exposed definitions and decision. Check `model_usage` separately for charged requests. A denied destination can mean that the proxy record was unavailable, changed or disallowed. Check the approved deployment before retrying. For the limits of enforcement see [model authorization](ARCHITECTURE.md#model-authorization).

### Switch to an offline policy

1. Pause submissions and direct operator probes. Record queued work, outstanding approvals and remote tasks. Stop old binaries before upgrading the API and workers. Drain active work or record unresolved effects. Policy changes cannot withdraw a sent request, cancel a remote task or recall a credential.
2. Disable external routes at the network boundary, including routes through internal relays. Revoke retired credentials. Check the inference service and proxy for callbacks, downloads, hosted tools, forwarding and fallback. Review tracing and its collector, Git publishing, A2A peers and callbacks, form and device brokers, workstation transfers, grading clients and release targets separately. Stop any sender whose destinations cannot be verified.
3. Install a new version with `"network":"offline"`. Remove external targets, peers, MCP registrations and references to them, including alternate routes. Remove their credentials and unset unused `RUNTIME_ALTERNATE_*` settings. Verify the upstream behind any retained address. Do not relabel an external destination. Start the updated services with internal settings.
4. Verify readiness and an approved internal operation. At each retired recipient check for unexpected traffic during startup, readiness, discovery and queued work. Check that retired tools are absent from the actual model request and that an explicit request for a retired server fails. Reconcile remote outcomes before resuming work. Review pending transfers and delayed replies again before restoring connectivity.

The [policy lock](ARCHITECTURE.md#mcp-discovery) covers individual external MCP exchanges and service model probes. A failed database connection or a stalled host can defeat coordination. Keep independent network controls in place. The explicit `inspect-deployment` command contacts its configured address even before enrollment. Only run it against an independently approved recipient.

### Inspect an MCP server

Use a trusted operator account on the worker host. Add a top-level `mcp` object to the [policy](#govern-model-and-tool-calls). Start with an empty entry list. For example, adapt this one registration to the actual subject, class, resource URL and issuer.

```json
{
  "palette": {
    "tenant":"team","user":"sam","actor":"sender","result":"ordinary",
    "url":"https://palette/mcp","issuer":"https://identity/issuer",
    "external":false,"name":"project-data","version":"1.0","entries":[]
  }
}
```

Give the submitting subject's initial class `"mcp":["palette"]` and grant the subject access to the result class for this purpose. Reserve distinct aliases outside the built-in tool names. Offline policy refuses external servers. For an internal connection use HTTPS with a single-label service name or loopback address. Use cleartext HTTP only for synthetic tests on a loopback IP. Both URLs require an explicit simple path with ASCII letters, digits, underscores, hyphens or slashes. Use a server that accepts the [stateless profile](ARCHITECTURE.md#mcp-discovery) and serves protected resource metadata for that path.

1. Install the policy. With a worker login in `DATABASE_URL`, run `polyagent-runtime inspect-mcp palette --identity-only`. This returns a binding digest without contacting the server.
2. Provision a private regular JSON file owned by the process user with mode 0600 outside the checkout. Use one object keyed by alias. In each record put the printed digest under `identity` and the separately issued bearer credential under `token`. Set `RUNTIME_MCP_CREDENTIALS` to the file path only. Keep the file out of API processes, guests and logs. Replace the credential when its binding changes.
3. Run `polyagent-runtime inspect-mcp palette --candidates`. Review this untrusted output locally, including the input and output schemas, descriptions and annotations. For each permitted entry copy only `kind`, `name` and `sha256` to `entries`. A resource uses its exact URI. Never grant authority based on a server's safety claim.
4. Install the new version and run `polyagent-runtime inspect-mcp palette`. The command lists only the matching pins. A missing or changed definition fails the pass. Investigate any failure before changing pins. Each pass accepts at most 128 definitions across up to eight pages per kind and 256 KiB per JSON response. Register up to 64 entries per alias.

### Request an MCP operation

Use a separate trusted worker with the [credential file](#inspect-an-mcp-server) and `serve --external-worker` without it. Approve only synthetic test destinations with independent network controls. Grant `mcp_request` in the relevant classes' `tools` and assign it a class in `results`. Also grant the specific alias under `mcp` for every class that can reach that server, including the server's result class. All workers that can claim these turns need the same provisioned access. Use a stable alias for the life of the session. Removing the registration can prevent access to earlier data.

In an ordinary `agent` run set `"mcp":"palette"` on the request to select the registered server. Omit it to leave MCP off. The worker advertises one `mcp_request` function, with a menu of reviewed names, kinds, input fields and required arguments. For example, the model can propose `{"kind":"tools","name":"lookup","arguments_json":"{\"item\":\"cap\"}"}`. For `resources` use the exact registered URI and `"{}"`. For `prompts` supply the named string arguments. Use one alias per run. Planning, assigned tasks, desktop, channel and transfer requests cannot select one.

Inspect each proposal under a separate approval credential. Check the server address, issuer, external flag, version, definition digest and decoded arguments. Treat any `remote_call` as potentially modifying. Review outbound data even for a `remote_read`. Grant or reject the exact proposal. To change remote arguments, reject and request a new operation. Read both the result and the evidence at the destination. If `unconfirmed_command` is present or a cancellation raced the send, check the recipient independently. Never resubmit automatically.

By default this profile accepts complete synchronous JSON responses. The menu is limited to 4,096 characters and simple ASCII identifiers. Use flat object schemas with named string, boolean or numeric fields. If a dialect is specified, use `https://json-schema.org/draft/2020-12/schema`. See the [supported keywords](src/polyagent_runtime/mcp_calls.py). References, nested schemas and extra argument fields are unavailable. The argument string is limited to 2,048 characters. The worker accepts text or a validated structured result, one matching text resource or text messages from a prompt. The tool message is capped at 4,096 characters. Binary results and unsolicited reverse requests cannot complete through this route. A rejected response can still follow an external effect.

### Follow an MCP task

Run the schema migration and upgrade API, worker and evaluator together. For a server that supports [Tasks](https://modelcontextprotocol.io/extensions/tasks/overview) on the 2026-07-28 profile, set `"tasks":true` in its registration before binding the credential. Rebind any existing credential. This requires an empty Tasks extension object on discovery and enables deferred results on tool calls only. The server may still return an immediate result. Require unique task IDs per server URL across accounts. Use 1–128 ASCII letters, digits, periods, underscores or hyphens. Use synchronized clocks and timestamps with an explicit zone and at most six fractional digits.

Review the task option with the original invocation. Granting it allows status queries and a cancellation attempt for the assigned ID. On `GET /runs/{id}`, inspect `mcp_task` while the operation lacks a receipt. The last reported state and next scheduled poll do not imply that a worker or remote job is running. For a queued run, keep a worker available. A paused run receives no further polls until resumed. The remote server can still continue. Check the final receipt in the event stream. Failure, cancellation and unnegotiated requests for input end local processing without submitting data. An expired grant, run or task, incompatible reply or a lost creation response can leave the effect unresolved.

Cancel through the ordinary run endpoint. A worker with a credential file can attempt `tasks/cancel` for a recorded, active task while the original authorization remains valid. Inspect `mcp_task.cancellation`. A null value records no attempt. `blocked` means preflight failed. `unconfirmed` marks a reserved attempt without a verified acknowledgement. `acknowledged` only records acceptance. Check completion or cleanup with the server independently, including when cancellation raced creation.

### Review an MCP input request

Use [Tasks](#follow-an-mcp-task) and migrate before starting the upgraded services. To permit [elicitation](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation), register a list under `elicitation` on that alias and rebind the credential. For example, a server with an issuer at `https://identity/issuer` can have these entries.

```json
[
  {"tool":"lookup","message":"Choose a shade","choices":{"shade":["navy","coral"]}},
  {"tool":"lookup","message":"Review this item","url":"https://identity/confirm"}
]
```

Review the exact message, fields and values. Never register secrets, credential requests or personal details. The field-name checks cannot recognize every language or disguised request. An entry admits a literal message and either a fixed HTTPS URL or a closed form. A form has one to eight required string fields, each with up to 16 distinct choices. All fields are required in sorted key order. Use the [literal schema](src/polyagent_runtime/mcp_client.py) without extra fields. Each tool call permits at most one request with one key. Free-form answers, dynamic links and further rounds are unavailable. Configure [root disclosure](#share-workspace-root-names) or [sampling](#review-a-model-request) separately.

1. Set `allow_questions` on the run as well as the alias in `mcp`. Confirm the original proposal permits `elicitation`. The worker advertises the registered modes only during that call and its task requests.
2. When `GET /runs/{id}` shows `awaiting_mcp_input`, inspect `mcp_input.prompt`. Display the server name, alias, destination, tool and task ID beside the untrusted server text. Present the actual values, allow local edits and obtain an explicit choice before submitting. Offer decline and cancel. Never treat the message as an operator instruction.
3. For URL mode, show the exact host and path. Verify the destination and obtain consent before opening it separately in a trusted external browser. The runtime does not navigate. The URL must match the registered HTTPS address at the issuer's host and port, with no query or fragment. A redirect or content at that address is outside these checks. Keep everything entered there out of the runtime. Acceptance cannot prove completion.
4. As the submitting credential, POST `{"digest":"<prompt_digest>","action":"accept","content":{"shade":"navy"}}` to `/runs/{id}/mcp/answer`. Omit `content` for URL acceptance, `decline` or `cancel`. This saves a local choice. To withdraw before release, cancel the run. A local cancellation fences further work. Sending a decline or cancel action to the server still requires release.
5. At `awaiting_mcp_review`, a separate approval credential inspects the same prompt and the complete `mcp_input.answer.response`. POST `{"digest":"<answer_digest>","approve":true}` to `/runs/{id}/mcp/decision`. A false decision cancels locally. A positive decision permits one update after rechecking the outstanding server request. On an uncertain send inspect the remote task independently.

An answer is visible in authorized run history. It does not become a separate model message. The server can include it in its tool result, which can reach the model. To compare a case with an approved response, put `interaction` on the expected `mcp_request` step with the prompt's `key`, normalized `params` and the exact `response` object.

### Share workspace root names

Use this only for compatibility with a registered server that still needs the [deprecated Roots feature](https://modelcontextprotocol.io/specification/2026-07-28/client/roots). Leave it off otherwise. A root is a directory name in the guest copy. The server receives no mount, file contents, live connection or right to read the workspace. It must understand the guest namespace independently.

1. On a [Tasks registration](#follow-an-mcp-task), add `"roots":[{"tool":"lookup","paths":["docs","src/lib"]}]`. Rebind the credential. Use one list of up to eight distinct relative directories per tool. Each component must start with an ASCII letter, digit, underscore or hyphen. Periods are also allowed after the first character. The complete relative path is limited to 128 characters.
2. On a workspace run with that alias and `allow_questions`, select a subset with `"mcp_roots":{"tool":"lookup","paths":["src/lib"]}`. Each selected directory must contain a file in the input revision. The operation is bound to that revision. Changing the workspace invalidates the selection. Omission disables root disclosure even on a registered server.
3. Review the exact list in the original tool proposal. For a later `roots/list` request the worker shows `mode` as `roots` with the proposed URI list. Follow the [two-person review](#review-an-mcp-input-request). Use `accept` without content to confirm the list. To decline the request, cancel the run or reject the response. The server cannot provide a path filter. It receives only the selected list, for example `{"roots":[{"uri":"file:///work/src/lib"}]}`. This uses the call's single input round.

### Review a model request

Enable [deprecated sampling](https://modelcontextprotocol.io/specification/2026-07-28/client/sampling) only for an existing server that requires it. Migrate before upgrading the API and workers. Keep the feature off when the model alias, prompt or possible response must stay private.

1. On a [Tasks registration](#follow-an-mcp-task) add `"sampling":[{"tool":"lookup","text":"Choose blue or red","max_tokens":64}]` and rebind the credential. Review the literal prompt before registration. Use one printable string of 1 to 1,024 characters and a limit of 1 to 512 output tokens per tool. The server must request exactly one user text block and the matching `maxTokens`. Extra context, preferences, instructions and tools are disallowed.
2. For a regular agent run select the alias in `mcp`, set `allow_questions` and set `"mcp_sampling":"lookup"`. Omit workspace access, partial output, memory selection and checkpoint compaction. Check the proposed prompt and limit before authorizing the tool. Budget for the proposal, the extra model request and the final answer.
3. At `awaiting_mcp_input`, inspect the full prompt and destination. For `mode` equal to `sampling`, follow the [input procedure](#review-an-mcp-input-request) with `accept` and no content. The independent decision on `answer_digest` permits one model request. The gateway receives only the registered user text as conversation input.
4. At `awaiting_mcp_release`, have a reviewer other than the requester inspect `mcp_input.sample.response`, including the model alias and generated text. POST `{"approve":true,"digest":"<output_digest>"}` to `/runs/{id}/mcp/decision` using the digest in `mcp_input.sample`. Treat the output as untrusted. Reject it if unfit for the registered destination. Each review can cancel the run with `approve` set to false. The requester can cancel locally. Cancellation cannot recall a previous transmission.
5. Check `model_attempts` and `model_usage` even after rejection. A worker that loses the result of an admitted request leaves the attempt unresolved and does not resample. For evaluation, include the exact generated response in `interaction.sample` and use `{"action":"accept"}` as `interaction.response`.

### Govern access and transfer

When a [policy is installed](#govern-model-and-tool-calls), register every credential, including viewers, as a subject under its own tenant and user. Assign each credential a stable ID and an initial class it may use. The API still requires its own approval, revision or viewer flag. Set the policy's `approve` flag as well for positive grants, revisions, reviews, task assignment, interactive control and form submissions. An owner can have credentials with different clearances. A page containing inaccessible jobs or inbox entries can be denied as a whole.

For every class involved, explicitly set `delivery` to the allowed channels. Options are `exact` for [a single approved string](#return-an-approved-string), `partial` for [provisional text](#subscribe-to-partial-text), `share` for arrival views, `artifact` for download grants, `preview` for live pages, `form` for the registered form broker, `git` for Git handoff, `transfer` for workstation export, `channel` for [device replies](#receive-a-request-from-a-channel-device) `trace` for the internal collector `frame_store`, `image` and `screen` for [still images](#send-one-image-or-still-screen-capture), and `listen`, `caption_store`, `caption` and `speaker` for [local audio](#use-local-audio-with-reviewed-captions). An omitted list grants none of these channels. A destination also needs the original named grant, pairing or broker configuration. Give read access only to trusted clients. A client with access to a document, run history or workspace can make its own copy.

For a [paired transfer](#transfer-a-workstation-run), install identical rules on both services and register both operators, the receiver and each permitted deployment. Review the server policy version, selection and manifest together. If either service changes policy, obtain the current signed target and check for any prior acceptance before trying again. A change to a sealed manifest requires reconciliation. A source policy change cannot recall a packet already issued. Keep both policies current and expire outstanding packets before relying on a source-only change. Keep the original synthetic-only restriction and separate approval.

### Qualify an alternate model

This option can disclose the same text to **two recipients**, including a document, approved tool results, context and history. Keep it off unless both have been approved. Stop old workers and run `migrate` to enable the worker's overload event. Use a dedicated database for a pool with the same primary, alternate and deployment policy. Keep retries and fallback disabled on both proxies.

1. Qualify two separate single-deployment proxies under one role alias. Inspect each independently. Register their targets as usual, including `wire` for Messages. Require distinct proxy URLs, upstream URLs and deployment IDs, and set the same verified `region` on both targets. Check the actual recipients, location and network boundary. An offline policy rejects any external target.
2. On the intended builds observe the exact tool set, strict schema enforcement, template, parser, context and output limits, single-call proposal and final choice with calls disabled. Exercise both protocols with the same task and compare actual input, output and usage. Keep the reviewed record privately. Take its SHA-256 digest as `evidence`. Requalify after a change. An operator can enter an incorrect digest or region. The runtime cannot prove where a service runs or what a provider enforces.
3. Choose a conservative `max_input_bytes` within both tested contexts. Measure the compact UTF-8 JSON array `[messages,tools]` before wire conversion with `ensure_ascii=False`. Use the effective ordered tool definitions after policy filtering and discovery. Check the actual template and token limits independently. Each permitted choice needs a separate contract. For a read-only turn with no other tools, prepare the following entry in the private operator policy. Here `rules` contains both inspected targets and `record` is the path to the reviewed evidence.

```python
from hashlib import sha256
from polyagent_runtime.authorization import Alternate, qualification
from polyagent_runtime.harness import TOOL

pair = (rules.targets["primary"], rules.targets["other"])
limits = {"evidence": sha256(record.read_bytes()).hexdigest(), "max_input_bytes": 3000}
rules.alternates["primary"] = Alternate(
    target="other",
    **limits,
    contracts=[qualification(*pair, [TOOL], choice, 1024, **limits)
               for choice in ("auto", "none")],
)
```

4. Enable both targets only on the permitted data classes and install the reviewed policy. On workers set `RUNTIME_ALTERNATE_URL` to the second keyed proxy base ending in `/v1`. Supply its own `RUNTIME_ALTERNATE_KEY` and select `RUNTIME_ALTERNATE_WIRE` (`chat` by default or `messages`). The role uses the same `RUNTIME_MODEL`. Omit all three alternate settings to disable switching. Readiness checks the primary. The worker checks the second proxy only after an eligible refusal.
5. Inspect `approval.authority.model_recipients` when the policy defines alternates. It lists the upper bound of targets permitted by the known classes for that result at the displayed policy version. The reviewer approves the operation. Current policy controls actual delivery. Inspect the later `policy.model` events as further restrictions can apply.
6. Reconcile the attempt numbers and policy event sequence numbers. A supported proxy refusal requires status 429 with `throttling_error` or 503 with `internal_server_error`, matching code and deployment ID, and no conflicting route headers. Check `model.overload` for the primary attempt, decision, qualification and candidate. Only a separate allowed `policy.model` event with `alternate_for` can lead to the second send. Workers pinned with `RUNTIME_CACHE_PARTITION_DEPLOYMENT` never switch to an alternate on overload (see [Configure the proxy](#configure-the-proxy)). The alternate cannot trigger another switch. Check both receivers even if the primary rejected the request. Count each unreported attempt as a full budget reservation, with billing unknown. Use the recipient records for actual charges. Never infer receipt from an admission event alone.

### Use a Messages deployment

Use a separate trusted LiteLLM proxy for this optional text and tool route. Install a [policy](#govern-model-and-tool-calls) before use. Do not enable vision. Workers in one database can claim the same mode. To pin every turn to a single deployment, run only workers configured for that deployment there.

1. In a private copy of [the proxy configuration](deploy/litellm.yaml) set `custom_llm_provider` to `anthropic` and `model` to the exact served profile. Use an approved upstream origin for `api_base`, without a path or trailing slash. Keep upstream credentials only on the proxy. Disable retries, fallback and parameter dropping. Verify network access and provider retention before enabling a recipient. Use synthetic inputs.
2. Keep the runtime's proxy URL ending in `/v1` and the configured alias. Set `RUNTIME_WIRE=messages` on the API and workers. Verify `inspect-deployment` against the approved inventory. Include `"wire":"messages"` in this target. Other targets default to Chat Completions. Set `external` from the actual destination.
3. Inspect both `/v1/messages` requests at a controlled upstream. Check the full strict definitions, automatic single-call choice, matching tool result and disabled final choice. In the loopback test with LiteLLM 1.113.3, conversion from Chat Completions lost `strict`. Use the native endpoint. Run the [live trial](#live-tool-trial) separately against the exact authorized service before relying on tool generation. Streaming text and a single client tool are supported. Unexpected blocks, partial tool calls and contradictory completions fail the request.

### Configure the proxy

The default Chat Completions route in `local` and `agent` uses a keyed LiteLLM proxy in front of the [inference service](https://github.com/mememade-github/polyagent-inference). Select a deployed profile with the required [tool contract](ARCHITECTURE.md#tool-generation-decision) for agent work. Use its served name and base URL ending in `/v1`.

Run the proxy with the [proxy configuration](deploy/litellm.yaml) in a separate environment without database or user credentials. Review the proxy distribution and terms, including enterprise extras, before using it. The example has a single local destination.

```sh
export INFERENCE_BASE_URL=http://127.0.0.1:8100/v1
export INFERENCE_MODEL=example-chat
export INFERENCE_API_KEY=unused-placeholder
export LITELLM_MASTER_KEY="sk-$(openssl rand -hex 32)"
export LITELLM_OFFLINE_MODE=true LITELLM_LOCAL_MODEL_COST_MAP=True
export DO_NOT_TRACK=1 LITELLM_TELEMETRY=false
uvx --from 'litellm[proxy]==1.113.3' litellm --config deploy/litellm.yaml --host 127.0.0.1 --port 4000
```

The configuration serves the alias `local-model` through LiteLLM's generic OpenAI provider. That provider refuses to call without a key, and the inference service has no authentication, so `INFERENCE_API_KEY` is a placeholder sent upstream. Do not switch to LiteLLM's vLLM provider: version 1.113.3 removes `strict` and `additionalProperties` from tool definitions without an error. The [offline setting](https://docs.litellm.ai/docs/proxy/outbound_requests) cannot enforce network isolation.

For an upstream that buffers a complete Chat Completions response, send the content or single tool call first with a null `finish_reason`. Send the actual finish reason in the next choice with an empty delta, then a separate usage event when available, the service report and `[DONE]`. Test both text and tool proposals through the keyed proxy. Combining the payload and finish in one choice can move the finish behind an empty report in LiteLLM 1.113.3. The runtime rejects this order with `invalid_stream`. Check the upstream count independently. Keep an unreported reservation until reconciled.

Only for the standalone disposable proxy above, keep the database and identity settings, set `RUNTIME_GATEWAY_KEY` to the trial master key and restart the runtime. For a shared service use the [virtual key procedure](#rotate-or-revoke-the-stack-key).

```sh
export RUNTIME_MODE=local
export RUNTIME_BASE_URL=http://127.0.0.1:4000/v1
export RUNTIME_MODEL=local-model
uv run --locked polyagent-runtime serve
```

In `local` mode, submit a plain question in `prompt`. This path never requests or executes tools. In `agent` mode the model may propose a read that waits for approval as in the [HTTP example](#http-example).

The API and model workers in `local` and `agent` modes need exactly one of `RUNTIME_GATEWAY_KEY` or `RUNTIME_GATEWAY_KEY_FILE` for the primary route. The latter must be an absolute path in a trusted directory. Mount the directory read-only in the runtime. Use a regular file with mode 0600 or 0640 readable by the runtime, up to 8192 bytes of printable ASCII without spaces, optionally ending with one LF. The gateway reads the file anew before each authenticated request. A missing or invalid file fails that request. The base URL must use `https`, or `http` with a loopback address or a single-label host name such as a Compose service. Once a policy exists, each service model probe requires a registered proxy URL, alias and wire protocol. Replacing a target can stop an old worker at startup and return 503 on readiness. At model worker startup and on each model readiness check the runtime first requests the model list without a key. Only a 401 response permits a second request with the key to check the alias. Other HTTP statuses fail with `gateway_unauthenticated`. A 401 cannot identify the server as LiteLLM. Configure a trusted endpoint and restrict access to it. The check does not run before each completion. The master key fits only a disposable trial. Use the [stack key procedure](#rotate-or-revoke-the-stack-key) for a deployed stack.

In agent mode under an installed policy, set `RUNTIME_AUTO_ZERO_DEPLOYMENT` on model workers (and on the API when using an embedded worker; an external-worker API uses the gateway only for readiness checks) to the approved 64-character lowercase hexadecimal deployment ID only after testing that deployment with temperature zero. Invalid or empty values fail startup with `invalid_deployment`. The primary Chat Completions gateway then sends `temperature=0.0` only for strict tools with explicit `tool_choice=auto` on that governed deployment, and records `temperature: 0.0` in the allowed `policy.model` event (and `gen_ai.request.temperature` on the `chat` trace span when tracing is enabled). Ungoverned runs, other request modes, alternate routes (`alternate_for`), Messages routes, and non-matching or rotated deployments omit `temperature` and retain their existing sampling settings. Unset the variable to restore the default. Inspect `policy.model` alongside actual tool proposals and results after a change or deployment rotation. Temperature zero does not guarantee reproducible output.

To pin a model worker (`work`, `once`, or `serve` with an embedded worker) to a dedicated governed Chat Completions deployment with opaque server-derived cache partitioning in `local` or `agent` mode, set both `RUNTIME_CACHE_PARTITION_DEPLOYMENT` and `RUNTIME_CACHE_PARTITION_KEY_FILE`. Leave both unset on `serve --external-worker` and `supervise` processes; setting either there, setting only one of the pair, or setting either in `demo` mode or with `RUNTIME_WIRE=messages` fails startup before any model call. Set `RUNTIME_CACHE_PARTITION_DEPLOYMENT` to the approved 64-character lowercase hexadecimal deployment ID only after confirming that the proxy and upstream deployment honor `polyagent.cache_partition` and return a single `llm_provider-x-polyagent-cache-partition: applied` header. Provision `RUNTIME_CACHE_PARTITION_KEY_FILE` as an absolute path to a private regular file (not a symlink) in a trusted directory outside the checkout, owned by the worker process user with mode `0400` or `0600` (mounted read-only in container workers), holding 64 lowercase hexadecimal characters (`umask 077 && openssl rand -hex 32 > ...`), optionally ending with one LF, and distinct from the deployment ID and gateway keys. Keep the key file out of external-worker API processes, supervisors, workspaces, guests, repositories and logs. Workers read the key at startup so the same file preserves partition derivation across restarts and across sibling workers; replace the file and restart workers to rotate partitions. Missing, unreadable, symlinked, overly permissive, wrongly owned, malformed or reused key files fail startup with `Invalid RUNTIME_CACHE_PARTITION_KEY_FILE` without disclosing the path or key. With the pin configured, worker startup (`work`, `once`, embedded-worker `serve`) and embedded-worker `/health/ready` require an installed policy enrolling that exact Chat Completions deployment before contacting the proxy (failing with `policy_destination` / HTTP 503 if ungoverned or unpinned in policy) and verify `/v1/model/info` against both the pinned deployment ID (`deployment_mismatch` on drift) and the enrolled upstream and profile (`policy_destination` on drift); `inspect-deployment` with both variables set also verifies the live deployment ID against the pin, while `serve --external-worker` leaves both unset and checks only the proxy model list on `/health/ready`. Before dispatching any model call, a pinned worker refuses ungoverned runs (`cache_partition_unsupported`), unselected or rotated policy deployments, Messages targets, and drifted live proxy deployments or upstreams (`policy_destination`) without sending a completion request, and a pinned gateway refuses unspecified, invalid, or mismatched deployments and alternate calls before HTTP. On governed calls to the pinned deployment, the worker derives the partition from server-trusted boundary state only (no user control), records `"cache_partition": true` in `policy.model` without logging or storing the value, and sends `polyagent.cache_partition`. On HTTP 429 or 503 overload, a pinned worker never switches to an alternate route (recording `model.overload` with `decision: "no_alternate"` when an alternate is configured and failing the run with `http_429` or `http_503`). On any HTTP 200 response missing a single exact `llm_provider-x-polyagent-cache-partition: applied` header (or with mismatched route headers or non-zero retries or fallbacks), the worker rejects the response with `deployment_mismatch`, discards any partial output, preserves reported usage, and performs no automatic retry or fallback; treat the request as possibly delivered and inspect the proxy and upstream before resubmitting. Unset both variables to disable the pin and preserve the default unpartitioned contracts (ungoverned runs, non-pinned deployments, Messages routes, and qualified `alternate_for` overload fallback omit `polyagent.cache_partition`).

## Local failure alerts

On Linux, run a separate receiver under a trusted service account. Use a short absolute path to a private local directory on durable storage with space reserved independently of PostgreSQL. Keep that directory and its parents under trusted control. Use one directory per installation. Keep it out of workspaces and guests. Supply the same path to the API, worker, supervisor and operator processes under the same effective UID. The example assumes the installed package and a new directory under a private home directory.

```sh
export RUNTIME_ALERT_DIRECTORY="$HOME/runtime-alerts"
mkdir -m 700 "$RUNTIME_ALERT_DIRECTORY"
python -m polyagent_runtime.alerts receive
```

Supervise this process independently. It needs no model or database credentials. It owns the Unix socket and a SQLite database in WAL mode. Monitor free space, receiver availability and standard error from the sender and receiver. Use a separate process to forward alarms to the operator. Read up to 100 receipts at a time. Start without a cursor. Save the last alert ID only after handling every preceding record. A missing cursor requires investigation. Keep the directory across restarts. Use SQLite's backup facility for a live copy. Plan retention separately.

```sh
python -m polyagent_runtime.alerts pending
python -m polyagent_runtime.alerts pending --after "$last_id"
python -m polyagent_runtime.alerts inspect "$alert_id"
```

The first two commands work during a PostgreSQL outage. For an event comparison with `inspect`, set `DATABASE_URL` to a trusted worker login on the matching live database. Check the execution and event IDs. `present` means the exact event is visible. `not_observed` cannot establish that a remote effect did not happen. Reconcile with the recipient before retrying. Protect even these metadata records.

| Fault | Operator action |
| --- | --- |
| `event_write_failed` | Check the session cursor, insert, constraints and role. A denied write also raises this alert. |
| `event_commit_unconfirmed` | The transaction containing an event failed at commit or lost its acknowledgement. Check the last inserted event reference, then the entire transaction. |
| `database_unavailable`, `transaction_failed` | Check the runtime store connection or SQL error. A run ID may be unavailable. |
| `unsafe_executor`, `wrong_container`, `invalid_container`, `wrong_executor_host` | Isolate the launcher, inspect the recorded daemon, identity and execution profile and verify guest cleanup. A refused check alone cannot establish an escape. |

The sender attempts one packet on the first failure, with a 200 ms timeout per socket operation. The receiver records the sender PID and the time just before insertion. It can commit up to 16 ready packets together. Each retains its own ID and acknowledgement. A matching reply confirms the local commit. A `runtime_alert unconfirmed` hint can precede a late receipt. Match by ID. Without the directory setting only a `local_only` hint is attempted. Standard error hints are best effort. A full pipe or socket can lose them. A pipe must also be reopenable via /proc/self/fd/2 by the service UID. Keep regular files and terminals responsive. Read the receipt log even without a hint. The base Compose file leaves this receiver off.

The original failure still reaches the caller. There is no automatic resend, isolation monitor between inspections, or guarantee under saturation or disk loss. A killed or stalled process can fail silently. Monitor service heartbeats and host availability from outside this host. Apply data handling rules to any downstream notification.

### Separate the alert socket from the ledger

On a trusted Linux host, build the current runtime image and add [alerts.yaml](deploy/alerts.yaml) after the base Compose file on every stack command. Start `alerts` first and wait for its health check. This checks the socket path and reads the ledger. Confirm delivery separately by comparing the notice ID at the receiver. Apply the site restart policy to the receiver as well. Keep the named volumes when upgrading. A lost ledger requires restoring an independent backup and reconciling missing IDs.

The receiver uses `RUNTIME_ALERT_DIRECTORY` for its private ledger and accepts `receive --socket-directory /run/runtime-alerts` for a separate socket. Both directories require the same private permissions. An omitted option keeps the socket with the ledger. The overlay gives the API and worker only the socket volume, read-only, and sets their `RUNTIME_ALERT_DIRECTORY` to its mount point. Give any separate command supervisor that same sender configuration. The receiver has no network interface beyond loopback and no runtime credentials. Use `docker compose -f deploy/compose.yaml -f deploy/alerts.yaml exec -T alerts python -I -m polyagent_runtime.alerts pending` with the installation's usual project and environment options. Check events against PostgreSQL from an authorized operator process separately. A PID can be zero across PID namespaces.

## Monthly costs

Use the [cost reader](src/polyagent_runtime/costs.py) for one closed UTC month. Keep a matching [restored dump](#restoring-a-database-dump) isolated with no writers. Check that all workers used the attempt ledger throughout the period. Use the existing backup reader with full visibility of the four ledger tables. Never give that login to a service. The report includes installation-wide identifiers, usage and financial data. Use a private directory and keep the dump fingerprint, statement, output and supporting evidence together.

Set `DATABASE_URL` privately for this copy. Save the following structure in `month.json`. All identifiers, dates, amounts and measurements here are synthetic. Supply the time the source was backed up in UTC, after the month and the last included records. The reader checks time consistency. Verify provenance and completeness separately.

```json
{
  "month": "2025-04",
  "backup_utc": "2025-05-03T00:00:00Z",
  "prices": {
    "quarter": "2025-Q2",
    "currency": "USD",
    "deployments": {
      "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee": {
        "input_per_million": "2",
        "cached_per_million": "0.5",
        "output_per_million": "6"
      },
      "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {"pool": "internal"}
    },
    "gpu_hour": {"internal": "4"},
    "slot_hour": {"executor": "2", "browser": "3"},
    "observation_month": "3"
  },
  "meters": {"internal": {"busy_gpu_seconds": 900, "idle_gpu_seconds": 2700}},
  "completed": null,
  "invoice": null
}
```

```bash
umask 077
python -m polyagent_runtime.costs month.json > report.json
```

- Recheck rates each calendar quarter. Keep one currency and one supported rate per resource for the whole month. Use nonnegative decimal strings with up to nine fractional places. Supply only deployments, pools and slot classes in scope. Include idle pools even if they served no calls. Use an empty map when none apply. Supply an explicit zero for a verified free resource. Omit an unknown rate or meter entry and use `null` for unknown observation cost.
- Bind token rates to the authorized deployment digest. Use these only for an inclusive prompt with a cached subset and a single output rate. For a self-hosted deployment give the pool instead. Assign each physical GPU interval once. For shared pools document the portion attributable to this installation, including its share of idle time. Collect per-GPU seconds separately. Keep any throughput experiment for a target input and output length outside the sum.
- Price a reserved executor or browser slot per hour under its recorded resource profile. Include idle time and cleanup in the slot rate calculation without duplicating the time already metered. Check host limits and the profile used for that period. The ledger measures occupancy. Obtain CPU consumption from host instrumentation.
- For `completed`, supply the distinct run IDs of independently accepted work among successful standalone runs ending that month. Children, draft plans and demos are ineligible. Use `[]` for zero confirmed completions or `null` for an unknown count. Both leave the unit cost blank. Review the count and month crossings before comparing periods.
- For `invoice`, supply a complete list of token charges for the same deployment scope, dispatch month and currency, such as `[{"run_id":"01234567-0123-4567-89ab-0123456789ab","ordinal":1,"amount":"0.00032"}]`. First establish the identity of each attempt independently. Use exact unrounded amounts with up to 15 fractional places. Keep `null` if no comparable statement exists.
- For operator reconciliation of Chat Completions SSE attempts against engine logs, each `attempts` entry in the report (and `polyagent.model_attempts.response_id_sha256`) includes an optional, non-unique lowercase hex SHA-256 digest of the stream's validated `chatcmpl-` response ID (never tool call IDs). Correlate it together with `deployment` and `dispatch_at` because engine restarts can reuse IDs. A null digest means the response ID is unavailable for matching. Check token counts separately. Verify that the deployed proxy preserves upstream response IDs before relying on them for engine attribution. It does not alter pricing or owner API responses.

Exit 0 returns an estimate for the supplied scope. Exit 1 returns a report with issues and a known subtotal. Inspect unmatched events, attempt states, disputed amounts, pool records and slot releases. Exit 2 rejects invalid input or a failed read. Resolve discrepancies against the original receipts. For a late settlement use a later backup and recalculate the original dispatch month. Preserve both reports with their statement and rate fingerprints. The reader holds the month in memory. It cannot attest to a bill or discover omitted meters, rates outside this scheme or work outside the installation.

## Capacity report

Run the [capacity reader](src/polyagent_runtime/capacity.py) against a private [restored dump](#restoring-a-database-dump) with no writers. Set `DATABASE_URL` for a reader with unfiltered visibility of `runs`, `events`, `guests`, `pauses` and `workspace_revisions`. The reader examines private file contents locally. Keep the database and output under operator control. Allow memory for the measurement and timestamp series plus a pair of consecutive file revisions. Give the UTC time of the backup snapshot and verify it against the source.

```sh
umask 077
python -m polyagent_runtime.capacity 2025-05-01T12:30:00+00:00 > capacity.json
```

The report covers the full copy across images and hosts. To compare steady and simultaneous arrivals, start from matching clean ledgers. Use the same jobs, images and host limits and record other load and cache state. Repeat in both orders. Compare observed processes on the launchers with the registered slots. Retain the [hourly latencies](#hourly-latency) and failed outcomes alongside resource demand.

- In `guests`, `peak_registered` counts overlapping registrations with known starts, ending at release. An open slot still counts. Review `missing_registration_times`, `unknown_resources`, the outcome counts and each metric's sample count. Read the [launcher fields](#launcher-resources) with their units and limits. `session_max_rss_kib` takes one maximum observed child RSS per measured session. Missing values can hide heavy executions.
- In `pauses`, `peak_paused` starts at confirmation and ends at resumption or a terminal event. Pending requests stay separate. Compare completed durations with open ages. `resume_to_claim_ms` ends at the next worker claim before any later pause request. A resumed approval may still need a decision. Inspect `resumed_without_claim` before interpreting that delay.
- `open_checkpoint_bytes` sums file contents referenced by currently paused workspace runs. It overlaps the retained revision total. Pause preserves a logical checkpoint and its files. It does not store a VM memory image.
- In `versions`, `retained_bytes` counts UTF-8 file bodies at every stored revision, including unchanged files. Ages run from publication to the backup. Each session starts with an empty tree. Added, modified and removed paths contribute the full sizes of their old and new bodies to the changed byte counts. A rename counts as removal and addition. Measure physical database, backup and temporary storage separately.

Distributions use inclusive percentiles and the maximum. A zero sample count leaves the values absent. Concurrent intervals exclude their end instant. Investigate a rejected report for incomplete grants, an incorrect snapshot time or inconsistent registrations, events or versions.

## Operation availability

Run the [probe](src/polyagent_runtime/availability.py) from each client network against the trusted loopback API or a protected local forward to it. Use a separate synthetic tenant and private files. A submission consumes budget and can trigger inference. Use the approved test deployment. Keep the reviewer, submitter and artifact viewer credentials separate. Supply just the required bearer token as `RUNTIME_PROBE_TOKEN` in the invoking process. Readiness needs none.

Prepare a UTF-8 JSON case. Give each observation a fresh random 32-character lowercase hex `sample`. Use opaque `network` and `subject` labels of up to 48 lowercase ASCII letters, digits, underscores or hyphens, starting with a letter. Keep one synchronized clock, route, mode, account and test purpose per series. The labels come from the operator. Keep wrong-token tests, revoked grants and other expected failures in separate series.

```json
{"network":"inside","subject":"probe-a","sample":"014fb8ce25b74f90bfb732600db901a7","operation":"ready","mode":"agent"}
```

Retain the first three fields. Choose one operation and only its fields. Use canonical lowercase UUIDs and lowercase hex SHA-256 digests.

| Operation | Additional fields | Confirmation |
|---|---|---|
| `ready` | `mode` | 200, ready in the expected mode |
| `submit` | `mode` | 202 with run and session IDs |
| `result` | `run_id`, `sha256` | 200, same run, succeeded, matching digest of the exact UTF-8 answer |
| `approval` | `approval_id`, `digest`, boolean `approve` | 204 for a single reviewed decision |
| `artifact` | `artifact_id`, 32-character hex `grant_id`, `sha256` | 200 with matching digest header and file bytes |

Use a known completed run for result checks and an active grant for a small test file. On the reviewer station, inspect the exact pending call, arguments and possible effects before preparing a single-use approval case. Never feed generated cases to a reviewer credential. The probe sends the specified decision once. Verify the stored decision, subsequent execution and actual effect independently.

```bash
umask 077
python -m polyagent_runtime.availability sample case.json --port 8787 >> observations.jsonl
python -m polyagent_runtime.availability summarize observations.jsonl --max-gap 60
```

Schedule each operation independently. Exit 0 confirms the response. Exit 1 records an unexpected HTTP status, a mismatch or an unconfirmed exchange. A configuration or record error exits 2. Inspect missing samples separately. The client requests identity encoding, reads at most 1 MiB of expected content, sets an eight-second I/O timeout and a ten-second request deadline, and skips redirects and retries. A failed exchange may have committed. Check the ledger before any further write.

For submission, retain the case privately. The key is `probe-` followed by `sample`. The agent-mode request is below. For other modes replace only `mode`. To recover the IDs use the [same-key procedure](#submit-once-from-the-cli-or-api) with exactly this body and the original identity. A replay can start work if the first submission never arrived. Keep recovery separate from sampling.

```json
{"mode":"agent","request":{"prompt":"Return only the word ready.","limits":{"requests":1,"tokens":8192,"seconds":60}}}
```

Each row records the wall-clock finish time and monotonic duration in nanoseconds. Grouped by network, subject and operation, the confirmed fraction counts observed responses against all attempts in the log. Estimate unavailable time from each non-confirmation until the next observation. An interval longer than `--max-gap` seconds goes entirely to unobserved time. There is no estimate before the first or after the last sample. A single failure can therefore have zero estimated duration. Check the last outcome, sample counts and clock continuity. Keep the log private. Monitor unfinished work and missing receipts separately with the [hourly reader](#hourly-latency).

## Hourly latency

Use the [hourly reader](src/polyagent_runtime/latency.py) on an isolated [restored dump](#restoring-a-database-dump) with no writers. Record the source snapshot time in UTC when taking the backup. Check coverage against the source, including the time of the last replicated transaction if a standby supplied it. The reader needs full visibility of `runs`, `events`, `approvals`, `occurrences`, `model_attempts` and `delivery_receipts`. Use the backup reader only on that copy. The command scans the full history. Keep memory available for the largest group and the grouped report.

Supply the restored `DATABASE_URL` and a private `RUNTIME_REPORT_KEY` of 32 random bytes encoded as 64 lowercase hexadecimal digits. Keep the key in the operator's secret store. Reuse it only across reports that should be linkable. The owner field is an HMAC over tenant and user. Even a pseudonym can identify activity on a small installation. Keep the report private, away from Prometheus and shared traces.

```bash
umask 077
python -m polyagent_runtime.latency 2025-05-01T12:30:00+00:00 > hourly.json
```

Check the exit status before consuming the file. Investigate a filtered reader, inconsistent event times, missing records or a wrong backup point on failure. A clean read cannot detect an entirely missing run. Compare `snapshot_age_seconds` with the incident window. It measures the interval between the supplied backup time and the read on the restored database. Verify replication lag separately.

- `arrivals` groups each run by its UTC creation hour, owner, mode, source and workspace flag. Each child counts once. Scheduled admissions are separate from other channel messages and direct requests. Match the sum of the status counts to `accepted`. An approval can require another claim. Additional claims and dispatches alone cannot establish retries. `limits` and `overloads` count recorded events.
- `departures` places each success, failure or cancellation in the hour of its terminal event, even if the submission came earlier. Absent groups have no records in the copy. An hour without completions can include open work.
- Each duration in milliseconds gives the observation count, linearly interpolated p50, p95 and p99 and the maximum. A count of zero has no latency estimate. Compare like workloads and sample sizes. Interpret small groups using individual times and maxima.
- Measure `first_claim_ms`, `first_review_ms` (approval or input request), `first_partial_ms`, `first_output_ms` and `terminal_ms` from run creation. First output uses a recorded partial or, when absent, a successful nonempty answer. An early partial can precede failure or be withheld from a viewer. Measure actual client display separately. `due_to_admission_ms` starts at a scheduled slot's due time.
- Inspect `open_age_ms` and its unclaimed subset at backup time. `receipt_ms` runs from the terminal event to the recorded acknowledgement. `unconfirmed_age_ms` covers addressed terminal runs still missing it. `unaddressed` counts runs with no destination.

For a burst trial on a dedicated installation, send the same scheduled and interactive tasks both spaced out and together. Keep a separate client record of arrivals, refusals, retries with the same key, approvals and successful reads. Compare missed slots with signed history. Check that an existing decision can finish and reconcile each effect and delivery before and after recovery. Pre-admission refusals, client outages, pending slots and actual display delays require evidence outside this report.

## Admission counters

Give each loopback `serve` process a private `RUNTIME_ADMISSION_KEY` separate from user, gateway and [ledger exporter](#ledger-metrics) credentials. Generate 32 random bytes and encode them as unpadded URL-safe base64. The CLI requires `--host 127.0.0.1` with this setting. Without the key the route is absent. Exclude the route from client forwards and reverse proxies. Store the same operator key in a private `admission.key` beside the local Prometheus configuration. Use a distinct scrape job for each key. For example, add this entry under `scrape_configs` for two trusted local processes sharing the monitor key.

```yaml
  - job_name: polyagent-admissions
    metrics_path: /metrics/admissions
    authorization:
      credentials_file: admission.key
    follow_redirects: false
    static_configs:
      - targets: ["127.0.0.1:8787", "127.0.0.1:8788"]
```

Check for 401 without the monitoring credential and verify both targets have `up` equal to 1. Scrape each process directly. Check `polyagent_admission_started_seconds` for resets. Compare changes per target over intervals with continuous coverage before summing across targets. A restart can lose observations since the last scrape.

`polyagent_admission_attempts_total` counts entries into storage admission after input checks. One request can generate several attempts. Requests lost or refused earlier are outside this count. Subtract the sum of the following `polyagent_admission_outcomes_total` values from attempts in the same snapshot to find calls still in progress.

| Outcome | Meaning |
|---|---|
| `accepted` | A new run committed in this call. Delivery of the response can still fail. |
| `replayed` | An existing run was returned for the same key and content. |
| `nested` | A schedule or procedure returned to its enclosing transaction. Check the ledger for the final outcome. |
| `queue_full`, `tenant_budget` | An outstanding-work limit or monthly allowance refused admission. |
| `conflict`, `refused` | A storage conflict or another storage refusal. |
| `unconfirmed` | A database or unexpected failure. Check for a possible commit before retrying. |

A retry after a refusal that left no run can count as a new acceptance. Use client records to identify retries. The counters retain no submission keys or user IDs. Collect [scheduler](#admit-signed-events-and-schedules) `tick` results separately from those API processes. Compare committed arrivals, completions and missing receipts in the [hourly report](#hourly-latency). The counters cannot establish durable demand or task completion.

## Ledger metrics

Use only on a trusted control host. This optional service reads across the installation. Keep the database login, collector passwords, time series, alerts and backups under operator control. Neither the API nor the worker needs access.

1. After [migration](#persistent-database), provision two separate roles as an administrator. Configure private authentication for the login, grant no other roles to it, then apply [metrics.sql](deploy/metrics.sql) once with `psql -X -v ON_ERROR_STOP=1 -f deploy/metrics.sql` against the runtime database.

   ```sql
   CREATE ROLE polyagent_metrics NOLOGIN;
   CREATE ROLE monitor LOGIN NOINHERIT;
   GRANT polyagent_metrics TO monitor;
   ```

2. In a new directory accessible only to the operator, place [prometheus.yaml](deploy/prometheus.yaml) and [metrics.rules.yaml](deploy/metrics.rules.yaml). Keep keys outside the checkout. Create independent, random, URL-safe secrets of 32 to 64 characters for the exporter, the collector and the operator. Store the first two as single lines in `metrics.key` and `collector.key`, respectively. In `web.yaml` set `basic_auth_users` to a mapping of `collector` and `operator` to their respective bcrypt password hashes. Both passwords grant access to the full local collector. Protect each file with mode 0600.
3. Run two independently supervised processes on loopback. Give only the exporter the monitor's `DATABASE_URL` and the value from `metrics.key` in `RUNTIME_METRICS_KEY`. Start the second process in the private directory without these environment variables. Set site retention for its data directory.

   ```sh
   python -m polyagent_runtime.metrics --port 9918
   ```

   ```sh
   prometheus --web.listen-address=127.0.0.1:9090 --web.config.file=web.yaml \
     --config.file=prometheus.yaml --storage.tsdb.path=series
   ```

4. Check that anonymous reads of both services return 401. As `operator`, inspect `up` for both jobs and the active rules at `/api/v1/rules`. The example evaluates every 15 seconds and has no notification destination. For delivery, configure an approved internal Alertmanager separately and check actual receipt. Keep the [local failure receiver](#local-failure-alerts) running independently for immediate failures.
5. Check rules before sending SIGHUP to Prometheus. Inspect `prometheus_config_last_reload_successful` on its authenticated `/metrics` endpoint and compare the loaded group with the intended rules. On a rejected rule file verify the previous group is still active, repair the file and reload. A failed self-scrape or a stopped collector can hide alerts. The monitoring gap rule checks for loss of an expected installation series for 30 seconds. Monitor both processes and the notification path independently.

### Reading the series

Runtime gauges describe the retained ledger at collection time. Group by `workload` in order of precedence, `task`, `workspace`, then the run mode (`agent`, `local` or `demo`). Empty groups have no series. Compare snapshots across gaps with the underlying ledger. A restore or retention change can reduce a total. A restart cannot reconstruct missed samples.

- Compare `polyagent_queued`, `polyagent_oldest_unclaimed_seconds`, `polyagent_expired_leases`, `polyagent_open_guests` and `polyagent_policy_version` with the active deployment. Check `polyagent_oldest_open_seconds` for unfinished runs including approvals and `polyagent_oldest_outstanding_seconds` for unsettled dispatches. An open registration may outlive a guest. Divide `polyagent_first_claim_seconds`, `polyagent_completion_seconds` and `polyagent_settlement_seconds` by the corresponding positive counts `polyagent_first_claims`, `polyagent_terminal_events` and `polyagent_settlements` for mean time to first claim, time to termination and dispatch-to-settlement time. Use `polyagent_limit_events` and `polyagent_overload_events` for recorded decisions.
- Compare `polyagent_reservations` with the sum of `polyagent_unsent`, `polyagent_outstanding`, `polyagent_unreported` and `polyagent_reported`. A dispatch marks the local send boundary. A settlement can lack a token count. `polyagent_reserved_tokens` covers all attempts without a reported total. `polyagent_reported_tokens` sums only reported counts and is absent if none were reported. Check per-attempt usage details and provider records separately for billing.
- Investigate `polyagent_missing_records` before relying on a workload total. It counts runs without exactly one admission event or terminal runs without an end event. It cannot detect a wholly absent run. Compare event IDs and provider receipts independently.
- Each scrape scans the retained ledger. Concurrent scrapes, a database error, a query exceeding two seconds or a failed role and policy check return 503. Inspect database contention, grants and row filters before retrying. Compare `scrape_duration_seconds` with `up` and check database waits on the target installation before enabling regular collection.

## Local traces

Tracing is off by default. `RUNTIME_TRACE=loopback` sends OTLP/HTTP to `127.0.0.1:4318`. `RUNTIME_TRACE=otlp` sends it to the traces URL in `RUNTIME_OTLP_ENDPOINT`, which follows the rule for the model base URL; a refused value stops the process at startup. Set the variable for each process that runs a worker.

With an installed policy, set its top-level `collector` to the exact internal OTLP traces URL and add `trace` to `delivery` for each eligible class. Verify the recipient and its network independently. A URL alone cannot establish the trust boundary. Register the same policy on both paired services, even if one keeps tracing off. The service sends no application or collector credentials. Restrict who can read the collector and its data directory.

The instrumentation scope pins a subset of the OpenTelemetry 1.40.0 [inference and tool](https://github.com/open-telemetry/semantic-conventions/blob/v1.40.0/docs/gen-ai/gen-ai-spans.md) and [agent](https://github.com/open-telemetry/semantic-conventions/blob/v1.40.0/docs/gen-ai/gen-ai-agent-spans.md) conventions. Keep operation names fixed. Never add prompts, tool arguments, model aliases, URLs, exception messages or account names. Use a separately authorized ledger login to resolve the organization and actor behind a run.

Match `gen_ai.conversation.id` and `runtime.claim_seq` to the session's `run.claimed` event. Verify `runtime.run_id` and `runtime.generation` on that event. Use the sequence within the session for ordering across workers. A child also carries `runtime.plan_id`. An `invoke_agent` span covers a worker turn in `polyagent_runtime`. A pause or pending remote task can end the turn with `runtime.deferred`. A failing span reports a bounded `error.type`. Consult the ledger for the final outcome.

For a governed `chat`, `gen_ai.provider.name` identifies the immediate LiteLLM gateway and `gen_ai.request.model` is the exact deployment ID used on the wire. Match the attempt's `policy_seq` to `policy.model` and its deployment and version. For an ungoverned connection `openai_compatible` describes the interface. The service omits the free-form model alias. Neither value identifies the ultimate host. Compare the reported total and any valid `gen_ai.usage` input, output and cache-read counts with the attempt. Cached input is part of input. Leave missing counts unknown.

Link a `chat` span to the attempt ledger using `runtime.run_id`, `runtime.generation` and `runtime.attempts` (the ordinal). Each span covers one admitted gateway attempt including a failed call. A replayed tool proposal, a denial before reservation and a demo echo make no such attempt. The collector alone cannot show that an upstream received or completed a request. Use `gen_ai.tool.call.id` and `runtime.approval_id` to match the attempted tool operation with the approval and its receipt. Command attempts include provisioning and may fail before launch. Background workers report their own generation. Reusing a receipt or querying a device journal creates no new execution span. Count the first MCP dispatch under `execute_tool`. A pending task can produce separate `mcp.tasks.get` and `mcp.tasks.update` client spans with the same approval and call references. Compare these attempts with server records, progress events and `mcp.sent` before inferring a delivery.

A stale policy version, mismatched collector or denied class produces `trace_denied`. Unsupported attributes or events produce `trace_invalid_metadata`. A transport error, non-200 response, malformed reply or partial rejection produces `trace_delivery_failed`. The local warning includes the affected span count. Check the collector and compare the affected time range with the run ledger. The worker makes no automatic resend. A queued batch can be lost on a crash, saturation or policy rotation. Reconcile missing spans against the ledger and recipient. An unfinished span may never leave a killed worker. Keep the collector private to authorized operators across all owners and enforce its retention independently.

For a viewer, unpack [Jaeger 2.23.0](https://github.com/jaegertracing/jaeger/releases/tag/v2.23.0), verify the binary against the published digest and place `jaeger` on PATH. From the repository root run the following on a private single-user machine.

```sh
config="$PWD/deploy/jaeger.yaml"
mkdir -p -m 700 "$HOME/.local/state/polyagent-traces"
(cd "$HOME/.local/state/polyagent-traces" && jaeger --config "$config")
```

The process receives OTLP on `127.0.0.1:4317` and `127.0.0.1:4318`, serves queries on `127.0.0.1:16685` and `127.0.0.1:16686`, and reports its own metrics on `127.0.0.1:8888`. Open the Jaeger UI on `127.0.0.1:16686` and search for `polyagent-runtime`. The example uses Badger with a 24-hour span lifetime. Reuse the working directory on restart. Trace IDs cover individual claims. Use `runtime.run_id` across approval boundaries. The query API takes it as `GET /api/v3/traces` with `query.service_name=polyagent-runtime`, `query.start_time_min`, `query.start_time_max` and `query.attributes` set to the URL-encoded JSON object `{"runtime.run_id":"<run ID>"}`. Jaeger 2.23 ignores the form `query.attributes[runtime.run_id]` and returns every trace in the time range.

## Container stack

When replacing the inference service, drain model requests first. Keep the service name and wait for the old connections to close. The proxy sets `AIOHTTP_TTL_DNS_CACHE=0` so that new connections resolve the name again. Existing connections and the resolver's own cache can still affect a cutover. Before resuming, send a synthetic request through the running worker's keyed proxy route and verify the answer and upstream identity. A fresh DNS lookup or the proxy's liveness response alone cannot establish that the route works.

The [`Dockerfile`](Dockerfile) builds the CLI image, and [`deploy/compose.yaml`](deploy/compose.yaml) runs a single-host trial stack: `db`, `migrate`, `api`, `worker`, `litellm` and, under the `traces` profile, `jaeger`. Every service joins the internal network `app`. Only the API also joins `edge`, which publishes it on the host's `127.0.0.1`. Only `litellm` joins the existing network that reaches the inference service, so the worker, which runs the harness, reaches the model only through the gateway. Services have resource limits and do not restart by themselves. When the database volume is created, a bootstrap script makes a schema owner for `migrate` and one login each for the API and the worker with the roles in the [table above](#persistent-database). It runs only then, so keep the passwords.

The default Compose project is `polyagent-runtime`. For parallel stacks on the same host, pass a distinct `-p NAME` to every Compose command for each stack and choose a separate `RUNTIME_API_PORT`. Keep the project name stable to reuse the database volume.

The build creates one runtime image for `migrate`, `api` and `worker`, plus a separate proxy image. On the Docker host, write an environment file outside Git and start the stack. Replace the last three values with the inference service's base URL on its Docker network, its profile name and the name of that network.

```sh
env_file="$HOME/polyagent-runtime.env"
export RUNTIME_TOKEN="$(openssl rand -hex 32)"
(umask 077; {
  for name in POSTGRES_PASSWORD DB_OWNER_PASSWORD DB_API_PASSWORD DB_WORKER_PASSWORD DB_PROXY_PASSWORD; do
    echo "$name=$(openssl rand -hex 32)"
  done
  echo "LITELLM_MASTER_KEY=sk-$(openssl rand -hex 32)"
  printf "RUNTIME_IDENTITIES='%s'\n" \
    "$(printf '[{"tenant":"demo","user":"reader","approve":true,"id":"reader-cli","token":"%s"}]' "$RUNTIME_TOKEN")"
  echo "INFERENCE_BASE_URL=http://inference:8100/v1"
  echo "INFERENCE_MODEL=example-chat"
  echo "MODEL_NETWORK=inference-net"
} > "$env_file")
docker compose -f deploy/compose.yaml --env-file "$env_file" build
stack() {
  docker compose -f deploy/compose.yaml --env-file "$env_file" "$@"
}
stack up -d --no-build --wait db litellm
stack exec -T litellm python -I /etc/litellm/gateway_key.py issue 30
stack up -d --no-build --wait
docker compose -f deploy/compose.yaml --env-file "$env_file" ps
```

| Variable | Meaning |
| --- | --- |
| `POSTGRES_PASSWORD` | Required. The bootstrap superuser, used only inside the database container. |
| `DB_OWNER_PASSWORD`, `DB_API_PASSWORD`, `DB_WORKER_PASSWORD` | Required. The logins of `migrate`, the API and the worker. |
| `DB_PROXY_PASSWORD` | Required. A fresh hex password for the gateway database login. |
| `LITELLM_MASTER_KEY` | Required. Supply the administrative key only to LiteLLM. Keep the environment file and Docker access under operator control. |
| `RUNTIME_IDENTITIES` | Required. The [identities](#identities-and-startup) as JSON in single quotes, with an `id` on every entry. |
| `INFERENCE_BASE_URL`, `INFERENCE_MODEL` | Required. The inference service as the proxy sees it and its profile name. |
| `MODEL_NETWORK` | Required. An existing Docker network that reaches the inference service. |
| `RUNTIME_API_PORT` | Optional, 8787. The API's port on the host's `127.0.0.1`. |
| `RUNTIME_MODE` | Optional, `agent`. |
| `RUNTIME_TRACE` | Optional, `off`. Set `otlp` with `--profile traces`. |
| `INFERENCE_API_KEY` | Optional. The placeholder the proxy sends upstream. |

The worker has no health check. It checks its roles and the gateway at startup and exits if either fails, which `--wait` does not catch, so confirm in `ps` that it is still running. Use the [HTTP example](#http-example) on the Docker host with the port above. In `agent` mode inspect the actual outcome. An answer without a tool may be valid. A proposal waits for review. On a [generation refusal](ARCHITECTURE.md#tool-generation-decision), qualify another compatible deployment before retrying.

With `--profile traces` before `up` and `RUNTIME_TRACE=otlp` in the environment file, Jaeger joins the stack. It keeps spans in memory until the container stops, and its UI is not published. Query `http://jaeger:16686/api/v3/traces` with the [parameters above](#local-traces) from a container on the stack's `app` network. `docker compose -f deploy/compose.yaml --env-file "$env_file" down` stops the stack and keeps the database volume.

### Rotate or revoke the stack key

Use a fresh stack or have the database owner apply the gateway database, login and connection grants from [the bootstrap script](deploy/compose.yaml) before upgrading. Existing volumes skip initialization. Check other authorized runtime database logins before revoking public connect access. Preserve the ledger. The proxy uses its own database on the same server. Include its storage and connections in capacity planning. Review its spending records and retention before using real workloads.

Use the [issuer](deploy/gateway_key.py) inside one running proxy. The example lifetime is 30 minutes. Verify the printed deployment ID against the approved destination and record the expiry. The [LiteLLM virtual key](https://docs.litellm.ai/docs/proxy/virtual_keys) covers the `llm_api` route group and the single deployment by alias and ID. Both are needed for startup and governed calls. The API performs readiness probes and the worker makes model calls. Both mount the key volume read-only. Protect its contents and backups. This shared key cannot distinguish users or enforce the organization's network policy.

Before expiry, issue a replacement and verify the new key through readiness and a model request. Then retire the previous one. Use the same Compose project throughout.

```sh
stack exec -T litellm python -I /etc/litellm/gateway_key.py issue 30
# Confirm the deployment, readiness and actual upstream receipt before retiring.
stack exec -T litellm python -I /etc/litellm/gateway_key.py retire
```

For emergency withdrawal use `stack exec -T litellm python -I /etc/litellm/gateway_key.py revoke`. Check readiness, the previous credential and actual recipient counts. Stop admission if the proxy is unavailable. Revocation cannot retract a dispatched request. Reconcile the proxy's key inventory after an interrupted operation, volume loss or database restore. A lost creation reply can leave an unrecorded key. Resolve outstanding keys before reissuing. Keep debug logging off and independently constrain upstream network access.

### Commission a disconnected host

Use synthetic inputs. The default bundle supplies four Linux amd64 images for a governed document agent with local tracing. The optional configuration adds a [disposable KVM executor](#disposable-kvm-executor). Provision inference and independent checkers separately.

**Prepare on the build host**

Use a clean reviewed checkout and a dedicated build daemon. Stage the pinned PostgreSQL and Jaeger images from `deploy/compose.yaml` and build the runtime and LiteLLM with the [stack instructions](#container-stack). Confirm their full local image IDs with `docker image inspect`. Verify the source revision, build inputs, terms, dependency lock and absence of credentials in the images. Keep a persistent staging name for every image during export. If an image has no name, tag its reviewed ID with an unused local name before packing. Removing the temporary export tag could otherwise remove the source or conflict with a running container. Allow no concurrent changes to the staging tags. Use Python 3.11 or later.

Prepare a JSON inventory outside Git with exactly these fields.

| Field | Evidence supplied by the operator |
| --- | --- |
| `upstream` | The isolated service URL of the form `http://inference:8100/v1` with a single service name |
| `profile` | Approved served profile name |
| `model_sha256`, `template_sha256` | Lowercase SHA-256 of the approved model artifact or model manifest and of the conversation template |
| `terms_sha256` | Lowercase SHA-256 of the reviewed license and distribution record for the complete release |

```sh
python3 deploy/offline.py pack "$out" --runtime "$runtime_id" --proxy "$proxy_id" --inventory "$inventory"
```

For an installation with workspaces, qualify the command launcher first. To include browsing, qualify the [browser image](#observe-local-pages) for both commands and page observations. Review its kernel, libraries, browser, wheels, package terms and the Linux amd64 Docker client for use inside the worker image. Record those decisions in the release terms. Supply the full local ID of that single image. Use this form of the pack command.

```sh
python3 deploy/offline.py pack "$out" --runtime "$runtime_id" --proxy "$proxy_id" \
  --inventory "$inventory" --launcher "$launcher_id" --docker-cli /usr/bin/docker
```

Add `--browser` to require page observation. A browser image alone leaves browser tools off. The archive records the launcher source ID and the target configuration ID. Compare both with the reviewed export. The worker needs a Docker client compatible with its libraries and the target daemon. Preserve the client file's mode 0555 on executable, read-only media.

Use an existing private output directory outside the checkout. The command prints the bundle location and manifest SHA-256. Review the manifest, image IDs, stack, pricing file fingerprint, license, proxy configuration and package lock. Authenticate the manifest fingerprint and importer independently of the transfer medium. Preserve the separate deployment records and artifacts. Inventory entries are declarations. Verify the actual files and terms at the inference host before use. The bundled pricing map cannot establish the provider's bill.

**Install on the disconnected target**

Use a new Linux amd64 Docker Engine with the classic `overlay2` store, Compose and Python 3.11 or later. Verify the clock before issuing credentials or admitting leases. Deny external routes at the host and upstream. Use an exclusive daemon with no extra networks, containers, volumes or images. Mount the verified bundle read-only. Run the independently trusted importer from outside the bundle.

```sh
python3 deploy/offline.py install "$bundle" --sha256 "$approved_manifest_hash"
```

Before using the workspace variant, check that the operator trusts the worker with full control of the disposable host. Even a read-only socket mount grants that authority. Do not use this variant on a shared daemon. Require x86-64 KVM and sufficient memory for the guest and services. Keep the API and guest free of daemon access. Verify that the daemon is local and uses the dedicated socket at `/var/run/docker.sock`. Set `COLD_KVM_GID` and `COLD_DOCKER_GID` in the private environment file below to the positive numeric groups with read and write access to `/dev/kvm` and that socket respectively. Do not grant world access. The device group applies to the launcher and the socket group to the worker.

Stop on any failure. Discard a partially populated test host after collecting evidence. Generate new passwords, proxy master key and API identities locally using the variables in the [stack table](#container-stack). Use separate submitter and reviewer IDs and keys. Keep the environment file outside the bundle with owner-only permissions. Use a clean environment. Leave the project name, networks, upstream, mode and tracing settings as supplied. The two internal bridges are `cold_app` and `cold_model`.

```sh
cold_stack() {
  docker compose --env-file "$env_file" -f "$bundle/stack.json" "$@"
}
cold_stack up --no-build --pull never -d --wait db jaeger litellm
cold_stack exec -T litellm python -I /etc/litellm/gateway_key.py issue 30
cold_stack run --rm -T --no-deps migrate
```

Use the matching trusted `deploy/offline.py` and adjacent `deploy/gateway_key.py` for import and verification. The importer checks the issuer inside the proxy image against this copy. Follow the [key procedure](#rotate-or-revoke-the-stack-key) with `cold_stack` in place of `stack`. Attach only the approved inference service to `cold_model` using the name in the inventory. Verify all members of both networks. Inspect the deployment with the worker configuration before enrolling it.

```sh
cold_stack run --rm -T --no-deps --entrypoint polyagent-runtime worker inspect-deployment
```

Independently check all returned fields. Prepare the [policy](#govern-model-and-tool-calls) with `network` set to `offline`, exactly this target with `external` false, and only the subject and tool grants needed for the trial. To receive spans, authorize trace delivery and set the collector to `http://jaeger:4318/v1/traces`.

```sh
cold_stack run --rm -T --no-deps migrate install-policy /dev/stdin --if-version 0 < "$policy"
cold_stack up --no-build --pull never -d --wait
cold_stack ps
```

Check the worker after startup. Before each subsequent start, first run the independently trusted importer again in verification mode. It checks the transferred files, loaded image inventory and embedded proxy materials without loading or retagging images. Check the actual running configuration and mount sources independently. Resolve any change before admitting work.

```sh
python3 deploy/offline.py verify "$bundle" --sha256 "$approved_manifest_hash"
```

For workspaces, start the API and worker together using the command above. Compose waits for the worker's [guest probes](ARCHITECTURE.md#disconnected-startup) before starting a stopped API. On restart, first stop both services and use the same start command. Restarting only a worker leaves a running API open. The check records the startup result for that container lifetime. Monitor the worker loop and the job queue separately. Inspect the worker's exit status and logs. Keep the worker stopped if any check fails. Inspect the daemon for leftover launcher containers after an interrupted check. Restore the verified release, device permissions and host before restarting. Never retry an unresolved user dispatch to diagnose a startup failure.

From a trusted client inside the application network verify readiness and one approved read. Compare the approval ID, digest and call ID with the single `tool.completed` receipt for that read. Match its result to the approved document revision and content. Check the two model requests and the corresponding trace. Restart the API and worker under the same policy and repeat. Then remove the read grant in a new policy revision using the current version. Confirm that the next model request omits the tool and a proposed read cannot obtain an approval or receipt. Allow for batched trace delivery. If a query returns 404 with `No traces found`, retry the query for a bounded interval. Report missing spans if the interval expires. Verify all actual recipients and failed connection attempts separately. Internal bridges and a successful start alone cannot establish absence of attempted downloads. Keep the original registration and state volume for recovery. Do not reinstall the initial policy on restart.

For an enabled workspace, authorize `run_command` for a synthetic file and repeat the normal [command trial](#disposable-kvm-executor). If enabled, authorize `workspace_browser` separately for a [local page](#observe-local-pages). Compare each approved call and digest with the receipt and actual output. Check that no daemon socket, host file, key or external interface is visible to the guest. Repeat after restarting the services and after withdrawing the tool grant. On a default installation confirm that a workspace request fails and the command tool never reaches the model.

## Session workspaces

Use synthetic inputs on a dedicated test installation. Provision and qualify the [guest image](#disposable-kvm-executor) first. Run the migration. Use `RUNTIME_MODE=agent` and the same operator-approved `RUNTIME_KVM_IMAGE` (full `sha256:` image ID) on the API and the worker. Run `serve --external-worker` without Docker access. On the trusted control host set `RUNTIME_KVM_GID` to the numeric group of the local KVM device and run `work` or `once`. Never mount the control socket in the trial stack. The API readiness check does not test the external worker or KVM. A mismatched worker leaves a run queued. Verify the model service accepts all seven [strict definitions](ARCHITECTURE.md#tool-generation-decision) with both choice modes before relying on this mode. Record the exact definitions in order and distinguish runtime length checks from constraints enforced during generation. In a workspace trial, offer workspace tools first, followed by the versioned memory reader and then any enabled question tool. Check that the model preserves the listed file path. Try a separate memory document with the same filename and verify both approvals and results. The scripted integration test does not qualify a model.

1. Create a session. To supply files, send `PUT /sessions/{session_id}/workspace` with a complete text snapshot such as `{"if_version":0,"files":{"hello.py":"print(42)"}}`. Owners can replace the tree only at the expected version with no active run. The initial version is zero. The response gives the new version and digest. Retrieve the current snapshot with `GET` at the same URL. Append `?version=1` to inspect a previous revision. Restore it by submitting its files with the current version as the precondition.
2. Submit a run using the [normal headers](#http-example) and a body such as `{"prompt":"Read hello.py, then run it and report the printed value.","workspace":true,"max_tool_calls":2}`. Without the workspace flag, only the document tool and any explicitly enabled [question tool](#answer-a-question) are offered. A workspace run can send file contents, proposed changes and command results to the model gateway. Keep secrets out of inputs. Pattern checks are limited.
3. Inspect every proposed operation separately. Review `approval.call` including the tool, arguments, image, version and snapshot digest. Check `changes` for a patch. Inspect the whole snapshot before granting a command, which can read every staged file and run arbitrary code inside the guest. Approve only the exact digest inspected. A command cannot publish files. Use a separate approved patch for persistent changes.
4. Read the events and inspect the published version, command status, input hash, exit code and streams. The model gets a shortened copy of long streams except for [exports](#selected-build-outputs), which omit them. A final answer alone establishes no specific edit or test outcome. A non-null `unconfirmed_command` identifies a dispatch without a receipt. Check the worker and launcher before deciding on any fresh run. See [recovery](ARCHITECTURE.md#workspace-operations).

To resume in another client with the same owner and session ID, call `GET /sessions/{session_id}/runs?active_only=true`. The newest runs come first. Omit `active_only` to include completed runs. Set `limit` from 1 to 100 (default 20) and pass a non-null `next` as `before` to continue. Use the returned run ID to fetch the current details and review the full operation before approving. Reload the workspace and compare revisions before saving. The current policy applies to the entire revision, including Git attribution, on discovery, replacement and workspace run admission. A conflict requires reconciling edits with the latest revision.

The HTTP body limit is 100,000 bytes. Send the exact byte count in `Content-Length` for POST and PUT requests. A short body is rejected before admission. A disconnected caller may receive no response. Reconcile with the original operation or submission key. A snapshot holds up to 128 text files. The serialized guest job including arguments must fit in 262,144 bytes. Use relative ASCII paths with letters, digits, underscores, hyphens and non-leading dots in each component. Links and hidden paths are unavailable. The serialized workspace tool arguments are limited to 4,096 characters after JSON encoding. `workspace_list` lists five files or literal line matches per page. `workspace_read` returns up to 2,048 characters from a zero-based offset. `workspace_patch` takes up to 16 ordered creates, unique text replacements, moves or deletes. It rejects ambiguous matches, collisions and changes to the [protected names](src/polyagent_runtime/workspace.py). `run_command` takes one argument vector, for example `["python","-m","unittest","-v"]`.

For a replacement in a file with uniform LF or CRLF endings, the worker adapts line breaks in both the search text and replacement to the file before checking for a unique match. Mixed endings, bare CR in the file and files without line breaks use literal matching. Creation and Git import retain the supplied bytes. Review the original proposal in `args.changes`, the effective edits in `applied_changes` when present and the resulting diff in `changes`. Git handoff replays the effective edits. Finish pending edits before upgrading workers. A changed diff requires a fresh approval.

### Start from an earlier workspace

Run the [migration](#persistent-database). To continue the same run with its remaining allowance, use [resume](#pause-and-resume). To start new work with earlier files, use the source owner's ordinary credential.

1. Read `GET /runs/{id}/branch-points`. The run must have a pinned workspace input. Follow the last `cursor` with `?after={cursor}` until the array is empty. A page holds 20 entries by default. Set `limit` from 1 to 32.
2. Select the queued input, a completed tool, a confirmed pause or a terminal event. Inspect the version and digest against the source session's workspace and the event ID against its journal. Even an earlier point reports the source run's **current** `unconfirmed_call`. Check it before starting similar work. Wait for guest release. Pause the source first if it must stay still.
3. Send the entire selected object as JSON to `POST /runs/{id}/branches` with a fresh `Idempotency-Key`. The service must still use the pinned image. If the point no longer matches, read it again and review the change. Retry a lost response with the same key, source run, credential and body. This recovers the original `session_id` even if the new files have changed since then.
4. Inspect `GET /sessions/{session_id}/origin` and the new session's workspace at version 1. Only the selected files and their optional Git attribution carry over. The new session has no transcript, process, approval or check results. Owner-scoped memory remains accessible under its ordinary rules. Submit a separate run with its own limits, required checks and decisions. Inspect the original run for later changes and outstanding effects.

### Command discovery and cancellation

To recover a lost run ID, call `GET /jobs`. Follow a non-null `next` session ID with `?after={next}`. Pages contain up to 50 items by default. Set `limit` from 1 to 100 and start each new scan from the beginning. Each row identifies the session, run, call, generation, tool, workspace revision and starting event sequence. The job field `run_status` gives the underlying queue state. Check `GET /runs/{id}` for `pausing` or `paused`. Fetch `GET /runs/{id}/events` for output. To include the dispatch itself, pass `start_seq - 1` as the last seen sequence.

| State | What the record establishes |
| --- | --- |
| `dispatched` | The worker registered a guest and recorded the dispatch. The program may still be starting. |
| `terminal_ready` | The worker recently received a terminal frame in this generation. Use the call ID and generation together. Every [control](#interactive-terminals) still needs a live grant. |
| `terminal_unresponsive` | The last frame confirmation expired. New controls, preview grants and reads return 409 while the connection is unconfirmed. Poll again or cancel the run. Release and the command outcome are still unknown. |
| `stopping` | The run, lease or deadline no longer permits this dispatch. Cleanup remains unconfirmed. |
| `released` | The worker recorded guest release. Read `released_at` and the separate `outcome` in the run's jobs view. A null outcome means there is no committed result yet. |

After a 202 cancellation, poll the URL in `Location` until the slot is released. Retrying an explicit cancellation does not create another event. A 204 response says only that the run is cancelled and no guest remains registered as allocated. Monitor unresolved commands and outstanding model requests independently. Disconnecting a client leaves the worker in charge of the original call until completion, cancellation or expiry. Listing a command cannot revive a lost worker.

### Emergency session stop

For an ordinary cancellation, use the [run endpoint](#command-discovery-and-cancellation). For an incident, notify the operator with the tenant, user, session UUID and incident reference. Stop all old processes and [migrate](#persistent-database) before putting this procedure into service. Use the migration login only from a trusted control host. Set `DATABASE_URL` for that database. For immediate guest removal use the original Docker daemon, `RUNTIME_KVM_IMAGE` and `RUNTIME_KVM_GID`.

```sh
polyagent-runtime emergency-stop "$tenant" "$user" "$session" --incident "$incident"
```

Use 1–80 ASCII letters, digits, dots, underscores or hyphens for the reference. Keep private details in the incident register. The command permanently closes that session to API credentials and cancels its active run, including an outstanding review. It retains the first database login, reference, time, prior lease and affected run. Events and registered guest identifiers remain for authorized investigation. Guest removal destroys volatile state. Arrange independent evidence capture in advance if required.

* Read the JSON before declaring containment. `fenced` confirms the database stop. `cancelled` is null if there was no active run. Without a receipt, check the database and repeat the same command. A blocked transaction can delay the stop. If control is lost, isolate the host and revoke credentials independently.
* Exit 2 with JSON means the guest or worker is still unconfirmed. `reclaimed` records confirmed guest absence on the registered daemon. `none_pending` means there was no open registration. If the guest is unconfirmed, restore the original executor settings and connectivity and retry. Review the host for unregistered containers as described under [disposable KVM executor](#disposable-kvm-executor).
* Repeat after the prior lease expires. Exit 0 covers the registered slot and lease only. `no_lease` means there was no lease at the stop. `lease_elapsed` establishes expiry. Neither establishes process exit or the outcome of an already admitted call. A second invocation preserves the original incident.
* Reconcile each affected service independently. `mcp_tasks_to_check` counts cancelled runs with a scheduled MCP poll, even after an ordinary cancellation. Emergency closure blocks further MCP exchanges, including automated cancellation. A zero count cannot rule out a remote effect or a lost creation receipt. Check the peer with separate operator credentials.
* Close other affected sessions, including child sessions, individually. Disable affected schedules, isolate transferred copies and rotate shared service keys at their issuers. Existing shared memory, delivered data and independent services have their own lifecycles. There is no reopen command.

### Background commands

Stop all old services and [migrate](#persistent-database) before enabling background execution. An old worker could claim a command reserved for a supervisor. Keep an ordinary workspace worker available for proposals and follow-up.

1. On the same trusted control host and Docker daemon, start `uv run --locked polyagent-runtime supervise` with the worker's `DATABASE_URL`, `RUNTIME_KVM_IMAGE` and `RUNTIME_KVM_GID`. Omit model and API credentials. Use `supervise --once` to process at most one command. Allow the active command to finish on graceful shutdown.
2. Review a proposed `run_command` or `open_terminal` and send `{"digest":"<proposal digest>","approve":true,"background":true}` to `POST /approvals/{id}/decision`. Only the approver can select this route. Omit `background` for ordinary execution. A rejection or any other tool cannot select the supervisor.
3. Check `background_approval` in the run, then use [jobs and events](#command-discovery-and-cancellation) for the dispatch, output, cancellation and release. A missing supervisor leaves the command queued. The run deadline and the grant's dispatch window keep counting. The ordinary worker can enforce the run deadline. Cancel if the supervisor is unavailable.
4. Check `tool.completed` for the result and `command.returned` for handoff. The latter lets an ordinary worker continue the same run. Other sessions can advance meanwhile. The original session stays occupied. A client can reconnect to a running terminal while its supervisor is alive. After a supervisor crash, inspect [recovery](ARCHITECTURE.md#what-survives-a-worker-restart) and the dispatch outcome before considering a new command.

### Interactive terminals

Drain active terminals, migrate the database and upgrade the API, workers and background supervisors together. A worker refreshes the terminal window at most once per second on incoming frames. Confirmation expires after four seconds, independently of the run lease. A stalled connection can recover with another frame. A worker can die inside that window. Check acknowledgements even when the terminal is listed as ready. An earlier input retry can return its recorded ID without a new dispatch.

Build the [guest image](#disposable-kvm-executor) before using this tool. A workspace agent may propose `open_terminal` with arguments such as `{"argv":["python","-i"],"rows":24,"columns":80}`. Review the image, snapshot, dimensions and command before granting the `interactive` effect. The worker stays attached for the duration of the command. There is no host shell, separate network endpoint or persistent login.

Read [run events](#http-example) with the owner's credential. Wait for `terminal.ready`. Keep its `data.call_id` and top-level `generation` together. The PID only identifies a process inside this guest. To reconnect during the call, fetch events with the last observed sequence number in `Last-Event-ID`. Render `terminal.output` strings as untrusted text. The offset counts previously delivered characters. A PTY combines stdout and stderr and may echo input. The ordinary `run_command` path keeps the two streams separate.

Use an approval-enabled credential of the same owner to send one control per `POST /runs/{id}/terminal`. For example, replace the call ID and generation with the live values and give each new operation a unique 32-character lowercase hexadecimal ID.

```json
{"call_id":"b362ed10-613b-4350-9db6-9bfa51d084eb","generation":2,"id":"98bde00a38dc466885fcc5b1a0263d82","action":"write","text":"print(2+3)\n"}
```

| Action | Additional fields | Effect requested |
| --- | --- | --- |
| `write` | `text`, 1–512 UTF-8 bytes | Write to the PTY, including any newline supplied |
| `resize` | `rows`, `columns`, each 1–500 | Set the PTY window size |
| `cpu` | `millicpus`, integer 500–1000 | Set the running PTY launcher's CPU quota in thousandths of one CPU. Start at 1000, reduce to 500 for half a CPU or return to 1000. |
| `memory` | `memory_mib`, integer 768–896 | Lower or restore the PTY launcher's 896 MiB hard limit. The combined memory and swap limit follows the same value. |
| `interrupt` | None | Send SIGINT to the original program's process group |
| `stop` | None | Send SIGKILL to that group and close the guest on command termination |

For `cpu` or `memory`, check `terminal.ack` for the matching ID and requested value. The worker checks the running launcher's Docker configuration after a live update. For memory it also reads the private cgroup v2 limits `memory.max` and `memory.swap.max` and requires zero swap. Use a daemon and launcher with these controls. A failed update or check ends the exchange. A missing confirmation leaves the outcome unknown.

The limits last only for this call. They cannot exceed the initial allocation, extend the deadline or change the VM's 384 MiB of RAM or its virtual CPU count. The minimum CPU quota is half a CPU. The minimum memory limit leaves room for the guest, the 144 MiB tmpfs and launcher overhead. Lowering a hard limit under load can terminate the launcher. Check the guest record before retrying. Python cells do not accept these controls.

A 202 response confirms that the request is recorded. An identical retry by the same credential returns the same ID. Changing the request under that ID returns 409. Wait for `terminal.ack` or `terminal.withheld` before issuing another control. The latter means a pause prevented delivery. The runtime never replays the withheld control. At most 32 controls fit in a single call. Check its status and the write byte count. A partial write needs a separate decision for the remaining bytes. Even a full write only confirms delivery to the PTY. Check the program output for its effect. An unacknowledged control may be lost or have an unknown outcome. Do not resend it under a fresh ID without checking.

Use synthetic inputs. Controls and output are private session events visible to the owner. Output is capped at 8,192 bytes. A detected secret can withhold output. Earlier chunks cannot be recalled and split values can escape recognition. The model receives the outcome without the transcript. Its copy marks `transcript_visibility` as `owner_only`. For a signalled process, `signal_origin` is `unknown_self_or_external`. Neither field establishes that output was captured or that an external process sent a signal. When `command.stdout_truncated` is true, the worker states that the PTY capture exceeded its limit and was truncated regardless of `command.status` or `command.code`. On an unwithheld PTY receipt without truncation, the worker states that `command.stdout_truncated` is omitted because capture stayed within its limit and that omitting the transcript is visibility redaction, not truncation, and does not show whether the program printed output. Check the original capture in the owner receipt. A signal number alone cannot identify the sender. For status alone the worker asks the model to copy `command.status`. For an exact machine value read the matching `tool.completed` event at `data.result.command.status` and check its call and approval IDs. The command has up to 90 seconds of wall time, subject to its run deadline, with the usual CPU and memory limits. The launcher times out at 105 seconds and the outer exchange at 115 seconds. Cancelling the run interrupts the exchange. Check `guest_allocated` and `unconfirmed_command` as for [other commands](ARCHITECTURE.md#workspace-operations). A replacement worker cannot attach to a lost serial stream. It reclaims the guest and never automatically relaunches an uncertain command.

### Python cells

Upgrade the [database](#persistent-database), API and workers together and rebuild the [guest image](#disposable-kvm-executor). The migration adds a unique cell receipt index and allows the worker to publish the result. Drain active terminals before changing the image.

Use a fresh workspace and approve `open_terminal` with exactly `{"argv":["python-cells"],"rows":24,"columns":80}`. This selects a Python 3.11 process in the offline guest. The dimensions remain in the approved arguments and have no display effect. Wait for `terminal.ready` with environment `python-cells-v1`. The worker and guest must stay alive. Reload events after a client disconnect. Restarting the API alone leaves the interpreter running.

Use the [terminal control endpoint](#interactive-terminals) with an approval-enabled owner credential. Check the prior inputs and replies. Use the current call ID and generation, a new control ID, and the latest `head` as `parent`. Take the initial head from `terminal.ready`, then the next one from each `terminal.cell`. For example, replace the illustrative identifiers and parent in this input.

```json
{"call_id":"b362ed10-613b-4350-9db6-9bfa51d084eb","generation":2,"id":"98bde00a38dc466885fcc5b1a0263d82","action":"cell","parent":"be9d3cb7fa137b122162b3fa4068903aeeb01ae68261f58d4fea80f5324572ec","text":"n = 6 * 7\nprint(n)"}
```

For a bounded wait, save the reviewed cell control above as `cell.json`. Set `RUNTIME_CLIENT_TOKEN` to the approval credential. Reserve one extra control for an interrupt. Run `polyagent-runtime run-cell "$RUN_ID" cell.json --interrupt-after 3` on the API host. Use 1–90 seconds. This authorizes both the exact cell and a targeted interrupt if the client still has no reply after that interval. The clock starts when the client validates the HTTP 202 response. Only an applied input can trigger the interrupt. The CLI must stay connected. Closing the client leaves the ordinary asynchronous control in force.

The CLI prints the recorded cell with the next head. `interrupt_requested` identifies an interrupt accepted during this invocation. It can be null when replaying a previously interrupted cell. Check the journal for earlier requests. Only a `returned` reply exits successfully. An interrupt can race a completed calculation or be caught. Check the reply and any partial effects. The client allows five seconds of polling grace after the deadline for a late acknowledgement or result, plus transport time. An accepted interrupt starts a fresh five-second grace period measured from the interrupt request. On an unconfirmed result, reconnect to the event journal before acting. Repeating identical input reuses the cell and interrupt IDs but restarts the client's wait. Use a new ID and the returned head for the next calculation.

Each cell accepts up to 512 UTF-8 bytes of Python statements. Use `print` for values. The worker records the input, reserves a single dispatch and checks the live authorization as for other controls. An applied `terminal.ack` confirms handoff to the interpreter socket. Wait for `terminal.cell` with the same ID before authorizing another cell. A retry with the original ID and body can resolve a lost submission response. An old parent cannot authorize a new submission.

- Read `reply.status` and both text streams. Python capture keeps the first 1,024 characters of each stream and reports truncation. Direct file descriptor output is discarded. The interpreter can report `returned`, `error` with the exception type, `memory_error`, `interrupted` or `artifact_error`. The worker can substitute `withheld` for detected sensitive material or `invalid_reply` for malformed data.
- To collect one file after execution, include `file` in the same input. Supply a flat name such as `answer.txt` or `plot.png` with a stem of 1–64 ASCII letters, digits, underscores or hyphens. The helper reads a regular, single-link file of 1–4,096 bytes under `/work`. A preexisting file can be returned. The worker accepts UTF-8 text or the PNG signature and records the supplied bytes as Base64 with their length and SHA-256 under `reply.artifact`. Verify the contents independently before use. Keep them away from the API origin and never render the bytes as active content. Collection leaves the workspace revision unchanged.
- To interrupt an outstanding cell, issue `interrupt` with `target` equal to its control ID after its acknowledgement. Wait for the result. An interrupt can be caught or ignored. Partial changes to memory and files can survive an exception or interrupt. To end a settled session send `close` with its current `parent`. To force termination use `stop`. Reserve room for those controls in the 32-control allowance. If a control cannot be issued, cancel the run. Ordinary PTY writes, resizes and service previews are disabled here.
- The 90-second deadline and process limits cover the whole interpreter. Its process limit is one. Treat an input without a reply as unresolved. Inspect `command.unconfirmed_cell` on a terminal receipt and the run's `unconfirmed_command` and guest allocation on connection loss. The command summary for the model reports only the boolean `cell_unconfirmed` for this condition. A signal number alone does not identify the cause. A successful final model response gives no assurance that an individual cell returned.
- A new interpreter starts from its approved snapshot with no prior variables or guest writes. After losing a guest, inspect the original inputs and effects, approve a new call and deliberately resubmit only the desired sources with fresh IDs and parents. Randomness, time and earlier side effects can change the result. Never assume that repeating the text restores identical state.

### Terminal service previews

Migrate and [rebuild the launcher](#disposable-kvm-executor). Configure a separate identity with `"preview_only":true` and a unique ID such as `display` within the same tenant and user. Give it a separate token. It cannot approve, control a terminal, read session files or access the journal. Never assign its ID to someone else during an outstanding grant. Revoke before rotating an identity to a new recipient.

1. Approve an [interactive terminal](#interactive-terminals) for the exact foreground server. For a synthetic example, include a short UTF-8 `index.html` in the snapshot and use `["python","-u","-m","http.server","8011","--bind","127.0.0.1"]`. Wait for the startup message. The initial terminal approval alone exposes no service.
2. Check that fetching the root is safe to repeat and that the named viewer may see anything this program could return. Both the readiness probe and each read send a real `GET /`. A program can act on that request, read any file in its guest, or change its response. Do not offer sensitive inputs. A pattern check on the returned text can miss secrets.
3. With an approval-enabled owner credential, send the following JSON to `POST /runs/{id}/previews`. Use the actual generation and call ID and a fresh 32-character lowercase hexadecimal grant ID. Select a port from 1024 to 65535 and a lifetime of 1–90 seconds. The clock starts on grant. An earlier command exit, loss of lease, cancellation or run deadline cuts access short.

```json
{"call_id":"b362ed10-613b-4350-9db6-9bfa51d084eb","generation":2,"id":"4bc37683c5bf414a8b76f81082b201de","port":8011,"viewer":"display","seconds":45}
```

A 201 response gives the relative `path` and `expires_at` after a successful probe. An identical retry recovers the same grant without extending it. A changed request with the same ID returns 409. A failed probe gives no address. Check [response limits](ARCHITECTURE.md#workspace-operations), the server output and the journal before requesting a new grant. Each terminal allows 16 grants and 32 viewer requests in total.

Give only the path to the designated viewer. Use that viewer's bearer token for a GET on the exact path. Do not add query parameters, a body, an upgrade or a target URL. Display the JSON `text` field as plain text. Never insert it as HTML. The path grants no authority on its own. There is no forwarding of cookies or credentials, subresource loading, file download or script execution by the runtime.

Use an approval-enabled credential to `DELETE` the same path to revoke it, even if a read is pending. Repeating revocation returns 204. Revocation blocks later delivery checks. It cannot undo a request already sent to the guest or recall bytes already released. A 410 indicates expiry or revocation. A 409 can indicate a stale terminal, another outstanding read, a refused response or a missing acknowledgement. Check for `preview.dispatch` and `preview.result` before making another request. The service waits about four seconds for an exchange. It never automatically repeats an uncertain read.

### Import selected Git files

Run `prepare-git` from the installed runtime on the owner's trusted Linux workstation. Use an authorized standalone checkout with trusted Git metadata and a complete local object store. Use a Git executable supporting `--no-lazy-fetch` under `/usr/local/bin`, `/usr/bin` or `/bin`. The service never opens a repository on the caller's behalf. The CLI needs no model, runtime credential or database.

```bash
umask 077
request=$(mktemp)
polyagent-runtime prepare-git --if-version 0 "$CHECKOUT" "$FULL_COMMIT_ID" lib/task.py tests/test_task.py > "$request"
```

To select all tracked files under a named directory, use a separate `--tree lib` option in place of `lib/task.py`. Repeat the option for disjoint directories. Put individual files before the options. Each directory must exist at that commit and contain files. An empty selection, overlaps, a restricted entry anywhere in the selection or more than 128 files rejects the entire request. Narrow the selection to explicit paths to omit files. Keep the encoded request within 100,000 bytes including the final newline.

Check the exit status. Review the selected paths, text, commit and blob IDs in the private JSON file. Send the reviewed bytes as the [workspace PUT](#session-workspaces) body using the owner's credential. The version is a precondition for replacing the **whole** snapshot. Keep the request out of logs and Git. On conflict inspect the latest snapshot and recalculate the proposed changes before making a new request.

Use the full lowercase SHA-1 or SHA-256 commit ID and explicit UTF-8 text files. Raw blobs preserve line endings. No worktree, index or filter supplies the file contents. The reader rejects linked worktrees, alternates, symlink entries, submodule entries, directories given as files, hidden paths and [selected sensitive names](src/polyagent_runtime/git_snapshot.py). These rules and content patterns cannot recognize every secret. Inspect every selected file. Submodules require a separately reviewed checkout. Large trees, binary data, links and executable modes are outside this text format.

The upload records the optional owner-supplied `git_source` on that revision. The API verifies the file set and recomputes each blob ID. It cannot verify repository access or commit membership. Compare against the trusted checkout before relying on attribution. A subsequent patch has its own revision. Retrieve `GET /sessions/{session_id}/workspace/diff?base=1&target=2` with positive stored version numbers to compare their digests, source attributions where available, changed file hashes and unified differences.

For `workspace_list`, use an empty query for file paths or a literal substring for matching lines. An empty content search says nothing about file names. To check for a file, list paths with an empty query. Start at offset zero. Each page has at most five matches. For a complete list, verify that each approved call kept the same query and used the preceding result's `next` offset until `next` was null. If the requested subset is already complete, no further page is necessary. A model can answer early. Check the receipts before treating the answer as exhaustive. Use [ordered steps](#require-workspace-observations-in-order) when the required offsets are known.

For a workspace run, `workspace_symbols` takes a Python file path and a zero-based offset. It returns up to five lexical class or function declarations in source order. These names can include nested declarations and are limited to 128 characters. Tokenization can fail on incomplete source. It does no type analysis. Match its one-based line number and SHA-256 to a literal `workspace_list` search. The line digest omits the line ending, while the file digest covers all UTF-8 bytes. Review each request and [recover](ARCHITECTURE.md#workspace-operations) it like any other workspace read.

For an ordinary workspace request without required checks, the system instructions tell the model to answer plain or tool-forbidding questions directly and to propose a requested workspace, command or terminal operation instead of answering without a receipt. Tool selection remains automatic under current policy and each proposal still requires approval. A model can still answer early or propose an unwanted call, so inspect `tool.completed` receipts and reject unnecessary proposals. For an ordinary workspace request, the final model call includes a reminder to respect a request for a value alone, even with a single approved operation. Check the actual answer before passing it to another program. The runtime preserves any extra text the model supplies. Use [recorded task evaluation](#evaluate-recorded-tasks) to compare the expected answer separately from the tool receipt.

### Read a captured command stream

For a paged stream the model sees the first and last omitted character indexes in the preview. Both are zero-based and inclusive. An omitted range can span multiple pages. The marker does not grant access, request a page or establish that the model read it.

A `run_command` receipt with more than 1,024 captured characters on either stream lists the corresponding virtual files in `result.output_files`. Use the original tool step and `stdout` or `stderr`. The model initially sees the first and last 512 characters with an omission marker. The preview's truncation flag describes that shortened view. Check `capture_truncated` separately. When true, the guest also omitted bytes beyond its 8,192-byte stream cap. Even the last available page ends at that capture boundary. The SHA-256 covers the UTF-8 encoding of the captured text.

Owners can read a page directly, for example `GET /runs/{id}/outputs/1/stdout?offset=1024&length=512`. Use a zero-based character offset and a length of 1–2,048 characters. Defaults are 0 and 2,048. Continue at `next` until it is null. Check the source version, binding and hash when joining pages. An unavailable file, including a withheld or short stream, returns 404. An invalid range returns 422. Current session and workspace clearance still apply.

When no test command is supplied, identify the project’s test entry point before approving an execution. The default Python guest omits site-packages. After an edit, a reminder can prompt the model to propose a requested retest. Verify the new revision before accepting it. A command in answer text has no execution receipt.

In an ordinary multi-step workspace request the model can see a new tool list after each approved operation. The worker reminds it of the tool-call limit and the requested answer format. After a required command exits with code zero and complete, visible, nonempty stdout, the worker can remind the model of the requested answer format even with calls left. Explicit execution counts have their own reminder. Further calls still require approval. Compare the actual answer with the request and the recipient’s copy. The worker does not rewrite the model’s answer. In ordinary requests with required checks, the opening prompt asks for the user's order. After an approved operation the reminder lists only checks still to attempt on the current revision. After listing files, budget the next requested check before optional reads. For a requested repair, allow a source read, a persistent workspace patch and every final check. File edits inside a command disappear with its guest. An observed failure counts as an attempt. It still prevents success. A patch makes every command due again. Review a proposed repeat against the actual need. If the first required command exits nonzero or a signal terminates it before any patch, the worker can remind the model to continue the requested steps. This requires enough tool calls for a patch and all final checks. A signal stays recorded as `signalled` and cannot trigger [repair of a known failure](#repair-a-known-workspace-failure). This hint does not request an edit or guarantee a repair. For a verification-only request, reject any proposed edit. For delivery of an unchanged range from a completed command, use [a separate approved read](#return-an-approved-string).

For a diagnosis after one command, set `max_tool_calls` to 1, omit required checks and steps, and approve only the requested command. If a signal ends it, the worker can remind the model that the receipt alone cannot identify the sender. Check the answer against the recorded output. A program can signal itself. In a fixed sequence a signal stops the run with `required_step_failed` before the model answers. A required check cannot pass on a signal.

If an ordinary workspace run has no required checks and exhausts its tools with a file read or patch after a command, a new answer starting with `<tool_call>` fails with `incomplete_response`. The worker allows verbatim quotations from visible user and tool messages. Inspect the last approved effect and workspace revision before resuming. A prose suggestion or another call format can still reach the recipient without execution.

For an agent to examine the middle of a stream, allow another tool step and, where a policy applies, register `read_output` in the result labels and permit it for the relevant classes. The model supplies `step`, `stream`, `offset` and `length`. Review the bound source and exact range before granting this read. It cannot launch a process. Denial keeps the owner's original receipt. A proposed page outside the capture fails with `range_unavailable`. The model can only request pages from its current run. Terminal transcripts and browser captures have no such tool path.

### Commit a reviewed workspace locally

Use a trusted, exclusive Linux checkout with its own Git directory and a configured local author. Review the baseline, repository configuration, filters and hooks first. Use hooks that cannot execute generated files on the workstation or send data. Keep the checkout and its parent directory private. Worktree creation materializes the remainder of the baseline as well as the approved changes. Run generated programs only in the isolated executor.

Start with a [Git import](#import-selected-git-files) and a workspace run that starts on that exact revision. Use a successful terminal run with no unconfirmed operation. Stop other writers for the review and commit. Give the owner process a scoped API credential in `RUNTIME_REVIEW_TOKEN`. Keep the API on loopback. The credential permits reading the run. Local Git authority belongs to the operator.

```bash
polyagent-runtime commit-git "$CHECKOUT" "$RUN_ID" --port 8787
```

Inspect the returned JSON in private. Check the complete before and after text, deleted paths, modes, baseline ref and commit, workspace digest, proposed Git tree and destination. The owner client uses `GET /runs/{run_id}/git-handoff` to retrieve the verified input, ordered edits and current terminal revision. It replays each edit and compares the final files. The proposal includes every change from the imported selection to the final revision. Compare the original and proposed modes. A move keeps the source mode, even after editing. A new file begins at 100644. A new file cannot replace an unselected baseline file. The command uses a disposable index and object store for review. The original worktree must be clean. Stop on an unexpected path, filter, hook or executable effect. A successful run can have no tests. Even a tested workspace covers only the selected files. `full_tree_tested` stays false.

Only after review, supply that proposal's exact digest. This is an owner decision on the workstation. No agent tool has this authority.

```bash
polyagent-runtime commit-git "$CHECKOUT" "$RUN_ID" --port 8787 --approve "$DIGEST"
```

The command rechecks the session revision, original Git blobs and local checkout. It creates a sibling worktree and a new branch, both named `polyagent-<run-id>`. It preserves the original branch as the restore point. It checks the resulting parent, tree, branch and approval trailer. The session check and the local Git transaction use separate systems. Later session edits cannot change the approved tree.

If a reply is lost, repeat the same command with the original digest. An existing destination can only return a matching clean commit. On any conflict or hook failure, inspect both worktrees and the branch before doing further work. An incomplete checkout or a rejected or altered commit can remain for inspection. Keep unrelated edits. The command never resets a branch, removes a worktree or publishes anything.

### Restore only the owner worktree

Use the same trusted, exclusive checkout with a complete index and a filesystem that preserves Unix executable modes. Stop concurrent editors. Preserve the original baseline and branch. Keep a backup independent of the worktree. Inspect the linked directory, baseline, commit and reverse diff in private. Compare them with your original approval. A matching commit message alone proves no authority. This operation needs local Git authority only.

```bash
polyagent-runtime restore-git "$CHECKOUT" "$RUN_ID"
polyagent-runtime restore-git "$CHECKOUT" "$RUN_ID" --approve "$RESTORE_DIGEST"
```

The second command checks for pending edits again, including ignored files in the linked worktree. It detaches that worktree at the baseline. It leaves the primary checkout, local branch, remote refs and review requests intact. Publish or open any intended review before detaching. Later publication requires the worktree to be back on the corresponding approved branch.

After an interruption run the same approved command to inspect state. With an existing intent it cannot switch branches again. Check `current` against the baseline and `preserved` against the approved commit. For a refusal, a changed ref or an unconfirmed checkout, inspect both worktrees and the index before deciding how to recover. A switch interrupted during file writes can leave partial changes.

### Publish to a registered bare Git receiver

This path transfers Git objects between two trusted, separately managed repositories on the same protected filesystem. It needs direct access to both. Use a dedicated private bare receiver with the same object format, a matching baseline branch, no object alternates and no external writers to the receipt namespace. The operator must be allowed to install objects and create refs directly. This uses Git pack transfer and ref transactions. It does not implement hosted branch protection or run receive-pack hooks. Do not point it at a hosted repository's backing store. Keep these repositories off mirrors that publish private refs.

1. Complete [local review](#commit-a-reviewed-workspace-locally). Independently verify the destination, its access rules and what a newly visible branch can trigger. Use the following commands only on the trusted pair. Set both variables to canonical absolute paths. Keep the registration, filesystem identity, permissions and source fixed through the operation.

```bash
git -C "$CHECKOUT" config --local polyagent.receiver "$BARE"
git -C "$BARE" config --local polyagent.acceptFrom "$CHECKOUT"
polyagent-runtime publish-git "$CHECKOUT" "$RUN_ID" --port 8787
```

2. Inspect the publication proposal including receiver identity, baseline, destination branch, Git tree, exact commit, author and message. Recheck the original local review and any effects on the receiver. The commit approval covers local changes only. With a separate decision use the **publication** digest.

```bash
polyagent-runtime publish-git "$CHECKOUT" "$RUN_ID" --approve "$PUBLICATION_DIGEST" --port 8787
```

3. If the response is lost, query the original operation. This query requires neither the API token nor a running service.

```bash
polyagent-runtime git-receipt "$CHECKOUT" "$PUBLICATION_DIGEST"
```

Compare `recorded` and `current`. A `published` response confirms matching receiver refs at lookup. A `moved` result means the branch no longer matches the recorded effect. Preserve intervening work. An `unknown` result means an intent exists without a verifiable receipt. Both outcomes return a nonzero status. Inspect the receiver before any new decision. Object bytes may already be present even if ref creation failed. Never republish on the strength of a missing response. A local edit, branch switch or worktree recovery does not undo publication. This command requests no review and runs no deployment.

### Publish and request review on private Gitea

Use the owner checkout and verified local commit from [the local handoff](#commit-a-reviewed-workspace-locally). This path uses normal Git HTTP and the [Gitea API](https://docs.gitea.com/development/api-usage/). No direct access to the server's storage is needed.

* Use a trusted private, non-mirror repository with pull requests enabled and Actions disabled. Inspect any webhooks, mail, external CI, access grants and publication policy. The operator must authorize the effects of creating the branch and opening the request independently. Use one writer for the entire operation. Protect the base, work branch, service identity and configuration from concurrent changes. Git transport and pull request creation are separate operations. The service can accept a change between the final observation and the write.
* Use SHA-1 Git objects, a single-component baseline branch and a dedicated account scoped to the target. Keep `RUNTIME_GITEA_REPOSITORY` and `RUNTIME_GITEA_TOKEN` in the owner process only. Set the repository to the exact HTTPS URL ending in `/owner/repository`, without a suffix, query or credentials. A private loopback trial can use `http://127.0.0.1:port`. Supply an access token independently for that service. The trial uses `read:user,write:repository,write:issue`. Use a trusted system certificate store. Do not export these settings into the runtime, model gateway or guest.
* First inspect the destination URL, repository ID, account ID, baseline, branch, commit, tree and author record. Withhold approval on any difference. The command checks the remote baseline and asks Git to create an absent branch. An existing branch cannot be advanced by this command.

```bash
polyagent-runtime push-gitea "$CHECKOUT" "$RUN_ID"
polyagent-runtime push-gitea "$CHECKOUT" "$RUN_ID" --approve "$PUSH_DIGEST"
```

Inspect the resulting branch and the proposed title, body, head and base. The pull request identifies the run, publication and commit hashes. It makes no test claim. To send that proposal to the same private project, approve its own digest.

```bash
polyagent-runtime review-gitea "$CHECKOUT" "$RUN_ID" --publication "$PUSH_DIGEST"
polyagent-runtime review-gitea "$CHECKOUT" "$RUN_ID" --publication "$PUSH_DIGEST" --approve "$REVIEW_DIGEST"
```

Keep both digests. After an interruption use either to look up the result with the original Git checkout and Gitea credentials. This works without the runtime API.

```bash
polyagent-runtime gitea-receipt "$CHECKOUT" "$REVIEW_DIGEST"
```

A push lookup checks current refs. It cannot prove which writer installed an identical commit. A request lookup checks the matching author's request and returns its number and status. The owner checkout stores the first verified number and server ID. If the creation response was lost, recovery requires a unique request from this account on this repository and branch, across open and closed requests. Preserve the private refs, including when copying the owner's checkout. Confirm the number and exact files from a separate reviewer account. A moved ref, a closed request, a missing or ambiguous match or a lookup failure requires investigation. Keep the original intent and do not resend. This command cannot merge or deploy.

For an isolated integration test set `RUNTIME_TEST_GITEA` to a trusted Gitea executable with PostgreSQL support and run `uv run --locked --group demo python -m pytest tests/test_forge.py` as an unprivileged user. The test uses loopback, two temporary accounts and a disposable database. It exercises Gitea 1.27.3. Without the executable the live case is skipped.

### Reverse a published tree

Use the owner checkout, protected private refs and the original publication digest. Keep the original receiver policy in force. Check the proposed inverse commit, author, date, project, parent, branch and diff. Check any effects of updating a review branch. Review the original grant and obtain a new decision. Use only the matching transport.

```bash
polyagent-runtime reverse-gitea "$CHECKOUT" "$PUSH_DIGEST"
polyagent-runtime reverse-gitea "$CHECKOUT" "$PUSH_DIGEST" --approve "$INVERSE_DIGEST"
```

For a paired bare receiver use `reverse-git` with the `publish-git` digest instead. Both commands work independently of a local restore and the runtime API. Keep the entire approval value, including the proposal timestamp. The command appends a direct child with the baseline tree to the published branch. It never moves the primary checkout or the local branch.

After a lost response, run the first command again without approval. An existing reservation makes the command query the receiver. If no reservation exists, it can only show a proposal. Inspect a moved or unknown result without resubmitting. Verify the parent, restored tree and current branch using a separate authorized checkout. Use actual Git objects to check file contents and modes. Check related reviews and downstream effects separately. A published inverse preserves history. It cannot retrieve copies, remove exposed secrets, cancel CI runs or undo a deployment.

### Deploy a stateless function

Use an isolated single-operator Linux control host and synthetic data. This target serves one Python entry point per activation on loopback. Each invocation runs in a fresh offline KVM guest with a single argument and returns bounded text. The lifetime of an activation is independent of the runtime worker and the HTTP process. The target allows one launch at a time, including probes. Do not use it for background jobs, mutable application data or requests containing secrets.

1. Prepare a dedicated empty PostgreSQL database, a trusted control account and the [KVM launcher](#disposable-kvm-executor). Set `RUNTIME_RELEASE_DATABASE_URL` to that database. Never share it with a tenant, agent or application. Protect the database, backups and accounts like the source checkout. They hold source, examples and approvals. Use a direct connection with session affinity. Pin `RUNTIME_KVM_IMAGE` to the image ID from the run, and set `RUNTIME_KVM_GID`. The target records the daemon, image, group, port, protocol and caller fingerprint.
2. Generate a unique random key of at least 32 bytes encoded as unpadded base64url. Supply it through `RUNTIME_RELEASE_KEY` only at initialization, at service startup and to the one authorized client. Use a fresh target for another audience. Never pass model, runtime or Git credentials to the serving process. Initialize once. Start the service separately under supervision.

```bash
polyagent-runtime init-release calculations --port 9092
polyagent-runtime serve-release
```

3. On the control host bring a successful, current Git-backed run through [local approval](#commit-a-reviewed-workspace-locally). Keep the same target database and launcher settings. Supply `RUNTIME_REVIEW_TOKEN` to the deploying process to read the run. Keep the specification outside the checkout. Choose only the final files needed by the function. Include the entry point itself. Provide 1–8 distinct example inputs with exact expected standard output. Each guest receives the input string as `sys.argv[1]`. A successful run alone does not authorize activation.

```json
{"entry":"plus.py","include":["plus.py","maths.py"],"checks":[{"value":"4","expected_stdout":"7\n"}]}
```

4. Review the complete selected source, run, Git tree, commit, target identity, audience, current generation, entry point, image and examples. The new decision authorizes the listed probes and enables repeated invocation by this client with other inputs. Check that the client may learn any part of the package. Do not use this for sensitive code. Recheck the proposal on each change.

```bash
polyagent-runtime deploy-run "$CHECKOUT" "$RUN_ID" "$SPEC" --port 8787
polyagent-runtime deploy-run "$CHECKOUT" "$RUN_ID" "$SPEC" --port 8787 --approve "$DEPLOY_DIGEST"
polyagent-runtime release-receipt "$DEPLOY_DIGEST"
```

Save the digest before execution. After a lost response, use the receipt command. An operation remains unconfirmed if a probe was interrupted before the final decision. Do not resubmit an uncertain operation. A wrong answer leaves the previous version active. An activated record is historical. Compare its operation with the current active identifier. Activation establishes which program the target selected. Verify reachability separately.

5. From the authorized client send `POST /invoke/{generation}` to the target port with a bearer credential and JSON such as `{"value":"8"}`. Use the actual current generation. Check the operation and output against a fresh example. A 401 means authorization failed. A 409 can indicate a stale generation, an occupied launcher, an invalid result or a failed execution. Do not automatically repeat an uncertain invocation. Treat output as untrusted text. Each invocation has access to the selected source and the one input. The launcher checks the image, input digest, exit status and output bounds. Screening cannot identify all secrets.

6. Review any previously activated package before bringing it back. Use the same procedure to inspect the current generation and obtain a **new** approval. Rollback reruns the original checks and selects the older program under a new generation. It restores neither external data nor schemas. To stop, separately inspect and approve the stop operation.

```bash
polyagent-runtime rollback-release "$OLD_DEPLOY_DIGEST"
polyagent-runtime rollback-release "$OLD_DEPLOY_DIGEST" --approve "$ROLLBACK_DIGEST"
polyagent-runtime stop-release
polyagent-runtime stop-release --approve "$STOP_DIGEST"
```

A stop retires the route even when the daemon is unavailable. Inspect the recorded guest separately. If the server dies during execution, the next authorized launcher acquires the target lock and reconciles the recorded guest on its original daemon before executing. Preserve the record if the daemon is inaccessible. Do not treat an inactive route as evidence that a guest was destroyed. Keep calls disabled after restoring a database until all later stops and other decisions have been reconciled.

### Require workspace observations in order

For a one-time sequence on an agent workspace, specify each operation and its exact arguments in `required_steps`. Set `max_tool_calls` to the sequence length for fixed steps. With no steps, the model still chooses which optional tools to use. A prompt or the `browser` permission alone cannot guarantee execution.

```json
{
  "prompt": "Run both scripts in order. Report only what the first printed.",
  "workspace": true,
  "max_tool_calls": 2,
  "required_steps": [
    {"tool": "run_command", "args": {"argv": ["python", "observe.py"]}},
    {"tool": "run_command", "args": {"argv": ["python", "second.py"]}}
  ]
}
```

Choose from `workspace_list`, `workspace_read`, `workspace_symbols`, `workspace_browser` (enable `browser`), `run_command` and `read_output` (reference an earlier command step in this run). Apart from [read-only plans](#request-a-read-only-plan), do not combine the sequence with another workflow, document requirements, questions, streaming, MCP, interactive browsing, uploads or collection. Review each proposal with origin `required_step` and its workspace binding. A refusal stops the sequence. The model receives the observations for its answer after the last approved step. Success requires matching receipts for every step. A command that exits with a nonzero code still supplies an observation. Use [required checks](#required-command-outputs) for a passing exit and expected stdout. Each check must correspond to a command in the sequence. A specified execution count must match.

To require a complete listing, literal search, file or Python symbol list without knowing the number of pages, set `all_pages` on the corresponding step. Start at offset zero and reserve enough calls for the pages and any later operations, up to eight calls in total.

```json
{
  "prompt": "Return every matching file path in order.",
  "workspace": true,
  "max_tool_calls": 4,
  "required_steps": [
    {"tool": "workspace_list", "args": {"query": "lantern", "offset": 0}, "all_pages": true}
  ]
}
```

Each non-null `next` requires a new approval with the same query or path. A refusal cancels the run. If the remaining calls cannot cover the known steps, the run fails with `required_step_limit` before asking the model. Prior approved effects remain. Unused slots expire with the sequence. In a later `read_output` step, refer to the command by its one-based position in the submitted list. Verify the actual command number after expansion in the approval. Compare the final answer with the receipts separately.

Drain pending work and update workers and the API together before accepting sequences. Older workers do not enforce them.

### Required command outputs

Set `required_checks` on a workspace run to check exact standard output against an owner-supplied example. Include the final newline when expected.

```json
{
  "prompt": "Implement addition in answer.py. Run the example after the last edit.",
  "workspace": true,
  "max_tool_calls": 4,
  "required_checks": [
    {"argv": ["python", "answer.py", "2", "3"], "expected_stdout": "5\n"}
  ]
}
```

List each argument vector once. Reserve one tool slot and a separate approval per execution, plus slots for required reads and other operations. The example must be nonempty UTF-8 text of at most 8,192 bytes without NUL or a replacement character. The request event retains a SHA-256 digest of the expected text. Short answers can be guessed from a digest. Use synthetic examples. The model sees each required vector and any observed output. It can propose other calls subject to the usual approvals.

For an exact count on an ordinary agent run, include `"executions": 2` in the check object to require two separate calls with that exact `argv` on the final revision. Set the count to 1 for a single call. Omit it for the existing latest-result rule. Free text alone does not enforce a count. Repair and delegated tasks reject explicit counts. Stop older workers before accepting these requests and settle outstanding runs before a downgrade. Older workers only understand the latest-result rule.

The limit applies to that vector on each workspace revision. A patch starts a new count even if it restores earlier content. Use `run_command` for that exact vector. The runtime rejects `open_terminal` with the same vector, including changes to a pending approval. A different command still requires review. Inspect the actual program and arguments for equivalent effects. The runtime rejects a proposal over the limit with `outside_task` before another approval. A failed execution consumes a slot. A later success cannot replace that failure on the same revision. For a counted check, inspect every row in `checks` by its one-based `execution`, total `executions`, approval ID and call ID. Only the slots on the final revision can pass. For new counted runs, match each row to the corresponding `tool.completed` event. Its `result.check` gives the same one-based position and total alongside `result.version`. The model sees these counts too. A position records a completed attempt even if the command failed. Inspect the command outcome and check the generated answer separately.

If the model answers before all checks have run on the latest revision, the worker can ask for the first outstanding command in request order. The pending approval and its `approval.requested` event carry `origin: required_check`. Review the full command and current files. Each remaining command needs a fresh decision, a tool slot and a budgeted model follow-up. After each receipt the model can propose another operation. If it answers early again, the worker recomputes outstanding checks on the current revision. For ordinary agent runs, the model can propose a new workspace patch only when enough tool slots remain for the edit and all required check executions on the new revision. The worker still honors existing approvals and pinned steps. Other proposals can consume remaining slots. Check the actual retest receipts before using the result. It discards the premature answer and asks for a new one after the approved command.

For an ordinary agent run, if the first required command exits nonzero before any edit and enough tool slots remain for a patch and all checks, budget for one more model request when the model immediately answers in text. The worker asks it to follow the remaining user instructions if any. Review each new proposal separately. For diagnosis only, decline any proposed edit. A text answer cannot turn a failed check into a pass.

For an ordinary workspace run without required checks, budget for one extra model request when the latest command exited nonzero and the model answers in text immediately after an edit with tool calls left. If context permits and `run_command` is available, the worker offers only that tool or a final answer on reconsideration. The first proposal after the edit still has the ordinary tool selection. Review any new proposal independently. For a requested retest, verify the original command and its receipt on the edited revision before accepting the answer.

Check `checks` on the run. For each row, compare the tested revision to the run's published revision. Inspect the receipt using the call and approval IDs. A missing run, stale revision, launch error, timeout, signal, nonzero exit, withheld or truncated output, empty standard output or wrong text cannot pass. Inspect separate independent cases before accepting a solution.

### Repair a known workspace failure

For an agent run on an existing workspace, use this request when you know the broken file and the exact symptom. Supply a separate Python test that exercises that file. Review its contents before granting execution.

```json
{
  "prompt": "Repair addition in calc.py without changing the test.",
  "workspace": true,
  "max_tool_calls": 4,
  "repair": {"path": "calc.py", "failure_stdout": "3\n"},
  "required_checks": [
    {"argv": ["python", "check.py"], "expected_stdout": "11\n"}
  ]
}
```

Migrate the database and upgrade the API and workers together. Deploy the inference gateway with strict single-call support for `required` first. Check that an upgraded worker can take a repair. Older workers cannot see these jobs in the migrated queue. Drain them before rolling back. Install a policy permitting all three operations and the internal Chat Completions deployment. The proxy must be on loopback or an internal service name. Messages and alternate deployments cannot take over the proposal.

Use one existing source file of at most 2,048 characters and one required Python command. Omit other task modes, required reads, partial output and exact delivery. Pin one complete nonblank failure example of at most 1,024 characters, including line endings.

- `failure_stdout` must differ from the expected output. The test must exit with 0 or 1 and empty standard error.
- For a top-level assertion in the test, replace `failure_stdout` with `failure_stderr`. Supply the full Python traceback, including the single frame under `/work/`, the final `AssertionError` line and any message. The test must exit with 1 and empty standard output.

Approve the check first. A pass ends the run immediately. The worker requests the source only on a complete match to the failure example. Any other failure ends the run without a repair. After the approved read (`approval.origin` is `repair_read`), one model request can propose a literal replacement. `required_proposal` means the model was required to use the patch tool. If the approval includes `replaces`, `origin` identifies the initial proposal and `by` identifies the editor of the current arguments. Inspect the actual change and reject guesses and hard-coded answers. An empty or invalid proposal ends the run without writing. Approve the same test again on the edited revision.

The sender receives a pass statement naming the tested revision. Inspect the command receipt and compare [workspace revisions](#session-workspaces) before relying on the change. Check independent inputs. A failed retest leaves the approved edit as the current version for the next run. To restore the earlier files, submit that snapshot with the latest version as the precondition.

Keep the policy version fixed through delivery. Repairs are isolated from conversation history and checkpoints. If a worker loses the proposal after dispatch, inspect the run before submitting a new request. Recovery cannot dispatch another proposal. For exploratory tasks without a known symptom, omit `repair` and review the agent's ordinary proposals.

### Result origin and observations

Read `result_origin` alongside `result` in the run response. A channel returning an answer also identifies its origin. The event stream keeps its existing records. Fetch the run for the origin after a terminal event.

- `model` identifies a generated answer. Verify the content independently even when the run succeeded, the requester acknowledged it or a required command passed.
- `tool_receipt` identifies an exact value from an approved operation. Treat the value as untrusted.
- `check_report` identifies the runtime's pass statement for a pinned repair. Compare the revision and command receipts in `checks`.
- `demo` identifies output from the demonstration route.

For browser runs, use `GET /runs/{id}?observations=true` or `polyagent-runtime run-status "$RUN_ID" --observations`. Display `browser_observations` separately from the model's answer. Each entry links to the completed operation by sequence, call, approval and workspace revision. An empty list means no completed navigation or interaction was recorded. Check the operation status, selected zero-based tab, frames and interaction effect before interpreting the accessibility text in `aria`. Treat this text as untrusted and check `aria_truncated` before quoting it. For older observations the combined truncation flag is used when no separate text flag exists. A page can change or misrepresent a fact. These reads neither acknowledge the result nor run a tool.

### Evaluate recorded tasks

Use a trusted control host with a local API and a session owner's credential in `RUNTIME_REVIEW_TOKEN`. Keep the reference files and reports outside agent access. This command only reads the API. It works without a model, database login or KVM device on the control host.

Before collecting runs, freeze a UTF-8 JSON array of 1 to 256 cases, including one entry per repetition. Reserve fresh tasks for qualification after changing the instructions, tools or sampling settings. Retain the exact file and its SHA-256 separately from the person collecting responses. For example, the following task requires both a document read and an exact answer.

```json
[
  {
    "request": {"mode":"agent", "recipient":"submit", "prompt":"Return the code in /memories/test.txt at version 1."},
    "steps": [
      {"tool":"read_document", "args":{"path":"/memories/test.txt","version":1}, "output":"C29"}
    ],
    "answer":"C29"
  }
]
```

Set `request` to the complete expected [submission record](#http-example) in `run.queued.data`. Use the submitting credential ID for `recipient`. Omit defaults such as a one-call limit and disabled questions. Include the image ID, input revision and digest returned or established at workspace setup as `workspace_image`, `input_revision` and `input_digest`. Use the same initial files for every candidate. Use one new session per attempt. The evaluator rejects prior turns, revised proposals, unplanned operations and terminals. It accepts an empty step list for a task that requires no tool.

List steps in order. Supply the exact arguments and the observed value you expect.

| Tool | Arguments | Expected output |
| --- | --- | --- |
| `ask_user` | `{}` leaves the wording of a valid question open | Exact reply of the submitting user, also in the receipt |
| `read_document` | `path`, `version` | Document contents |
| `mcp_request` | `kind`, `name`, `arguments_json` | JSON text of the expected returned data. Freeze the alias and policy revision in the request. The comparison checks the admitted definition, grant, dispatch, any recorded task transitions and returned data. Verify external effects separately. |
| `read_output` | `step`, `stream`, `offset`, `length` | Exact page from a previously verified command in the same suite case. The command itself must satisfy the usual output and exit checks. |
| `workspace_list` | `query`, `offset` | JSON text containing the expected ordered `matches` and `next`, e.g. `{"matches":[],"next":null}`. Use an empty query to list files. The evaluator compares the receipt and its serialized content with the page reconstructed from the exported revision. |
| `workspace_read` | `path`, `offset` | Text in this page. The evaluator checks the text, file digest and next offset in both the receipt and its serialized content against the exported revision. |
| `workspace_patch` | Ordered `changes` with exact arguments | Lowercase SHA-256 digest of the complete expected workspace after this edit. Use a job without patch hooks. |
| `run_command` | `argv` | Exact nonempty standard output, including trailing newlines. Requires dispatch of the expected input, normal exit with code zero and untruncated streams by default. |
| `workspace_browser` | Exact [navigation and file arguments](#observe-local-pages) | Complete, nonempty accessibility text for the selected frame |
| `workspace_interact` | Exact [control arguments](#interact-with-one-local-control) except `reference` | Complete, nonempty accessibility text after a matched action |

For a repair task, freeze the failing command, the expected edits and a successful rerun of the same command. To require the initial failure, add `"expected_failure":{"code":1,"stderr":"assertion failed\n"}` to that step and set `output` to its exact stdout (possibly empty). Use a normal nonzero exit in 1–255 and a nonempty exact diagnostic. A timeout, withheld output or either stream being clipped fails this check. Omit `expected_failure` on the rerun.

When a task requires a specific build result, set `expected_artifact_sha256` on the successful `run_command` step for `python-build` or `python-export`. Supply the lowercase SHA-256 of the expected file bytes and keep the expected standard output in `output`. The evaluator checks the digest and a positive size in that command's receipt, plus the selected file name for an export. A missing or mismatched artifact makes the effects unverified. Without this field the command comparison covers the output alone. The evaluator never requests a download grant. Verify delivery separately with the authorized viewer.

Calculate the expected tree digest with `hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()`. The reviewer needs read access to each pinned revision. The evaluator reconstructs each change from the previous files, checks the proposed diff and publication receipt, reads the stored revision and compares the last revision with the run export. A rejected edit must leave that export unchanged. When a different approved edit produces the same full tree and diff, inspect `choices.different_edits` separately from `effects_match`. If the remaining checks and the answer match, the verdict is `equivalent_edit`. This stays outside the strict proposal pass count. A rejected proposal must match its specified arguments exactly. Use [independent workspace checks](#independent-workspace-checks) to assess alternative solutions, hidden fixtures and artifacts.

To require a recipient acknowledgment, set `"require_receipt": true` alongside `answer` in the frozen case. Include the intended credential ID in `request.recipient`. Collect the report after that recipient acknowledges the terminal event, including for a rejection. The evaluator only reads the receipt. It reports `receipt_match` and a digest of the delivery record separately from the answer and effects. A missing or mismatched receipt gives `unverified_delivery` on an otherwise correct run. An acknowledged wrong answer still fails. To check a late acknowledgment, use a new report path with the same run IDs. The default skips this check. Acknowledgment does not establish human acceptance.

The text comparator does not evaluate the `prepare` verb. For a browser pair, include `browser` and `browser_interactions` in the frozen request. Put the interaction immediately after its observation. The generated observation ID is unknown before collection. The evaluator resolves it from the preceding call and checks the actual reference, the approved control and the resulting job hash. It reconstructs the selected input from the exported files, verifies each screenshot's recorded digest and size, and checks the text projection without dispatching a browser. It requires complete accessibility text. Rebuild the browser image for the separate `aria_truncated` flag. A clipped diagnostic alone still allows comparison. For older receipts a combined truncation flag leaves the observation unverified. A stale target or unverified action fails even if the final accessibility text and answer match. The check does not read text from pixels, establish that a page reported the truth, or verify external transactions.

For a rejection control, use `null` as both the last operation's output and the expected answer. Only an explicit rejection of that proposal can satisfy the control. An answer to a question cannot be rejected this way.

Record the runtime and inference revisions, model, template, instructions, tools in order, sampling and isolation settings in a private environment file. Keep observed request hashes per attempt. Mark anything unobserved. Hash the exact bytes of that file and the frozen suite with `sha256sum`. Provide a second JSON file with these fields.

- `suite_sha256` must match the suite bytes.
- `environment_sha256` identifies the operator's declaration for this set of runs. Verify this separately against the actual deployment and request records.
- `runs` is an array of canonical run UUID strings in case order. Put `null` in each missing slot. Keep every retry. Extra slots fail evaluation.

Each input file has a 1 MiB limit. Provide at most 256 run slots. Use a fresh report path in a private directory.

```sh
polyagent-runtime evaluate "$SUITE_FILE" "$ATTEMPTS_FILE" "$NEW_REPORT" --port 8787
```

Check for a final summary and a zero exit before accepting all cases. Each JSON line goes to the terminal and an exclusively created owner-only file. The start record pins the suite, run assignments, declared environment and verifier. A malformed envelope, a changed suite digest or a write error invalidates the evaluation. Treat a partial file as incomplete. Preserve it and use another path to retry. Individual failures, duplicates, missing or inaccessible runs and unfinished tasks stay in the population. Compare results by case index across candidates using the same suite digest. A passing rejection control counts as a passed case. Count completed tasks separately.

`choices` compares recorded proposals by position. Its optional `runtime_checks` lists the one-based steps proposed by the worker for omitted checks. Keep those steps in the total and distinguish them from model selections when judging a model. A completed task can include worker proposals. For a question it checks argument structure and leaves wording to the reviewer. It excludes malformed model output rejected before a proposal. Inspect gateway evidence separately. `effects_match` requires a verified sequence of decisions and receipts. `answer_match` compares the recorded string exactly, including spaces, line breaks and Markdown. A missing answer has a null comparison. A run can fail after a verified operation. Inspect `status_match` separately. A null effect comparison means that evidence remains unresolved. Elapsed time covers the queue through the last event, including human waits. Preserve pending, unreported and reserved usage separately from reported tokens. Attach actual charges, infrastructure time, human judgments and any authorization to deploy separately. Neither file digest proves when the criteria were set or that the operator supplied every attempt.

### Independent workspace checks

On the dedicated trusted control host, use `grade` to evaluate a terminal run separately from the agent. Set `RUNTIME_REVIEW_TOKEN` to a credential for the session owner. Set `RUNTIME_KVM_IMAGE` to the original reviewed image ID and `RUNTIME_KVM_GID` for the control host. Use only the trusted local API on IPv4 loopback, port 8787 by default. Do not give the token, suite, reports or control socket to the agent.

Create a private JSON array of at most 16 examples, up to 262,144 bytes in total. Prepare the suite independently and validate it with known correct and incorrect submissions. For example, test an implementation of `compute` in `answer.py` with a reviewer-owned driver.

```json
[
  {
    "include": ["answer.py"],
    "fixtures": {"judge.py":"from answer import compute\nprint(compute(117,5))"},
    "argv": ["python", "judge.py"],
    "expected_stdout": "122\n"
  }
]
```

Each case selects at least one submitted file. Exclude submission-side test runners, configuration and support modules unless explicitly required. All other files are absent. The optional `fixtures` supply separate files such as the reviewer's driver. A submission's own `judge.py` is omitted here. Listing a path in both sets is an error. Each guest can inspect that case's arguments and files. Keep the expected result solely in the host criterion. The [exact output and optional build hash](#required-command-outputs) rules apply. Mark a deliberately excluded example with `"skip":true`.

```bash
polyagent-runtime grade "$RUN_ID" "$SUITE_FILE" "$NEW_REPORT"
```

Review the trusted suite, selected source and image. This first invocation prints the plan and starts no guest. Its zero exit indicates a fully collected plan. Check each case by zero-based index. To authorize execution, supply the exact approval value for each pending case once, repeating `--approve` for additional cases. Missing, duplicate or stale values prevent execution. For the single example above:

```bash
polyagent-runtime grade "$RUN_ID" "$SUITE_FILE" "$NEW_REPORT" --approve "$CASE_APPROVAL"
```

Use the same optional `--port` on both invocations. Each approval binds the target, suite, verifier fingerprint, selected input and report location. These digests confirm a local operator's selection. They are neither credentials nor signatures. The run's existing tool grants do not authorize the verifier. A new private report file is required. Keep reports in a trusted directory. The verifier writes the population before execution, a container and daemon reference before each dispatch, one result per observed case and a final summary. It does not store the arguments, expected answers or captured streams there. Treat the hashes as sensitive. A small answer space may be guessable.

An execution exits zero only when every case passed. Examine the report for skipped cases (including exit 77), missing input, collection errors, empty output, failed commands, wrong answers and verifier errors. A verifier error stops further dispatch. Count remaining pending cases in the population. Retain the review output for empty or malformed suites and the failed attempt when setup or authorization fails before a report can be created. No final summary means the attempt is incomplete. Inspect any unresolved dispatch by full container ID on the original daemon before considering a fresh review. No automatic retry or background cleanup is provided for this standalone command.

Separate the recorded run status and reported model usage from the case verdicts and elapsed times. A cancelled or failed run can leave a useful partial result. A pass describes only the selected observations. It does not certify a model, verify an arbitrary test framework's own claims or change the run's status.

#### Grade a Python unittest module

For a Python 3.11 check, put the reviewed test module in `fixtures`. Select only the submission files it needs. Set `argv` to exactly `["python","-m","unittest","MODULE"]` and list every expected test ID once. Keep a nonempty exact stdout observation as an independent condition.

```json
[
  {
    "include": ["calc.py"],
    "fixtures": {"test_add.py":"import unittest\nfrom calc import add\nclass Addition(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(add(2,3),5)\n        print('sum',add(2,3))"},
    "argv": ["python","-m","unittest","test_add"],
    "expected_tests": ["test_add.Addition.test_ok"],
    "expected_stdout": "sum 5\n"
  }
]
```

Review the plan and grant the new digest. For this mode the verifier supplies a driver and the reviewed module as guest arguments, outside the submitted file tree. The test source and the ID list must each fit one 8 KiB argument. The driver starts isolated Python without site initialization and loads the standard library before adding the submission directory. The guest runs the tests. The control host checks the runner outcome, input receipt and captured output.

Check for `empty_suite`, `collection_error`, `test_error`, `test_failure`, `skipped`, `expected_failure`, `unexpected_success` and `test_mismatch`. A pass requires exactly the named successes and matching output. The driver uses exit 88 for completed success so early exit zero cannot count. A direct `python -m unittest` command without a list that would pass on output alone returns `unverified_tests`. Regrade earlier matching runs before relying on test coverage. Ordinary commands, wrappers and other frameworks establish only their explicit output and artifact checks.

Use this for cooperative submissions. Test and submission code share a guest interpreter. Neither a list of IDs nor a guest exit code can establish integrity against a submission that manipulates its own runner. For independent behavioral evidence use separate private inputs and compare the resulting values on the control host.

### Offline Python builds

Use an isolated staging copy of `deploy/executor`. Leave its `wheelhouse` empty for the standard library profile. For a package profile, place only reviewed, zip-importable pure Python wheels from an approved source and a UTF-8 `wheelhouse/SHA256SUMS` in the copy. Obtain the hashes independently of the downloads, for example from a reviewed lockfile. Each line has a lowercase SHA-256, two spaces and a flat filename. For the opt-in fixture use the following entry from [uv.lock](uv.lock).

```text
81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2  packaging-26.4-py3-none-any.whl
```

The image builder checks each file against the manifest and rejects extra wheels. Use at most 16 distinct distributions and 8 MiB of wheels in total. Use names such as `name-1.0-py3-none-any.whl` with underscores in distribution names. No resolver, installation scripts, package index, native extensions from wheels or network downloads run in the guest. Supply the complete dependency set. Review all wheels as readable by **every command** on this image. The lock controls a Python search path. It cannot prevent a program from reading other bundled wheels, shadowing a module or ignoring a dependency.

Build the [guest image](#disposable-kvm-executor) from the staging copy, then approve its new image ID for the API and worker. For the fixture set `RUNTIME_TEST_KVM_PACKAGING=1` along with the two KVM test variables and run `tests/test_executor.py` and `tests/test_workspace.py` with the isolated database in [verification](#verification). Test with a standard library image separately. The same locked command must report a missing wheel there.

Upload `wheels.lock` at the workspace root using the manifest format. Only owner uploads can change that file in a published snapshot. Review the lock, script, image and argument vector before approving each `run_command`.

* `["python-locked","check.py"]` rechecks the selected wheel hashes inside the fresh guest before starting Python. A missing lock, invalid pin, unavailable wheel or digest mismatch returns `dependency_error` and a reason without starting the script. Inspect `lock_sha256` on execution and check the exit code and streams for script errors.
* `["python-build","make.py"]` also requires a new, nonempty regular file named `build.out` in the workspace root on a zero exit. Use at most 1 MiB. A pre-existing path or missing or invalid output gives `artifact_error`. A successful receipt contains the observed file's byte count and SHA-256. The bytes disappear with the guest.
* To require a known build result, add `expected_artifact_sha256` to the [required check](#required-command-outputs) for the exact `python-build` or `python-export` vector alongside `expected_stdout`. Use 64 lowercase hex digits. A different or absent digest cannot pass. Without a required check, an answer can succeed after a failed command.

Compare input, launcher image, lock and observed artifact hashes on independent fresh runs. Keep builds with different hashes separate. A digest identifies the bytes read at collection time. It provides no guarantee of reproducibility, package use or freedom from background writers.

### Selected build outputs

Use `GET /sessions/{id}/artifacts?name=report.txt&limit=20` as the owner to find an earlier export or browser download. Omit `name` to list all names. The current policy must permit workspace access and artifact delivery. A download-only credential cannot list files. The response lists matching completion events newest first. Choose a limit from 1 to 100. While `next` is non-null, pass it as `before` with the same filter to read older entries.

Use the session and `seq` to distinguish versions, even when names, bytes or workspace versions repeat. Each item gives the originating run, status, event ID, workspace version, file reference and storage state. An expired file can still await cleanup. A retired file keeps its metadata. Inspect the run and approval before selecting the exact `ref.id` and digest. Even a retained file needs a separate grant and a successful run. Retiring one ID leaves other versions alone.

To review across sessions, use `GET /artifacts?name=report.txt&limit=20` with the same owner credential. Each entry adds `session_id`. Results are ordered by completion event time and artifact ID, descending. Here `next` is the last artifact ID. Pass it unchanged as `before` with the same name filter. A page requires access to the source sessions. Neither listing grants download rights. Omit the name to discover available output names.

To retire all versions of one exact name, use an approval-enabled credential. Choose `scope` explicitly. Use a canonical lowercase session UUID for one session or the literal `owner` across the current tenant and user's sessions. Read all pages of the corresponding listing with the same name. Inspect each source and collect the `ref.id` of every entry whose state is `retained` or `expired`. The following Python constructs the body for `POST /artifacts/retire` from that reviewed selection.

```python
import hashlib
import json

selection = json.dumps([scope, name, sorted(ids)], separators=(",", ":")).encode()
body = {"scope": scope, "name": name, "digest": hashlib.sha256(selection).hexdigest()}
```

A 204 retires all selected bodies together. An empty or changed selection gives 409 without a partial update. After a lost response, list again and check the reviewed IDs before making any new decision. A later export with the same name has a new ID. A successful retirement preserves event history and cannot recall previous downloads or clear backups. To retire a single ID follow step 5 below.

Use synthetic data only. Migrate the database, rebuild the [wheel-enabled image](#offline-python-builds) and update API and workers together. Older launchers lack the export label. Use a distinct credential with `"artifact_only":true` for the receiving client. Keep tokens out of URLs and documents. Give a new recipient a new ID. Replacing a token under the same ID keeps its grants. Use a dedicated download client or separate download origin. Keep untrusted attachments away from application pages.

1. Review and approve the full workspace, lock, command and named output. For example, `["python-export","report.txt","make.py"]` runs the script under the same lock as a Python build. This authorizes collection into the owner's database. The output must be a new, nonempty regular file at the guest root of the workspace. The stem takes 1–64 ASCII letters, digits, underscores or hyphens. Each output is at most 48 KiB. Unretired bodies count toward a 1 MiB limit per tenant and user pair.
2. Inspect the approved call and its `tool.completed` event. Verify the input version, image, lock and `result.command.artifact` with its random ID, name, format, byte count and SHA-256. A missing reference, `artifact_error` or unconfirmed dispatch cannot authorize delivery. An export omits both text streams from events and the model. The worker can compare a nonempty stdout digest and the optional artifact digest in a [required check](#required-command-outputs). Other commands, cell captures and browser screenshots follow their own retention rules.
3. After the run succeeds, use an approval-enabled owner credential to send the following fields to `POST /artifacts/{id}/grants`. Supply a fresh 32-character lowercase hexadecimal request ID, the actual digest and a viewer ID from the same tenant and user. Confirm the synthetic classification independently. Format checks cannot detect all confidential or harmful data. Select 1–3,600 seconds. The server caps access at the body's expiry. Retrying the identical request recovers the original path and expiry. A changed grant or reuse after revocation fails.

   ```json
   {"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","viewer":"download","classification":"synthetic","digest":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","seconds":60}
   ```

4. Use the designated viewer credential to `GET` the returned `path`. Pass no request body, range, upgrade or query. Treat the response as an untrusted attachment. Compare the actual bytes to the size and digest in the approved receipt. Every read checks current credentials, scope, both lifetimes, the linked event and the stored bytes.
5. Use an approval-enabled credential to `DELETE` that path to revoke one grant, or `DELETE /artifacts/{id}` to retire the body and block all grants. After one hour from storage the API refuses access even if workers are down. A worker clears one expired body per poll when no run expiry is pending. A delayed sweep can delay quota recovery. Retirement clears the live row's body. Metadata, prior deliveries, in-flight reads that passed authorization, PostgreSQL history, dumps, replicas and backups require separate controls. After a restore, follow [the file reconciliation procedure](#reconciling-restored-files) before enabling viewers.

Allowed formats are printable UTF-8 text with tabs and line endings (`.txt` and `.log`), non-interlaced 8-bit RGB or RGBA PNG up to 256 × 256 with a single data chunk and no metadata (`.png`), and mono 16-bit PCM with a standard 44-byte WAV header at 8, 16, 24, 44.1 or 48 kHz (`.wav`). A format match does not certify the file as safe to execute or render.

## Dedicated display

Use this opt-in path for a deterministic synthetic app on an isolated device. The supplied [adapter](deploy/desktop/broker.py) handles one window on an exclusive Xvfb server. A virtual display does not isolate the app. Give its supervisor a disposable environment, no network or host files, no personal desktop, credentials, clipboard bridges or peripherals, and no untrusted clients. Permit only reviewed apps with no shortcuts, automatic submissions, text command interpreters or effects on hover. A click also moves the pointer. Use static screens with no blinking cursor. The device, app, supervisor, local socket permissions and clock are trusted.

1. Start an exclusive 24-bit Xvfb display at up to 1920 × 1080, with TCP disabled and one full-screen, borderless app. In the trusted supervisor use Python 3.11+, Python Xlib and Pillow. Pass an explicit X connection owned by the controller. Pin the application's focus window ID yourself. The controller never sets focus. Capture each allowed screen as a PNG with the same Pillow build and settings as `Controller.frame`. Record the exact SHA-256 of each PNG. Do this before connecting a worker. Only name states that may go to the model.
2. Create a profile as below. Replace the example window, hashes, controls, names and socket with the registered values. The event is one lowercase ASCII letter or digit, or one left click at a fixed pixel. Inspect cumulative effects of every reachable sequence. Give the requesting identity no approval right. The named approver must have that right under the same tenant and user.

```json
{
  "tenant":"lab", "user":"author", "requester":"editor", "approver":"reviewer",
  "device":"panel", "application":"counter", "window":2097169, "revision":"v1",
  "socket":"/run/panel/control.sock",
  "screens":{"ready":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
             "edited":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
             "saved":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"},
  "controls":{"edit":{"source":"ready","target":"edited","event":{"key":"a"}},
              "save":{"source":"edited","target":"saved","event":{"x":130,"y":130}}}
}
```

3. In a private directory with a restrictive umask construct `broker.Controller(display, profile, enabled)`. Supply a fast local `enabled()` that checks the live registration and revocation status without using X. Publish the returned object's `profile` including its new instance nonce through operator configuration. Run `broker.server(controller).serve_forever()` with exclusive access to the display connection. Grant socket access only to the dedicated worker. For a remote device supply a protected transport with authenticated endpoints outside the runtime. The adapter speaks only to the local socket. Revoke at the device first and retire its server before changing a registration. Never reuse its instance, app or display for another run.
4. Migrate the database. Set `RUNTIME_DESKTOPS` to a JSON array of the complete profiles on the API and matching external agent workers. The default is empty. Keep the socket off the API host. Start with `serve --external-worker` and `work` or `once` as in [Run the API](#run-the-api). A worker with a different profile cannot take the job. If the device is withdrawn, cancel outstanding jobs.
5. As the named requester, submit a run with `{"desktop":"panel","max_tool_calls":3,"prompt":"Observe the screen, edit and save."}`. Leave workspace, browser, planning, required reads and questions disabled. Use the normal [approval route](#http-example) separately for observation and every input. Compare `call.display` with the registered device, instance, app, window and revision. Check `history` for cumulative actions, `before` for the screen and serial, `control` for the exact event and transition and `expected` for the destination hash. Reject unexpected state, sequence or effects. To change a control reject and start a new registration.
6. Compare `tool.completed` before and after hashes, serial and operation digest with the device. Only a registered state label, eligible control names and the latest reference enter the tool message. `reconciled` means a lookup supplied the receipt. On `desktop_unresolved` or an outstanding `unconfirmed_command`, stop and inspect the device independently. A device failure can leave an input applied or held. Discard the whole instance. Never resubmit automatically.

## Disposable KVM executor

The [launcher](src/polyagent_runtime/executor.py) runs on a trusted Linux control host with a local Docker daemon, its CLI at `/usr/bin/docker`, x86-64 KVM, and access to the approved launcher image. Docker daemon access carries host privileges. Keep it away from the API and from every guest. Use a dedicated host with no unrelated tenants. The image gives QEMU just the KVM device, a read-only root, no network, a private temporary directory and bounded CPU, memory and process count. The standard guest has its own Linux kernel, one virtual CPU and 384 MiB of RAM. The launcher requires [KVM acceleration](https://www.qemu.org/docs/master/system/security.html) on the pc machine type. No emulation fallback is enabled.

Build on a trusted, connected staging host. The base image is pinned. The Debian packages resolve at build time. Review and retain the resulting image ID and installed package versions before authorizing a build. Repeat qualification after rebuilding. Use the numeric group of the Docker host's KVM device, which can differ from the client host's group.

```bash
docker build -t runtime-guest:trial deploy/executor
export RUNTIME_TEST_KVM_IMAGE="$(docker image inspect runtime-guest:trial --format '{{.Id}}')"
export RUNTIME_TEST_KVM_GID="$(stat -c '%g' /dev/kvm)"
uv run --locked python -m pytest -v tests/test_executor.py
```

The opt-in tests run synthetic Python and BusyBox commands, including a failing test and its repair. Check for skips. Separate cases change the inspected configuration of a stopped container to test refusal before boot. The launcher verifies the image, user, device, mounts, network and resource settings before starting the container. Only the trusted launcher sees Docker. The guest receives a bounded set of text files and one argument vector over standard input through the launcher's temporary boot archive. It runs as UID 10001 in `/work`, with a fixed environment and no inherited credentials. There are no host shares, package downloads, persistent guest files, graphical Python modules or network interfaces other than loopback.

The result distinguishes launch failure, exit, signal and timeout. Each stream returns at most 8,192 bytes of UTF-8 text with a truncation flag. Invalid UTF-8 sequences and NUL bytes become replacement characters before truncation. An ordinary non-interactive command has eight seconds of elapsed time, five CPU seconds per process and 96 MiB of address space per process. A guest program can report false information. Its output is untrusted and a zero exit code alone cannot establish a correct solution. The host returns the immutable launcher image ID and the hash of the input. After an interruption check `guest_allocated` in the run status. Restart a worker on the original Docker daemon with the same image. Each poll checks for one abandoned guest on that host. A failed attempt moves behind other pending entries. Cleanup checks the daemon once before taking a run lock. It releases the run lock before reconciling the container, then holds the registration lock for up to nine Docker calls. Each call has a 15-second timeout. This allows up to 135 seconds of Docker calls while holding that lock, plus 15 seconds for the initial query. A slow daemon can delay a late release and the next claim on that worker. Use PostgreSQL's default READ COMMITTED isolation for the queue. The worker needs a fresh snapshot after locking the run. After cancellation or lease expiry, the worker compares the full ID, image and executor label before stopping and removing the container. It checks for absence after removal and rechecks the daemon fingerprint after observing absence. If the launcher races cleanup and a Docker command fails, reconciliation verifies the original daemon and absence again. Keep the local Docker socket stable. Separate CLI calls cannot detect a temporary switch away and back between the two fingerprint checks. A daemon change, persistent cleanup errors or an unavailable worker can leave the slot occupied. Keep the original worker and image available until all slots are closed. Inspect containers labelled `org.polyagent.executor=kvm` by full ID to find any stopped containers left before dispatch registration or by a standalone launcher. Confirm ownership before manual cleanup. A missing receipt cannot establish whether the command ran.

### Launcher resources

Migrate the database and upgrade the workers and standalone launchers before enabling an image with `org.polyagent.resources=1`. Use Docker with private cgroup namespace support. Build and qualify the [executor](#disposable-kvm-executor) and extensions again. Retain workers for older image IDs until their sessions finish. A new worker can use the original unlabelled measurement format. Its resource fields stay unknown.

On a private restored copy, inspect `polyagent.guests` as an operator. Include command, terminal, browser and patch check slots. Each row belongs to a run, call and generation. The API cannot select `reading`. Standalone grading and function calls have no such slot. Verify timestamps, call IDs and actual container state separately when investigating open registrations.

- `registered_at` through `released_at` covers the reservation including cleanup. An older registration can lack a start. An open registration may outlive the process.
- In `reading`, `exchange_ns` runs from the launch attempt to receipt or interruption, before cleanup. `status` describes this exchange or the guest's reported outcome. For a lost exchange, `launcher_exit` holds Docker's exit code and OOM flag only when the launcher has already exited and inspection succeeded. A replacement that reclaims the slot records `reclaimed`. Neither a missing receipt nor exit 137 alone proves an out-of-memory kill.
- Under `resources`, `boot_ns` covers input, assembly, guest execution and temporary directory cleanup. On Linux, `child_cpu_us` sums user and system time of reaped launcher children, including cpio and QEMU. `child_max_rss_kib` is the largest child resident set high-water mark. This excludes the launcher parent and cannot measure simultaneous total resident memory.
- `staged_bytes` counts logical bytes of temporary launcher files immediately before QEMU. The private cgroup v2 readings `memory_peak_bytes`, `read_bytes` and `written_bytes` cover the launcher group up to sampling. Memory can include cache. I/O sums reported device counters, which can overlap across layers. These values cannot describe every guest write, peak temporary storage or physical disk occupancy.
- Keep absent readings, unsupported counters, interrupted and forcibly stopped launches visible as unknowns. Excluding failed launches can hide the largest demands. Compare like images and workloads with actual host utilization and queued work before changing capacity.

### Observe local pages

Build the optional launcher on the trusted staging host after building `runtime-guest:trial` as above. Stage a reviewed Linux x86-64 Playwright 1.66.0 installation and its matching Chromium headless shell, revision 1259 (160.0.8195.19). Use the Python package's `playwright/driver` as `DRIVER` and the extracted `chrome-headless-shell-linux64` directory as `SHELL_DIR`. Verify both sources and permissions before building. Keep the driver license, notice, third-party notices and shell license with the build. The repository distributes no binaries. Pin the resulting image by ID and qualify it on the control host.

```bash
set -eu
stage="$(mktemp -d)"
mkdir -p "$stage/browser/driver" "$stage/browser/chrome"
tar -C deploy/browser -cf - Dockerfile .dockerignore pack.py browser.js | tar -C "$stage" -xf -
tar -C "$DRIVER" -cf - node package | tar -C "$stage/browser/driver" -xf -
tar -C "$SHELL_DIR" -cf - . | tar -C "$stage/browser/chrome" -xf -
docker build --build-arg EXECUTOR=runtime-guest:trial -t runtime-browser:trial "$stage"
export RUNTIME_TEST_BROWSER_IMAGE="$(docker image inspect runtime-browser:trial --format '{{.Id}}')"
export RUNTIME_TEST_CONTROL_IMAGE="$RUNTIME_TEST_BROWSER_IMAGE"
uv run --locked --group demo python scripts/demo.py --test
```

Rebuild the browser image to include Nanum fonts for Korean. Verify the actual viewport before approving an action. If a glyph is missing, stop and qualify a new image. A font change can alter element bounds and pixels. Start a new observation and review it before interacting.

Keep the standard test image and group from the previous section. Check that the guest tests for observation, collection, interaction, form preparation and upload ran. Allow 3 GiB of container memory per simultaneous observation, including a temporary boot archive on a tmpfs capped at 896 MiB. The VM receives 1,792 MiB and one vCPU. Ordinary commands retain the smaller guest and receive no browser archive.

Migrate the database and configure the external agent worker and API with the browser image ID as `RUNTIME_KVM_IMAGE` and `RUNTIME_KVM_BROWSER=1`. The default is off. Keep previous workers available to drain runs pinned to earlier images. On a [workspace run](#session-workspaces), set both `workspace` and `browser` to true. Planning and assigned checks cannot use this tool. A sample `workspace_browser` proposal has these arguments.

```json
{"files":["index.html","panel.html","app.js"],"tabs":["index.html"],"tab":0,"visit":"","back":false,"frame":"panel.html"}
```

Review the `browse` effect, all selected files including scripts, image, version and input hash before approving. One foreground call opens up to four HTML tabs in order. It selects a zero-based tab, optionally visits another selected HTML file and optionally goes back after that visit. Use an empty frame for the main document or give a unique child frame path. List all allowed resources in `files`, up to 16 files ending in `.html`, `.css`, `.js` or `.txt`. All tabs share this set and temporary site storage during the call. Use only synthetic inputs. Each subsequent call starts empty.

Inspect the owner's `tool.completed` event in [the event stream](#http-example). Compare `result.content`, the text supplied to the model, with `result.command.screen`, a base64 JPEG of the selected tab's 800 × 480 viewport. Verify `screen_bytes` and `screen_sha256` before opening it in an isolated viewer. Accessibility labels in the selected frame and console text across tabs can be invisible in the screenshot. Treat every observation, including apparent approval prompts, as untrusted. The model receives bounded text, size and digest. The screenshot field stays in the owner's event. Patterns cannot detect all sensitive content.

Check `observation.truncated`, `blocked` and the outcome before drawing conclusions. Request diagnostics cover intercepted calls, and some browser policies block a load before interception. A missing frame, ambiguous selection, unstable page or screenshot over 64 KiB can yield `browser_error`. The guest stops waiting for the browser after 18 seconds. A timeout or withheld result has no usable screenshot. Follow [guest recovery](ARCHITECTURE.md#workspace-operations) on interruption. Request a new observation with fresh approval to try again. This tool offers no external sites, downloads, form submission or persistent element handles.

### Collect static pages and a linked file

Enable the [offline browser](#observe-local-pages) and use an image with `org.polyagent.collection=1`. Set `workspace`, `browser` and `browser_collection` to true on the run. Review each `workspace_collect` proposal with the `collect` effect. Its `browser` record binds the synthetic origin, classification, approved names, content hashes, limits and query to this workspace revision. Review the recorded limits. A changed limit invalidates the pending decision or dispatch. Use synthetic files only.

```json
{"pages":["start.html","items.html"],"query":"Delivery","download":"items.txt"}
```

List one to six static HTML files with stems of 1–48 ASCII letters, digits, underscores or hyphens. The first is the entry point. Use simple text markup, headings, tables, lists and literal links such as `<a href="items.html">Items</a>`. The [controller](deploy/browser/browser.js) restricts tags and attributes. Avoid styles, scripts, forms, embedded media, refresh and base tags. Only listed files enter this guest. The controller follows approved links in discovery order, visits each linked page once for search and skips unlinked pages. Each page can have up to 64 anchors. The 18-second guest browser deadline covers the entire call.

Supply a printable, nonblank literal query of 1–64 characters. In `result.command.collection` check `requests`, the ordered `sources`, each page's byte count and digest, and the number of excluded links. The first eight matching headings (levels 1–3), paragraphs, list items or table rows give the source path, tag, zero-based position among those elements and up to 160 characters from the match. Search is case-sensitive. Check `omitted` for additional matches. Browser text and positions refer to the parsed document. Validate a quotation against the original revision.

Use an empty `download` for search alone. To collect one file, approve the exact flat name of a synthetic workspace text or log file and its hash. A single visited page must offer one visible link such as `<a href="items.txt" download="items.txt">Get</a>`. The controller may reopen the source page before navigating to the reviewed link. It rejects ambiguous targets, changed names and incomplete streams. Check `downloaded_from` and the sibling `command.artifact` before using the [same viewer grant and retention procedure](#selected-build-outputs). Retirement of this copy leaves the original workspace intact.

A missing, withheld or failed receipt establishes no download. Check the dispatch before requesting a fresh attempt. The worker reuses committed results and leaves unconfirmed calls unresolved. This operation has no upload, remote navigation or lasting browser state. The recorded task evaluator does not score collection results.

### Interact with one local control

Use a newly qualified [browser image](#observe-local-pages) with the `org.polyagent.controls=1` label. Set `workspace`, `browser` and `browser_interactions` to true and `max_tool_calls` to at least two. Approve a `workspace_browser` observation first. Its result can include a `reference` and up to eight named controls in the selected frame. The next request offers `workspace_interact` only for a visible observation with controls and restricts its reference to that observation ID. A missing or withheld observation and a completed action require a fresh observation. Use a separate approval for each action. The restricted reference does not verify the target or authorize the input. The observation ID changes the tool definition on every new view. An [alternate model](#qualify-an-alternate-model) contract for the unrestricted schema cannot cover that request. Keep the exact contract check even when the primary is busy. For example, for an observed text input with ID `city`, substitute the actual reference in these arguments.

```json
{"reference":"previous-observation-id","target":"city","verb":"fill","value":"Seoul","expected":"Chosen Seoul","confirm":""}
```

1. Inspect the preceding viewport image and the matching `controls` entry. The four bounds are the left and top coordinates, width and height in pixels relative to that viewport. Compare the page-supplied ID, type, bounds, frame, expected effect and actual code. A label can misrepresent the action. A local script can react even to focus or pointer movement.
2. Review `approval.call.browser`, including the selected files, navigation, observation ID, document and screen hashes, proposed input and exact confirmation text. Check that the `interact` grant covers the intended action. A revision needs a new decision. Never type credentials, payment data or other private values. Arguments become part of the session history and can reach the model.
3. Use `fill` for text inputs or textareas, `select` for a single option by value and `click` for a button or checkbox. Use `press` for an arrow key, Home or End on a text or select control. Use `scroll` to bring an element into view. Leave `value` empty for clicks and scrolling. Leave `confirm` empty to dismiss dialogs. Only a click on a single-frame page can accept a confirmation with the approved exact message. Links, password fields and file selectors are outside the control list. A listed submit button accepts only the separate [draft operation](#prepare-a-form-offline).
4. Inspect `observation.effect` and `dialog` in the second receipt. The worker reopens the selected files in a fresh offline VM. `stale` means the controller declined the action. Reobserve before proposing again. `matched` means the expected substring appeared in the bounded accessibility text and the dialog outcome agreed. `unverified` means this comparison failed. The controller waits up to one second for new text before capturing the result. Keep unresolved dispatches separate from all three outcomes. Never infer a submitted form or a committed external change from a display update.

The action changes only its disposable page. A further action requires another observation and decision. There is no carryover of fields, cookies or element handles between calls. A nonrepeatable page may never qualify. Keep the checks enabled and investigate why the page changes.

### Prepare a form offline

Use the same two approvals and a freshly built image. Select only one HTML file and one tab, with no visit, frame, scripts, styles or external resources. Use a single UTF-8 form like this one.

```html
<meta charset="utf-8">
<form method="post" action="/submit">
  <label>Item <input name="item" value="Blue paper"></label>
  <button type="submit" id="send">Save</button>
</form>
```

The controller lists a qualifying submit button with one to six visible text inputs. Use distinct lowercase ASCII field names starting with a letter and containing only letters, digits or underscores, up to 32 characters. Values must contain nonblank text of up to 80 ASCII letters, digits, spaces, periods, underscores, hyphens or Hangul syllables. Use only the [listed static elements and attributes](deploy/browser/browser.js). Inline event handlers, hidden fields, extra controls outside the form, uploads, alternate targets and ambiguous names do not qualify. All values can reach the model. Use synthetic data only.

Approve a `workspace_interact` proposal like this one only after comparing the observation, decoded fields in `call.browser.action.fields`, intended recipient alias in `value`, operation name in `expected` and encoded body digest. Use lowercase identifiers up to 32 characters, starting with a letter. The page cannot supply a network route.

```json
{"reference":"previous-observation-id","target":"send","verb":"prepare","value":"orders","expected":"save","confirm":""}
```

The guest turns off page scripts, rechecks the document and viewport, activates the button and intercepts the local POST. Compare `observation.post_sha256` with `action.body_sha256`. A `prepared` receipt records a matching form body in the offline guest. It grants no permission to send it. If the browser prevents submission, the observation can remain `unverified`. On interruption use the same recovery procedure as for other browser actions. Never infer delivery from this receipt or the model's answer.

### Prepare and deliver one file

Use a new [offline browser image](#observe-local-pages) with `org.polyagent.upload=1`. Enable `workspace`, `browser` and `browser_upload` on a synthetic run. For a file operation, the [receiver](#deliver-a-prepared-form) for this owner must use `"contract":"atomic-upload-v1"` and `"fields":["file"]`. An ordinary text form receiver cannot receive a file.

Prepare one static page such as `send.html`. Use flat names with stems of ASCII letters, digits, underscores or hyphens, up to 48 characters for HTML and 64 for the file. Select a single nonempty, printable UTF-8 `.txt` or `.log` file of at most 48 KiB. Tabs and line endings are permitted. Review the complete source page and file at the proposed revision.

```html
<form action="/upload" method="post" enctype="multipart/form-data">
  <input type="file" name="file">
  <button id="send" type="submit">Send</button>
</form>
```

Review the `prepare_upload` effect, both hashes, size, synthetic classification, submit button, recipient and operation. An example `workspace_upload` proposal follows.

```json
{"page":"send.html","name":"report.txt","target":"send","recipient":"orders","operation":"save"}
```

The guest disables page scripts and accepts only simple static markup. It checks the file control and submit button in the viewport before and after selecting the file. It intercepts exactly one native multipart POST to the local path. Check `result.command.status` for `observed` and inspect `observation.upload`. The worker reconstructs the complete multipart bytes using the recorded boundary. No external receiver has been contacted at this point.

For delivery, finish the run with this capture as its final action and use the [submission decisions](#deliver-a-prepared-form). Review the page and file names, version, file digest, byte count, multipart digest, submit target, receiver and operation from the stored intention. This path records the source page hash and has no screen receipt. A changed workspace invalidates a pending transfer. While an upload remains applied, another run for the same owner, recipient and operation cannot publish the same file bytes again, even under a new name. A confirmed compensation permits a fresh review.

The file broker follows the [broker contract](#broker-contract) with two changes for the original operation. The POST body is `multipart/form-data` with the approved boundary and one `text/plain` part named `file`. The receipt must also include `filename`, `file_bytes` and `file_sha256` for that part. Verify the complete POST and the stored part independently. A missing or inconsistent receipt leaves the outcome unknown. Compensation still has an empty body and uses the standard receipt. The original file remains in the workspace history. Agree on downstream retention separately.

### Deliver a prepared form

The default is disabled. Use synthetic records only. A trusted local HTTP broker on a protected Unix socket must implement the contract below. The runtime has no public Internet fallback. Migrate PostgreSQL before starting the API. Configure only the API with `RUNTIME_RECEIVERS`, a JSON array with at most one entry per tenant and user. An example entry for the preceding form is shown below.

```json
[{"tenant":"sample","user":"author","approver":"sender","recipient":"orders","operation":"save","compensate":"undo","fields":["item"],"revision":"first","socket":"/run/example/orders.sock","contract":"atomic-receipt-v1"}]
```

Use an existing credential ID with approval rights. Use a dedicated socket under a directory that only the broker operator can change. The broker must authenticate the runtime at this boundary and attach its own downstream credentials. No browser headers or user bearer tokens are forwarded. Qualify each receiver with real duplicate, lost-response and lookup tests before registration. The capability response declares support. It cannot establish that the implementation keeps its promises.

1. Finish an agent run with a `prepared` form or a [captured file upload](#prepare-and-deliver-one-file) as its last completed action. Use the named approver to call `POST /runs/{run}/submissions` without a body. The server returns 201 and a new operation. For a text form inspect the decoded fields, ordered names, revision, file, target, document and screen hashes, receiver, operation, digest and expiry. For a file use the upload checks above. A draft is unique per run. There is no send on creation.
2. Submit `{"approve":true,"digest":"<returned digest>"}` to `POST /submissions/{id}/decision` within five minutes. The API checks the configured profile, workspace head and image again. A pending decision can be cancelled with `approve:false`. Changes require a new reviewed run. The model has no decision endpoint credentials.
3. Read `GET /runs/{run}/submissions` with an approval-enabled credential of the same owner after losing a response. Inspect the operation status even on HTTP 200. A committed decision enters `unknown` before contact. A failed capability check gives `not_sent` if the API can record it. A missing record, disconnect or inconsistent receipt after dispatch leaves the operation `unknown`. Use `POST /submissions/{id}/reconcile` with the named approver to query the original ID. No reconciliation request sends the body again. Another send to this recipient for this owner remains blocked while an outcome is unknown. A process loss before dispatch can also leave an unresolved ID. Preserve the original profile and investigate with the receiver. Never switch recipients to bypass this state.
4. Only a matching receiver receipt can give `applied` or `declined`. Once a decision has committed, cancelling the run or closing the client cannot undo the change. If the profile includes a compensation operation, request `POST /runs/{run}/submissions/{id}/compensation` for the applied original. Review its distinct ID, original ID, operation and empty body before making a separate decision. The original and compensation retain their own receipts. Omit `compensate` for an irreversible operation. A cancelled, expired or definitively unsent compensation can be proposed again with a fresh ID. A new proposal records the expired state of a pending offer past its deadline. An unknown outcome requires reconciliation first. Keep both the original and every subsequent decision for inspection.

To change reviewers, stop the old API instances and remove the old credential. Restart with the new approver under a distinct ID for the same tenant and user. Keep the receiver, contract, fields, revision, socket and operations unchanged. The replacement can query an unknown delivery and propose its own compensation, or cancel a pending decision. It cannot approve a predecessor's proposal. Changing the route itself prevents reconciliation. Restore the trusted original route or investigate directly with the recipient. Stopping an API cannot retract an already dispatched operation.

#### Broker contract

For a file receiver apply the [multipart and receipt rules](#prepare-and-deliver-one-file) to the following contract. Use HTTP over the configured local socket with host `broker.invalid`. Redirects and compressed responses are refused. Return uncompressed HTTP 200 with a single UTF-8 JSON object of at most 4096 bytes. Each connection uses a three-second inactivity timeout.

* Before dispatch, `GET /capabilities` must return exactly `contract`, `revision`, `recipient`, `operation`, `compensate` (null if absent) and the ordered `fields` list from the approved profile.
* Accept `POST /operations/{id}` with `X-Intent` (approval digest), `X-Receiver`, `X-Revision` and `X-Operation`. Only compensation includes `X-Original`. The body is the approved UTF-8 form encoded as `application/x-www-form-urlencoded`, or empty for compensation. Check the profile again when receiving the POST. Enforce unique operation IDs, reject reuse with a different intention, and atomically store the effect and its receipt. For an identical duplicate return the stored receipt. Recheck the original's owner and applied state before compensation.
* Serve the same durable receipt on `GET /operations/{id}` with the same identifying headers. Bind the ID to the authenticated caller. Return only `id`, `recipient`, `operation`, `original` (null for the first operation), `body_sha256` (lowercase hex over actual bytes), `digest` from `X-Intent`, `status` (`applied` or definitive `declined`) and `receipt` (1 to 80 ASCII letters, digits, underscores or hyphens). Return 404 for a missing record. Do not report a pending request as declined.

## Development container

For the optional [coding environment](https://github.com/mememade-github/polyagent-devcontainer), copy `.devcontainer/.env.example` to a new `.devcontainer/.env` if absent. Use distinct project and container names for parallel workspaces. Path A uses VS Code's **Dev Containers: Reopen in Container**. Path B runs the following commands on the Docker host.

```sh
docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml up -d --build
docker exec -it polyagent-runtime-dev bash
```

Keep this Docker-enabled development environment separate from any model-controlled execution environment.

## Privilege boundary

This template is **not** a security sandbox. The container mounts the
host's `/var/run/docker.sock` and gives the in-container user access to
it (through the `docker` group or a proxy owned by that user), which
Docker's official documentation describes as equivalent to host root: anyone inside the container can launch
privileged containers, mount the host filesystem, and execute as root
on the host. This is required so that commands like
`docker compose build` and `devcontainer up` from inside the container
target the *host* daemon (not Docker-in-Docker).

Treat the container as a workspace boundary, not a trust boundary. Do
not run untrusted code or untrusted MCP tools inside it expecting
isolation from the host. If host-level isolation matters, run the
DevContainer inside a VM or on a dedicated machine.

## Configuration (`.devcontainer/.env`)

Template build and startup configuration lives in `.devcontainer/.env`, a
copy of `.devcontainer/.env.example`; [Quick start](#development-container)
covers initial setup. The development Compose commands in this file pass
`--env-file .devcontainer/.env` and fail with `Couldn't find env file` when it
is absent. `COMPOSE_PROJECT_NAME` is set only in that file: a Compose command
run without it names the project, and the volume prefix, after the
`.devcontainer` directory (`devcontainer`). For every variable below
except `TYPESAFE_API_KEY`, a variable of the same name in the shell that runs
`docker compose` takes precedence over the file's value.

The second column is the value in effect with an unedited copy of
`.env.example`; where that file leaves a variable empty, the fallback in
`docker-compose.yml` applies (`DNS_PRIMARY`, `HOST_WORKSPACE_PATH`).

| Variable | With `.env.example` | Used by | Purpose |
|----------|---------|---------|---------|
| `COMPOSE_PROJECT_NAME` | `polyagent-runtime-dev` | Docker Compose | Docker namespace |
| `CONTAINER_NAME` | `polyagent-runtime-dev` | docker-compose.yml | Container name |
| `IMAGE_NAME` | `polyagent-runtime-dev` | docker-compose.yml | Image name |
| `IMAGE_TAG` | `latest` | docker-compose.yml | Image tag |
| `TZ` | `UTC` | docker-compose.yml | Timezone |
| `TYPESAFE_API_KEY` | *(empty)* | `.devcontainer/.env` | Optional TypeSafe key; store only in `.devcontainer/.env`; load it in the command before a request |
| `DNS_PRIMARY` | `8.8.8.8` | docker-compose.yml dns | First DNS resolver; set to your network's DNS server if internal hostnames must resolve |
| `PROJECT_NODE_VERSION` | *(empty)* | Dockerfile ARG | Project Node.js version (empty = not installed) |
| `HOST_WORKSPACE_PATH` | `..` | docker-compose.yml volumes | Empty binds the parent of `.devcontainer` to `/workspaces`. If that path does not identify the same project for the Docker daemon, set a project path accessible to the daemon. This can occur inside another container, with a remote daemon, or on a host that needs path translation (see [Docker from inside the container](#docker-from-inside-the-container)). On Windows, if the daemon expects `/c/...` paths, `C:\Users\you\my-project` becomes `/c/Users/you/my-project`. |

## Docker from inside the container

The container uses the host's Docker daemon through the host socket, which
`docker-compose.yml` mounts at `/var/run/docker-host.sock`; clients in the
container use `/var/run/docker.sock`. This is not Docker-in-Docker (see
[Privilege boundary](#privilege-boundary)). It needs the mounted socket, `socat`
from the image, and, for `devcontainer` commands, the `devcontainer` CLI.

Startup step 1 follows the devcontainers `docker-outside-of-docker` feature and
never changes the mounted socket, which every container on the daemon shares:

- When the socket's group number equals the container's `docker` group, or is
  not 0 and no group in the container has it (the step then gives that number to
  `docker`), `/var/run/docker.sock` becomes a link to the mounted socket. A
  changed `docker` number reaches only processes whose groups are set after the
  step, so open a new terminal; a terminal of a VS Code server that was already
  running may need a window reload.
- Otherwise (group 0, as Docker Desktop hands it over, or a number another group
  in the container holds), the step starts a `socat` proxy (`-t 86400`) at
  `/var/run/docker.sock`, owned by the container user with mode 660, and checks
  that the daemon answers through it. `-t 86400` prevents half-closed Docker
  API streams whose client has closed its input (such as non-interactive
  `docker exec`) from being cut off silently at `socat`'s 0.5 s default; the
  timer resets on daemon output, so such a stream closes only after 24 hours
  with no output from the daemon. The proxy log is
  `/tmp/polyagent-docker-proxy.log`. If the proxy exits later, Docker access is
  lost without a warning until the container restarts; restarting the container
  starts it again.

The step runs under a lock, so the entrypoint run and path A's
`postCreateCommand` run do not start two proxies. Each failure (no mounted
socket, an unreadable group, a failed `groupmod` or link, a proxy that does not
start or does not reach the daemon) prints a WARN and startup continues. The
session-start hooks check only that `/var/run/docker.sock` exists. A wrong mount
or a missing `socat` is not fixed by a restart: correct it, rebuild the image,
and recreate the container.

| Works through the socket | Not possible in the container |
|--------------------------|-------------------------------|
| `docker compose build`, `docker images`, `docker inspect` | VS Code extension testing |
| `devcontainer up`, `devcontainer exec` | GUI-dependent features |
| Compose bind mounts whose source path the daemon can see (below) | |

Compose resolves the two kinds of path in different places:

| Command | Who reads the path | Path inside this container |
|---------|--------------------|----------------------------|
| `docker compose build` | The Docker CLI reads the build context and sends it to the daemon | Works |
| `docker compose up` with a bind mount | The daemon mounts the source from its own filesystem | Works only if the daemon sees the same path |

The daemon may not see this container's `/workspaces/...` paths. For example,
with Docker Desktop on WSL2 the container's 9p-mounted `/workspaces` and the
daemon's host paths are different filesystem namespaces. In that case set
`HOST_WORKSPACE_PATH` to the project's path as the daemon sees it, and keep the
usual command form from the repository root:

```bash
HOST_WORKSPACE_PATH=<daemon-visible project path> \
  docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml up -d
```

`HOST_WORKSPACE_PATH` changes only the `/workspaces` bind source; the build
context stays `.devcontainer/` and the CLI reads it from this container. Do not
add `--project-directory <host path>`: Compose then resolves the build context
against that host path as well, which the CLI inside the container cannot read.
Running the same command with `config` instead of `up -d` prints both resolved
paths without starting anything.

The daemon-visible source of a running container's workspace is:

```bash
docker inspect <container_name> \
  --format '{{range .Mounts}}{{if eq .Destination "/workspaces"}}{{.Source}}{{end}}{{end}}'
```

## Runtime layout

```
AI agent infrastructure:
  Claude Code → native binary (~/.local/bin/claude, auto-updated)
  Codex CLI   → npm global (~/.npm-global/bin/codex), a `#!/usr/bin/env node`
                script run by the first `node` on PATH
  Antigravity → native binary (~/.local/bin/agy, self-updating)
  Node.js     → Node 22 LTS at /usr/bin/node
  Python      → system python3 + uv (general development)

Project code (when PROJECT_NODE_VERSION is set):
  Node.js → project-node (nvm alias; interactive bash runs `nvm use`,
            which applies .nvmrc when present)
  Python  → install via deadsnakes / pyenv / etc.
  Other   → Go, Rust, etc. installed freely.

Aliases:
  project-node → Node ${PROJECT_NODE_VERSION}
  default      → Node ${PROJECT_NODE_VERSION}
```

With `PROJECT_NODE_VERSION` set, interactive bash (`vscode`'s shell and the
VS Code terminal's default profile) puts the project Node first on PATH, so
`node`, `npm`, and Codex with its launcher's npm update run on the project
Node there, and so does any shell or script started from it, because it
inherits that PATH. Processes started without that PATH keep Node 22: the
startup setup, and a non-interactive bash or a zsh started directly by
`docker exec`. Without `PROJECT_NODE_VERSION`, nvm is not installed and
`node` is Node 22.

## DevContainer lifecycle

```
Dockerfile ENTRYPOINT → entrypoint.sh (every container start)
  └── setup-env.sh (path A's postCreateCommand runs it once more when the
        container is created; the two runs can overlap in time; the Docker
        socket setup in step 1 and the Codex update in step 4 are each
        serialized by a flock)
        [1/6] Permissions   — Docker socket access, git core.filemode,
                              git safe.directory '*' (for mounts whose owner
                              differs from the container user; it turns off
                              Git's ownership check in every directory, on
                              any filesystem), command-history setup
        [2/6] SSH            — chmod 700/600/644 on ~/.ssh keys (optional)
        [3/6] Claude CLI     — `claude update` (skip with SKIP_CLAUDE_UPDATE=1)
        [4/6] Codex CLI      — reconcile PATH-first launcher, then refresh the
                              real ~/.npm-global/bin/codex with npm --prefix
                              (skip with SKIP_CODEX_UPDATE=1)
        [5/6] Codex config   — warn when the project .codex/config.toml is missing
                              or it or ~/.codex/config.toml sets the obsolete
                              `ask_for_approval`; remove a ~/.codex/config.toml
                              symlink to the project config and warn on any
                              other symlink there; never copy project config
                              into ~/.codex
        [6/6] Antigravity    — `agy update` (skip with SKIP_AGY_UPDATE=1)

postStartCommand (every start, devcontainer.json)
  git config core.filemode false
```

Both `docker compose up` and VS Code "Reopen in Container" route through
`entrypoint.sh`, so the 6 steps run regardless of how the container was started.
The container healthcheck runs `--version` of the three agent CLIs (no login,
no network call; Codex with `SKIP_CODEX_UPDATE=1`) and checks that
`/workspaces` has at least one of `.git`, `AGENTS.md`, `CLAUDE.md`,
`README.md`, or `.devcontainer/`. It shows only that the CLIs run and that one
of those entries exists, not that the intended project is mounted.

A is VS Code "Reopen in Container". B uses Docker Compose and does not read
`devcontainer.json`. Both paths use the Dockerfile and Compose declarations below.

| Common value | Source |
|--------------|--------|
| `LANG=en_US.UTF-8`, `LC_ALL=en_US.UTF-8`, `DEVCONTAINER=true` | Dockerfile `ENV`; also declared in `devcontainer.json` `containerEnv` |
| `LANGUAGE=en_US:en` | Dockerfile `ENV` |
| `TZ=UTC` by default | Dockerfile `ENV`; Compose `environment` uses `${TZ:-UTC}` |
| `init: true` | Compose; also declared in `devcontainer.json` |
| `tty: true`, `stdin_open: true` | Compose |
| Working directory `/workspaces` | Dockerfile `WORKDIR`; also `devcontainer.json` `workspaceFolder` |
| Default user `vscode` | Dockerfile `ARG USERNAME=vscode` and `USER ${USERNAME}` |

A also has these declarations in `devcontainer.json`:

| Declaration | Source |
|-------------|--------|
| `waitFor: postCreateCommand` | `devcontainer.json` `waitFor` |
| `remoteUser: vscode`; the same default user as Dockerfile `USER` for B | `devcontainer.json` `remoteUser` |
| `updateRemoteUserUID: true` | `devcontainer.json` `updateRemoteUserUID` |
| `shutdownAction: stopCompose` | `devcontainer.json` `shutdownAction` |
| Host `~/.ssh` bind to `/home/vscode/.ssh` | `devcontainer.json` `mounts` |
| `NODE_OPTIONS=--max-old-space-size=4096` | `devcontainer.json` `containerEnv` |
| VS Code editor settings and four extensions | `devcontainer.json` `customizations.vscode` |

For configuration values and workspace path conditions, see
[Configuration](#configuration-devcontainerenv).

After configuration changes, A uses **Dev Containers: Rebuild Container**.
For B, run these commands from the repository root:

```bash
# Reapply configuration (rebuild the image and recreate the container)
docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml up -d --build --force-recreate --remove-orphans
# Check status and logs
docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml ps
docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml logs
# Stop
docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml down
```

`--remove-orphans` removes containers of the same Compose project
(`COMPOSE_PROJECT_NAME`) whose service is no longer in the file, such as one
left by a renamed service; containers of other projects are not touched.

The connection step is in [Quick start, path B](#development-container).

Another B instance uses a separate env file, such as `.devcontainer/.env.project-b`,
with distinct values for the two identifiers described in [Quick start](#development-container).
Every Compose command selects that file with `--env-file`.

See [Persistent volumes](#persistent-volumes) for volume deletion behavior.

### Project setup file

After step 6, `setup-env.sh` sources `/usr/local/bin/setup-env.project.sh` if
that file exists. The template image does not contain it. A project that needs
its own startup steps keeps the script as `.devcontainer/setup-env.project.sh`,
adds `COPY setup-env.project.sh /usr/local/bin/` to the Dockerfile next to the
`setup-env.sh` copy, and rebuilds; edits to the file take effect only after a
rebuild.

The file then runs on every container start, at the end of `setup-env.sh` and
in the same Bash process, and on path A once more through `postCreateCommand`.
It runs under `setup-env.sh`'s `set -e`, an `exit` in it ends the setup, and
variables it exports do not reach the container's main process or later
shells.

When a command in the file exits non-zero, or the file has a syntax error,
`setup-env.sh` stops at that point. On a start through the entrypoint, the
container's command starts anyway after
`[entrypoint] WARN: setup-env.sh exited with error (non-fatal)`. The
entrypoint does not name the failed command; Bash names it only when it
reports the error itself, as for a command that is not found, so a command
that exits non-zero without a message, such as `false`, leaves no name. The healthcheck does not reflect
the failure.

## Persistent volumes

| Volume | Mount | Purpose |
|--------|-------|---------|
| `claude-config` | `~/.claude` | Claude Code auth (survives rebuild) |
| `codex-config` | `~/.codex`  | Codex CLI auth (survives rebuild) |
| `gemini-config` | `~/.gemini` | Antigravity login token, settings, conversations, plugins (survives rebuild) |
| `antigravity-secrets` | `~/.config/antigravity` | Antigravity plugin and MCP secrets (`plugin-secrets.json`) |
| `command-history` | `/commandhistory` | Shell history |

> Named volumes are prefixed by `COMPOSE_PROJECT_NAME` and shared identically by
> both entry paths (`docker compose up` and VS Code "Reopen in Container").
> For multiple instances, see [DevContainer lifecycle](#devcontainer-lifecycle).
> The image creates the mount points as `vscode`, so new volumes are `vscode`-owned.

`down` preserves named volumes; `down -v` removes the three vendors' auth, secrets, and history volumes.

## Pre-installed tools

| Category | Tools |
|----------|-------|
| Shell | tmux, zsh, fzf, jq, shfmt (the pre-push gate needs jq and shfmt), tree, htop |
| Search | ripgrep (rg), fd-find (fd) |
| Git | git, git-lfs, gh |
| Container | docker CLI, docker compose v2, devcontainer CLI |
| Editor | vim, nano |
| Network | curl, wget, openssh-client |
| Claude | Claude Code CLI |
| Codex | Codex CLI (npm global), AGENTS.md, `.codex/` hooks |
| Antigravity | Antigravity CLI (`agy`), AGENTS.md, `.agents/hooks.json` adapter, `.agents/rules.json` |
| Node.js | Node 22 LTS, npm, npx |
| Python | python3, uv, ruff, pytest, mypy |

### Tool versioning policy: rolling, not pinned

The template intentionally pulls latest releases at build/run time:
- **Claude Code**: `curl https://claude.ai/install.sh | bash` (latest at build).
- **Codex CLI**: `npm install -g --prefix ~/.npm-global @openai/codex`
  into `~/.npm-global` (latest published, unpinned). The image installs a
  PATH-first `codex` launcher (`/usr/local/bin/codex-launcher`) that updates
  through the same explicit prefix, then re-execs the real
  `~/.npm-global/bin/codex` binary. The template does not persistently mutate
  npm's global prefix.
- **Antigravity CLI**: the official installer is downloaded to a file and run
  with Bash (latest at build; the installer checks the manifest sha512).
  Successful output loses only the pre-initialization glog prefix on `I`-level
  lines from the installer's final `agy install` step. A nonzero installer exit
  or any `E`/`W`/`F`-level prefix keeps the full raw log.
- **`claude update`**: runs on every container start (`setup-env.sh` step 3),
  unless `SKIP_CLAUDE_UPDATE=1` is set. Startup reports "already latest" only
  when `claude update` exits 0 and the version is unchanged; a failed update
  prints a WARN, the version still in use, and the tail of its output, and
  startup continues.
- **Codex update**: every container start reconciles the launcher symlinks,
  then (`setup-env.sh` step 4) skips refresh with a WARN if neither
  `~/.npm-global/bin/codex` nor `npm` is present, or prints `Skipped
  (SKIP_CODEX_UPDATE=1)` when `SKIP_CODEX_UPDATE=1` is set (without calling the
  launcher in either case). Otherwise startup delegates to
  `/usr/local/bin/codex-launcher --update-only`, which updates
  `~/.npm-global/bin/codex` via `npm install -g --prefix ~/.npm-global
  @openai/codex@latest`. Whenever the launcher itself runs (`--update-only` or
  each new launcher-mediated `codex` process — under `flock` when available),
  it first recovers any `.codex-pkg-bak` left by an interrupted reinstall
  (restoring it if the installed package is missing or unhealthy, or deleting
  the stale backup if already healthy), even when `SKIP_CODEX_UPDATE=1` or
  offline. Before reinstalling, it moves the previous package aside and
  restores it on failure; when the registry is unreachable, an existing
  executable is never removed (with no executable, reinstall is still tried).
  Codex's built-in `codex update` is **not** used because it targets root-owned
  `/usr/lib/node_modules`.

  | `--update-only` exit | Meaning | Startup (`setup-env.sh` step 4) | Interactive `codex` preflight |
  |----------------------|---------|---------------------------------|-------------------------------|
  | `0` | Reinstalled, already latest, or direct `--update-only` with `SKIP_CODEX_UPDATE=1` | Prints `already latest` when unchanged, or `<before> → <after>` when changed | Silent |
  | `3` | Latest version unchecked (`npm` missing, or registry unreachable with executable binary) | Prints `WARN` | Silent |
  | `4` | Reinstall failed, or was aborted before npm ran; an installed codex (normally the previous one) still runs | Prints `WARN` + npm output tail | One line on stderr |
  | `5` / other | Reinstall failed with no working binary, or unexpected error (e.g., backup recovery I/O failure) | Prints `WARN` + npm output tail | One line on stderr |

  Startup continues in every case. Interactive preflight never writes to
  stdout; the diagnostics above cover the preflight phase only (a missing
  executable at launch separately prints an error on stderr and exits `127`).
- **Antigravity updates**: `agy update` runs on every container start
  (`setup-env.sh` step 6), unless `SKIP_AGY_UPDATE=1` is set. A failed update
  prints a WARN and the tail of its output, keeps the installed binary, and
  startup continues. The CLI also
  updates in the background during sessions. The healthcheck uses
  `agy --version`, which does not start the updater.

Same git commit may produce different installed versions on different days.
For reproducible images, pin the rolling sources: replace the Claude installer
URL with a tagged release, set `npm install -g @openai/codex@<version>`, and
`npm install -g @devcontainers/cli@<version>` (the Antigravity installer has
no version option), and pin the apt packages, the pip
tools (`ruff`/`pytest`/`mypy`), and Node to an
exact version (`setup_22.x` already fixes only the major), and pin the base
image to a digest or fully-qualified version tag — `ubuntu-22.04` is a rolling
alias that gets rebuilt. The `docker compose` plugin and `uv`
are already version-pinned. The tracked compose file passes only `TZ`.
To skip startup refresh, pass `SKIP_CLAUDE_UPDATE=1`, `SKIP_CODEX_UPDATE=1`, or
`SKIP_AGY_UPDATE=1` before startup through compose `environment:` in a local override.
`exec -e` affects only the new process and cannot change an earlier startup step.

## Agent system

### Governance roles

| Agent | Purpose | Invocation |
|-------|---------|------------|
| evaluator | Context-isolated evaluation against authorized requirements using observed evidence | For meaningful changes |
| wip-manager | Multi-session task tracker | For work likely to span sessions, or an explicit planning request |

Current Codex supports in-process subagents and project
`.codex/agents/*.toml`. The template mirrors these Claude role bodies as Codex
skills for portable discovery. Independent evaluation uses
`scripts/meta/run-isolated-role.sh evaluate` in a fresh `codex exec --ephemeral`
process supplied, in the prompt file, with the evaluator role body and the
inputs that role names, without the modifier's reasoning; the
helper appends the report destination (its `<output-file>` argument) to the prompt.
The report destination must be outside the repository or gitignored. The helper
clears any previous report before execution and fails on process failure or a
missing or empty report, without validating report content or format.
`.agents/skills/` is Codex's native repo skills root: Codex skill discovery
consumes the mirror directly, so do not delete it as a mere convention. Mirrored
`SKILL.md` frontmatter (`tools`, `model`, `maxTurns`, `color`) is Claude-host
metadata that Codex ignores.
Antigravity discovers the mirrored skills, including the evaluator and wip-manager roles.
Independent evaluation uses a fresh built-in `self` subagent supplied with the
evaluator role body and the same permitted inputs, excluding the parent
conversation and modifier's reasoning. Children retain repository rules and
hooks and need no `.agents/agents/*.md` definition file.

### Hooks

Claude: `session-start.sh`, `pre-push-gate.sh`.

Codex: `session-start.sh`, `pre-push-gate.sh`.
Codex matchers support `Bash`, `apply_patch`, `Edit`, and
`Write`; the push gate intentionally inspects `Bash` commands.

In `agy -p` sessions (agy 1.5.18) Antigravity ran the adapter whether or not
the project path was in `trustedWorkspaces`, with or without
`--dangerously-skip-permissions`. `.agents/hooks.json` registers
SessionStart and PreToolUse (`run_command`), calling
`.agents/hooks/claude-hooks-adapter.sh` from `.agents/`. The adapter runs the
unmodified Claude hooks: `session-start.sh` with the repository root as
`CLAUDE_PROJECT_DIR`, and the gate with the call's `Cwd` as the `.cwd` of its
input, or the repository root when the call gives no `Cwd`. A `Cwd` that is
not a directory is passed on as it is, so a push that depends on it is
reported as not checked, while a push to an absolute path and the credential
check on the command text still work:

| agy event | Claude hook | agy answer |
|-----------|-------------|------------|
| PreToolUse `run_command` | `pre-push-gate.sh` | exit 2 → `{"decision":"deny","reason":<stderr>}`; exit 0 → `{"decision":"ask"}`; any other exit (including a 124 timeout), or the adapter cannot run the gate (no `jq`, unreadable input, no hook file) → `{"decision":"ask"}` plus `pre-push gate: not checked: <cause>` on the adapter's stderr |
| SessionStart | `session-start.sh` (`{"source":"startup"}`) | `additionalContext`, followed by the contents of the repository root `PROJECT.md` when that file is non-empty and readable, → `injectSteps[0].systemMessage.systemMessage`; with neither, `{"injectSteps":[]}`. agy 1.5.18 kept about the first 48 KB of that message and replaced the rest with `<truncated N bytes>` |

`ask` hands the call to agy's own permission settings and is not an approval;
agy treats an empty
`{}` as a block, so the adapter never emits one for a registered event. The adapter never runs the
command itself and always exits 0 with valid JSON; that is the response format,
and the Claude hooks keep their fail-open policy. An unchecked `ask` carries no
`reason` field; the not-checked line is on the adapter's stderr only.
The adapter intercepts `run_command`, not file-editing tools. A hook `deny`
still blocks under `--dangerously-skip-permissions`.

The pre-push gate is an advisory policy tripwire (see §Privilege boundary),
not a security sandbox. It reads the command text and blocks (exit 2) only on
a match: a credential pattern in the raw text of any command (including
`git commit`, and a command that only prints the text), or a push in the text
(defined below) when the git config the gate resolves for it stores a literal
credential under `remote.*`, `url.*`, or `credential.*`. That config is not
always the one the push uses, as the doubts below show. The gate does not block
force pushes; approval for them is the agent's duty in `AGENTS.md` and each
vendor's permission settings.

The Claude and Codex entries share `.claude/hooks/pre-push-gate-core.sh` and
`.claude/hooks/pre-push-gate.jq` and differ only in the exit code for "not
checked". For a command that contains `git` and `push` once quotes, backslashes,
`$`, and newlines are deleted, the core parses the text with `shfmt` and walks
the syntax tree in the order of the text:

- **Push**: a word `git`, or a path ending in `/git`, whose subcommand, or any
  later word of the same simple command, is the word `push`. This covers
  `git lfs push` and `git subtree push`; it also means that `git stash push`,
  `git log --grep push`, and `git commit -m push` are checked like pushes, so
  they are blocked in a repository that stores a credential. Pushes are found
  wherever a command can stand, including substitutions and here-documents that
  expand them. Text inside a longer quoted word, comments, and the literal text
  of here-documents is data. Words count when they are static, that is, made
  only of unquoted text without glob, brace, or tilde syntax, `\x` (read as
  `x`), `'…'`, `"…"` without an expansion, and `$'…'` without a backslash.
  `$'…'` with a backslash, `$"…"`, and expansions are not static, except the
  spellings of the directory named next.
- **Directory**: it starts at the `.cwd` of the hook input and moves with each
  `cd <static path>` or `cd -- <static path>`. A `cd` inside a subshell, a
  substitution, a coprocess, or a function body counts only inside it. Each
  branch of an `if` or `case` starts where the condition or the tested word
  leaves the directory; after the clause, and after a loop, every directory that
  a branch or up to two passes of the loop can leave is possible, and so is the
  one where the branches or the loop began. A push is checked in each possible
  directory. `$PWD`, `${PWD}`, `$(pwd)`, and `` `pwd` `` stand for the
  directory followed.
- **Repository**: the gate runs `cd` along the followed path and asks git
  itself, with the push's own `-C`, `--git-dir`, `--work-tree`, `--bare`, and
  leading `GIT_DIR=`. It runs no other part of the command.

A stored credential found for any push blocks, even when the gate has a doubt
about that push or could not check another one.

Some doubts do not stop the check: the push is still checked in the directory
where the shell was last known to be, a stored credential there blocks, and
only a clean result is reported as not checked. The doubts are:

- an earlier `cd` in any other form (a variable, an option, `cd -`, `cd` alone),
  until a `cd` to an absolute static path;
- another `GIT_*` variable, `HOME`, or `XDG_CONFIG_HOME` is set in front of the
  push, or `GIT_DIR` is set there to a value that is not static;
- the push runs under another command, as in `timeout 60 git push`; even
  `echo git push` counts, because the gate does not know what the command does
  with its arguments;
- `-c`, `--config-env`, `--namespace`, or `--attr-source` before the subcommand
  has a separate value that is not static, or `-c` or `--config-env` sets a key
  under `remote.*`, `url.*`, `credential.*`, `include.*`, or `includeIf.*`: the
  gate does not pass these options to git.

In these cases a push is not checked at all, and the gate reports that unless
another push blocks:

- the hook input has no command or is not JSON, `jq`, `shfmt`, or `git` is
  missing, a file of the gate is missing, a step fails, or the text does not
  parse;
- the check needs more than 4 seconds; the vendors stop the hook after 5. Each
  external program the core starts is killed at that deadline, and later pushes
  are not checked, but the shell's own work between those programs is not timed.
  A stored credential found before the deadline still blocks;
- there is no absolute `.cwd` and no `cd` to an absolute path before the push,
  or a followed directory does not exist. A push whose first repository option
  is an absolute path does not depend on either and is still checked;
- git cannot use a repository or read its config for the push; the cause gives
  the first line of git's own message with credential patterns masked, or says
  `diagnostic masked/unavailable`;
- the subcommand, an option before it, or the value of a repository option is
  not static, or git's option is not one the gate knows.

A kind of command that the gate does not know in the syntax tree is reported as
not checked too, and the pushes inside it are still checked.

The gate does not simulate execution. It takes every static `cd` outside the
bodies named above to run and succeed, in the order of the text, whatever
`exit`, `break`, `continue`, a failure before `&&` or `||`, `!`, a redirection, a
pipe, `&`, or `;&` in a `case` would change, and it also checks a push that the
shell would never reach. It does not follow functions, aliases, `source`, `eval`,
scripts, variables set or exported by an earlier statement, dynamic paths, or
any other way to change the directory (`pushd`, `command cd`, `CDPATH`). So a
push can be checked in another directory or repository than the one it uses, and
the gate does not report that.

The gate also does not see, and does not report, a push that the text does not
show as one: in a script file, behind a shell or git alias, in a string given to
`eval` or `bash -c`, or in the literal body of a here-document, which is not read
as commands even when a shell is its reader (`bash <<EOF`). A `git` word that is
not static (`$GIT push`, `$'\147it' push`, `$"git" push`) is not recognized
either, nor is a `push` that is not static after a static subcommand
(`git lfs $X`, `git lfs $"push"`). A subcommand that is not static (`git $X`) is
reported as not checked when the text passes the `git` and `push` test above,
and otherwise not seen. The text is read as shfmt 3.4.3 parses it, as bash
(`coproc git push | cat`, for example, is parsed as a coprocess named `git`, and
what `&&`, `||`, or `|` joins to a function definition as part of its body); a
session shell that is not bash (Claude Code's was zsh where this was observed)
can run the same text differently. So exit 0 is not evidence that every target
was checked.

Exit 0 means the gate did not block. It is not an approval and not evidence that
the command is safe. A command that was not checked gets one line on stderr,
`pre-push gate: not checked: <causes>`, with all causes joined by `; `, and is
not blocked. The Claude gate then exits 1, which Claude Code's hooks documentation
defines as a non-blocking error for PreToolUse. The Codex gate exits 0,
because the Codex hooks documentation defines only exit 0 and exit 2 for
PreToolUse, so on Codex an unchecked command has the same exit code as a
checked one. In the sessions observed (Claude Code 2.1.332, codex-cli 0.172.0,
agy 1.5.18) the line never reached the agent: Claude Code recorded it as a hook
error in its debug log and `stream-json` hook events, `codex exec` showed it
nowhere in its output, and Antigravity wrote it only to its own log file
(`--log-file`). To learn whether the gate reported a command as not checked, read the Claude Code or
Antigravity record; the observed `codex exec` output does not tell an
unchecked command from a checked one. Because a push target can go unchecked
without a report (above), the absence of the line from those records does not
show that every target was checked. No hook requires a verification step before a commit, and none
scans file contents.

Codex project trust and hook review are covered in
[Codex sandbox bypass](#codex-sandbox-bypass-devcontainer-only).

### Skills

| Skill | Description |
|-------|-------------|
| /status | Workspace status |
| /verify | Run the checks relevant to a change and report what ran, failed, or was skipped |
| typesafe-ai | TypeSafe workflow skill from [typesafe-ai/skills](https://github.com/typesafe-ai/skills), commit `65a39f393687675ce170e6094757de20370365b9`; MIT; vendored with one local delta: an offline snapshot of the HTTP API reference at `reference/api.md` and the SKILL.md sentences that name it and limit it, with local docs and SDK types, to reading and design under behavioral rule 1; generated mirror for Codex |

### TypeSafe (optional)

Store `TYPESAFE_API_KEY` only in `.devcontainer/.env` (gitignored).
Load it in the command before a request, for example `set -a; . .devcontainer/.env; set +a`.
The `typesafe-ai` skill reads the live TypeSafe documentation
for API and SDK usage, so this file carries no request shapes or SDK commands.

## Verification

For the application run `uv run --locked --python 3.11 --group demo python scripts/demo.py --test` on Linux. The suite runs in a private PostgreSQL cluster that is removed afterwards. It starts the API and `once` workers as separate processes against a scripted model service. If running pytest directly, set `TEST_DATABASE_URL` only to a dedicated, idle test database. Tests create roles, databases and rows and can claim any queued job. PostgreSQL tests skip when no test database is supplied, and tests that create roles or databases skip without a superuser. With `RUNTIME_LITELLM_TEST=1` the suite adds the proxy contract test, which starts `litellm[proxy]==1.113.3` with uvx on loopback in front of the scripted service; the first run downloads the proxy. Run `uv run --locked ruff check src tests scripts/demo.py` for lint and `uv run --locked ruff format --check src tests scripts/demo.py` for formatting.

With both [KVM test variables](#disposable-kvm-executor) set, the suite also exercises session edits, failing and repaired Python tests, cancellation and receipt recovery on real guests with scripted model replies.

For a live test, follow the [model gateway](#model-gateway). Check a `local` text answer and its usage separately from an `agent` [tool trial](#live-tool-trial). For an incompatible profile verify the [refusal](ARCHITECTURE.md#tool-generation-decision), absence of approval and absence of execution. `demo` exercises a scripted approval.

#### Live tool trial

Use a compatible environment supplied by the inference operator and the [keyed gateway](#model-gateway). Record the runtime and inference revisions, profile, proxy, effective sampling settings where available, number of trials and who makes each decision. Keep credentials and private trial records outside Git.

1. Use a fresh test owner and write two synthetic documents containing distinct random strings. Paths belong to the owner across sessions. Read back the versions before submitting. Keep both values out of the prompt.
2. In a fresh `agent` session request the two paths and versions in order, with `required_reads` naming both and `max_tool_calls` set to 2. Ask for only the two values separated by one space. Keep the strict definition and single-call restriction on every request, including the final request with choice `none`.
3. Check each proposed path, version, effect and step before granting its digest separately. Match approval and call identifiers and the digest against each completion in event order. Check the final status, missing reads, exact answer and reported usage independently. Record an early answer or a wrong value as a failed task even if transport succeeded.
4. In separate sessions, reject a proposed read and verify cancellation without a read receipt. Ask a simple question requiring no tools and check the answer and absence of proposals. Retain failed attempts with their conditions.

Report proxy behavior, upstream enforcement evidence and observed model choices separately. A successful reply alone cannot test a truncated call or a missing verification report. Repeat with the exact tool set before claiming coverage for any other profile or workspace operation.

To [evaluate a document task](ARCHITECTURE.md#what-a-successful-answer-establishes), put a fresh identifier in a test document and keep it out of the prompt. Ask for the identifier alone. Match the path and version in the approved call to the test document and its call ID and digest to the receipt. Check the final answer separately for the exact identifier. Record a matching answer without a receipt as an unverified read. As a control, ask an unrelated question and check that no read took place.

With [local tracing](#local-traces) enabled, look up each claim by run ID. Check that the prompts, document paths, content and credentials are absent from the retrieved spans. Verify persistence across a Jaeger restart only with the local Badger configuration. Compose keeps traces in memory.

### Code and tests by task

Start with one effect. For example, `rg '^\| Repair \|' REFERENCE.md` identifies the procedure, implementation and tests for a known failure. To work backwards from an edit, use `rg '^\| .*\(src/polyagent_runtime/relocation\.py\)' REFERENCE.md`. The rows identify places to inspect. Follow callers of a shared function to find which effects actually change. Update the affected row when an entry point moves.

Read the procedure for the requested effect and the selected test's inputs and assertions. A failure reproduced under [explicit repair instructions](#repair-a-known-workspace-failure) does not establish that a model will choose to repair it unaided. Check the [origin of the result](#result-origin-and-observations) and what the recipient received. On a lost transfer receipt, use the [reconciliation procedure](#transfer-a-workstation-run) before considering another send.

To run a selected case, set `PYTEST_ADDOPTS='-rs tests/test_workspace.py -k final_browser_guidance'` for the [test command](#verification). The [runner](scripts/demo.py) supplies the disposable database. [Scripted responses](tests/fake_inference.py) can verify the observation sent to the model. To judge the answer, use the [live trial](#live-tool-trial) with the original task and check the recipient's value. For deployment changes, exercise the linked procedure on the target as well.

| Task | Procedure | Source and configuration | Test entry points |
| --- | --- | --- | --- |
| Submission | [Submit once from the CLI or API](#submit-once-from-the-cli-or-api) | [api](src/polyagent_runtime/api.py), [cli](src/polyagent_runtime/cli.py), [storage](src/polyagent_runtime/storage.py) | [intake](tests/test_intake.py), [runtime](tests/test_runtime.py) |
| Admission | [Outstanding run limits](#outstanding-run-limits) | [api](src/polyagent_runtime/api.py), [storage](src/polyagent_runtime/storage.py) | [admission](tests/test_admission.py) |
| Budgets | [Monthly tenant budgets](#monthly-tenant-budgets) | [storage](src/polyagent_runtime/storage.py), [costs](src/polyagent_runtime/costs.py), [deploy/budgets.sql](deploy/budgets.sql) | [budgets](tests/test_budgets.py), [costs](tests/test_costs.py) |
| Device | [Receive a request from a channel device](#receive-a-request-from-a-channel-device) | [channels](src/polyagent_runtime/channels.py), [api](src/polyagent_runtime/api.py), [storage](src/polyagent_runtime/storage.py) | [channels](tests/test_channels.py) |
| Schedules | [Admit signed events and schedules](#admit-signed-events-and-schedules) | [channels](src/polyagent_runtime/channels.py), [storage](src/polyagent_runtime/storage.py) | [schedules](tests/test_schedules.py) |
| Vision | [Send one image or still screen capture](#send-one-image-or-still-screen-capture) | [vision](src/polyagent_runtime/vision.py), [channels](src/polyagent_runtime/channels.py) | [vision](tests/test_vision.py) |
| Voice | [Use local audio with reviewed captions](#use-local-audio-with-reviewed-captions) | [voice](src/polyagent_runtime/voice.py), [channels](src/polyagent_runtime/channels.py) | [voice](tests/test_voice.py) |
| Remote | [Contact a remote agent](#contact-a-remote-agent) | [remote](src/polyagent_runtime/remote.py), [a2a_client](src/polyagent_runtime/a2a_client.py) | [remote](tests/test_remote.py) |
| Workstation | [Single-user workstation](#single-user-workstation) | [workstation](src/polyagent_runtime/workstation.py), [cli](src/polyagent_runtime/cli.py) | [workstation](tests/test_workstation.py) |
| Transfer | [Transfer a workstation run](#transfer-a-workstation-run) | [relocation](src/polyagent_runtime/relocation.py), [workstation](src/polyagent_runtime/workstation.py), [cli](src/polyagent_runtime/cli.py), [api](src/polyagent_runtime/api.py) | [relocation](tests/test_relocation.py) |
| Sharing | [Review an arrival on another client](#review-an-arrival-on-another-client) | [sharing](src/polyagent_runtime/sharing.py), [access](src/polyagent_runtime/access.py) | [sharing](tests/test_sharing.py) |
| Access | [Govern access and transfer](#govern-access-and-transfer) | [access](src/polyagent_runtime/access.py), [api](src/polyagent_runtime/api.py), [storage](src/polyagent_runtime/storage.py) | [access](tests/test_access.py) |
| Authorization | [Govern model and tool calls](#govern-model-and-tool-calls) | [authorization](src/polyagent_runtime/authorization.py), [harness](src/polyagent_runtime/harness.py), [storage](src/polyagent_runtime/storage.py) | [authorization](tests/test_authorization.py), [cutover](tests/test_cutover.py) |
| Worker | [Pause and resume](#pause-and-resume) | [runner](src/polyagent_runtime/runner.py), [harness](src/polyagent_runtime/harness.py), [storage](src/polyagent_runtime/storage.py) | [runtime](tests/test_runtime.py), [processes](tests/test_processes.py), [workspace](tests/test_workspace.py) |
| Approval | [Correct a pending proposal](#correct-a-pending-proposal) | [api](src/polyagent_runtime/api.py), [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py) | [runtime](tests/test_runtime.py), [access](tests/test_access.py), [storage](tests/test_storage.py) |
| Stop | [Emergency session stop](#emergency-session-stop) | [storage](src/polyagent_runtime/storage.py), [runner](src/polyagent_runtime/runner.py), [executor](src/polyagent_runtime/executor.py) | [emergency](tests/test_emergency.py) |
| Plan | [Request a read-only plan](#request-a-read-only-plan) | [planning](src/polyagent_runtime/planning.py), [harness](src/polyagent_runtime/harness.py), [storage](src/polyagent_runtime/storage.py) | [planning](tests/test_planning.py), [runtime](tests/test_runtime.py), [workspace](tests/test_workspace.py) |
| Assignment | [Run and review a planned task](#run-and-review-a-planned-task) | [planning](src/polyagent_runtime/planning.py), [storage](src/polyagent_runtime/storage.py), [runner](src/polyagent_runtime/runner.py) | [storage](tests/test_storage.py), [runtime](tests/test_runtime.py) |
| Plan limits | [Request limits](#request-limits) | [storage](src/polyagent_runtime/storage.py), [schema](src/polyagent_runtime/schema.sql) | [storage](tests/test_storage.py) |
| Delegation | [Delegate verification within one owner](#delegate-verification-within-one-owner) | [planning](src/polyagent_runtime/planning.py), [storage](src/polyagent_runtime/storage.py), [runner](src/polyagent_runtime/runner.py) | [planning](tests/test_planning.py), [runtime](tests/test_runtime.py), [storage](tests/test_storage.py), [access](tests/test_access.py) |
| Procedures | [Publish a reusable procedure](#publish-a-reusable-procedure) | [procedures](src/polyagent_runtime/procedures.py), [storage](src/polyagent_runtime/storage.py) | [procedures](tests/test_procedures.py) |
| Streaming | [Subscribe to partial text](#subscribe-to-partial-text) | [gateway](src/polyagent_runtime/gateway.py), [runner](src/polyagent_runtime/runner.py), [api](src/polyagent_runtime/api.py) | [partial](tests/test_partial.py) |
| Results | [Results inbox](#results-inbox) | [storage](src/polyagent_runtime/storage.py), [api](src/polyagent_runtime/api.py), [schema.sql](src/polyagent_runtime/schema.sql) | [storage](tests/test_storage.py), [channels](tests/test_channels.py), [schedules](tests/test_schedules.py) |
| Delivery | [Return an approved string](#return-an-approved-string) | [api](src/polyagent_runtime/api.py), [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py) | [exact_result](tests/test_exact_result.py) |
| Documents | [Correct a document used in a conversation](#correct-a-document-used-in-a-conversation) | [storage](src/polyagent_runtime/storage.py), [access](src/polyagent_runtime/access.py) | [memory_history](tests/test_memory_history.py), [access](tests/test_access.py) |
| Memory | [Review a memory change](#review-a-memory-change) | [memory](src/polyagent_runtime/memory.py), [storage](src/polyagent_runtime/storage.py) | [memory_changes](tests/test_memory_changes.py) |
| Index | [Choose a memory index](#choose-a-memory-index) | [storage](src/polyagent_runtime/storage.py), [authorization](src/polyagent_runtime/authorization.py) | [memory_index](tests/test_memory_index.py) |
| Retrieval | [Find and cite a passage](#find-and-cite-a-passage) | [retrieval](src/polyagent_runtime/retrieval.py), [storage](src/polyagent_runtime/storage.py) | [retrieval](tests/test_retrieval.py) |
| Checkpoint | [Keep an earlier decision](#keep-an-earlier-decision) | [continuity](src/polyagent_runtime/continuity.py), [storage](src/polyagent_runtime/storage.py) | [continuity](tests/test_continuity.py) |
| MCP | [Inspect an MCP server](#inspect-an-mcp-server) | [mcp_client](src/polyagent_runtime/mcp_client.py), [mcp_calls](src/polyagent_runtime/mcp_calls.py) | [mcp](tests/test_mcp.py) |
| MCP tasks | [Follow an MCP task](#follow-an-mcp-task) | [mcp_tasks](src/polyagent_runtime/mcp_tasks.py), [mcp_client](src/polyagent_runtime/mcp_client.py), [storage](src/polyagent_runtime/storage.py) | [mcp](tests/test_mcp.py) |
| Model | [Configure the proxy](#configure-the-proxy) | [gateway](src/polyagent_runtime/gateway.py), [harness](src/polyagent_runtime/harness.py), [deploy/litellm.yaml](deploy/litellm.yaml), [cli](src/polyagent_runtime/cli.py), [storage](src/polyagent_runtime/storage.py), [runner](src/polyagent_runtime/runner.py) | [gateway](tests/test_gateway.py), [cache_partition](tests/test_cache_partition.py), [litellm_contract](tests/test_litellm_contract.py) |
| Alternate | [Qualify an alternate model](#qualify-an-alternate-model) | [gateway](src/polyagent_runtime/gateway.py), [runner](src/polyagent_runtime/runner.py) | [alternate](tests/test_alternate.py) |
| Messages | [Use a Messages deployment](#use-a-messages-deployment) | [messages](src/polyagent_runtime/messages.py), [gateway](src/polyagent_runtime/gateway.py) | [messages](tests/test_messages.py) |
| Workspace | [Session workspaces](#session-workspaces) | [workspace](src/polyagent_runtime/workspace.py), [storage](src/polyagent_runtime/storage.py), [api](src/polyagent_runtime/api.py) | [workspace](tests/test_workspace.py), [session_edit](tests/test_session_edit.py) |
| Guidance | [Pin workspace guidance](#pin-workspace-guidance) | [guidance](src/polyagent_runtime/guidance.py), [harness](src/polyagent_runtime/harness.py) | [guidance](tests/test_guidance.py) |
| Patch checks | [Require checks on workspace patches](#require-checks-on-workspace-patches) | [guidance](src/polyagent_runtime/guidance.py), [storage](src/polyagent_runtime/storage.py), [runner](src/polyagent_runtime/runner.py) | [patch_hooks](tests/test_patch_hooks.py) |
| Ordered observations | [Require workspace observations in order](#require-workspace-observations-in-order) | [api](src/polyagent_runtime/api.py), [workspace](src/polyagent_runtime/workspace.py), [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py) | [workspace](tests/test_workspace.py) |
| Checks | [Required command outputs](#required-command-outputs) | [harness](src/polyagent_runtime/harness.py), [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py) | [workspace](tests/test_workspace.py) |
| Repair | [Repair a known workspace failure](#repair-a-known-workspace-failure) | [harness](src/polyagent_runtime/harness.py), [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py), [workspace](src/polyagent_runtime/workspace.py) | [repair](tests/test_repair.py), [workspace](tests/test_workspace.py) |
| Output | [Read a captured command stream](#read-a-captured-command-stream) | [workspace](src/polyagent_runtime/workspace.py), [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py) | [command_output](tests/test_command_output.py) |
| Grading | [Independent workspace checks](#independent-workspace-checks) | [grading](src/polyagent_runtime/grading.py), [executor](src/polyagent_runtime/executor.py) | [grading](tests/test_grading.py) |
| Evaluation | [Evaluate recorded tasks](#evaluate-recorded-tasks) | [evaluation](src/polyagent_runtime/evaluation.py) | [evaluation](tests/test_evaluation.py) |
| Executor | [Disposable KVM executor](#disposable-kvm-executor) | [executor](src/polyagent_runtime/executor.py), [deploy/executor](deploy/executor) | [executor](tests/test_executor.py), [workspace](tests/test_workspace.py) |
| Build | [Offline Python builds](#offline-python-builds) | [workspace](src/polyagent_runtime/workspace.py), [executor](src/polyagent_runtime/executor.py), [deploy/executor/guest.py](deploy/executor/guest.py) | [executor](tests/test_executor.py), [workspace](tests/test_workspace.py) |
| Background | [Background commands](#background-commands) | [runner](src/polyagent_runtime/runner.py), [storage](src/polyagent_runtime/storage.py), [executor](src/polyagent_runtime/executor.py) | [workspace](tests/test_workspace.py) |
| Terminal | [Interactive terminals](#interactive-terminals) | [api](src/polyagent_runtime/api.py), [workspace](src/polyagent_runtime/workspace.py), [storage](src/polyagent_runtime/storage.py), [executor](src/polyagent_runtime/executor.py), [deploy/executor/guest.py](deploy/executor/guest.py) | [workspace](tests/test_workspace.py), [executor](tests/test_executor.py), [processes](tests/test_processes.py) |
| Cells | [Python cells](#python-cells) | [cli](src/polyagent_runtime/cli.py), [workspace](src/polyagent_runtime/workspace.py), [storage](src/polyagent_runtime/storage.py), [deploy/executor/compute.py](deploy/executor/compute.py), [deploy/executor/cells.py](deploy/executor/cells.py) | [workspace](tests/test_workspace.py) |
| Preview | [Terminal service previews](#terminal-service-previews) | [api](src/polyagent_runtime/api.py), [storage](src/polyagent_runtime/storage.py), [executor](src/polyagent_runtime/executor.py), [deploy/executor/preview.py](deploy/executor/preview.py) | [workspace](tests/test_workspace.py), [executor](tests/test_executor.py) |
| Browser | [Observe local pages](#observe-local-pages) | [harness](src/polyagent_runtime/harness.py), [gateway](src/polyagent_runtime/gateway.py), [workspace](src/polyagent_runtime/workspace.py), [executor](src/polyagent_runtime/executor.py), [deploy/browser](deploy/browser) | [workspace](tests/test_workspace.py), [executor](tests/test_executor.py) |
| Collection | [Collect static pages and a linked file](#collect-static-pages-and-a-linked-file) | [collection](src/polyagent_runtime/collection.py), [deploy/browser/browser.js](deploy/browser/browser.js) | [collection](tests/test_collection.py), [workspace](tests/test_workspace.py) |
| Uploads | [Prepare and deliver one file](#prepare-and-deliver-one-file) | [uploads](src/polyagent_runtime/uploads.py), [submissions](src/polyagent_runtime/submissions.py) | [submissions](tests/test_submissions.py), [workspace](tests/test_workspace.py) |
| Forms | [Deliver a prepared form](#deliver-a-prepared-form) | [submissions](src/polyagent_runtime/submissions.py), [api](src/polyagent_runtime/api.py) | [submissions](tests/test_submissions.py) |
| Desktop | [Dedicated display](#dedicated-display) | [desktop](src/polyagent_runtime/desktop.py), [deploy/desktop/broker.py](deploy/desktop/broker.py) | [desktop](tests/test_desktop.py) |
| Artifacts | [Selected build outputs](#selected-build-outputs) | [artifacts](src/polyagent_runtime/artifacts.py), [storage](src/polyagent_runtime/storage.py) | [artifacts](tests/test_artifacts.py), [artifact_scope](tests/test_artifact_scope.py) |
| Restored files | [Reconciling restored files](#reconciling-restored-files) | [artifact_recovery](src/polyagent_runtime/artifact_recovery.py), [artifacts](src/polyagent_runtime/artifacts.py) | [artifact_recovery](tests/test_artifact_recovery.py) |
| Git import | [Import selected Git files](#import-selected-git-files) | [git_snapshot](src/polyagent_runtime/git_snapshot.py) | [git_snapshot](tests/test_git_snapshot.py) |
| Git commit | [Commit a reviewed workspace locally](#commit-a-reviewed-workspace-locally) | [handoff](src/polyagent_runtime/handoff.py), [git_snapshot](src/polyagent_runtime/git_snapshot.py) | [handoff](tests/test_handoff.py) |
| Git restore | [Restore only the owner worktree](#restore-only-the-owner-worktree) | [restoration](src/polyagent_runtime/restoration.py) | [restoration](tests/test_restoration.py) |
| Publication | [Publish to a registered bare Git receiver](#publish-to-a-registered-bare-git-receiver) | [publication](src/polyagent_runtime/publication.py), [handoff](src/polyagent_runtime/handoff.py) | [publication](tests/test_publication.py) |
| Gitea | [Publish and request review on private Gitea](#publish-and-request-review-on-private-gitea) | [forge](src/polyagent_runtime/forge.py) | [forge](tests/test_forge.py) |
| Reversal | [Reverse a published tree](#reverse-a-published-tree) | [reversal](src/polyagent_runtime/reversal.py), [restoration](src/polyagent_runtime/restoration.py) | [reversal](tests/test_reversal.py) |
| Release | [Deploy a stateless function](#deploy-a-stateless-function) | [release](src/polyagent_runtime/release.py), [executor](src/polyagent_runtime/executor.py) | [release](tests/test_release.py) |
| Capacity | [Capacity report](#capacity-report) | [capacity](src/polyagent_runtime/capacity.py), [storage](src/polyagent_runtime/storage.py) | [capacity](tests/test_capacity.py) |
| Latency | [Hourly latency](#hourly-latency) | [latency](src/polyagent_runtime/latency.py) | [latency](tests/test_latency.py) |
| Availability | [Operation availability](#operation-availability) | [availability](src/polyagent_runtime/availability.py) | [availability](tests/test_availability.py) |
| Metrics | [Ledger metrics](#ledger-metrics) | [metrics](src/polyagent_runtime/metrics.py), [deploy/metrics.sql](deploy/metrics.sql), [deploy/metrics.rules.yaml](deploy/metrics.rules.yaml), [deploy/prometheus.yaml](deploy/prometheus.yaml) | [metrics](tests/test_metrics.py) |
| Tracing | [Local traces](#local-traces) | [telemetry](src/polyagent_runtime/telemetry.py), [deploy/jaeger.yaml](deploy/jaeger.yaml) | [telemetry](tests/test_telemetry.py) |
| Alerts | [Local failure alerts](#local-failure-alerts) | [alerts](src/polyagent_runtime/alerts.py), [deploy/alerts.yaml](deploy/alerts.yaml) | [alerts](tests/test_alerts.py) |
| Keys | [Rotate or revoke the stack key](#rotate-or-revoke-the-stack-key) | [gateway](src/polyagent_runtime/gateway.py), [deploy/gateway_key.py](deploy/gateway_key.py) | [gateway](tests/test_gateway.py), [litellm_contract](tests/test_litellm_contract.py) |
| Stack | [Container stack](#container-stack) | [Dockerfile](Dockerfile), [deploy/compose.yaml](deploy/compose.yaml), [deploy/postgres.yaml](deploy/postgres.yaml), [deploy/guard.py](deploy/guard.py) | [offline](tests/test_offline.py) |
| Offline | [Commission a disconnected host](#commission-a-disconnected-host) | [deploy/offline.py](deploy/offline.py), [authorization](src/polyagent_runtime/authorization.py) | [offline](tests/test_offline.py), [cutover](tests/test_cutover.py) |

### Development environment verification

Two tiers, split by cost:

| Tier | Command | Covers | When |
|------|---------|--------|------|
| Fast checks | `bash scripts/meta/completion-checker.sh` | Shell syntax of the tracked `*.sh` files; JSON of `.claude/settings.json`, `.codex/hooks.json`, `.agents/rules.json`, and `.agents/hooks.json`; TOML of `.codex/config.toml`; the tracked-content leak scan; mirror drift; env-sync where [Shared status and verification](#shared-status-and-verification) applies it | For a change that touches what it covers; report which checks ran, failed, or were skipped |
| Template checks | `bash .devcontainer/verify-template.sh` | Tools present on the runner, the fast checks once, hook scripts and the Antigravity adapter on synthetic input | After a change to the hooks, the adapter, or the fast checker, and in the initialization and upgrade procedures; otherwise on request, not per commit |

`completion-checker.sh` needs no Docker, network, or canonical checkout path,
and it checks the checkout that contains the script (a worktree's copy checks
that worktree). It exits 1 when any check failed or could not read its input.
The Codex TOML parse uses python3's `tomllib` (Python 3.11 or later) or
`tomli` when installed; when neither is available, that check is reported as
`NOT CHECKED` and the run can still exit 0.

`verify-template.sh` exits 0 when every required check ran and passed, 1 when
a check failed, and 2 when nothing failed but a required check (the fast
checks or the hook cases) could not run. An optional tool missing from the
runner (Docker, the agent CLIs, node, python3, uv) does not change the exit
code. The fast checks need git and jq, and the hook cases need git, jq, and
shfmt; without them they fail or do not run. Its hook cases show only the hook scripts' and the
adapter's output for synthetic input, not a real agent session's rule
loading, hook invocation, or blocking. It starts no container and creates no
Docker objects, so observe a normal container start and the healthcheck by
starting the container as README describes.

## Polyagent parity

```bash
bash scripts/sync-agents-mirror.sh         # .claude/ → .agents/ generated mirror
bash scripts/sync-agents-mirror.sh --dry   # diff only
```

`.claude/` is the source of `.agents/rules/` and `.agents/skills/`, which are
generated. The sync copies content and file modes, and **prunes** entries in
those two trees whose `.claude/` source was deleted, so the mirror tracks
metadata and deletions, not just additions. Other `.agents/` entries
(`hooks.json`, `hooks/`, `rules.json`) are Antigravity's hand-maintained native
files; the sync neither compares, checks for symlinks, nor removes them.
Symlinks are rejected only in the two generated trees and their `.claude/`
sources, and when `.agents` itself is a symlink. `--dry` exits 0 and prints
the number of differences; a failed
`find`, `diff` or `stat` exits 1 before any result is printed or any file is
changed. The sync copies file content verbatim and does not judge what it
says; text that only one vendor can use must be made vendor-neutral in the
`.claude/` source.

### Codex sandbox bypass (DevContainer only)

Codex CLI sandboxes commands with [bubblewrap](https://github.com/containers/bubblewrap), which needs to create unprivileged user namespaces. Docker's [default seccomp profile](https://docs.docker.com/engine/security/seccomp/) denies `unshare` and namespace-creating `clone` calls to a container without `CAP_SYS_ADMIN`, and the template's Compose file sets no other profile and adds no capability. In a container started that way, `bwrap` fails with `bwrap: No permissions to create new namespace`, `unshare -U true` fails with `Operation not permitted`, and so every sandboxed Codex shell call fails. A daemon or container with another seccomp profile or added capabilities, or a host that restricts unprivileged user namespaces, can behave differently; the template does not detect which case applies.

| Environment | Sandbox works | Recommended |
|-------------|:-------------:|-------------|
| Linux host that allows unprivileged user namespaces | ✓ | (default) `--sandbox workspace-write` |
| **DevContainer** under Docker's default seccomp profile | ✗ (seccomp) | `--dangerously-bypass-approvals-and-sandbox` |

The bypass is a compatibility measure, not a security or trust boundary: Codex
commands then run unsandboxed with the container's access. The mounted Docker socket grants host-level
power; outside containers, keep the default sandbox.

In a project that is not trusted, Codex runs neither the project
`.codex/config.toml` nor the project hooks, and `--dangerously-bypass-hook-trust`
does not change that, even with `-c features.hooks=true`. The Codex hooks
documentation says project hooks load only from a trusted project, each hook
definition must also be reviewed and trusted in `/hooks`, new or changed
definitions are skipped until trusted, and `--dangerously-bypass-hook-trust`
skips only the stored hook trust for one invocation. That the hooks run once
the project and its hooks are trusted rests on that documentation; this
template's checks do not observe a Codex session.

### Codex commands

See the [official Codex CLI reference](https://developers.openai.com/codex/cli/reference).

## Antigravity CLI (agy)

See the [official CLI reference](https://antigravity.google/docs/cli/reference/)
and [troubleshooting](https://antigravity.google/docs/cli/troubleshooting/).

### Authentication

Without D-Bus, account tokens are stored under `~/.gemini/antigravity-cli/`,
inside the `gemini-config` volume.

### Container prerequisites

| Feature | Requirement | Template configuration |
|---------|-------------|------------------------|
| Terminal sandbox (`--sandbox`; also agent mode `auto`, the default, for commands agy runs without review) | Kernel namespaces, which Docker's default seccomp profile denies | Unavailable in this container: a sandboxed command fails with `Command failed to run: fork/exec /home/vscode/.local/bin/agy: operation not permitted` |
| Browser | Google Chrome | Not installed |
| Voice | Microphone | No microphone device configured |
| Remote control | Eligible account and paired external device | Supplied separately by the user |

Observed with agy 1.5.18 in `agy -p` sessions in this container: without
`--dangerously-skip-permissions`, `echo hi` went to the terminal sandbox and
failed with that error, in a trusted workspace and also with
`enableTerminalSandbox: false`; agy's documentation says the sandbox has no
effect where it is unavailable, but here the command failed instead. With
`--mode accept-edits` and no other setting, print mode denied the command
because it cannot prompt for the `command` permission. The command ran with
`--dangerously-skip-permissions`; with `"toolPermission": "always-proceed"`,
both in the default mode and with `--mode accept-edits`; and with
`--mode accept-edits` plus a matching `permissions.allow` rule such as
`command(echo hi)` (a rule without `--mode accept-edits` was not tried). The
settings were passed with `--settings`. Running agy commands outside the sandbox is a
compatibility measure for a container under Docker's default seccomp profile,
as for Codex (§Codex sandbox bypass): the commands then run with the
container's access, including the host Docker socket, so it is not a security
boundary.

### Registering deeper rule folders

Antigravity reads only direct children of `.agents/rules/` and drops a rule file
without `trigger` frontmatter. `.agents/rules.json` registers
`.agents/rules/project`. To add a nested folder such as
`.claude/rules/project/backend/`:

1. Start each rule file with `---`, `trigger: always_on`, `---`.
2. Run `bash scripts/sync-agents-mirror.sh`.
3. Add `{ "path": ".agents/rules/project/backend" }` to the `entries` array in
   `.agents/rules.json`.
4. Run `bash scripts/meta/completion-checker.sh` (it validates the JSON).

`agy plugin validate` accepts a missing or wrong `trigger`, so it is not
evidence that a rule loads.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| Build fails | From the repository root: `docker compose --env-file .devcontainer/.env -f .devcontainer/docker-compose.yml build --no-cache` |
| Claude re-auth needed | check named volume: `docker volume ls \| grep claude-config` |
| Codex re-auth needed | check named volume: `docker volume ls \| grep codex-config` |
| Antigravity re-auth needed | check named volumes: `docker volume ls \| grep -E 'gemini-config\|antigravity-secrets'` |
| Antigravity files are root-owned after using an older image | `sudo chown -R vscode:vscode ~/.gemini ~/.config/antigravity` |
| Antigravity ignores a rule | See [Registering deeper rule folders](#registering-deeper-rule-folders) |
| Codex says `Run npm install -g @openai/codex to update` | restart the current Codex process; new sessions enter through the launcher and re-exec the latest real binary |
| Strict config rejects `ask_for_approval` | replace it with `approval_policy` in `~/.codex/config.toml`; project config is not copied there |
| Wrong Node version | `nvm use` or create `.nvmrc` |
| Files with only a mode change show as modified in a repository cloned under `/workspaces` after the container started | `git config core.filemode false` in that repository; restarting the container also works outside `node_modules` and `.venv` |
| `.agents/` drift | `bash scripts/sync-agents-mirror.sh` |

## Shared status and verification

`scripts/git/git-status.sh` and `scripts/meta/completion-checker.sh` are maintained
here. Each receiving project decides when to adopt a new version and may keep its
own changes; upgrade steps are in [UPGRADING.md](UPGRADING.md). Status finds
nested Git repositories and worktrees, excluding `node_modules` and `.venv`.
Full and brief output show each repository’s branch, changes and upstream state.

The default tracked-content policy checks for the internal identifiers built
into `scripts/meta/completion-checker.sh`. A private
project can replace it with its own extended regexes in
`scripts/meta/leak-patterns.txt`; optional untracked identifiers come from
`.env/leak-patterns`. Matches report filenames without copying secret values.
A pattern file that exists as a directory entry must be readable, and
`scripts/meta/leak-patterns.txt` must hold at least one pattern; otherwise the
scan fails. A `git grep` error, such as a pattern it rejects or a tracked file
it cannot read, also fails the scan; its messages are not printed because they
can quote the patterns. In the checker's `Leak patterns:` line, a local file it
cannot see is reported as `none`. Repositories that already own
`scripts/meta/verify-env-sync.sh` run it when their `.env` directory exists. Others have no
additional synchronization check.
