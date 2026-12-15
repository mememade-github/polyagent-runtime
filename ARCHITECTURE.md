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
