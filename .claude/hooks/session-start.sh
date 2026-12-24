#!/bin/bash
# SessionStart hook: inject project context (branch, WIP, environment) as
# additionalContext JSON. Context-only: never blocks a session (always exit 0).
set -u

INPUT=$(cat)
SOURCE=$(echo "$INPUT" | jq -r '.source // "startup"' 2>/dev/null) || SOURCE="startup"  # fallback outside $(): never appended to partial output
PROJECT_DIR="${CLAUDE_PROJECT_DIR:-.}"
ACTUAL_ROOT=$(git -C "$PROJECT_DIR" rev-parse --show-toplevel 2>/dev/null || echo "$PROJECT_DIR")
NL=$'\n'
CONTEXT=""

# 1. Git status summary
if command -v git &>/dev/null && [ -e "$ACTUAL_ROOT/.git" ]; then
  BRANCH=$(git -C "$ACTUAL_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null) || BRANCH="unknown"
  DIRTY=$(git -C "$ACTUAL_ROOT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
  CONTEXT="${CONTEXT}Git branch: ${BRANCH} (${DIRTY} uncommitted changes)${NL}"
fi

# 2. Active WIP tasks — resume only when the current request permits
if [ -d "$ACTUAL_ROOT/wip" ]; then
  WIP_DIRS=("$ACTUAL_ROOT"/wip/*/)
  if [ -d "${WIP_DIRS[0]}" ]; then
    CONTEXT="${CONTEXT}Active WIP tasks:${NL}"
    for d in "${WIP_DIRS[@]}"; do
      CONTEXT="${CONTEXT}  - $(basename "$d")${NL}"
      [ -f "$d/README.md" ] && CONTEXT="${CONTEXT}$(head -5 "$d/README.md" | sed 's/^/    /')${NL}"
    done
    CONTEXT="${CONTEXT}${NL}WIP tasks detected. Follow the current request; when it permits resuming saved work, read the relevant WIP README.md and continue its first actionable item.${NL}"
  fi
fi

# 3. Environment quick check
ENV_ISSUES=""
[ ! -S /var/run/docker.sock ] && ENV_ISSUES="${ENV_ISSUES}  - Docker socket not available${NL}"
[ ! -f "$ACTUAL_ROOT/.devcontainer/.env" ] && ENV_ISSUES="${ENV_ISSUES}  - .devcontainer/.env missing (copy .devcontainer/.env.example)${NL}"
[ -f /.dockerenv ] && ! command -v agy >/dev/null 2>&1 && ENV_ISSUES="${ENV_ISSUES}  - agy not found in container; see UPGRADING.md${NL}"
[ -f /.dockerenv ] && ! command -v shfmt >/dev/null 2>&1 && ENV_ISSUES="${ENV_ISSUES}  - shfmt not found in container; see UPGRADING.md${NL}"
[ -n "$ENV_ISSUES" ] && CONTEXT="${CONTEXT}Environment issues:${NL}${ENV_ISSUES}"

# 4. Environment info
if [ -f /.dockerenv ]; then
  OS_INFO=$(. /etc/os-release 2>/dev/null && echo "$NAME $VERSION_ID" || echo "Linux")
  CONTEXT="${CONTEXT}Environment: Dev Container (${OS_INFO})${NL}"
else
  CONTEXT="${CONTEXT}Environment: Host ($(uname -s))${NL}"
fi
CONTEXT="${CONTEXT}Hook source: ${SOURCE}${NL}User: $(whoami)${NL}"

jq -n --arg ctx "${CONTEXT%"$NL"}" \
  '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $ctx}}' || true

exit 0
