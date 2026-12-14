# Session execution

## What survives a worker restart

A session belongs to a tenant and a user. The API resolves both from the bearer credential and issues session and run IDs. A request key is unique inside a session. Retrying the same key with the same prompt and mode returns the first run ID. Changing either value conflicts. A partial unique index admits one active run per session.

The `runs` table is the queue. When a worker claims a job it locks the row, increments the generation, sets a 120-second lease and appends `run.claimed`. The input and any approved call come from recorded events. The worker checks its lease again after loading history. State changes and events share a PostgreSQL transaction. Appending compares the session cursor with the latest event and increments it for the next insert. Events are ordered **within a session**. A subscriber to a single run can therefore see gaps.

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

The demo model understands `read /memories/note.txt@1`. It proposes the registered tool with an exact path and version. Deep Agents interrupts before execution. The worker validates that the SDK request matches the proposal and stores it in an approval event. The worker is then free to take another job.

The digest covers the owner, session, run, call ID, tool name, path, version and policy identifier. The decision is the point of authorization. The API accepts it only from an approval-enabled credential belonging to the owner. The server loads the recorded request. The client supplies its digest and decision. The decision event records `by`, the credential's required `id`, and `basis`, the permission it relied on. The five-minute expiry is checked when deciding and again before a new read. An unattended expired request occupies the session until a decision or cancellation arrives.

A fresh worker reconstructs the proposed call using the recorded ID. It checks equality with the grant and runs the same SDK with this call enabled. The tool checks the current lease, policy and document version at execution. It reads the scoped document and appends a receipt in one transaction. A second claim after that transaction uses the receipt even if the current version has moved on. Approval never grants general file access.

### Recovery decision

For these bounded workflows the session events supply the input, decision, tool result and response. The queue supplies scheduling state. There is no independent LangGraph checkpoint database. Restart reconstructs a step from these records. Arbitrary SDK state, interrupted streams and reconstruction of the entire database from events alone are outside this recovery mechanism. Making SDK checkpoints authoritative would require a separate decision and a consistency protocol.

## What the model sees

The SDK owns the agent loop. The runtime excludes built-in filesystem tools and the general-purpose subagent, and rejects unexpected tool bindings. There is no shell backend. In demo mode a read result is data returned by a scripted model. A model never writes memory. The API accepts direct user edits, checks common secret patterns and appends an immutable version with the content hash and policy. The owner scope is its only attribution. This limited pattern check cannot identify every secret. The path is a database key under `/memories/`. It never resolves on the host.

Local mode accepts at most 4,096 characters in a prompt and takes up to three successful local turns from the same session. The oldest whole pairs are removed until the history and prompt fit 16,000 characters. The assembled request has a 16,384-character ceiling. A local invocation sends a single model request with a maximum of 512 output tokens, rejects replies over 8,192 characters and rejects reported total usage over 8,192 tokens. Usage can be unknown. A reported total is checked after inference. Context size in tokens depends on the selected model. There is no prepaid budget or aggregate cost limit.

The CLI accepts a loopback IP and a configured model alias. The runtime sends one streaming Chat Completions request with usage requested. A valid response needs one text choice, a normal stop and the final stream marker. Direct inference can append a report. A proxy can strip that report and leave an empty envelope before a matching usage chunk. The [parser](src/polyagent_runtime/gateway.py) distinguishes those cases from an interrupted response. No automatic fallback is selected.

### Tool generation decision

The [inference contract](https://github.com/mememade-github/polyagent-inference/blob/d944578a7465524eb61074b809f7feec0462e4d1/src/polyagent_inference/api/tools.py) rejects `strict: true`. The runtime keeps the strict-generation requirement and disables real model tools. The scripted model exercises execution-time validation and human approval. It cannot establish a real model's generation guarantees. Enabling weaker generation with validated arguments remains an open decision.

## Trust boundaries

- The API, scheduler and PostgreSQL are trusted. Database transactions set a role and owner context. Row policies enforce the scope of document and event queries. The worker role can discover jobs across owners. A service credential that can set these roles is privileged and must stay inside the control plane.
- Session content and documents are durable and sensitive. Tracing is off by default. When enabled the runtime exports its own metadata spans with run and session references. Trace retention and database retention are independent.
- A loopback endpoint can itself call other services. Operators must control its routes, logs and network before using sensitive data. Running a proxy in offline mode alone cannot establish network isolation.
- Any future shell, arbitrary file tool or untrusted program needs an isolated execution environment per session, a resource budget and enforced network policy. Development containers have host privileges. Neither user approval nor a tool schema supplies this isolation.
