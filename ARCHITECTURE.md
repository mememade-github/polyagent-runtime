# Session execution

## What survives a worker restart

A session belongs to a tenant and a user. The API resolves both from the bearer credential and issues session and run IDs. A request key is unique inside a session. Retrying the same key with the same prompt, mode, workspace image, limits and ordered list of required reads returns the first run ID. Changing any of them conflicts. A partial unique index admits one active run per session.

The `runs` table is the queue. A worker claims only runs submitted in its own mode; runs of another mode stay queued. When a worker claims a job it locks the row, increments the generation, sets a 120-second lease and appends `run.claimed`. The input and any approved call come from recorded events. The worker checks its lease again after loading history. State changes and events share a PostgreSQL transaction. Appending compares the session cursor with the latest event and increments it for the next insert. Events are ordered **within a session**. A subscriber to a single run can therefore see gaps.

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running : claim
    running --> running : reclaim expired lease
    running --> awaiting_approval : propose tool
    awaiting_approval --> queued : grant
    awaiting_approval --> cancelled : reject or expire
    awaiting_approval --> failed : deadline or late usage over budget
    queued --> cancelled : cancel
    awaiting_approval --> cancelled : cancel
    running --> cancelled : cancel
    running --> failed : error
    running --> succeeded : result
```

A cancellation prevents the worker from advancing the run. It can still settle an earlier model request. An HTTP call already in progress can still finish. Losing the connection after a model request can lead to another generation on reclaim. A durable tool receipt lets a later worker reuse a completed document read. This says nothing about repeating a payment, deletion or other external write. These tools are unavailable.

## Where a read pauses

A read is proposed with an exact path and version. In `demo` mode the scripted model understands `read /memories/note.txt@1`. In `agent` mode a service that supports [strict generation](#tool-generation-decision) can return a `read_document` call. The runtime checks the model's arguments against the JSON Schema and then a strict model before Deep Agents sees the call. An invalid call is never executed: the model gets a tool message naming the failed checks and may correct it twice, after which the run fails with `invalid_arguments`. The runtime gives a valid call its own ID and drops text sent beside it. An answer without a call triggers the [completion check](#what-a-successful-answer-establishes).

Deep Agents interrupts before execution. The worker validates that the SDK request matches the proposal and records it in `approval.requested`, with the token totals of the proposal requests and the number of attempts. The proposed call has not run. Earlier receipts remain in the log. The worker is then free to take another job.

The digest covers the owner, session, run, call ID, tool name, path, version and policy identifier. The decision is the point of authorization. The API accepts it only from an approval-enabled credential belonging to the owner. The server loads the recorded request. The client supplies its digest and decision. The decision event records `by`, the credential's required `id`, and `basis`, the permission it relied on. The five-minute expiry is checked when deciding and again before a new read. The queue keeps the current deadline while a run waits. A worker checks one due request of its own mode before each claim. It locks the run, loads the outstanding request under its owner, then checks the original expiry on the database clock. It records `approval.expired` with the worker ID and `basis: deadline`, cancels the run and frees the session in one transaction. An approval and a timer serialize on the run. A grant that has already won cannot be revoked by the timer. Without a matching worker an unattended request can occupy the session past its deadline. A late decision or an explicit cancellation also releases the slot.

A fresh worker reconstructs the proposed call using the recorded ID, without asking the model again. It checks equality with the grant and runs the same SDK with this call enabled. The tool checks the current lease, policy and document version at execution. It reads the scoped document and appends the receipt `tool.completed`, with the approval, digest, call ID and result, in one transaction. In `agent` mode the next model request includes the approved calls and results in step order. Earlier receipts supply context and evidence of completed reads. These calls never re-enter the execution graph. Approval never grants general file access.

An agent run allows one tool call by default. The caller may set `max_tool_calls` to an integer from 1 through 8. This ceiling bounds the number of approvals and receipts a worker has to load on each claim. It does not guarantee that every result will fit in context. With capacity remaining, the model can answer or propose one more call. Even the same path and version require a fresh call ID and grant. The runtime checks the approval ID as well as the digest. The step number orders requests within the run. A unique constraint binds each decision to an approval and each receipt to both an approval and a call. Rejection or a late decision cancels the run and retains earlier receipts. A grant that expires before first use fails the run.

After the last permitted call, the model must answer without a call. A call fails the run with `unexpected_tool_call`. If a worker stops before recording a proposal, a new claim may ask again. After a receipt, recovery reuses the original result even if the current revision has changed. Each proposal allows up to three model requests per claim. The final answer after the limit takes one. All these attempts draw on the [same run allowance](#model-attempts-and-limits), even if a worker disappears.

### Workspace operations

Only an explicit [workspace run](REFERENCE.md#session-workspaces) can select these additional tools. The API pins the configured image at submission. Only a worker with that image can claim it. History selection also matches this setting. A workspace is a sequence of immutable text snapshots for one session. The session lock serializes owner uploads with admission. An active run excludes uploads. The worker reads the selected revision from PostgreSQL, never from a host path.

Every call waits for approval. The binding includes the arguments, policy, image ID, input version and snapshot digest. A patch adds the computed file changes, old and new hashes and the next snapshot digest. A command adds the hash of all staged files and arguments. A grant rechecks the current version, digest and image. The worker rebuilds the operation under its lease. A read or search writes its receipt in the same transaction. A patch must apply completely and produce the approved result. The new revision and receipt commit together. Resumption after commit returns the receipt without another edit.

For a command the trusted launcher inspects a stopped container. Immediately before boot the worker rechecks the lease, grant, expiry, version, digest and remaining allowance. It commits a unique `tool.started` event for the call before sending any job data. That event records permission to dispatch. A fresh KVM guest receives the approved snapshot and argument vector. Guest changes disappear on termination. The worker checks for revocation while waiting and the launcher stops and removes its own container on return or exception. Cancellation cannot recall data already sent. Worker death may leave a container for operator cleanup.

A matching result under the current lease creates `tool.completed`. This receipt includes the image and input hash, command status and bounded streams when available. Common secret patterns can cause both streams to be withheld. A reclaimed worker reuses a committed receipt. A start without a receipt blocks redispatch and fails a recovered claim with `command_unresolved`. Inspect `unconfirmed_command` even on cancelled or failed runs. A dispatch record alone proves neither guest execution nor cleanup. No other call may use that grant.

### What a successful answer establishes

The default success condition is an answer. A model can return the expected text without reading a document. For tasks that require specific reads, submit their paths and versions in [`required_reads`](REFERENCE.md#http-example). They are part of the idempotent request. The agent sees these references appended to the current question, and the normal context limit still applies. Each proposed read still needs a separate grant.

Before committing success, the runtime checks each required path and version against this run's requests, approvals, grants and completion events. A different revision, a previous run or a repeated read of one document cannot satisfy a missing read. If any are missing, the run ends with `required_read_missing`. The worker records reported usage and discards the answer so it cannot enter later history. Rejection, cancellation and tool errors retain their own outcomes. The status response lists required, completed and missing reads independently of the outcome. A receipt establishes a read. Answer accuracy and whether the model used the document still need independent evaluation.

### Recovery decision

For these bounded workflows the session events supply the input, decision, tool result and response. The queue supplies scheduling state. There is no independent LangGraph checkpoint database. Restart reconstructs a step from these records. Arbitrary SDK state, interrupted streams and reconstruction of the entire database from events alone are outside this recovery mechanism. Making SDK checkpoints authoritative would require a separate decision and a consistency protocol.

## What the model sees

The SDK owns the agent loop. The runtime excludes built-in filesystem tools and the general-purpose subagent, and rejects unexpected tool bindings. Only the explicitly enabled offline executor can run a command. The SDK has no host shell backend. In `demo` mode the scripted model returns a read result as its answer. In `agent` mode the document reaches the model as a tool message, and the system prompt tells it to treat document contents as untrusted data. A model never writes memory. The API accepts direct user edits, checks common secret patterns and appends an immutable version with the content hash and policy. The owner scope is its only attribution. This limited pattern check cannot identify every secret. The path is a database key under `/memories/`. It never resolves on the host.

A prompt has at most 4,096 characters. `local` and `agent` runs take up to three successful earlier turns of their own mode from the same session. The oldest whole pairs are removed until the history and prompt fit 16,000 characters in `local` mode, or 7,680 in `agent` mode before accounting for earlier exchanges in the same run. Each such exchange reduces the space for earlier turns. The prompt and the current run’s exchanges remain intact. If these exceed the ceiling the worker fails with `context_limit` before sending. Each assembled request has a 16,384-character ceiling. A `local` worker sends one request per claim with a maximum of 512 output tokens. An `agent` request allows 1,024 output tokens. Every request rejects a reply over 8,192 characters and a reported total over 8,192 tokens. Usage can be unknown. A reported total is checked after inference. Context size in tokens depends on the selected model. The runtime accounts for token totals. It cannot enforce provider charges.

### Model attempts and limits

A run has a database deadline and cumulative model request and token limits. The clock starts on the first claim and includes time spent waiting for approval. The worker checks time with the run locked, including before and after a leased write. A delayed response can still cost tokens. A late write rolls back. A waiting run can time out on the next decision or worker poll. If the approval expired first, its earlier expiry governs the decision.

Before each model request the worker reserves a turn and 8,192 tokens, the maximum reported total it accepts for a response. A second transaction checks the lease, deadline, remaining allocation and unused attempt immediately before dispatch. An authorization to send cannot be reused. It does not prove that the provider received the request. The bound governs admission. The upstream can still report a larger total. A report settles that attempt even after cancellation or worker replacement. An interruption or a missing count leaves the reservation charged against the run. The record distinguishes an outstanding attempt from a completed attempt with no count.

A final request may use the exact remaining allowance. A model-proposed operation needs room for the next model request, both when requesting approval and before execution. During review no new attempt can start. A late settlement rechecks the remaining allowance under the same lock as a decision and ends an unaffordable wait immediately. If the next reservation cannot fit or time has run out, the worker records `limit.exceeded` and `run.failed` together. The timer can also fail a waiting run. An in-flight model request is subject to its separate transport timeout. There is no signal to stop upstream computation. The [run status](REFERENCE.md#http-example) reports usage across claims. This accounting covers calls made by workers with the attempt ledger. There is no reconstruction of prior deployments' charges, shared budget across child agents or billing reconciliation.

Each of `approval.requested`, `run.succeeded` and `run.failed` records `usage` for its own claim. The proposal includes correction attempts. A later proposal includes only its own attempts. A final event covers only the current claim. A worker adds the valid token counts it receives, including those reported for truncated replies or calls it cannot store for approval. If only some requests report a count, the event marks the subtotal with `usage_partial: true`. If none do, `usage` is null. Claims that lose their lease or stop before committing the event leave no such record. These values cannot establish the total cost of a recovered run.

### Model route

The runtime reaches a model only through a keyed LiteLLM proxy and one configured alias. A worker refuses to start against an endpoint that answers without the key ([gateway rules](REFERENCE.md#model-gateway)). Each request streams Chat Completions with usage requested. A valid response needs one choice with text, or on a proposal one tool call, a normal stop and the final stream marker. The proxy strips the report that the inference service appends and leaves an empty envelope before a matching usage chunk. The [parser](src/polyagent_runtime/gateway.py) distinguishes that case from an interrupted response. No automatic fallback or retry is selected.

### Tool generation decision

The runtime keeps the strict-generation requirement. A request with tools always carries the definition with `strict: true` and `parallel_tool_calls: false`; there is no request without them. Each proposal sets `tool_choice` to `"auto"`. The follow-up at the call limit sets it to `"none"`. The inference service must therefore accept `strict: true` with an enforced guarantee and honour `parallel_tool_calls: false`. The runtime is built against inference commit [`d944578`](https://github.com/mememade-github/polyagent-inference/tree/d944578a7465524eb61074b809f7feec0462e4d1). Its [contract](https://github.com/mememade-github/polyagent-inference/blob/d944578a7465524eb61074b809f7feec0462e4d1/src/polyagent_inference/api/tools.py) refuses `strict: true` because no engine run has shown the flag honoured. An `agent` run then fails after one request with `strict_unsupported`; a service or profile that refuses `parallel_tool_calls: false` ends it with `parallel_tool_calls_unsupported`. Until a service provides both, only `demo` and `local` runs can complete.

The `agent` tests use scripted responses, including the tests through LiteLLM. They exercise approval and recovery. A complete run with a real model that enforces the tool schema remains unverified. Relaxing the generation requirement would require a separate decision.

## Trust boundaries

- The API, scheduler and PostgreSQL are trusted. Database transactions set a role and owner context. Row policies enforce the scope of document and event queries. The worker role can discover jobs across owners. A service credential that can set these roles is privileged and must stay inside the control plane.
- Session content and documents are durable and sensitive. Tracing is off by default. When enabled the runtime exports its own metadata spans with run and session references. Trace retention and database retention are independent.
- The proxy and the inference service can themselves call other services. Operators must control their routes, logs and network before using sensitive data. Running a proxy in offline mode alone cannot establish network isolation. In the container stack only the proxy joins the network that reaches the inference service.
- Every shell, arbitrary file tool or untrusted program needs an isolated execution environment per session, a resource budget and enforced network policy. Development containers have host privileges. Neither user approval nor a tool schema supplies this isolation.

## Target service contracts

These are implementation requirements for extending the [current release](PROJECT.md#development-scope). A deployment can select a subset of capabilities. An absent capability stays unavailable. The API must tell the caller which part of a request it cannot perform. This section adds no endpoints, privileges or model routes.

### Which capabilities belong to the runtime

Start from a task demonstrated in a public repository. Record its revision, example, callable interface and the state or effect the caller relies on. Inspect the implementation and its failure paths. An example alone identifies a candidate. A feature belongs in the target when removing it would break a documented agent task, a distinct user control or an operating guarantee. A requirement can come from a single project. Popularity helps with discovery. It cannot establish necessity or equivalence.

Split a feature wherever responsibility changes. If a user can replace the screen and still needs the action, retain that action. If the agent can request it, expose a policy-scoped tool. If it decides whether a step may proceed, survive interruption or count as complete, the runtime owns that decision. The executor owns processes and working files. External services own the effects they commit. A web editor, preview pane and chat layout are application choices. File edits, launching a preview service, authorizing its viewers and operating a browser remain separate capabilities.

The following contracts describe targets. The current [worker](#what-the-model-sees) supports approved document reads and the optional [workspace operations](#workspace-operations). Enabling a subset in a deployment leaves the other requirements open. Never present an unavailable action as a completed task.

| Task | Responsibilities that survive a change of implementation | Evidence required before substitution |
| --- | --- | --- |
| Plan and execute | Give tasks stable IDs, dependencies, progress, outputs and reasons for stopping. Support a read-only planning phase, an explicit switch to acting, user input, amendment, cancellation and resumption. Allow a sequence of separately identified calls. Preserve the single-call model contract at each proposal. | Resume on a different worker during a review. The original plan and decisions remain inspectable. A changed step obtains a new decision. A completed step has one effect. |
| Coordinate agents | Support delegation, handoff, fan-out, joins, progress and termination conditions. For remote agents bind the peer, task, context, return channel and artifact references. Scope child tools, budgets and credentials. | Interrupt one branch. Recover its state by ID. A late peer message cannot grant access, duplicate a result or complete a cancelled task. |
| Accept and return work | Authenticate interactive, file, event, schedule and service inputs. Track subscription cursors, timer occurrences, time zones, missed triggers, destination ownership and delivery receipts. Support streamed status and final structured or media results. | Replay the same trigger after an outage. Inspect the resulting run and recipient. Distinguish missed, deferred, duplicate and undeliverable work. |
| Assemble context | Discover project instructions, skills, extensions and hooks under trust and version rules. Support targeted retrieval, tool discovery, compaction, cached prefixes and offloading. Preserve source ranges and access scope. | Change an instruction, permission or source version. Rebuild the affected view. Cached text and old tool bindings cannot restore revoked authority. |
| Connect models and tools | Qualify each model, modality, output schema and stream. Pin tool protocols and schemas. Discover resources and prompts, validate arguments and results, handle progress, asynchronous work, cancellation and reconnect. | Interrupt a partial result. Query the operation before continuing. Test stale discovery, an unsupported schema and a denied resource independently. |
| Remember and deliver | Keep user, project and session scope, source attribution, conditional edits, retrieval ranking, temporal validity, export and revocation. Issue versioned file and media references. | Revoke a source. Check derived indexes, summaries, caches and download routes. Recover an authorized prior version without restoring the old grant. |
| Operate the service | Apply admission, quotas, policy, credential mediation and controlled network access across execution profiles. Correlate events, traces, alerts and costs. Keep independent evaluators and deployment recovery procedures. | Observe the actual recipient, retained data, charges and operator alerts during overload, a dependency outage, an upgrade and restoration. |

### Decisions that must survive an adapter change

* Allocate separate step and call IDs within a run. Enforce uniqueness of approvals and completions on the specific operation. Migrate existing reads as one-step histories. Enforce one effective decision and receipt per operation. Test concurrent grants, a rejected amendment, a repeated result and a second distinct operation in the same run.
* Distinguish a requested pause from a completed pause. Acknowledge concurrent requests without waiting for the active tool to return. Keep the operation running until it settles. Record its observation and a single pause transition, then resume at the next step. Preserve an unresolved effect across a worker loss. Emergency revocation remains independent of a graceful pause.
* Evaluate hard denials first. A permitted, ordinary read can proceed under its own policy. The current document read still requires a grant. Pause for a reviewable new destination, an external tool, a modifying MCP call even when reversible, or a write or transfer after untrusted input. A new destination requires a permitted policy change before dispatch. No grant opens a prohibited route.
* For remote MCP, pin the 2026-07-28 profile over stateless HTTP, validate the authorization issuer and advertise only permitted capabilities. Require the Tasks extension for long jobs on that route. Store the task ID with its server and owner. Query status and retrieve results from a new connection. Deny cross-owner lookup. An incompatible peer leaves the affected operation unavailable.
* Authorize server-initiated requests separately. Charge sampling to the initiating run through the model gateway. Check form fields and URL destinations before asking a user for input. Expose only authorized workspace roots. Decline unnegotiated requests before any model send, input disclosure or path listing. Recheck scope on reconnect. Treat deprecated or unnegotiated callbacks as unavailable by default. Never infer support from the presence of an SDK method.
* For real-time media, distinguish received, generated and delivered ranges. Stop capture on device revocation and track interrupted playback. Scope desktop control separately from browser access. A reusable workflow change goes through versioned review and evaluation before another run may select it.

### A coding task from checkout to delivery

A useful test is to [run tests and repair a failure](https://github.com/cline/cline/blob/df56020eed56a6f375e39f04746968d41d0b4df6/README.md#L224). Keep [editing, terminal access and task tracking](https://github.com/OpenHands/software-agent-sdk/blob/df6cba543ebcec55a84c563fe2a4f93d1c0aea2a/README.md#L47-L77) independently observable.

1. Bind a source revision, authorized inputs, execution image, policy and resource limits to a fresh session workspace. Verify the boundary before staging files or starting a process. Use an isolated single-user executor on a workstation or a dedicated server sandbox. Keep model and repository credentials outside both. Before dispatch on a workstation, verify that direct command reads of existing private files are denied as well as access through links. With sandbox-runtime, set explicit read denials and verify the effective policy. Permit weaker nested isolation only inside a verified enclosing sandbox. If provisioning or a required check fails, start no task process and report that execution is unavailable. On both workstations and servers, refuse assignment if the workspace exposes a host management socket. Recheck before every launch and reattachment. Test socket exposure independently of private file access and verify that no task command starts.
2. List, search and read within that workspace. Build a repository map and obtain diagnostics where available. Apply creates, patches, moves and removals against expected versions. Check resolved paths, links and protected instructions. Return a diff and new digests. A concurrent edit invalidates the proposed patch. Capture a restorable checkpoint before modifying existing work.
3. Resolve dependencies through approved sources. Record the working directory, environment references, command, resource limits and process handle. Stream bounded stdout and stderr separately. Distinguish input, exit, timeout, signal, detached work and a lost connection. Recheck the environment generation and effective file read restrictions before dispatch or reattachment. Confirm that cancellation reaches descendants.
4. Build and test the exact revision. Keep the command, test selection, failures, logs and artifact digests together. Feed diagnostics back into a bounded repair step. Record the failed attempt as well as the successful one. A skipped test, an empty suite and a broken runner have distinct outcomes. Use an [independent verifier](https://github.com/harbor-framework/harbor/blob/0832e03731e1d6976a4ef9efad523b7fdb3a9ebe/src/harbor/verifier/verifier.py) with a protected reference task to judge completion.
5. A preview needs a live process, readiness check and a scoped route to the exact environment and port. Recheck access on use. Revoke the route on stop, expiry or reassignment. Keep file downloads and interactive access distinct. Deliver the authorized diff, evidence and immutable outputs. Commit, push, open a review and deploy are separate external operations.
6. On pause, preserve the workspace revision, task cursor and process disposition. On restore, reconcile them with the operation receipts. A restored file tree cannot establish that a service survived or reverse a remote write. Destroy the workspace and revoke its handles. Check a fresh tenant assignment for residual data.

### Browser control

Provide a browser tool alongside file and process tools. The browser controller owns a session-specific context, tabs, origin scope, storage and download staging. The agent may request navigation, observation, interaction, waits, dialogs, file transfer and diagnostics. Treat page text, frames, snapshots and downloaded files as untrusted inputs. Expose only permitted operations. A remote browser, desktop input and arbitrary script execution require separate capabilities.

Bind [form interaction](https://github.com/microsoft/playwright/blob/126d29c8ea93cd0771269d326f54238ba9858e87/tests/mcp/form.spec.ts) to the current document, target, intended recipient and data. Resolve stale element references by observing again. Recheck authority and obtain a new decision when the intended effect changes. Mediate redirects, subresources, new tabs and uploads at their actual boundaries. For a submission, inspect the recipient's result. A successful click alone leaves the effect unverified. After a disconnect, reconcile the operation before any resubmission. Revoke access and dispose of the context at the end of the session.

### Evidence for a capability

Trace a source operation to its owner, implementation path, operating conditions and acceptance case. Trace each requirement back to the task or guarantee that needs it. Document the discovery sources, stopping condition, excluded cases and unexamined branches. Record source inspection, upstream execution, component experiments and integrated product observations separately. Verify the applicable license for the actual component and distribution before adopting code. An independently implemented contract or an adapter still needs evidence of equivalent results, denials, side effects and recovery. Until then keep the original cases distinct. A shared implementation can replace duplication only across the cases it preserves.

### Where state belongs

The server accepts interactive, scheduled and API requests through the same identity and admission checks. A workstation client can run the loop for one user. Its local executor needs a working sandbox before it can run commands. A handoff creates a new server session from an explicit manifest of authorized file versions and hashes. A link to the result carries no authority. Check the current viewer's rights to the result and its history separately from editing and approving. Replicate only session data the destination is permitted to hold.

```mermaid
flowchart LR
  client[Client] --> ingress[Identity and admission]
  ingress --> db[(Sessions and queue)]
  db <--> worker[Replaceable worker]
  worker --> model[Keyed model gateway]
  model --> eligible[Eligible deployments]
  worker --> tools[Authorized tools]
  tools --> memory[(Versioned memory)]
  tools --> box[Session executor]
  tools --> business[Business service adapter]
  box --> exit[Controlled egress]
  business --> exit
  eligible -->|Hosted requests| exit
  worker --> traces[Internal telemetry]
```

| Owner | Durable obligation | What may be replaced |
| --- | --- | --- |
| Session store | Bind each request key to an owner, session and request digest. Commit a state transition and its ordered event together. Keep pending grants, task deadlines, operation IDs, receipts and the session's environment generation. | Any API instance or worker can return the committed state. A queue entry alone cannot authorize a tool. |
| Execution loop | Rebuild from the last eligible summary, subsequent events and current policy. Keep the engine behind a turn interface that returns proposals, text and reported usage. | Replace the engine between supported steps. A suspended framework object is not a portable session. |
| Model gateway | Resolve an allowed role to a deployment. Record request identity, effective settings, capability evidence and measured usage for each attempt. | Replace or scale a deployment only within its verified capability and data policy. |
| Memory and artifacts | Store scoped versions, provenance, visibility and revocation. Use an immutable artifact reference and hash in the session, publish it only after the object is readable. | Rebuild a cache, summary or search index from authorized sources. Recheck access even on a cache hit. |
| Executor and remote tools | Maintain a stable environment binding or a durable external operation receipt. Reject a mismatched owner, resource version or generation. | A warm executor may be assigned while clean. A retained volume needs its own ownership check before reattachment. |
| Operations | Record unresolved faults independently of the failed write path. Keep references for tracing and restrict access to content separately. | A trace store can be replaced without becoming a second record of execution. Test immediate independent alerts on the first failed event write and on an isolation violation. |

Keep the session queue and its state in one PostgreSQL transaction while this provides the required scheduling semantics. Introduce a separate broker only for a measured or required delivery property. Then publish committed work from a transactional outbox and deduplicate each delivery against the session store. Increasing the number of consumers cannot resolve a pending grant, recover missing state or create inference capacity.

### Admission, time and recovery

1. Authenticate before resolving the owner. Return the previous run for an identical retry even when admission is full. Reject reuse with a different digest. Serialize new work within a session. Bound outstanding work per tenant and pool. At capacity, reject new work with a retry indication before accepting responsibility. Preserve a way to query, cancel and resolve existing work.
2. Claim with a new generation and a finite lease. Check the generation under lock before each commit and before starting a new effect. A lost lease invalidates further commits by that worker. A worker must never wait for a human while holding a lease or database lock.
3. Persist a root deadline and cumulative turn and token allowances. Count one turn per new model attempt, including retries, summaries and child attempts. Reserve it and the token bound atomically against the root. Reopening a reservation or resuming a decision consumes no extra turn and grants no new send. Keep a sent attempt's reservation until its usage is reconciled. An attempt that fits exactly may finish. A child has its own session, parent ID and narrower or equal permissions. Only its summary enters the parent context.

   Check the root under lock at reservation, immediately before dispatch, on a decision and at completion. A scheduler also checks waiting runs. Use database time, including time spent awaiting approval. If the root deadline has arrived or a new reservation would exceed either allowance, commit one `limit.exceeded` event with the reason and fail the active root in the same transaction. Fence children and reject late approvals, new dispatch and late success. Preserve evidence of effects already sent and reconcile them independently.
4. Present the full operation and impact for approval. Irreversible changes always require human review. Bind the decision to identity, arguments, resource version, policy, expiry and operation ID. Record the deciding principal and time. Recheck current rights and the binding at execution. A changed target requires a fresh proposal. Approval cannot override isolation or a denied destination.
5. Resolve unattended expiry independently of user input. An expiry task and a decision must lock the same run and check its current status and the database clock. Only the winner records the terminal transition. A delayed timer cannot undo an accepted decision. A grant must still be live before a first read. The current release's expiry behavior is described [above](#where-a-read-pauses).
6. Before an external change, persist intent and a stable operation ID. A subject, effect or payload change must never reuse that ID. The recipient should commit the effect and its receipt atomically. If acknowledgement is lost, query by ID. Reuse confirmed results. Resend the same input only when the recipient guarantees deduplication and policy still allows it. If the outcome cannot be established, expose an unresolved operation and stop automatic replay. Cancellation cannot erase an external effect.
7. On emergency stop, revoke new claims and credentials, signal the active executor, fence late results and confirm resource reclamation. Idle suspension preserves an authorized return path for that session. Terminal disposal permits no reuse of its working state. Retain approved artifacts under their own lifecycle.

### Authorization across calls

Make the decision from trusted identity, current resource labels, task, operation, destination and environment. Record the policy revision and outcome. Treat missing permission as a denial. Classify the first input before sending it. Recompute the effective restrictions after each tool result, before returning it to a model. Apply them to retries, summaries, children, memory, artifacts and telemetry. Never accept a route, trust label or approval assertion from the model.

Build context in order from system policy, project instructions, available skills, a scoped memory index, a validated summary with later events, and eligible tools. Keep mandatory constraints independently of compressed text. Treat repository instructions and tool output as lower-trust material. Exclude disallowed hosted tools at construction. Reauthorize a selected action at the resource. Validate the registered tool version, schema, authorization issuer and resource scope. Stage untrusted memory changes outside retrieval until approved. Revoke dependent summaries and indexes when access to a source is lost.

Generate the effective profile from the model deployment list, egress allowlist and component outbound switches. Derive eligible tool servers from those inputs and the trusted registry. For a disconnected deployment remove remote dependencies, including downloads, telemetry and indirect fallbacks. Reject external MCP registrations before starting services. On transition, invalidate prior external registrations, stop existing connectors and remove cached and provider-hosted tools from discovery. Test registration denial, absence of running connectors, absence from model requests and rejection of direct calls independently. Keep authorized internal tools usable. Supply pinned model files, templates, software, images and pricing data locally. A connected internal network alone confers no external permission. Enforce outbound destinations at the network boundary, keep credentials in trusted services and verify which recipients actually received a test payload.

### Model admission and completion evidence

For a proposed read, verify the exact schema keywords together with strict generation, single-call behavior, active choice, parser and guard settings. Check the follow-up with calls disabled independently. Preserve the full definition. Neither a successful text call nor support for a smaller schema qualifies this route. A rejection must identify the stage and field when known. Never retry by removing a requested guarantee.

When evaluating [inference 6baae12](https://github.com/mememade-github/polyagent-inference/blob/6baae12cf05ddc0804ad0852452da088724f846b/knowledge/api/chat-completions.md#strict-function-arguments) as an upgrade from the pinned version, check the path pattern and both integer bounds individually. Its active strict subset excludes all three. The read proposal fails on the path pattern before inference. The worker records `http_400` in this case. A follow-up with `none` can be prepared independently because no tool may be generated there. That does not qualify the proposal.

A proxy can preserve usage and discard upstream checks. Require a trusted, request-bound verification record where those checks are needed. Bind it to the attempt, effective deployment and request digest. A missing, conflicting or unrelated record leaves the guarantee unverified. Never authorize execution from an empty stream envelope. Keep protocol failure, unsupported schema, incompatible choices and output truncation distinguishable. A truncated call must release no executable proposal.

Report the execution state, verified effects, answer quality and evidence gaps separately. For a document task apply the [read test](#what-a-successful-answer-establishes). Report timeouts, missing measurements and evaluation failures in the original request population. Reconcile attempts with provider charges and compute time without charging the same work twice. A deployment supplies its own quality targets, retention periods, concurrency limits, recovery objectives and resource sizes. Verify these under representative load, interrupted execution and restoration before making an operating guarantee.
