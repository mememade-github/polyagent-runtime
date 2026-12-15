# Polyagent Runtime

The project connects a model to durable agent sessions. Its long-term goal is to run the same harness with local and hosted models while keeping memory, approval policy and execution isolation independent of the model. The current release develops the local path first.

## Responsibility

| Component | Current boundary |
| --- | --- |
| [API](src/polyagent_runtime/api.py) | HTTP on loopback unless configured otherwise, server-configured identities, session creation, document versions, run submission, status, cancellation, approval, bounded event replay and [result receipts](REFERENCE.md#results-inbox) |
| [Worker](src/polyagent_runtime/runner.py) | Claims of runs in its own mode, lease checks, dispatch and terminal results |
| [Harness](src/polyagent_runtime/harness.py) | Deep Agents with a restricted tool surface. A versioned read waits for approval and can resume on another worker. The pinned inference service rejects the tool definition in `agent` mode. |
| [Gateway](src/polyagent_runtime/gateway.py) | One model alias behind a keyed LiteLLM proxy, streaming Chat Completions with at most one strict tool call, response validation and the token totals each response reports |
| [Storage](src/polyagent_runtime/storage.py) | PostgreSQL session events, delivery receipts, queues, approvals, workspace revisions and owner-scoped documents in [one schema](src/polyagent_runtime/schema.sql) |
| [KVM executor](REFERENCE.md#disposable-kvm-executor) | A separate agent worker can launch a fresh offline guest on a trusted Linux host for each approved command. [Workspace tools](src/polyagent_runtime/workspace.py) inspect and edit immutable session revisions. |
| [Offline browser](REFERENCE.md#observe-local-pages) | An optional [Chromium controller](deploy/browser/browser.js) observes and operates selected local pages in a disposable guest. [Static collection](REFERENCE.md#collect-static-pages-and-a-linked-file) searches linked pages and can save one approved text attachment. [File uploads](REFERENCE.md#prepare-and-deliver-one-file) need a separate delivery decision. |
| [Form delivery](REFERENCE.md#deliver-a-prepared-form) | The [API](src/polyagent_runtime/submissions.py) can deliver a prepared form to a registered local broker under a separate approval and reconcile the receipt by ID. |
| [Owner Git handoff](REFERENCE.md#commit-a-reviewed-workspace-locally) | Reads a completed Git-backed revision on loopback. A separate local decision commits the exact change set on a new branch and worktree. [Restore](REFERENCE.md#restore-only-the-owner-worktree) detaches that worktree at the baseline and preserves the branch. |
| [Git publication](REFERENCE.md#publish-to-a-registered-bare-git-receiver) | Transfers an approved local commit to a paired bare repository. Checks the receiver's base before creating a new branch and publication receipt. Both Git transports support an independently approved [inverse commit](REFERENCE.md#reverse-a-published-tree). |
| [Private Gitea](REFERENCE.md#publish-and-request-review-on-private-gitea) | Separate owner decisions for a branch and a pull request. Reads back the remote refs and review number after an interruption. |
| [Private function target](REFERENCE.md#deploy-a-stateless-function) | Operator-approved Git selections, PostgreSQL activation records, isolated probes and calls, rollback and stop. |
| [Dedicated display](REFERENCE.md#dedicated-display) | A separate agent run with a registered device, a single synthetic app, a distinct approver and a one-run Xvfb controller. Screen hashes and named controls limit what reaches the worker. |
| [Tracing](src/polyagent_runtime/telemetry.py) | Optional OpenTelemetry spans at worker, model and tool boundaries |
| [Image and stack](deploy/compose.yaml) | One CLI image and a single-host Compose stack with the database, migration, API, worker, proxy and optional Jaeger |
| [Polyagent Inference](https://github.com/mememade-github/polyagent-inference) | Model downloads, profiles, engine lifecycle, inference optimizations and the local model HTTP service |

## Development scope

Start with the [demo and tests](README.md#try-an-approval). The [runtime guide](REFERENCE.md#run-the-api) describes the persistent service. [Architecture](ARCHITECTURE.md) describes current behavior and the [target service contracts](ARCHITECTURE.md#target-service-contracts) for future capabilities.

Hosted inference needs an approved provider, data classification and independently enforced egress policy. No hosted route is enabled. [Workspace execution](REFERENCE.md#session-workspaces) covers synthetic text snapshots, [selected Git blobs](REFERENCE.md#import-selected-git-files) and disposable commands. [Selected build outputs](REFERENCE.md#selected-build-outputs) support short-lived, revocable downloads within one owner scope. [Interactive terminals](REFERENCE.md#interactive-terminals) and [stateful Python cells](REFERENCE.md#python-cells) are limited to the life of a single worker call. Persistent services and recursive repository import remain open. [Independent grading](REFERENCE.md#independent-workspace-checks) covers selected examples on terminal workspace revisions. Model-proposed tools need generation guarantees that the pinned inference service does not provide yet ([tool generation](ARCHITECTURE.md#tool-generation-decision)). There is no production identity service, external MCP integration, project-wide shared memory, long-context compaction, distributed deployment or certified offline installation.

The [task evaluator](REFERENCE.md#evaluate-recorded-tasks) compares fixed cases with recorded runs in fresh sessions. Operators still collect attempts, qualify model deployments and decide where to route work. There is no command-line harness for a workstation with its own sandbox. Tracing follows no pinned version of the OpenTelemetry semantic conventions and has no metrics or alerts. Lost traces show only as messages on standard error. Nothing raises an alarm when an event cannot be recorded. Memory has no index placed in the model's context, no memory tool for the model and no link from a document version to the session or event that produced it. There are no deployment profiles for connected and offline operation and no list of what an offline installation must import. There is no cost formula and no mapping of threats to controls. The [dump recovery procedure](REFERENCE.md#restoring-a-database-dump) covers PostgreSQL. Cross-service recovery remains unverified. A request rejected for forged routing fields leaves no audit record.

The [container stack](REFERENCE.md#container-stack) gives the runtime the proxy's master key, because a key limited to one model needs the proxy's own database. Its API container sits on a network with outbound access; the worker container does not. Do not run the proxy at debug log level in operation: it then prints message bodies.

The public repository is [mememade-github/polyagent-runtime](https://github.com/mememade-github/polyagent-runtime). Its [development container](REFERENCE.md#development-container) uses the [base upgrade procedure](UPGRADING.md).
