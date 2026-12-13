# Polyagent Runtime

The project connects a model to durable agent sessions. Its long-term goal is to run the same harness with local and hosted models while keeping memory, approval policy and execution isolation independent of the model. The current release develops the local path first.

## Responsibility

| Component | Current boundary |
| --- | --- |
| [API](src/polyagent_runtime/api.py) | Loopback HTTP, server-configured identities, session creation, document versions, run submission, status, cancellation, approval and bounded event replay |
| [Worker](src/polyagent_runtime/runner.py) | Database claims, lease checks, dispatch and terminal results |
| [Harness](src/polyagent_runtime/harness.py) | Deep Agents with a restricted tool surface. One scripted read can be interrupted and resumed. |
| [Gateway](src/polyagent_runtime/gateway.py) | One configured text model, streaming Chat Completions, response validation and usage accounting |
| [Storage](src/polyagent_runtime/storage.py) | PostgreSQL session events, queues, approvals and owner-scoped documents in [one schema](src/polyagent_runtime/schema.sql) |
| [Tracing](src/polyagent_runtime/telemetry.py) | Optional OpenTelemetry spans at worker, model and tool boundaries |
| [Polyagent Inference](https://github.com/mememade-github/polyagent-inference) | Model downloads, profiles, engine lifecycle, inference optimizations and the local model HTTP service |

## Development scope

Start with the [demo and tests](README.md#try-an-approval). The [runtime guide](REFERENCE.md#run-the-api) describes the persistent service. [Architecture](ARCHITECTURE.md) records the decisions that constrain additions.

Hosted inference needs an approved provider, data classification and independently enforced egress policy. Real model tools need verified generation constraints. Command execution needs a separately provisioned per-session sandbox. These capabilities have no active route in this release. There is no production identity service, external MCP integration, project-wide shared memory, long-context compaction, distributed deployment or certified offline installation.

The public repository is [mememade-github/polyagent-runtime](https://github.com/mememade-github/polyagent-runtime). Its [development container](REFERENCE.md#development-container) uses the [base upgrade procedure](UPGRADING.md).
