# Session execution

## What survives a worker restart

A session belongs to a tenant and a user. The API resolves both from the bearer credential and issues session and run IDs. A request key is unique inside a session. Retrying the same key with the same prompt and mode returns the first run ID. Changing either value conflicts. A partial unique index admits one active run per session.

The `runs` table is the queue. A worker claims only runs submitted in its own mode; runs of another mode stay queued. When a worker claims a job it locks the row, increments the generation, sets a 120-second lease and appends `run.claimed`. The input and any approved call come from recorded events. The worker checks its lease again after loading history. State changes and events share a PostgreSQL transaction. Appending compares the session cursor with the latest event and increments it for the next insert. Events are ordered **within a session**. A subscriber to a single run can therefore see gaps.

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running : claim
    running --> running : reclaim expired lease
    running --> awaiting_approval : propose read
    awaiting_approval --> queued : grant
    awaiting_approval --> cancelled : reject or decide after expiry
    queued --> cancelled : cancel
    awaiting_approval --> cancelled : cancel
    running --> cancelled : cancel
    running --> failed : error
    running --> succeeded : result
```

A cancellation invalidates future writes by the worker. An HTTP call already in progress can still finish. Losing the connection after a model request can lead to another generation on reclaim. A durable tool receipt lets a later worker reuse a completed document read. This says nothing about repeating a payment, deletion or other external write. These tools are unavailable.

## Where a read pauses

A read is proposed with an exact path and version. In `demo` mode the scripted model understands `read /memories/note.txt@1`. In `agent` mode a service that supports [strict generation](#tool-generation-decision) can return a `read_document` call. The runtime checks the model's arguments against the JSON Schema and then a strict model before Deep Agents sees the call. An invalid call is never executed: the model gets a tool message naming the failed checks and may correct it twice, after which the run fails with `invalid_arguments`. The runtime gives a valid call its own ID and drops text sent beside it. A model that answers without a call ends the run with that answer.

Deep Agents interrupts before execution. The worker validates that the SDK request matches the proposal and records it in `approval.requested`, with the token totals of the proposal requests and the number of attempts. Nothing has been executed at that point. The worker is then free to take another job.

The digest covers the owner, session, run, call ID, tool name, path, version and policy identifier. The decision is the point of authorization. The API accepts it only from an approval-enabled credential belonging to the owner. The server loads the recorded request. The client supplies its digest and decision. The decision event records `by`, the credential's required `id`, and `basis`, the permission it relied on. The five-minute expiry is checked when deciding and again before a new read. An unattended expired request occupies the session until a decision or cancellation arrives.

A fresh worker reconstructs the proposed call using the recorded ID, without asking the model again. It checks equality with the grant and runs the same SDK with this call enabled. The tool checks the current lease, policy and document version at execution. It reads the scoped document and appends the receipt `tool.completed`, with the approval, digest, call ID and result, in one transaction. In `agent` mode the worker then sends one follow-up request with the call and the document. A tool call in that reply fails the run with `unexpected_tool_call`. A run executes at most one approved read. Without interruption, the proposal takes at most three model requests in one claim and the answer takes one in the next claim. Approval never grants general file access.

If a worker stops before the approval request is recorded, the next claim asks the model again, and nothing has been executed. If it stops after the receipt, the next claim reuses the receipt even if the current version has moved on, and only the follow-up request is sent again. Each new claim has its own request limit. Two corrections, a valid proposal and an interrupted answer followed by a retry take five requests. There is no cumulative request cap across claims.

### What a successful answer establishes

`run.succeeded` records that the worker returned an answer. A model can give the expected answer without requesting a read. For a task that requires a specific document, check the grant and the matching `tool.completed` receipt for that run, then judge the answer against the approved version. The receipt establishes the read. It cannot establish the accuracy of the answer. A task that needs no document can succeed without either event.

### Recovery decision

For these bounded workflows the session events supply the input, decision, tool result and response. The queue supplies scheduling state. There is no independent LangGraph checkpoint database. Restart reconstructs a step from these records. Arbitrary SDK state, interrupted streams and reconstruction of the entire database from events alone are outside this recovery mechanism. Making SDK checkpoints authoritative would require a separate decision and a consistency protocol.

## What the model sees

The SDK owns the agent loop. The runtime excludes built-in filesystem tools and the general-purpose subagent, and rejects unexpected tool bindings. There is no shell backend. In `demo` mode the scripted model returns a read result as its answer. In `agent` mode the document reaches the model as a tool message, and the system prompt tells it to treat document contents as untrusted data. A model never writes memory. The API accepts direct user edits, checks common secret patterns and appends an immutable version with the content hash and policy. The owner scope is its only attribution. This limited pattern check cannot identify every secret. The path is a database key under `/memories/`. It never resolves on the host.

A prompt has at most 4,096 characters. `local` and `agent` runs take up to three successful earlier turns of their own mode from the same session. The oldest whole pairs are removed until the history and prompt fit 16,000 characters in `local` mode, or 7,680 in `agent` mode to leave room for a full document in the follow-up. Each assembled request has a 16,384-character ceiling. A `local` worker sends one request per claim with a maximum of 512 output tokens. An `agent` request allows 1,024 output tokens. Every request rejects a reply over 8,192 characters and a reported total over 8,192 tokens. Usage can be unknown. A reported total is checked after inference. Context size in tokens depends on the selected model. There is no prepaid budget or aggregate cost limit.

Each of `approval.requested`, `run.succeeded` and `run.failed` records `usage` for its own claim. The proposal includes correction attempts. After approval the final event covers only the answer. A worker adds the valid token counts it receives, including those reported for truncated replies or calls it cannot store for approval. If only some requests report a count, the event marks the subtotal with `usage_partial: true`. If none do, `usage` is null. Claims that lose their lease or stop before committing the event leave no such record. These values cannot establish the total cost of a recovered run.

The runtime reaches a model only through a keyed LiteLLM proxy and one configured alias. A worker refuses to start against an endpoint that answers without the key ([gateway rules](REFERENCE.md#model-gateway)). Each request streams Chat Completions with usage requested. A valid response needs one choice with text, or on a proposal one tool call, a normal stop and the final stream marker. The proxy strips the report that the inference service appends and leaves an empty envelope before a matching usage chunk. The [parser](src/polyagent_runtime/gateway.py) distinguishes that case from an interrupted response. No automatic fallback or retry is selected.

### Tool generation decision

The runtime keeps the strict-generation requirement. A request with tools always carries the definition with `strict: true` and `parallel_tool_calls: false`; there is no request without them. The proposal sets `tool_choice` to `"auto"`, the follow-up to `"none"`. The inference service must therefore accept `strict: true` with an enforced guarantee and honour `parallel_tool_calls: false`. The runtime is built against inference commit [`d944578`](https://github.com/mememade-github/polyagent-inference/tree/d944578a7465524eb61074b809f7feec0462e4d1). Its [contract](https://github.com/mememade-github/polyagent-inference/blob/d944578a7465524eb61074b809f7feec0462e4d1/src/polyagent_inference/api/tools.py) refuses `strict: true` because no engine run has shown the flag honoured. An `agent` run then fails after one request with `strict_unsupported`; a service or profile that refuses `parallel_tool_calls: false` ends it with `parallel_tool_calls_unsupported`. Until a service provides both, only `demo` and `local` runs can complete.

The `agent` tests use scripted responses, including the tests through LiteLLM. They exercise approval and recovery. A complete run with a real model that enforces the tool schema remains unverified. Relaxing the generation requirement would require a separate decision.

## Trust boundaries

- The API, scheduler and PostgreSQL are trusted. Database transactions set a role and owner context. Row policies enforce the scope of document and event queries. The worker role can discover jobs across owners. A service credential that can set these roles is privileged and must stay inside the control plane.
- Session content and documents are durable and sensitive. Tracing is off by default. When enabled the runtime exports its own metadata spans with run and session references. Trace retention and database retention are independent.
- The proxy and the inference service can themselves call other services. Operators must control their routes, logs and network before using sensitive data. Running a proxy in offline mode alone cannot establish network isolation. In the container stack only the proxy joins the network that reaches the inference service.
- Any future shell, arbitrary file tool or untrusted program needs an isolated execution environment per session, a resource budget and enforced network policy. Development containers have host privileges. Neither user approval nor a tool schema supplies this isolation.

## Target service contracts

These are implementation requirements for extending the [current release](PROJECT.md#development-scope). A deployment can select a subset of capabilities. An absent capability stays unavailable. The API must tell the caller which part of a request it cannot perform. This section adds no endpoints, privileges or model routes.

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
| Operations | Record unresolved faults independently of the failed write path. Keep references for tracing and restrict access to content separately. | A trace store can be replaced without becoming a second record of execution. |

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

Generate the effective profile from the model deployment list, egress allowlist and component outbound switches. Derive eligible tool servers from those inputs and the trusted registry. For a disconnected deployment remove remote dependencies, including downloads, telemetry and indirect fallbacks. Supply pinned model files, templates, software, images and pricing data locally. A connected internal network alone confers no external permission. Enforce outbound destinations at the network boundary, keep credentials in trusted services and verify which recipients actually received a test payload.

### Model admission and completion evidence

For a proposed read, verify the exact schema keywords together with strict generation, single-call behavior, active choice, parser and guard settings. Check the follow-up with calls disabled independently. Preserve the full definition. Neither a successful text call nor support for a smaller schema qualifies this route. A rejection must identify the stage and field when known. Never retry by removing a requested guarantee.

When evaluating [inference 6baae12](https://github.com/mememade-github/polyagent-inference/blob/6baae12cf05ddc0804ad0852452da088724f846b/knowledge/api/chat-completions.md#strict-function-arguments) as an upgrade from the pinned version, check the path pattern and both integer bounds individually. Its active strict subset excludes all three. The read proposal fails on the path pattern before inference. The worker records `http_400` in this case. A follow-up with `none` can be prepared independently because no tool may be generated there. That does not qualify the proposal.

A proxy can preserve usage and discard upstream checks. Require a trusted, request-bound verification record where those checks are needed. Bind it to the attempt, effective deployment and request digest. A missing, conflicting or unrelated record leaves the guarantee unverified. Never authorize execution from an empty stream envelope. Keep protocol failure, unsupported schema, incompatible choices and output truncation distinguishable. A truncated call must release no executable proposal.

Report the execution state, verified effects, answer quality and evidence gaps separately. For a document task apply the [read test](#what-a-successful-answer-establishes). Report timeouts, missing measurements and evaluation failures in the original request population. Reconcile attempts with provider charges and compute time without charging the same work twice. A deployment supplies its own quality targets, retention periods, concurrency limits, recovery objectives and resource sizes. Verify these under representative load, interrupted execution and restoration before making an operating guarantee.
