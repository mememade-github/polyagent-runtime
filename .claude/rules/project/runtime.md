---
trigger: always_on
---
# Runtime changes

Follow [the execution contracts](../../../ARCHITECTURE.md). Exercise each changed boundary with the relevant [runtime checks](../../../REFERENCE.md#verification). Use an isolated test database and synthetic inputs. Distinguish a scripted tool result from a model-generated decision, and a direct inference run from a proxied run. State which one you observed.

When adding a tool, document the point of authorization, what gets recorded before and after execution, and what happens after an interrupted call. Never run model-generated commands in the development container. Keep credentials, documents, traces, model data and private design inputs out of the public tree.
