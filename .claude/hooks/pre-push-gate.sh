#!/bin/bash
# Pre-push gate (PreToolUse, matcher: Bash): a policy tripwire, not a security
# sandbox. It judges the command TEXT, not what the shell will run; REFERENCE.md
# §Hooks states the matching rules and their limits. Exit codes:
#   2  blocked (stderr is the reason): a credential pattern in the raw text of
#      ANY command (inline token-shaped fixture text blocks too; keep it in
#      files), or a git command carrying the word `push` when the git config
#      the gate resolves for it stores a literal credential. Force pushes are
#      not judged.
#   0  not blocked. Not an approval and not evidence that the command is safe.
#   1  not checked: one line "pre-push gate: not checked: <causes>" on stderr.
#      Claude Code treats it as a non-blocking error, so the command still runs.
set -uf

not_checked() { echo "pre-push gate: not checked: $1" >&2; exit 1; }

CORE="$(dirname -- "${BASH_SOURCE[0]}")/pre-push-gate-core.sh"
[ -r "$CORE" ] || not_checked "$CORE not found"
. "$CORE"
judge_command
