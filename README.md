# Polyagent Runtime

A worker asks to read a document. The user checks the path and version, then approves the request. A different worker can pick up that decision and finish the read. PostgreSQL keeps the request, decision and result together in the session history.

Polyagent Runtime runs the agent and owns that history. [Polyagent Inference](https://github.com/mememade-github/polyagent-inference) serves local models. The three modes below use one Deep Agents harness.

| Mode | What runs | What can leave the process |
| --- | --- | --- |
| `demo` | A scripted model proposes one versioned read. The SDK pauses for approval. Other messages are echoed. | State goes to PostgreSQL. No model endpoint is called. |
| `local` | A text model answers through a keyed LiteLLM proxy in front of the inference service. | The system prompt, current question and recent successful local turns go to the proxy. No tools are offered. |
| `agent` | The model may request a document read or an enabled [workspace operation](REFERENCE.md#session-workspaces). A separate [dedicated display](REFERENCE.md#dedicated-display) run may observe a registered synthetic screen and request one control at a time. Each operation requires its own approval. If enabled, [clarifying questions](REFERENCE.md#answer-a-question) wait for the submitting user. The [limit](REFERENCE.md#http-example) defaults to one call per run. With the pinned inference service these runs end with `strict_unsupported`, because it refuses the required [generation guarantee](ARCHITECTURE.md#tool-generation-decision). | The system prompt, current question, recent successful agent turns and the selected tool definitions go to the proxy. Replies to questions also go to the proxy. After approval the call and its result can go there too, including file contents, patches, command output, [local browser observations](REFERENCE.md#observe-local-pages) and [control inputs](REFERENCE.md#interact-with-one-local-control). |

This is an initial single-host implementation. Keep the API on loopback and use synthetic data. Workspaces and offline commands require an explicitly configured external worker and a run that requests them. The standard stack leaves them disabled. A named approver can separately [send a prepared form](REFERENCE.md#deliver-a-prepared-form) through an explicitly registered local broker. The supplied stack has no cloud destination. The optional [alternate model](REFERENCE.md#qualify-an-alternate-model) can receive the same input and tool results as the primary after an eligible overload refusal. Check the allowed recipients before approval. The optional development container has access to the host Docker daemon.

## Try an approval

Use [uv](https://docs.astral.sh/uv/) on Linux x86-64 as an ordinary user. The first run downloads Python packages, including a PostgreSQL distribution for the example. No GPU, model account or running database is required.

```sh
git clone https://github.com/mememade-github/polyagent-runtime.git
cd polyagent-runtime
uv run --locked --python 3.11 --group demo python scripts/demo.py
```

The example stores a synthetic note, starts a run through the in-process HTTP client and prints the proposed call. Type `approve` to read it with a new worker. You should see `succeeded Meeting at 10:30.` Press Enter to reject it and see `cancelled`. The database lives in a private temporary directory for this run.

To run the HTTP service with a persistent database, a model or the container stack, follow the [runtime guide](REFERENCE.md#run-the-api).

## Verify a change

```sh
uv run --locked --python 3.11 --group demo python scripts/demo.py --test
```

The suite uses a new PostgreSQL cluster and a scripted model service behind a key. It exercises model-proposed reads with argument checks, approval and resumption by a separate worker process, workers killed before approval and after the read, competing workers and writers, access control, cancellation, malformed streams, refused tool fields, migration by an owner without superuser rights and trace content. By default these tests use scripted responses and skip the real proxy and KVM trials. The [verification guide](REFERENCE.md#verification) adds the opt-in proxy test and a live check.

## Read the implementation

- [Project scope](PROJECT.md) describes the implemented features and the limits of this release.
- [Architecture](ARCHITECTURE.md) follows a request through the session log, model and tool boundaries, and records the open decisions.
- [API and operations](REFERENCE.md) covers startup, credentials, the model gateway, the container stack, tracing, tests and the [development container](REFERENCE.md#development-container).
- [Contributor instructions](AGENTS.md) describe the shared agent workflow.

## License and attribution

The project authors release their work under the [MIT License](LICENSE). The development environment, shared agent setup and its maintenance scripts come from [Polyagent DevContainer v4.0.3-rebuild](https://github.com/mememade-github/polyagent-devcontainer/tree/v4.0.3-rebuild) and retain its [MIT notice](.devcontainer/LICENSE). The [TypeSafe AI skill](.claude/skills/typesafe-ai/LICENSE) has its own notice. Dependencies, external services and model weights retain their respective terms.
