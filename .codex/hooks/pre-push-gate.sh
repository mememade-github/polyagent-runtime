#!/bin/bash
# Pre-push gate for the Codex harness (PreToolUse, matcher: Bash): the same
# checks as the Claude gate, from the core in .claude/hooks/. A policy tripwire,
# not a security sandbox; it judges the command TEXT, not what the shell will
# run. REFERENCE.md §Hooks states the matching rules and their limits. Exit codes:
#   2  blocked (stderr is the reason): a credential pattern in the raw text of
#      ANY command (inline token-shaped fixture text blocks too; keep it in
#      files), or a git command carrying the word `push` when the git config
#      the gate resolves for it stores a literal credential. Force pushes are
#      not judged.
#   0  not blocked, or not checked. Neither is an approval or evidence that the
#      command is safe. Not checked writes one line
#      "pre-push gate: not checked: <causes>" to stderr; the Codex hooks
#      documentation defines only exit 0 and 2 for PreToolUse, so the command
#      still runs.
set -uf

not_checked() { echo "pre-push gate: not checked: $1" >&2; exit 0; }

CORE="$(dirname -- "${BASH_SOURCE[0]}")/../../.claude/hooks/pre-push-gate-core.sh"
[ -r "$CORE" ] || not_checked "$CORE not found"
. "$CORE"
judge_command
