# Syntax-tree reader of the pre-push gate (pre-push-gate-core.sh includes it).
# It reads the tree shfmt prints for a command and says from which directories
# each push in it, a git command carrying the word `push`, has to be checked.
# It does not simulate execution; REFERENCE.md §Hooks states the limits.
#
# A place is one directory the shell may be in:
#   steps  the `cd` paths that lead there, from an absolute one; null when no
#          absolute directory is known
#   doubt  why the shell may be somewhere else, or null

# --- Words ---

# Stands for the directory of the place inside a static text; the core replaces it.
def directory_mark: "\u001f";
def is_marked: contains(directory_mark);
def is_absolute: startswith("/") and (is_marked | not);
def is_in($names): . as $name | $names | index([$name]) != null;

# Only positions have a Line; a slice ${x:1:2} has an Offset too.
def is_position: type == "object" and has("Line");

def without_positions:
  if type == "array" then map(without_positions)
  elif type == "object" then with_entries(select(.value | is_position | not) | .value |= without_positions)
  else . end;

# Exactly $PWD, ${PWD}, $(pwd) and `pwd`, as shfmt 3.4.3 prints them.
def is_directory_expansion:
  without_positions | del(.Short, .Backquotes)
  | . == {Type: "ParamExp", Param: {Value: "PWD"}, Excl: false, Length: false, Width: false,
          Names: 0, Index: null, Slice: null, Repl: null, Exp: null}
    or . == {Type: "CmdSubst", TempFile: false, ReplyVar: false, Last: [], Stmts: [
          {Comments: [], Negated: false, Background: false, Coprocess: false, Redirs: [],
           Cmd: {Type: "CallExpr", Assigns: [], Args: [{Parts: [{Type: "Lit", Value: "pwd"}]}]}}]};

def drop_escapes($escapable): gsub("\\\\(?<char>" + $escapable + ")"; .char);

# The text of one word part, or null when only the shell can know it or when it
# already contains the mark. $'...' is its literal text only without a backslash;
# $"..." depends on the locale. $escapable is what a backslash escapes there.
def part_text($escapable):
  if .Value // "" | is_marked then null
  elif .Type == "Lit" then .Value | drop_escapes($escapable)
  elif .Type == "SglQuoted" and (.Dollar and (.Value | contains("\\")) | not) then .Value
  elif .Type == "DblQuoted" and (.Dollar | not) then
    [.Parts[] | part_text("[$`\"\\\\]")] | if any(. == null) then null else join("") end
  elif is_directory_expansion then directory_mark
  else null end;

# shfmt leaves tilde, glob and brace syntax inside unquoted literals.
def has_shell_pattern:
  [.Parts[] | if .Type == "Lit" then .Value | gsub("\\\\[\\s\\S]"; "x") else "x" end]
  | join("") | test("^~|[*?]|\\[.*\\]|\\{.*\\}");

# The text of a static word, or null when the word is dynamic.
def static_text:
  if has_shell_pattern then null
  else [.Parts[] | part_text("[\\s\\S]")] | if any(. == null) then null else join("") end end;

# A readable rendering of a word for the not-checked line.
def rendering:
  [.Parts[]
    | if .Type == "Lit" or .Type == "SglQuoted" then .Value
      elif .Type == "DblQuoted" then rendering
      elif .Type == "ParamExp" then "$" + .Param.Value
      else "$(...)" end]
  | join("");

# --- git command lines ---

def options_with_value:
  ["-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"];
def options_with_attached_value:
  ["--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source", "--exec-path"];
def flags:
  ["-p", "--paginate", "-P", "--no-pager", "--no-replace-objects", "--no-lazy-fetch",
   "--no-optional-locks", "--no-advice", "--bare", "--literal-pathspecs", "--glob-pathspecs",
   "--noglob-pathspecs", "--icase-pathspecs"];
def options_that_exit:
  ["-v", "--version", "-h", "--help", "--html-path", "--man-path", "--info-path", "--exec-path"];
def repository_selectors: ["-C", "--git-dir", "--work-tree", "--bare"];
def config_options: ["-c", "--config-env"];

# Repository selectors are replayed as $words. The core passes no other option to
# git, so a value that may change the inspected config stays a doubt.
def read_option($option; $value; $words; $steering_sections):
  if $option | is_in(repository_selectors) then
    if $value.text == null then .unresolved += ["git \($option) \($value.shown): the value is not static text"]
    else
      .selectors += $words
      | if $option == "-C" then .first_directory = (.first_directory // $value.text)
        elif $option == "--git-dir" then .git_dir = $value.text
        else . end
    end
  elif $value.text == null then .doubts += ["git \($option) \($value.shown): the value is not static text"]
  elif ($option | is_in(config_options)) and ($value.text | test("^(\($steering_sections))\\."; "i")) then
    .doubts += ["git \($option) \($value.text | capture("^(?<key>[^=]*)").key) may change the inspected config"]
  else . end;

def read_git_word($steering_sections):
  .rest[0] as $word
  | .rest[1] as $next
  | $word.text as $text
  | if $word == null then .subcommand = "none"
    elif $text == null then .abstained = "git \($word.shown): the subcommand or an option is not static text"
    elif $text | is_in(options_with_value) then
      .rest |= .[2:]
      | if $next == null then . else read_option($text; $next; [$text, $next.text]; $steering_sections) end
    elif $text | is_in(flags) then
      .rest |= .[1:] | if $text | is_in(repository_selectors) then .selectors += [$text] else . end
    elif $text | is_in(options_that_exit) then .subcommand = "none"
    elif $text | contains("=") and (split("=")[0] | is_in(options_with_attached_value)) then
      ($text | capture("^(?<option>[^=]*)=(?<text>[\\s\\S]*)$")) as $attached
      | .rest |= .[1:]
      | read_option($attached.option; $attached; [$text]; $steering_sections)
    elif $text | startswith("-") then .abstained = "git \($text): unknown git option"
    else .subcommand = $text | .carries_push = any(.rest[]; .text == "push") end;

# Input: the words after `git`, as {text, shown}. The command is a push when the
# subcommand or any word after it is `push`, as in `git lfs push`: git has
# subcommands and extensions without end, and this misses none that shows it.
def git_call($steering_sections):
  {rest: ., carries_push: false, selectors: [], doubts: [], unresolved: []}
  | until(.subcommand or .abstained; read_git_word($steering_sections));

# --- Pushes ---

# Input: a CallExpr. GIT_DIR is replayed only as a plain static assignment; any
# other variable that steers git is a doubt.
def push_environment:
  [.Assigns[] | select(.Name.Value | test("^(GIT_.*|HOME|XDG_CONFIG_HOME)$"))
    | {name: .Name.Value, git_dir: (if .Name.Value != "GIT_DIR" or .Append or .Index or .Array then null
                                    elif .Value then .Value | static_text
                                    else "" end)}]
  | {git_dir: (map(.git_dir | strings) | last),
     doubts: map(select(.git_dir == null) | "\(.name) is set for the push")};

# Input: a push. When its first selector is absolute it runs the same from every
# place, even an unknown or missing one, so it is replayed without the steps.
def check_from($place):
  [(.environment.git_dir | strings | "GIT_DIR=" + .), "git", .selectors[]] as $invocation
  | (.environment.doubts + .doubts) as $doubts
  | if (.first_directory // .git_dir // .environment.git_dir // "" | is_absolute)
      and (any($invocation[]; is_marked) | not) then {steps: [], $invocation, $doubts}
    elif $place.steps == null then {unresolved: $place.doubt}
    else {steps: $place.steps, $invocation, doubts: ([$place.doubt | strings] + $doubts)} end;

# Input: a CallExpr. A `git` that is not the command word runs under a wrapper,
# which may change the directory or the environment.
def pushes($places; $steering_sections):
  push_environment as $environment
  | [.Args[] | {text: static_text, shown: rendering}] as $words
  | range($words | length) as $index
  | select($words[$index].text // "" | split("/") | last == "git")
  | $words[$index + 1:]
  | git_call($steering_sections)
  | .environment = $environment
  | if $index > 0 then .doubts += ["push runs under \($words[0].shown)"] else . end
  | if .abstained then {unresolved: .abstained}
    elif .carries_push | not then empty
    elif .unresolved != [] then {unresolved: .unresolved[]}
    else check_from($places[]) end;

# --- The walk ---

# Input: the words after `cd`. The one static path, or null for any other form.
def cd_path:
  map(static_text)
  | if length == 2 and .[0] == "--" and .[1] != "-" then .[1]
    elif length == 1 and (.[0] // "-" | startswith("-") | not) then .[0]
    else null end;

# Input: a CallExpr. The places after it: only `cd` moves the shell.
def places_after($places):
  if (.Args == []) or (.Args[0] | static_text != "cd") then $places
  else
    (.Args[1:] | cd_path) as $path
    | "\([.Args[] | rendering] | join(" ")) is not a change to one static path" as $cause
    | $places
    | map(if $path == null then .doubt = (.doubt // $cause)
          elif $path | is_absolute then {steps: [$path], doubt: null}
          elif .steps == null then .
          else .steps += [$path] end)
    | unique
  end;

# The nearest nodes below this one. An object without a position of its own (the
# Exp, Repl or Slice of an expansion) only groups nodes.
def child_nodes:
  .[]
  | if type == "array" then child_nodes
    elif type != "object" or is_position then empty
    elif .Pos then .
    else child_nodes end;

def in_text_order: [child_nodes] | sort_by(.Pos.Offset);

def command_kinds:
  ["CallExpr", "BinaryCmd", "Block", "Subshell", "IfClause", "CaseClause", "WhileClause",
   "ForClause", "FuncDecl", "CoprocClause", "TimeClause", "DeclClause", "TestClause",
   "ArithmCmd", "LetClause"];
def subshell_like: ["Subshell", "CoprocClause", "FuncDecl", "CmdSubst", "ProcSubst"];

# Input: a node, entered from $places. {places, found}: the places after it, and
# the findings in it. Every node below it is walked, in the order of the text.
def walk_node($places; $steering_sections):
  def walk_all($nodes; $start):
    reduce $nodes[] as $node ({places: $start, found: []};
      . as $before
      | $node | walk_node($before.places; $steering_sections)
      | .found = $before.found + .found);

  def walk_children: walk_all(in_text_order; $places);

  # Each branch, a list of nodes, starts where the rest of the clause ends, and
  # it may be that none of them runs.
  def walk_branches($rest; $branches):
    walk_all($rest | in_text_order; $places) as $entry
    | [$entry, ($branches[] | walk_all(.; $entry.places))]
    | {places: (map(.places) | add | unique), found: (map(.found) | add)};

  # The body may run no time, once, or again from where the first pass ended.
  def walk_loop:
    walk_children as $once
    | ($places + $once.places | unique) as $reached
    | if $reached == $places then $once
      else walk_all(in_text_order; $reached) end
    | .places = ($reached + .places | unique);

  if .Type == "CallExpr" then
    places_after($places) as $after
    | [pushes($places; $steering_sections)] as $pushes
    | walk_children
    | {places: $after, found: (.found + $pushes)}
  elif .Type | is_in(subshell_like) then walk_children | .places = $places
  elif .Type == "IfClause" then
    # shfmt gives `elif` and `else` the fields of an IfClause, without a Type.
    walk_branches(del(.Then, .Else); [.Then, [.Else | objects | .Type = "IfClause"]])
  elif .Type == "CaseClause" then walk_branches(del(.Items); .Items | map([.]))
  elif .Type == "WhileClause" or .Type == "ForClause" then walk_loop
  elif .Cmd and (.Cmd.Type | is_in(command_kinds) | not) then
    "unknown shfmt node \(.Cmd.Type)" as $cause
    | walk_children
    | {$places, found: ([{unresolved: $cause}] + .found)}
  else walk_children end;

# --- Entry point ---

# A finding as a run of strings:
#   unresolved <cause>
#   check <doubts> <number of steps> <steps> <number of words> <invocation>
def fields:
  if .unresolved then "unresolved", .unresolved
  else "check", (.doubts | join("; ")), (.steps | length), .steps[], (.invocation | length), .invocation[] end;

def without_repeats: to_entries | unique_by(.value) | sort_by(.key) | map(.value);

# Input: the tree of the command. Every string ends with a NUL, and "complete"
# follows the last finding.
def findings($cwd; $steering_sections):
  (if $cwd | startswith("/") then {steps: [$cwd], doubt: null}
   else {steps: null, doubt: "the hook input gives no absolute working directory"} end) as $start
  | (walk_node([$start]; $steering_sections).found | without_repeats[] | fields), "complete"
  | "\(.)\u0000";
