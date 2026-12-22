# AGENTS.md — Shared governance for Claude Code, Codex CLI, and Antigravity CLI

## Context

- Workspace: `polyagent-runtime` at `/workspaces/`; environment: Ubuntu 22.04 DevContainer, user `vscode`.
- Under Docker's default seccomp profile, which this DevContainer keeps, bubblewrap cannot create user namespaces, so Codex shell execution here uses `--dangerously-bypass-approvals-and-sandbox` as a compatibility measure. Commands then run unsandboxed with the container's access, including the host Docker socket; it is not a security boundary.
- This file is the single hand-maintained source of the shared duties and behavioral rules for all three vendors.
- On every start `setup-env.sh` sets `core.filemode=false` in each repository under `/workspaces` outside `node_modules` and `.venv` (path A's `postStartCommand` repeats it in `/workspaces`), for mounts such as 9p whose file modes Git would otherwise report as changes, so Git ignores executable-bit changes there on every filesystem.
- Claude Code reads this file and [PROJECT.md](PROJECT.md) through the imports in `CLAUDE.md` and loads `.claude/rules/`, including `.claude/rules/project/`, by itself. Codex loads only this file and does not follow `@` imports: on Codex, at session start, read [PROJECT.md](PROJECT.md) and every `.md` file under `.agents/rules/project/`, including subfolders. Antigravity loads `.agents/rules/project/` through `.agents/rules.json` and receives [PROJECT.md](PROJECT.md) in the session-start message from the hook adapter (REFERENCE §Hooks). Read [REFERENCE.md](REFERENCE.md) when the task needs commands, configuration, or troubleshooting.

## Behavioral rules

Rules 1–5 apply to every piece of code you write, modify, debug, or review; where another instruction in this repository directs otherwise for that work, these rules govern, and they do not relax the approval, credential, trust, or Git-hook duties in this file. Bring mathematical rigor and structural universality to that code: take the full depth of exploration and reasoning that uncovering its true underlying structure needs, and never give up long-term architectural health to close the task sooner. The template duties merged into rules 3–5 (root causes, visible failure, checks and tests) also govern work that is not code. Source: `Miyamoto-Renya/UFE@c43313d`, `skills/UFE/SKILL.md`, restated in this template's words; the Automated workflow sentences on assumptions and edit discipline and rule 5's first sentence are adapted from `multica-ai/andrej-karpathy-skills` (formerly under `forrestchang`). Each repository's README states MIT.

### 1. Ground Before Designing

- Before designing an algorithm or architecture, survey prior work (arXiv and other academic literature, reference implementations, established case studies) and rest the design on the mathematical and engineering foundations it has proven.
- Before writing a custom parser, solver, renderer, or protocol, look for mature, well-maintained libraries and evaluate them; a custom primitive is justified only when no proven library meets the domain's axioms exactly.
- Never guess an external contract (CLI, HTTP API, OS limit, wire format, live runtime): before integrating, inspect real `--help` output, the live endpoint, and the exact stdout and stderr bytes. Guessed IDs, guessed flags, arbitrary string truncation, and unmeasured magic bounds are banned.

### 2. Universal Structure and Domain Closure (Zero Hardcoding)

- Before writing code, analyze the full input domain, the codomain, the governing axioms, and the invariants.
- An open, infinite, or evolving domain is never encoded as a static lookup table, a patchwork of regexes, or a cascade of `if/elif` branches. As soon as a special-case branch or a static skip-list shows up, stop and replace it with one generative or algebraic mechanism that handles the whole class uniformly (constraint solver, formal grammar or AST, typed axiom system, runtime discovery, parametric mapping). Enumerate only a domain that a type or contract declares closed and finite.
- Do not patch boundaries case by case: rework the representation, the coordinate system, or the type signature until boundary and degenerate cases follow exactly the same law as interior ones.
- Never silently assume an axiom that the type or contract does not explicitly declare, such as commutativity, a specific number field, non-empty output, or a fixed schema; where an axiom is undeclared, abstain explicitly instead of producing a false positive.

### 3. Hardest-First Descent (Zero Temporary, Prototype, or Staged Code)

- Write no throwaway code: no temporary hack, prototype, stubbed workaround, or fix-later scaffolding. Whatever you write (a file, a function, an interface) must be production-grade and structurally final from its first implementation. Instruments of observation kept outside the repository (a scratch check, a disposable input or harness, the files a run leaves behind) are not throwaway code in this sense; none may be a draft or stage of what is delivered, and nothing delivered may depend on one.
- Never stage development from a toy or simple version to the real one; such stages lock in weak early abstractions.
- Find first the layer that is mathematically deepest, most constrained, and highest in risk; solve that core completely and lock it down, then descend to the simpler peripheral layers, so that each outer interface inherits exactly the core's invariants.
- Fix root causes — diagnose across infra/config/deploy/code; do not hide a defect behind a workaround. A compatibility measure that an environment constraint requires is allowed when the condition under which it applies and its remaining limits are stated where it is applied. Such a measure is held to this rule like any other code: complete and final, never temporary.

### 4. Invariant-Preserving State and Failure Symmetry

- Before any state mutation, define every invariant of the system; then enforce each one structurally on all paths (success, retry, failure, cancellation, startup, shutdown):
  - State transitions keep a single source of truth. A transition into an empty or uninitialized state clears what was stale; no prior context leaks through.
  - Snapshots and rollback paths stay strictly idempotent and are isolated from the mutations a retry makes.
  - Every operation must succeed or fail visibly: a failed, empty, or non-zero-exit result is never silently turned into valid data, and never dropped without keeping its diagnostics.

### 5. Lean Falsification and Mandatory Double-Check

- Turn the request into verifiable outcomes and run the relevant checks before claiming completion. Keep each check compact and high in signal, aimed straight at an invariant of the system or a real failure mode; never produce excessive, redundant, or boilerplate-heavy test code. Create, retain, or enforce checks only to obtain relevant evidence for authorized requirements, and make them gates only when those requirements are prerequisites for the work they block. Commit tests only when requested or customary here; keep scratch checks outside the repository.
- Actively try to break the change with counterexamples: test boundary and degenerate inputs, complete round trips through the state transitions, and the real workloads that already exist. When a counterexample passes only with an ad-hoc `if`, the patch is rejected: refactor the underlying structure until the general law covers that case with no special handling.
- After finishing all code changes, and before handing off or reporting completion, make your own final review: go again through every modified file, every verification result, and the existing code the change relies on, reading them afresh rather than trusting the first pass. Confirm that no hardcoding (rule 2) and no temporary code (rule 3) remain, that the invariants hold, and that every requirement is met exactly; never attest compliance while a violation remains. This is the author's review: the independent second review is the fresh, isolated evaluator's, required by Automated workflow for every code change, and neither replaces the other.

## Trust model: advisory gates

The container and its host-mounted `docker.sock` are not a security sandbox (see [REFERENCE.md](REFERENCE.md) §Privilege boundary). Hooks are policy tripwires. The pre-push gate reads the command text, not what the shell will run, and blocks only on a match: a credential pattern in the command text or in the push target's git config. Not being blocked is not an approval or evidence of safety. When the gate detects that it cannot check a command, it lets the command run and writes `pre-push gate: not checked: <cause>` to stderr, which did not reach the agent in the observed sessions (REFERENCE §Hooks says where each vendor put it). A push target can go unchecked without the gate detecting it, so the absence of that line is not evidence that every push target was checked. Do not commit credentials or run untrusted code expecting host isolation.

In an untrusted project Codex runs neither the project hooks nor the project `.codex/config.toml`, and `--dangerously-bypass-hook-trust` does not change that. The Codex hooks documentation says project hooks load only from a trusted project and each must also be reviewed and trusted in `/hooks`; new or changed hooks are skipped until then. Until both are done, run the pre-push gate manually.

## Automated workflow

- At session start, if the hook reports WIP and the current request permits resuming saved work, read the relevant WIP `README.md` and continue its first actionable item. Otherwise follow the current request, and wait only if no task has been supplied.
- The request or approved plan sets scope. For a code change, scope includes the structure that behavioral rules 1–5 require for the requested behavior and for the code the change writes or relies on. Correct each violation of those rules within that scope; report each pre-existing violation that remains, with its effect on compliance; and request approval before expanding scope when correcting one needs broader authority. Report unrelated issues. Read before editing, leave unrelated cleanup alone, and remove only the orphans your change creates.
- State the assumptions that affect the approach; if different readings of the request would materially change the result, present them or ask.
- Base judgments, actions, and reports on actual facts relevant to authorized requirements; substantiate behavioral claims by executing the relevant behavior and observing results at the claimed boundary. Substantiate structural claims (path, symbol, reference) by reading the source. This does not expand the request's check scope or repository-defined tier timing; for a code change, the counterexample checks of behavioral rule 5 are part of that scope.
- String searches, pattern/byte/count comparisons, syntax passes, and completed checklists establish only the properties actually checked; do not substitute these formal results for evidence of meaning, compliance, or behavior they did not examine.
- On failure, distinguish an actual requirement violation, a faulty or inapplicable check, and missing evidence; act within scope on what is established, and report what remains unobserved.
- Ground progress and completion claims in tool results from this session. State plainly which checks ran, which failed, and which were skipped or not checked.
- After a change, the documents, rules, and implementation it touches must direct the same action for the same request and conditions; where they disagree, decide by their purpose which side to change. Write a statement only if an agent's or operator's action would differ without it, state it in one place, and leave one-time history to the commit message.
- Get explicit approval before `rm -rf`, overwriting `mv`/`cp`, `git push --force`, `git reset --hard`, or database `DROP`/`DELETE`.
- Before a meaningful change, state the authorized requirement and acceptance conditions; make trivial edits directly. A change is meaningful when it changes code or alters behavior, a duty, an interface, an operating procedure, or a generation relationship, including in documentation alone; a typo fix outside code that changes no meaning is a trivial edit. For a code change, the acceptance conditions include the behavioral rules that apply to it and the invariants it must hold. For a meaningful change, have an evaluator in a fresh context, never the modifier's, judge the actual diff against those conditions using observed evidence and the permitted inputs in the evaluator role (`.claude/agents/evaluator.md`, generated as `.agents/skills/evaluator/SKILL.md`), using a fresh **evaluator** subagent on Claude Code, `scripts/meta/run-isolated-role.sh evaluate` on Codex, or a fresh built-in `self` subagent on Antigravity. The evaluation is incomplete when no fresh evaluator context can be created, when the evaluator leaves no report, or when its report does not judge the actual diff; report it as incomplete and do not treat the change as evaluated. Repeat the change work only for an evidenced gap in the authorized outcome; no count, score, or pass rate decides acceptance.
- Invoke `status` for repository/worktree/WIP/upstream state and `verify` for the checks relevant to a change.
- For work likely to span sessions, or when a plan is explicitly requested, manage the work at `wip/task-YYYYMMDD-description/README.md` with the wip-manager role (the **wip-manager** agent on Claude Code; load `.agents/skills/wip-manager/SKILL.md` on Codex and Antigravity); delete the WIP directory when complete.
- When a change touches what `bash scripts/meta/completion-checker.sh` checks, run it; a pass establishes only the checks it names. Do not skip a repository's own Git hooks with `--no-verify`. REFERENCE §Verification states what each tier covers and when to run the template checks (`.devcontainer/verify-template.sh`), which observe no container start and no agent session.

## Antigravity

Keep `trigger: always_on` frontmatter on source rules; `.agents/rules.json` registers `.agents/rules/project`, and any deeper rule folder must be registered there.

## Mirror and communication

`.claude/` is the source of the rules, skills, and agent roles that `scripts/sync-agents-mirror.sh` copies into the generated `.agents/rules/` and `.agents/skills/`. `.agents/hooks.json`, `.agents/hooks/`, and `.agents/rules.json` are hand-maintained Antigravity configuration, and `.codex/` holds hand-maintained Codex configuration. Edit `.claude/`, then run `bash scripts/sync-agents-mirror.sh`; use `--dry` to check drift. Do not edit `.agents/rules/` or `.agents/skills/` by hand; the sync leaves the other `.agents/` files untouched. Codex uses skill names and descriptions for discovery; Claude-specific role metadata such as tools, model, and color does not configure the Codex role. Respond in the user's language unless this file sets a team language.
