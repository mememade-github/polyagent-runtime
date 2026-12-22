---
name: verify
description: Run the checks relevant to a change and report what ran, failed, or was skipped
argument-hint: "[product-name|all]"
user-invocable: true
allowed-tools: Bash, Read
---

Run the checks relevant to the request and the change for `$ARGUMENTS` (default: `all`).

For `all`, run the fast checker:

```bash
bash "${CLAUDE_PROJECT_DIR:-${CODEX_PROJECT_DIR:-$(git rev-parse --show-toplevel)}}/scripts/meta/completion-checker.sh"
```

It names the checks that passed, failed, or were not checked; a pass establishes only the checks it names. Run the template checks when REFERENCE.md §Verification calls for them, not per commit; that section states what each tier covers, and the template checks start no container:

```bash
bash "${CLAUDE_PROJECT_DIR:-${CODEX_PROJECT_DIR:-$(git rev-parse --show-toplevel)}}/.devcontainer/verify-template.sh"
```

For a specific product, read its governance and `REFERENCE.md` verification section, then run repository-defined checks. Report which commands ran and passed, which failed, and which checks were skipped.
