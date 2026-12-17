# Polyagent Runtime

The runtime connects a model to durable agent sessions. The goal is one harness for local and hosted models with independent memory, approval policy and execution isolation. The current release develops the local path first.

## Responsibility

Start with the requested effect. Find its row in [code and tests by task](REFERENCE.md#code-and-tests-by-task) and open the linked contract only for the boundary you need. The implementation and configuration determine what can run. The tests define their own inputs and assertions. To assess a deployment, compare the authorized request with the actual effect and the value delivered to the recipient.

| Owner | Boundary |
| --- | --- |
| API and PostgreSQL | The API authenticates configured identities and admits work. PostgreSQL owns session events, document versions, approvals, leases, workspace revisions and delivery receipts. |
| Worker | A worker claims work in its mode. The Deep Agents harness proposes bounded operations. A different worker can resume an approved operation under the current policy. |
| Execution host | A trusted Linux host runs approved commands in disposable offline KVM guests. Browser control and delivery to a registered receiver require separate capabilities. A dedicated display uses a separate approver. |
| Model gateway | A keyed proxy routes each role to a qualified deployment. An agent response can propose at most one strict call. [Polyagent Inference](https://github.com/mememade-github/polyagent-inference) owns model downloads, profiles, engine lifecycle, optimizations and the local model API. |

## Development scope

Use synthetic inputs and loopback on a trusted single host. The [execution contracts](ARCHITECTURE.md) distinguish current behavior from [target service contracts](ARCHITECTURE.md#target-service-contracts). Operators qualify deployments and decide where to route work.

- No hosted route is enabled. Hosted inference requires an approved provider, classification and independently enforced egress. Production identity, external routing controls, a threat-to-control assessment and distributed deployment remain open. A request rejected for forged routing fields leaves no audit record.
- Workspaces accept [selected files and directory trees from one Git commit](REFERENCE.md#import-selected-git-files). Terminals and stateful Python cells last one worker call. Persistent services and submodule import remain open. The workstation needs its own single-user runtime and KVM executor.
- The [stack](REFERENCE.md#container-stack) shares a rotating virtual key between API and worker. LiteLLM uses a separate database on the same PostgreSQL instance. Reserve the master key for disposable trials. Keep proxy debug logging off because it prints message bodies.
- The default API has outbound access. The [disconnected variant](REFERENCE.md#commission-a-disconnected-host) places API and worker on an internal bridge and publishes no ports. It excludes independent checkers. Operators supply and verify inference, weights, templates and licenses separately. A complete offline installation remains unverified.
- Local traces can be lost on a crash. Off-host paging and silent process loss need separate monitoring. A PostgreSQL restore alone leaves cross-service recovery unverified.

The public repository is [mememade-github/polyagent-runtime](https://github.com/mememade-github/polyagent-runtime). Its [development container](REFERENCE.md#development-container) uses the [base upgrade procedure](UPGRADING.md).
