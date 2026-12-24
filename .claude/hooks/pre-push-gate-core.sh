# shellcheck shell=bash
# Shared core of the pre-push gate, sourced by .claude/hooks/pre-push-gate.sh
# and .codex/hooks/pre-push-gate.sh. It parses the command text with shfmt;
# pre-push-gate.jq finds each push and the directories to check it in; git itself,
# started there with the push's own repository selectors, shows the config to
# check. Of the command text it runs only `cd` to static paths and git with
# those selectors. REFERENCE.md §Hooks states the rules and their limits.
#
# The sourcing script defines not_checked <causes>, which reports that the
# command was not fully checked and exits as its vendor expects. judge_command
# exits 2 for a blocked command and 0 for one it checked and did not block.

GATE_JQ_DIR=${BASH_SOURCE[0]%/*}

# Both vendors and the Antigravity adapter kill the gate after 5 seconds, and a
# killed gate reports nothing, so the gate stops first and says so. The deadline
# is fixed when this file is loaded. Every external program this file starts is
# killed at the deadline, and no further push is checked after it. The work of
# the shell itself between those programs, `cd` included, is not timed.
GATE_BUDGET_SECONDS=4
BUDGET_CAUSE="the check needs more than $GATE_BUDGET_SECONDS seconds"
MICROSECONDS_PER_SECOND=1000000

# EPOCHREALTIME always has six decimals; its separator depends on the locale.
set_microseconds_now() { MICROSECONDS_NOW=${EPOCHREALTIME//[!0-9]/}; }

set_microseconds_now
GATE_DEADLINE=$((MICROSECONDS_NOW + GATE_BUDGET_SECONDS * MICROSECONDS_PER_SECOND))

budget_is_spent() {
  set_microseconds_now
  [ "$MICROSECONDS_NOW" -ge "$GATE_DEADLINE" ]
}

# The config sections (as regex alternatives) that a push is checked for, and
# the ones that bring in config from elsewhere.
INSPECTED_SECTIONS='remote|credential|url'
IMPORTING_SECTIONS='include|includeif'

CREDENTIAL_RE='ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,}|oauth2:[^@[:space:]]+@|x-access-token:[^@[:space:]]+@|[A-Za-z][A-Za-z0-9+.-]*://[^/@:[:space:]]+:[^/@[:space:]]+@'

# The characters that quoting can put between the letters of a static word: both
# quotes, the backslash, the dollar sign, and the newline of a continuation.
# This is a tr set, in which the backslash is itself written as two.
QUOTING_CHARACTERS=$'\'"$\n\\\\'

# Stands for the followed directory in the strings of pre-push-gate.jq.
DIRECTORY_MARK=$'\x1f'

CAUSES=()
add_cause() {
  local cause=${1//[[:cntrl:]]/ } known
  for known in "${CAUSES[@]}"; do [ "$known" != "$cause" ] || return 0; done
  CAUSES+=("$cause")
}

report_causes() {
  local line
  printf -v line '%s; ' "${CAUSES[@]}"
  not_checked "${line%; }"
}

# within_budget <command...>: runs it and kills it at the deadline. The shell's
# own "Killed" message is dropped; the command keeps its stderr.
within_budget() {
  local left
  ! budget_is_spent || return 124
  left=$((GATE_DEADLINE - MICROSECONDS_NOW))
  printf -v left '%d.%06d' "$((left / MICROSECONDS_PER_SECOND))" "$((left % MICROSECONDS_PER_SECOND))"
  { timeout -s KILL "$left" "$@" 2>&3; } 3>&2 2>/dev/null
}

# failure_cause <cause>: prints why a step failed. Once the deadline has passed
# that is the budget, whatever the step itself reported.
failure_cause() {
  if budget_is_spent; then printf '%s' "$BUDGET_CAUSE"; else printf '%s' "$1"; fi
}

step_failed() { not_checked "$(failure_cause "$1")"; }

# read_strings <array> <command...>: the command's NUL-ended output strings in
# the array, and its status.
read_strings() {
  mapfile -d '' -t "$1" < <("${@:2}")
  wait "$!"
}

# contains_credential <text>: a grep error is not "no match".
contains_credential() {
  local status
  printf '%s\n' "$1" | within_budget grep -Eq "$CREDENTIAL_RE"
  status=$?
  [ "$status" -le 1 ] || step_failed "grep exited $status"
  return "$status"
}

require_tool() { command -v "$1" >/dev/null 2>&1 || not_checked "$1 not found"; }

read_hook_input() {
  local input fields
  input=$(within_budget cat) || step_failed "could not read the hook input"
  require_tool jq
  read_strings fields within_budget jq -j '(.tool_input.command // "", .cwd // "") | "\(.)\u0000"' <<<"$input" 2>/dev/null ||
    step_failed "jq could not read the hook input as JSON"
  [ "${#fields[@]}" -eq 2 ] || not_checked "the hook input is not one JSON object with plain strings"
  COMMAND=${fields[0]}
  START_DIRECTORY=${fields[1]}
  [ -n "$COMMAND" ] || not_checked "no tool_input.command in the hook input"
}

block_credential_in_text() {
  contains_credential "$COMMAND" || return 0
  echo "Blocked: the command text matches a credential-looking secret." >&2
  echo "Keep tokens in gitignored files; supply them via a credential helper at call time." >&2
  exit 2
}

# Deleting characters can join letters but never separate them, so every word
# the walker can read as `git` or `push` is still in the text once they are gone.
may_contain_push() {
  local letters
  letters=$(printf '%s' "$COMMAND" | LC_ALL=C within_budget tr -d "$QUOTING_CHARACTERS") ||
    step_failed "tr could not reduce the command text: exit $?"
  [[ $letters == *git* && $letters == *push* ]]
}

# print_findings: the strings that findings in pre-push-gate.jq prints for the
# command. A syntax tree can be thousands of times larger than its text, so it
# goes from shfmt to jq through a pipe only. On failure the last string is the
# cause: what the two programs wrote to stderr, and their statuses.
print_findings() {
  local cause
  {
    cause=$(
      exec 2>&1
      printf '%s' "$COMMAND" | within_budget shfmt -tojson |
        within_budget jq -L "$GATE_JQ_DIR" -j 'include "pre-push-gate"; findings($cwd; $steering_sections)' \
          --arg cwd "$START_DIRECTORY" --arg steering_sections "$INSPECTED_SECTIONS|$IMPORTING_SECTIONS" >&3
      statuses=("${PIPESTATUS[@]:1}")
      [ "${statuses[*]}" != "0 0" ] || exit 0
      printf '(shfmt exited %s, jq exited %s)' "${statuses[@]}"
      exit 1
    ) && return
  } 3>&1
  printf '\0%s\0' "${cause//[[:cntrl:]]/ }"
  return 1
}

find_pushes() {
  read_strings FINDINGS print_findings || step_failed "the command could not be parsed and walked: ${FINDINGS[*]: -1}"
  [ "${FINDINGS[*]: -1}" = complete ] || not_checked "the walk of the shfmt syntax tree is incomplete"
}

describe_invocation() {
  local words
  printf -v words '%q ' "${INVOCATION[@]}"
  printf '%sin %q' "$words" "$PWD"
}

# visible_config: in a subshell, follows STEPS and prints the config lines that
# INVOCATION (git and its repository selectors) sees there. On failure it
# prints the cause instead, with the first line of git's own message.
visible_config() (
  cd / || exit
  for step in "${STEPS[@]}"; do
    step=${step//$DIRECTORY_MARK/"$PWD"}
    cd -- "$step" >/dev/null 2>&1 || { printf 'cannot enter %q' "$step"; exit 1; }
  done
  INVOCATION=("${INVOCATION[@]//$DIRECTORY_MARK/"$PWD"}")
  # A failing git can already have printed config, so the cause is the last line.
  config=$(
    {
      message=$(
        exec 2>&1
        within_budget env "${INVOCATION[@]}" rev-parse --git-dir >/dev/null || exit
        within_budget env "${INVOCATION[@]}" config --get-regexp "^($INSPECTED_SECTIONS)\\." >&3
        status=$?
        # git config exits 1 when no key matches; any other non-zero status is an error.
        [ "$status" -eq 1 ] || exit "$status"
      ) && exit
    } 3>&1
    status=$?
    message=$(printf '%s\n' "${message%%$'\n'*}" | mask_credentials "diagnostic masked/unavailable")
    printf '\n%s' "$(failure_cause "git exited $status; $message ($(describe_invocation))")"
    exit 1
  ) || { printf '%s' "${config##*$'\n'}"; exit 1; }
  printf '%s\n' "$config"
)

# mask_credentials <fallback>: prints stdin with credentials masked, or the
# fallback when masking fails or leaves nothing; never the unmasked text.
mask_credentials() {
  local masked
  masked=$(within_budget sed -E "s#$CREDENTIAL_RE#<credential>#g") && [ -n "$masked" ] || masked=$1
  printf '%s\n' "$masked"
}

# block_stored_credential <config lines>: a url.* key can itself hold the
# credential, so the keys are listed with it masked.
block_stored_credential() {
  local keys
  keys=$(printf '%s\n' "$1" | within_budget grep -E "$CREDENTIAL_RE" |
    within_budget awk '!seen[$1]++ {print "  " $1}' |
    mask_credentials "  (the keys could not be listed)")
  echo "Blocked: the git config the gate resolves for this push stores a literal credential in:" >&2
  printf '%s\n' "$keys" >&2
  echo "Fix: keep remote URLs clean; let a credential helper read the token from a gitignored file (variable-reference helper values pass)." >&2
  exit 2
}

# check_push <doubts>: checks the config that STEPS and INVOCATION lead to.
check_push() {
  local config
  if ! config=$(visible_config); then
    add_cause "$config"
  elif contains_credential "$config"; then
    block_stored_credential "$config"
  elif [ -n "$1" ]; then
    add_cause "$1"
  fi
}

# Checks every push in FINDINGS that the budget allows before any cause is
# reported, because a stored credential wins over a push that was not checked.
replay_findings() {
  local at=0 doubts count
  while [ "${FINDINGS[at]}" != complete ]; do
    if budget_is_spent; then
      add_cause "$BUDGET_CAUSE"
      return
    fi
    if [ "${FINDINGS[at]}" = unresolved ]; then
      add_cause "${FINDINGS[at + 1]}"
      at=$((at + 2))
      continue
    fi
    doubts=${FINDINGS[at + 1]}
    count=${FINDINGS[at + 2]}
    STEPS=("${FINDINGS[@]:at + 3:count}")
    at=$((at + 3 + count))
    count=${FINDINGS[at]}
    INVOCATION=("${FINDINGS[@]:at + 1:count}")
    at=$((at + 1 + count))
    check_push "$doubts"
  done
}

judge_command() {
  read_hook_input
  block_credential_in_text
  may_contain_push || exit 0
  require_tool shfmt
  require_tool git
  find_pushes
  replay_findings
  [ "${#CAUSES[@]}" -eq 0 ] || report_causes
  exit 0
}
