# Polyagent Runtime

A worker asks to read a document. The user checks the path and version, then approves the request. A different worker can pick up that decision and finish the read. PostgreSQL keeps the request, decision and result together in the session history.

Polyagent Runtime runs the agent and owns that history. [Polyagent Inference](https://github.com/mememade-github/polyagent-inference) serves local models. Both paths below use one Deep Agents harness.

| Mode | What runs | What can leave the process |
| --- | --- | --- |
| `demo` | A scripted model proposes one versioned read. The SDK pauses for approval. Other messages are echoed. | State goes to PostgreSQL. No model endpoint is called. |
| `local` | A text model answers through a loopback Chat Completions endpoint, directly or through LiteLLM. | The system prompt, current question and recent successful local turns go to the configured endpoint. No tools are offered. |

This is an initial single-host implementation. Keep the API on loopback and use synthetic data. Shell access, workspace file operations, external actions and cloud model routes are disabled. The optional development container has access to the host Docker daemon.

## Try an approval

Use [uv](https://docs.astral.sh/uv/) on Linux x86-64 as an ordinary user. The first run downloads Python packages, including a PostgreSQL distribution for the example. No GPU, model account or running database is required.

```sh
git clone https://github.com/mememade-github/polyagent-runtime.git
cd polyagent-runtime
uv run --locked --python 3.11 --group demo python scripts/demo.py
```

The example stores a synthetic note, starts a run through the in-process HTTP client and prints the proposed call. Type `approve` to read it with a new worker. You should see `succeeded Meeting at 10:30.` Press Enter to reject it and see `cancelled`. The database lives in a private temporary directory for this run.

To exercise the HTTP interface, start a persistent database or connect a local model, follow the [runtime guide](REFERENCE.md#run-the-api).

## Verify a change

```sh
uv run --locked --python 3.11 --group demo python scripts/demo.py --test
```

The suite uses a new PostgreSQL cluster. It exercises separate worker processes, access control, cancellation, competing writers, approval replay, malformed streams and trace content. It uses synthetic model responses. [How to check a live model](REFERENCE.md#local-inference) describes the separate inference path.

## Read the implementation

- [Project scope](PROJECT.md) describes the implemented features and open decisions.
- [Architecture](ARCHITECTURE.md) follows a request through the session log, model and tool boundaries.
- [API and operations](REFERENCE.md) covers startup, credentials, tracing, tests and the [development container](REFERENCE.md#development-container).
- [Contributor instructions](AGENTS.md) describe the shared agent workflow.

## License and attribution

The project authors release their work under the [MIT License](LICENSE). The development environment, shared agent setup and its maintenance scripts come from [Polyagent DevContainer v4.0.3-rebuild](https://github.com/mememade-github/polyagent-devcontainer/tree/v4.0.3-rebuild) and retain its [MIT notice](.devcontainer/LICENSE). The [TypeSafe AI skill](.claude/skills/typesafe-ai/LICENSE) has its own notice. Dependencies, external services and model weights retain their respective terms.
