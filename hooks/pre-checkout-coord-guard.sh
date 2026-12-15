#!/usr/bin/env bash
# ----------------------------------------------------------------------------
# pre-checkout-coord-guard.sh
#
# Purpose
#   Guard branch-mutating git operations (`git switch`, `git checkout <branch>`,
#   `git reset --hard`) against a working tree the caller does NOT hold a live
#   `Worktree` claim for in qontinui-coord. Hardened by plan
#   `2026-06-03-shared-checkout-coordination-gap-fix.md` (Layer 1) to:
#     - resolve the TARGET tree from an explicit cwd (issue A - the hook
#       process cwd is the non-git umbrella root, so the old
#       `git rev-parse --show-toplevel` against the process cwd could never
#       identify a sub-repo);
#     - treat "not inside a git tree" as ALLOW/exit 0 (issue B - it used to
#       exit 2, which the shim mistranslated into a block);
#     - default to WARN-ONLY (log + visible stderr) and only hard-block when
#       `QONTINUI_COORD_GUARD_ENFORCE` is set (operator opt-in once
#       worktree-mode/claims are live);
#     - distinguish a SAME-MACHINE peer session (different
#       `agent_session_id` under the same `machine_id`) from a foreign
#       machine (issue E);
#     - leave a breadcrumb on every fire (`~/.qontinui/coord-guard.log`) so
#       "did the guard run, and what did it decide?" is always answerable
#       instead of a silent no-op.
#
# Why this isn't a real git pre-checkout hook
#   Git ships no `pre-checkout` hook. This is a wrapper script the agent (or
#   the Claude Code PreToolUse shim) invokes BEFORE the underlying git
#   command. It does NOT run git itself - the caller runs the real command
#   after the gate passes. Keeps the gate semantically simple and reusable
#   before `reset --hard`, `checkout -B`, etc.
#
# Target working tree resolution (issue A fix)
#   The tree to guard is resolved in this order:
#     1. `--cwd <dir>` argument.
#     2. `$GIT_GUARD_CWD` env var (the shim sets this from the Bash tool's
#        envelope `cwd` plus any leading `cd <dir>` / `git -C <dir>`).
#     3. The guard's own process cwd (legacy behavior - correct only when
#        the guard is invoked from inside the target repo).
#   The resolved dir is fed to `git -C <dir> rev-parse --show-toplevel`.
#   If that dir is not inside a git tree, the guard ALLOWS (exit 0) - there
#   is nothing to guard (e.g. the umbrella root).
#
# Identity model (issue E fix)
#   Caller identity is a (machine_id, session_id) pair:
#     machine_id (the holder key coord stores):
#       1. $QONTINUI_AGENT_ID (env override)
#       2. ~/.qontinui/machine.json::.machine_id
#       3. ~/.qontinui/machine_id (legacy bare-string)
#     session_id (distinguishes same-machine peers; may be empty):
#       1. $QONTINUI_AGENT_SESSION_ID
#       2. ~/.qontinui/agent_session_id  (written by session-id-stamp.sh)
#   A claim is "ours" only when BOTH the holder's machine_id matches AND
#   either the holder reports no session_id (legacy) or it matches ours.
#   A holder with our machine_id but a DIFFERENT session_id is a
#   same-machine peer - the precise case the machine-only model was blind to.
#
# Enforcement mode
#   QONTINUI_COORD_GUARD_ENFORCE in {1,true,yes,block,enforce} → hard-block
#   on a conflict (exit 1). Anything else (incl. unset) → WARN-ONLY: log the
#   would-be block, print a visible stderr warning, and exit 0. Warn-only is
#   the default so this guard can ship before worktree-mode actually issues
#   claims, without locking out every branch switch.
#
# Override flag
#   QONTINUI_COORD_GUARD=skip bypasses the check entirely (recovery /
#   one-off interactive use). Logged so the bypass is auditable.
#
# Endpoint usage
#   GET  <COORD_URL>/coord/claims/by-resource?kind=worktree&key=<urlenc>
#        the claim check (the only thing that can produce a verdict).
#   POST <COORD_URL>/coord/trees/branch-events
#        branch-provenance OBSERVATION, added by plan
#        `2026-08-28-shared-checkout-branch-provenance-and-reclaim-signal`
#        (Phase 3). Bearer-less and device-scoped, mirroring
#        `POST /coord/trees/upsert` - this hook must work with no runner up, so
#        there is no JWT to mint. Fired only for a branch CREATE/SWITCH in a
#        primary/shared checkout (never inside `agent-worktrees/`, which already
#        reports via `POST /agents/allocate`), only when the guarded command is
#        supplied via `--command` / $GIT_GUARD_COMMAND, in the BACKGROUND with
#        both fds detached, and it NEVER changes this script's exit code.
#
# Robustness - every error path FAILS OPEN (warn + exit 0):
#   missing curl/git target, coord unreachable, HTTP 4xx/5xx, bad JSON,
#   unknown identity. The guard is advisory; it must never wedge git.
#
# Exit codes
#   0  - allow (held by us / fail-open / skip / not-a-git-tree / warn-only)
#        The branch-events POST has NO exit code of its own - it is telemetry,
#        and every one of its failure modes lands in this same arm.
#   1  - block (enforce mode AND a real conflict: no claim, peer, or foreign)
#   2  - usage error (git not on PATH)
# ----------------------------------------------------------------------------

set -euo pipefail

# ---- trap unexpected exits (fail open) -------------------------------------
on_unexpected_exit() {
  local rc=$?
  if [[ $rc -ne 0 && $rc -ne 1 && $rc -ne 2 ]]; then
    printf '%s: unexpected exit (rc=%d) - failing open\n' \
      "qontinui-coord guard" "$rc" >&2
    exit 0
  fi
}
trap on_unexpected_exit EXIT

# ---- arg parse: --cwd <dir> / --command <cmd> ------------------------------
arg_cwd=""
# The git command line being guarded. OBSERVATION-ONLY input: it feeds the
# branch-provenance POST below and nothing else - no claim decision, no exit
# code, reads it. Absent -> that POST is simply not made.
arg_command=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --cwd)
      arg_cwd="${2:-}"
      shift 2 || shift
      ;;
    --cwd=*)
      arg_cwd="${1#--cwd=}"
      shift
      ;;
    --command)
      arg_command="${2:-}"
      shift 2 || shift
      ;;
    --command=*)
      arg_command="${1#--command=}"
      shift
      ;;
    *)
      # Unknown args are ignored - the guard takes no positional args.
      shift
      ;;
  esac
done

# ---- breadcrumb log --------------------------------------------------------
# Append one line per fire so "did the guard run, and what did it decide?"
# is answerable after the fact (issue B / I1). Never fails the guard.
GUARD_LOG="${QONTINUI_COORD_GUARD_LOG:-$HOME/.qontinui/coord-guard.log}"
log_breadcrumb() {
  local msg="$1"
  local ts
  ts="$(date '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || echo '?')"
  {
    mkdir -p "$(dirname "$GUARD_LOG")" 2>/dev/null || true
    # Cheap size-based rotation: if the log grew past ~1MB, keep the tail.
    if [[ -f "$GUARD_LOG" ]]; then
      local sz
      sz="$(wc -c < "$GUARD_LOG" 2>/dev/null || echo 0)"
      if [[ "$sz" =~ ^[0-9]+$ ]] && (( sz > 1048576 )); then
        tail -n 500 "$GUARD_LOG" > "$GUARD_LOG.tmp" 2>/dev/null \
          && mv -f "$GUARD_LOG.tmp" "$GUARD_LOG" 2>/dev/null || true
      fi
    fi
    printf '%s pid=%s %s\n' "$ts" "$$" "$msg" >> "$GUARD_LOG" 2>/dev/null || true
  } 2>/dev/null || true
}

# ---- enforcement mode ------------------------------------------------------
enforce=0
case "${QONTINUI_COORD_GUARD_ENFORCE:-}" in
  1|true|TRUE|yes|YES|block|BLOCK|enforce|ENFORCE) enforce=1 ;;
  *) enforce=0 ;;
esac

# ---- escape hatch ----------------------------------------------------------
if [[ "${QONTINUI_COORD_GUARD:-}" == "skip" ]]; then
  printf '%s: QONTINUI_COORD_GUARD=skip - bypassing claim check\n' \
    "qontinui-coord guard" >&2
  log_breadcrumb "ALLOW reason=skip (QONTINUI_COORD_GUARD=skip)"
  trap - EXIT
  exit 0
fi

# ---- pre-flight: tooling ---------------------------------------------------
if ! command -v curl >/dev/null 2>&1; then
  printf '%s: curl not on PATH - guard skipped (fail-open)\n' \
    "qontinui-coord guard" >&2
  log_breadcrumb "ALLOW reason=no-curl (fail-open)"
  trap - EXIT
  exit 0
fi

if ! command -v git >/dev/null 2>&1; then
  printf '%s: git not on PATH - cannot determine working tree\n' \
    "qontinui-coord guard" >&2
  log_breadcrumb "ALLOW reason=no-git (usage)"
  trap - EXIT
  exit 2
fi

# ---- resolve the TARGET working-tree root (issue A) ------------------------
# Precedence: --cwd arg > $GIT_GUARD_CWD > the guard's own process cwd.
target_cwd="$arg_cwd"
if [[ -z "$target_cwd" ]]; then
  target_cwd="${GIT_GUARD_CWD:-}"
fi
if [[ -z "$target_cwd" ]]; then
  target_cwd="$(pwd)"
fi

wt_root=""
if ! wt_root="$(git -C "$target_cwd" rev-parse --show-toplevel 2>/dev/null)"; then
  # Not inside a git tree (e.g. the non-git umbrella root). Nothing to
  # guard -ALLOW. This is the issue-B fix: this case used to exit 2,
  # which the shim turned into a spurious block.
  printf '%s: %s is not inside a git working tree - nothing to guard (allow)\n' \
    "qontinui-coord guard" "$target_cwd" >&2
  log_breadcrumb "ALLOW reason=not-a-git-tree target=$target_cwd"
  trap - EXIT
  exit 0
fi

# Canonicalize: prefer realpath; fall back to `cd && pwd -P`.
canonical_path=""
if command -v realpath >/dev/null 2>&1; then
  canonical_path="$(realpath "$wt_root" 2>/dev/null || true)"
fi
if [[ -z "$canonical_path" ]]; then
  canonical_path="$(cd "$wt_root" && pwd -P)"
fi

# Normalize to the runner's `worktree_resource_key` form so the coord lookup
# key matches byte-for-byte (qontinui-runner agent_worktree/mod.rs:
# worktree_resource_key): MSYS `/d/foo` -> `d:/foo`, backslashes -> slashes,
# strip trailing slash, lowercase. `realpath` under Git-Bash emits the `/d/...`
# shape, but the runner STORES `d:/...` and coord only lowercases the drive on
# lookup (it does NOT fold `/d/` -> `d:/`), so without this the key never
# matches and the guard always sees "no claim". Fail-open: on any failure the
# raw path is kept (a non-matching key just yields a null lookup -> WARN).
normalize_resource_key() {
  local p="$1"
  if [[ "$p" =~ ^/([a-zA-Z])/(.*)$ ]]; then
    p="${BASH_REMATCH[1]}:/${BASH_REMATCH[2]}"
  fi
  p="${p//\\//}"   # backslashes -> forward slashes
  p="${p%/}"        # strip a single trailing slash
  p="${p,,}"        # lowercase (matches the runner's .to_lowercase())
  printf '%s' "$p"
}
# Keep the pre-normalized basename: `coord.primary_trees.repo` stores the
# directory name verbatim (qontinui-runner fleet.rs:1882
# `repo_path.file_name()`), and the branch-provenance POST below joins to that
# table by `(repo, branch)`. normalize_resource_key() lowercases for the CLAIM
# lookup key only.
tree_repo_name="${canonical_path##*/}"
canonical_path="$(normalize_resource_key "$canonical_path" 2>/dev/null || printf '%s' "$canonical_path")"

# ---- resolve caller identity (machine_id + session_id) --------------------
machine_id=""
if [[ -n "${QONTINUI_MACHINE_ID:-}" ]]; then
  machine_id="$QONTINUI_MACHINE_ID"
elif [[ -n "${QONTINUI_AGENT_ID:-}" ]]; then
  machine_id="$QONTINUI_AGENT_ID"
fi
# machine.json carries the canonical id under `device_id` (post unified-devices);
# fall back to legacy `machine_id`. The coord owner token is keyed on the device
# UUID, so reading device_id first is what makes "held-by-us" recognize our own
# runner-registered worktree claim (mirrors the runner's read_device_id chain).
if [[ -z "$machine_id" ]] && [[ -f "$HOME/.qontinui/machine.json" ]]; then
  if command -v jq >/dev/null 2>&1; then
    machine_id="$(jq -r '.device_id // .machine_id // empty' "$HOME/.qontinui/machine.json" 2>/dev/null || true)"
  else
    machine_id="$(grep -oE '"device_id"[[:space:]]*:[[:space:]]*"[^"]+"' \
      "$HOME/.qontinui/machine.json" 2>/dev/null \
      | sed -E 's/.*:[[:space:]]*"([^"]+)".*/\1/' | head -n1 || true)"
    if [[ -z "$machine_id" ]]; then
      machine_id="$(grep -oE '"machine_id"[[:space:]]*:[[:space:]]*"[^"]+"' \
        "$HOME/.qontinui/machine.json" 2>/dev/null \
        | sed -E 's/.*:[[:space:]]*"([^"]+)".*/\1/' | head -n1 || true)"
    fi
  fi
fi
if [[ -z "$machine_id" ]] && [[ -f "$HOME/.qontinui/machine_id" ]]; then
  machine_id="$(tr -d '[:space:]' < "$HOME/.qontinui/machine_id" 2>/dev/null || true)"
fi

if [[ -z "$machine_id" ]]; then
  printf '%s: identity unknown (no $QONTINUI_AGENT_ID, machine.json, or machine_id) - guard skipped\n' \
    "qontinui-coord guard" >&2
  log_breadcrumb "ALLOW reason=no-identity key=$canonical_path"
  trap - EXIT
  exit 0
fi

# session_id distinguishes same-machine peer sessions (issue E). May be
# empty on older sessions / non-Claude callers - then we fall back to the
# machine-only comparison.
session_id="${QONTINUI_AGENT_SESSION_ID:-}"
if [[ -z "$session_id" ]] && [[ -f "$HOME/.qontinui/agent_session_id" ]]; then
  session_id="$(tr -d '[:space:]' < "$HOME/.qontinui/agent_session_id" 2>/dev/null || true)"
fi

# ---- coord URL -------------------------------------------------------------
# Resolve coord base: COORD_HTTP_URL (the stack-wide standard the runner + skills
# use) -> legacy COORD_URL -> prod default. The old `localhost:9870` default was
# unreachable in prod, so the guard silently no-op'd (fail-open) and never checked
# a real claim. Default to prod so the guard actually queries the live coord.
coord_url="${COORD_HTTP_URL:-${COORD_URL:-https://coord.qontinui.io}}"
# ws/wss -> http/https + strip a trailing /ws (runner agent_runtime parity).
coord_url="${coord_url%/ws}"
coord_url="${coord_url/#wss:/https:}"
coord_url="${coord_url/#ws:/http:}"
coord_url="${coord_url%/}"

# ---- branch-provenance observation (plan 2026-08-28, Phase 3) --------------
# ONE fail-open POST beside the claim GET above. It records the FACT that a
# branch was created/switched to in a primary/shared checkout, so coord can
# later join it to `repo_branches`/`pr_events` and answer "whose branch is this
# and did its PR ever conclude" - the archaeology (`git reflog` + `gh pr view`)
# that plan's provenance section describes doing by hand.
#
#   POST <coord>/coord/trees/branch-events
#   { "device_id", "repo", "branch", "agent_session_id"?, "created_via" }
#
# The route is BEARER-LESS and device-scoped on purpose, mirroring
# `POST /coord/trees/upsert` (the runner's tree publisher, fleet.rs:3070, which
# coord serves with no bearer - see routes.rs:2512 and its tenant_scope note).
# This hook has to work with no runner up, so there is no JWT to mint. Send no
# Authorization header.
#
# THIS IS OBSERVATION, NEVER A GATE. It adds no refuse path and no exit code.
# Every failure - no command to classify, an allocated worktree, a coord 404,
# an unreachable coord - lands in the same fail-open shape the GET arms use:
# a breadcrumb and nothing else. The session never sees an error from it.
#
# `repo` is the working-tree directory BASENAME, matching what the runner's
# publisher stores in `coord.primary_trees.repo`
# (fleet.rs:1882 `repo_path.file_name()`), so the two tables join.

# The command being guarded. The guard does not run git and is not handed the
# argv, so without this it cannot know (a) whether the op is branch-mutating at
# all and (b) which branch is being switched TO - `git rev-parse HEAD` runs
# BEFORE the checkout and would report the branch being left. Sources:
#   1. `--command <cmd>` / `--command=<cmd>`
#   2. $GIT_GUARD_COMMAND
# Absent -> NO EVENT. Per the plan's own risk note that reads as UNKNOWN, never
# as "nobody checked anything out"; the guard's legacy inline callers (the
# `hooks/README.md` shell functions) pass no command and are unchanged.
guard_command="$arg_command"
if [[ -z "$guard_command" ]]; then
  guard_command="${GIT_GUARD_COMMAND:-}"
fi

# Split a shell command into segments on UNQUOTED `&& || ; | &`, so a verb
# inside a quoted argument (`git commit -m "git checkout -b x"`) cannot be
# mistaken for the command itself.
#
# The quote model is the simple one this function has always had. A `'` or `"`
# outside a quote opens a quote that only the SAME character closes. There is
# no backslash escape, no `$(...)`/`${...}` nesting, and no comment or heredoc
# awareness. Outside a quote, each of `& | ;` and newline becomes a newline.
# Every other character, the quotes included, is copied through unchanged.
#
# The cost is linear in the command's length (plan
# `2026-09-27-command-segmenter-linear-time-and-shell-quote-model`, Phase 4).
# The previous body walked one character at a time with `${s:i:1}`. In bash
# every substring expansion re-measures the WHOLE value, so that walk was
# quadratic: 0.49 / 1.59 / 6.78 s at 10 / 20 / 40 KB on a Windows Git Bash box.
# This guard runs synchronously on the Claude Code PreToolUse path under a 15 s
# hook timeout, so a long checkout-class command timed the hook out, and a
# timed-out hook fails open. The walk now works like this:
#   * The input is cut into 64 KiB superblocks, 8 KiB blocks sliced from the
#     superblock, and 512-byte windows sliced from the block. No per-step
#     expansion touches more than one window.
#   * Inside a window, `${win%%...}` jumps straight to the next byte that can
#     change state: a quote character outside a quote, or the closing
#     character inside one. The run before it is appended whole, and an
#     unquoted run has its separators rewritten in one `${run//...}`.
#   * Output is collected per window and per block before it is joined onto
#     `out`, because `+=` copies the whole existing value.
# What remains is a constant per QUOTE character, about 20 us on that box. Two
# terms are still superlinear, and both run at memory speed: one pass over the
# whole command (a length and a copy) per 64 KiB, and one copy of `out` per 8 KiB
# block. Neither matters at any size a hook is handed.
#
# The walk runs in the C locale, so every length, offset and pattern match works
# on BYTES. That keeps the output identical to the old walk wherever the charset
# is UTF-8 or single-byte. Every character acted on is ASCII, and in UTF-8 an
# ASCII byte is never part of a multibyte character. In a UTF-8 locale on Git
# Bash neither half is safe:
#   * A 4-byte character counts as two, and a truncated sequence counts
#     differently depending on the byte after it. Slices measured apart then do
#     not add up.
#   * A pattern expansion such as `${win%%...}` round-trips the text through wide
#     characters, and that rewrites some invalid bytes, for example an encoded
#     lone surrogate.
# The one known difference from the old walk is a double-byte locale such as
# Shift-JIS, where a trail byte can be `|`. The old walk kept such a character
# whole; this one splits on the `|`. The fleet runs no such locale. When the
# caller's `LC_ALL` names a locale that is not installed, bash repeats its
# "cannot change locale" warning on stderr as the function returns. The output
# does not change.
# `scripts/tests/test_pre_checkout_split_segments.py` pins the output
# byte-for-byte against the old character walk, and pins linearity.
split_command_segments() {
  # Byte semantics for this function only; bash restores the caller's locale
  # when the function returns. Declared before anything is measured.
  local LC_ALL=C
  # NOT one `local ... len=${#s}` line: bash expands every word of the `local`
  # builtin BEFORE running it, so `${#s}` would read the (unset) GLOBAL `s` and
  # abort under `set -u`.
  local s="$1" out="" q="" sup="" blk="" win="" run="" bout="" wout=""
  # The patterns live in variables and expand UNQUOTED inside `${...}`, where
  # they stay patterns. That spares the parser a bracket of quote characters.
  local nl=$'\n' quote_suffix="[\"']*" sep='[&|;]'
  local len slen blen wl rl a b w
  len=${#s}
  for (( a = 0; a < len; a += 65536 )); do
    sup=${s:a:65536}
    slen=${#sup}
    for (( b = 0; b < slen; b += 8192 )); do
      blk=${sup:b:8192}
      blen=${#blk}
      bout=""
      for (( w = 0; w < blen; w += 512 )); do
        win=${blk:w:512}
        wl=${#win}
        wout=""
        while (( wl > 0 )); do
          if [[ -n "$q" ]]; then
            # Inside a quote: only the same quote character closes it.
            run=${win%%"$q"*}
            rl=${#run}
            if (( rl == wl )); then
              # Still open at the window's end; `q` carries into the next one.
              wout+=$run
              break
            fi
            wout+=$run$q
            q=""
          else
            # Outside a quote: copy up to the next quote character, with every
            # separator in between turned into a newline.
            run=${win%%$quote_suffix}
            rl=${#run}
            if (( rl == wl )); then
              wout+=${run//$sep/$nl}
              break
            fi
            q=${win:rl:1}
            wout+=${run//$sep/$nl}$q
          fi
          # Step past the run and the quote character that ended it. The length
          # is re-measured rather than derived, so the `rl == wl` test above
          # always compares two measurements of the same kind.
          win=${win:rl+1}
          wl=${#win}
        done
        bout+=$wout
      done
      out+=$bout
    done
  done
  printf '%s\n' "$out"
}

# Strip a trailing then a leading `"`, then a trailing then a leading `'`, from
# $2, each one independently, and store the result in the variable named by $1.
#
# It stores through `printf -v` because the old `tok="$(dequote ...)"` forked a
# subshell for every token after `git checkout`. That cost about 185 ms per token
# on a loaded Windows box, so a checkout followed by a few hundred words ran past
# the hook's 15 s timeout and the guard failed open.
#
# Each `${t%...}` / `${t#...}` runs only when it will remove a character. On no
# match, bash tries every position and re-measures the rest of the string at
# each one. That is quadratic in the token's length: one 200 KB word took 18.6 s
# on Git Bash. The `[[ ]]` tests are linear. When an expansion does run it
# removes exactly what the unconditional one did. Bash converts the text back
# from wide characters only when a pattern matched, so the result keeps the same
# bytes as before, including how a multibyte locale re-encodes it.
#
# It does not reproduce what the old `$(...)` call site did to trailing
# newlines. A token containing a newline goes through `dequote_print`, inside a
# `$(...)`, instead.
dequote_into() {
  local t="$2"
  if [[ "$t" == *\" ]]; then t="${t%\"}"; fi
  if [[ "$t" == \"* ]]; then t="${t#\"}"; fi
  if [[ "$t" == *\' ]]; then t="${t%\'}"; fi
  if [[ "$t" == \'* ]]; then t="${t#\'}"; fi
  printf -v "$1" '%s' "$t"
}

# Print $1 dequoted, for use inside `$(...)`. This keeps the old forking path,
# on purpose, for the one kind of token it cannot be taken off. The command
# substitution also rewrote the result: it dropped trailing newlines, and on
# Git Bash it drops a `\r` before each of them too. The only way a token gets a
# newline is a glob matching a filename that contains one, so this path is
# rare. Going through the same `$(...)` keeps it exact on every platform.
dequote_print() {
  local d
  dequote_into d "$1"
  printf '%s' "$d"
}

# Is $1 plausibly a BRANCH name being created/switched to (vs a commit-ish,
# a pathspec, or a flag)? Conservative: when in doubt, emit nothing.
looks_like_branch() {
  local b="$1"
  [[ -n "$b" ]] || return 1
  [[ "$b" == -* ]] && return 1
  case "$b" in
    .|..|-|HEAD|FETCH_HEAD|ORIG_HEAD|MERGE_HEAD) return 1 ;;
  esac
  # `~` `^` `:` never appear in a refname; they mark a revision expression.
  [[ "$b" == *[~^:]* ]] && return 1
  # A raw object id (`git checkout 9763836e`) detaches HEAD - not a branch.
  [[ "$b" =~ ^[0-9a-fA-F]{7,40}$ ]] && return 1
  return 0
}

# Emit the branch a `git checkout`/`git switch` segment creates or switches to,
# or nothing. Deliberately silent for every op class the shim calls
# `tree_disturb` (`checkout .`, `checkout -- <path>`, `pull`, `rebase`,
# `stash pop|apply`) and for `reset --hard`: none of those create or switch a
# branch, so none of them is a provenance event.
branch_target_from_command() {
  local seg tok verb branch
  local create_branch first_positional positionals has_pathspec suppress
  local -a toks
  while IFS= read -r seg; do
    # shellcheck disable=SC2206  # deliberate word-split of a shell segment
    toks=( $seg )
    (( ${#toks[@]} )) || continue
    local i=0
    # Leading `VAR=value` assignments (`GIT_GUARD_CWD=x git switch y`).
    while (( i < ${#toks[@]} )) && [[ "${toks[$i]}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; do
      i=$(( i + 1 ))
    done
    [[ "${toks[$i]:-}" == "git" ]] || continue
    i=$(( i + 1 ))
    # git's own global options, incl. the value-taking ones the shim's
    # classifier also skips (`-C <dir>`, `-c <k=v>`, `--git-dir`, ...).
    while (( i < ${#toks[@]} )) && [[ "${toks[$i]}" == -* ]]; do
      case "${toks[$i]}" in
        -C|-c|--git-dir|--work-tree|--namespace|--exec-path) i=$(( i + 2 )) ;;
        *) i=$(( i + 1 )) ;;
      esac
    done
    verb="${toks[$i]:-}"
    [[ "$verb" == "checkout" || "$verb" == "switch" ]] || continue
    i=$(( i + 1 ))
    branch=""
    # Scan the WHOLE post-verb segment before deciding, rather than returning
    # on the first positional token. `git checkout <branch> -- <path>` and
    # `git checkout <branch> <path>` are working-tree RESTORES: HEAD never
    # moves, so neither is a provenance event. Stopping at the first positional
    # reported the restore source as a checked-out branch - and because that
    # source is usually `main`, it manufactured a default-branch row in
    # `primary_tree_branch_events` that Phase 4's `(repo, branch)` join then
    # resolved against a concluded PR. Deciding after the scan is what makes
    # the `--` arm below actually reachable.
    create_branch=""
    first_positional=""
    positionals=0
    has_pathspec=0
    suppress=0
    while (( i < ${#toks[@]} )); do
      tok="${toks[$i]}"
      # Only a token with a quote or a newline in it can change, so only that
      # kind pays for a function call. Only a newline costs a fork.
      case "$tok" in
        *$'\n'*) tok="$(dequote_print "$tok")" ;;
        *[\"\']*) dequote_into tok "$tok" ;;
      esac
      case "$tok" in
        # A pathspec separator makes this a working-tree restore, not a
        # branch move. The guard is deliberately STRICTER than the shim here:
        # the shim's regex only matches `checkout` followed IMMEDIATELY by
        # `--`/`.`, so it classifies `git checkout main -- a` as branch_mut and
        # runs this guard unconditionally. That is why the restore reached this
        # classifier at all, on a clean tree as well as a dirty one.
        --) has_pathspec=1; break ;;
        # `--pathspec-from-file` names the paths in a file instead of inline.
        # Still a restore, and still not a branch move.
        --pathspec-from-file=*|--pathspec-file-nul) has_pathspec=1; break ;;
        --detach|--orphan=*|--patch|-p) suppress=1; break ;;
        # The create forms: the branch is the NEXT token.
        -b|-B|-c|-C|--orphan|--create|--force-create)
          create_branch="${toks[$(( i + 1 ))]:-}"
          case "$create_branch" in
            *$'\n'*) create_branch="$(dequote_print "$create_branch")" ;;
            *) dequote_into create_branch "$create_branch" ;;
          esac
          break
          ;;
        # Value-taking options that are not the branch.
        --pathspec-from-file)
          has_pathspec=1
          break
          ;;
        # Value-taking options that are not the branch. `-t`/`--track` are
        # boolean in git and their operand IS a branch create - but the local
        # branch git creates is the SHORT name (`x` from `origin/x`), which this
        # parser cannot derive without knowing the remote names. Consuming the
        # operand keeps it silent; emitting `origin/x` would write a branch that
        # no `(repo, branch)` join can resolve. A missing row is UNKNOWN, a
        # wrong row is corruption, so silence is the correct trade here.
        --conflict|--start-point|-t|--track)
          i=$(( i + 2 ))
          continue
          ;;
        -*) i=$(( i + 1 )); continue ;;
        # Shell redirections are NOT operands. `toks=( $seg )` word-splits raw
        # command text, so `>/dev/null` arrives as a plain token - and the `&`
        # split in split_command_segments leaves `2>` behind from `2>&1`.
        # Counting either as a second operand silences a real
        # `git checkout <branch> >/dev/null 2>&1`, which is a form agents write
        # constantly and which the shim forwards verbatim.
        [0-9]*'>'*|'>'*|'<'*)
          i=$(( i + 1 ))
          continue
          ;;
        *)
          positionals=$(( positionals + 1 ))
          # NOT `[[ -z .. ]] && ..`: under `set -e` that list returns non-zero
          # once a positional is already recorded, and this function is only
          # incidentally called where `-e` is suspended (`|| true`).
          if [[ -z "$first_positional" ]]; then
            first_positional="$tok"
          fi
          i=$(( i + 1 ))
          continue
          ;;
      esac
    done
    if [[ -n "$create_branch" ]]; then
      # An explicit create/force-create names the branch outright.
      branch="$create_branch"
    elif (( suppress == 0 && has_pathspec == 0 && positionals == 1 )); then
      # `git checkout <branch>` / `git switch <branch>`: exactly one operand
      # and no pathspec. Two or more operands is a restore
      # (`git checkout main src/foo.c`), so it stays silent.
      branch="$first_positional"
    else
      branch=""
    fi
    if looks_like_branch "$branch"; then
      printf '%s' "$branch"
      return 0
    fi
  done < <(split_command_segments "$1")
  return 1
}

# Minimal JSON string escaping. Refname rules forbid most of what would need
# escaping, but the path/repo halves are filesystem-derived.
json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '%s' "$s"
}

# Fires in the BACKGROUND with both fds detached, so the POST costs the session
# no wall-clock time and cannot hold the caller's stdout pipe open (the Claude
# Code shim reads this guard through a command substitution). The child writes
# its own breadcrumb, so the outcome is still recorded.
post_branch_event() {
  local url="$1" body="$2" repo="$3" branch="$4" code=""
  trap - EXIT
  code="$(curl -sS -m 3 -o /dev/null -w '%{http_code}' \
      -X POST -H 'Content-Type: application/json' \
      --data-binary "$body" "$url" 2>/dev/null)" || code=""
  log_breadcrumb "EVENT reason=branch-event-posted key=$canonical_path repo=$repo branch=$branch http=${code:-unreachable}"
}

if [[ -n "$guard_command" ]]; then
  branch_target="$(branch_target_from_command "$guard_command" || true)"
  if [[ -z "$branch_target" ]]; then
    # Not a branch create/switch (tree_disturb, `reset --hard`, a pathspec
    # restore, a detaching checkout). No event, no network call.
    log_breadcrumb "EVENT reason=branch-event-skipped-not-branch-mut key=$canonical_path"
  elif [[ "$canonical_path" == */agent-worktrees/* || "$canonical_path" == */.agent-worktrees/* ]]; then
    # A coord-ALLOCATED worktree already reports its branch through
    # `POST /agents/allocate` (`coord.agent_worktrees.branch`). Emitting here
    # too would double-count the same checkout in two tables - a correctness
    # bug, not just noise. This table is for the path that has nothing (plan
    # D5). `canonical_path` is already lowercased by normalize_resource_key.
    log_breadcrumb "EVENT reason=branch-event-skipped-allocated-worktree key=$canonical_path branch=$branch_target"
  else
    # Un-lowercased basename: `primary_trees.repo` stores exactly this
    # (fleet.rs:1882), and normalize_resource_key() lowercases only the
    # claim-lookup key.
    event_repo="${tree_repo_name:-${canonical_path##*/}}"
    event_body="{\"device_id\":\"$(json_escape "$machine_id")\""
    event_body+=",\"repo\":\"$(json_escape "$event_repo")\""
    event_body+=",\"branch\":\"$(json_escape "$branch_target")\""
    if [[ -n "$session_id" ]]; then
      event_body+=",\"agent_session_id\":\"$(json_escape "$session_id")\""
    fi
    event_body+=",\"created_via\":\"checkout_guard_observed\"}"
    {
      post_branch_event "$coord_url/coord/trees/branch-events" \
        "$event_body" "$event_repo" "$branch_target" &
    } </dev/null >/dev/null 2>&1
  fi
fi

# ---- urlencode the path ----------------------------------------------------
urlencode() {
  local s="$1" out="" c
  local i=0 len=${#s}
  while (( i < len )); do
    c="${s:$i:1}"
    case "$c" in
      [a-zA-Z0-9._~-]) out+="$c" ;;
      *) out+="$(printf '%%%02X' "'$c")" ;;
    esac
    i=$((i + 1))
  done
  printf '%s' "$out"
}
encoded_path="$(urlencode "$canonical_path")"
lookup_url="$coord_url/coord/claims/by-resource?kind=worktree&key=$encoded_path"

# ---- shared decision helper ------------------------------------------------
# Emits the breadcrumb + stderr message and exits with the mode-appropriate
# code. In warn-only mode every "conflict" still ALLOWS (exit 0).
decide_conflict() {
  local reason="$1" detail="$2" log_holder="${3:-none}"
  local logline="reason=\"$reason\" key=$canonical_path holder=$log_holder"
  if (( enforce )); then
    log_breadcrumb "BLOCK $logline enforce=on"
    cat >&2 <<EOF
qontinui-coord guard: BLOCK - $reason for $canonical_path
$detail
Local identity: machine_id=$machine_id session_id=${session_id:-<none>}
Coord lookup:   $lookup_url

Override (one-off interactive use / recovery):
    QONTINUI_COORD_GUARD=skip <git command>
EOF
    trap - EXIT
    exit 1
  else
    log_breadcrumb "WARN $logline enforce=off"
    cat >&2 <<EOF
qontinui-coord guard: WARNING (warn-only) - $reason for $canonical_path
$detail
This would be blocked once QONTINUI_COORD_GUARD_ENFORCE is set. Proceeding.
EOF
    trap - EXIT
    exit 0
  fi
}

# ---- query coord -----------------------------------------------------------
http_code=""
response_body=""
tmp_body="$(mktemp 2>/dev/null || mktemp -t coordguard)"
# shellcheck disable=SC2064
trap "rm -f '$tmp_body'; on_unexpected_exit" EXIT

if ! http_code="$(curl -sS -m 10 -o "$tmp_body" -w '%{http_code}' \
    "$lookup_url" 2>/dev/null)"; then
  printf '%s: coord unreachable at %s - guard skipped (fail-open)\n' \
    "qontinui-coord guard" "$coord_url" >&2
  rm -f "$tmp_body"
  log_breadcrumb "ALLOW reason=coord-unreachable key=$canonical_path"
  trap - EXIT
  exit 0
fi

response_body="$(cat "$tmp_body" 2>/dev/null || true)"
rm -f "$tmp_body"
trap on_unexpected_exit EXIT

if [[ "$http_code" =~ ^[45] ]]; then
  printf '%s: coord returned HTTP %s for %s - guard skipped (fail-open).\n' \
    "qontinui-coord guard" "$http_code" "$lookup_url" >&2
  log_breadcrumb "ALLOW reason=coord-http-$http_code key=$canonical_path"
  trap - EXIT
  exit 0
fi

# ---- interpret response ----------------------------------------------------
# Shapes:
#   null                       - no live claim
#   { "machine_id": "...", "session_id": "...", ... } - live claim
trimmed="$(printf '%s' "$response_body" | tr -d '[:space:]')"

if [[ "$trimmed" == "null" || -z "$trimmed" ]]; then
  decide_conflict "no Worktree claim held" \
"Acquire one before changing branches in this tree. The claim doors take a
device credential (coord will refuse anonymous claim writes; plan
2026-10-15-main-merge-claims-are-takeable-by-any-caller), staged in a 0600
header file and never on argv:
    : \"\${COORD_DEVICE_JWT:?set COORD_DEVICE_JWT to a fresh device JWT}\" && hdr=\$(mktemp) &&
    printf 'Authorization: Bearer %s\\n' \"\$COORD_DEVICE_JWT\" > \"\$hdr\" &&
    curl -X POST $coord_url/claims/acquire \\
         -H @\"\$hdr\" -H 'Content-Type: application/json' \\
         -d '{\"kind\":\"worktree\",\"resource_key\":\"$canonical_path\",\"machine_id\":\"$machine_id\"}'; rm -f \"\$hdr\"
    (mktemp creates the file 0600. A device JWT lives about 4 h. On a qontinui
    fleet box, source qontinui-claude-config's scripts/lib/coord-tenant-credential.sh
    and pass the header file \`ctc_stage_for_tenant <tenant>\` prints as -H @<file>
    in place of \$hdr. To keep the claim alive afterwards, run
    scripts/coord-claim-heartbeat.sh start --ledger <f>, then
    add --ledger <f> --kind worktree --key <path> --ttl <ttl_seconds from the acquire>.)" \
    "none"
fi

# Extract holder machine_id + session_id.
extract_field() {
  local field="$1"
  local val=""
  if command -v jq >/dev/null 2>&1; then
    val="$(printf '%s' "$response_body" | jq -r ".$field // empty" 2>/dev/null || true)"
  fi
  if [[ -z "$val" ]]; then
    val="$(printf '%s' "$response_body" \
      | grep -oE "\"$field\"[[:space:]]*:[[:space:]]*\"[^\"]+\"" \
      | sed -E "s/.*\"$field\"[[:space:]]*:[[:space:]]*\"([^\"]+)\".*/\1/" \
      | head -n1 || true)"
  fi
  printf '%s' "$val"
}
holder="$(extract_field machine_id)"
holder_session="$(extract_field session_id)"

if [[ -z "$holder" ]]; then
  printf '%s: response had no machine_id field - fail-open. Body: %s\n' \
    "qontinui-coord guard" "$response_body" >&2
  log_breadcrumb "ALLOW reason=no-holder-field key=$canonical_path"
  trap - EXIT
  exit 0
fi

# Decision matrix:
#   different machine                                  → foreign conflict
#   our machine, holder has no session OR session==ours → we hold it (allow)
#   our machine, holder session differs               → same-machine peer
if [[ "$holder" != "$machine_id" ]]; then
  decide_conflict "Worktree claim held by another machine" \
"Held by machine_id=$holder${holder_session:+ session_id=$holder_session}. The git command would race that holder." \
    "machine:$holder"
fi

if [[ -z "$holder_session" || "$holder_session" == "$session_id" ]]; then
  # We hold the claim (or a legacy machine-only claim by us).
  log_breadcrumb "ALLOW reason=held-by-us key=$canonical_path session=${session_id:-<none>}"
  trap - EXIT
  exit 0
fi

# Same machine, different session - the same-machine peer case.
decide_conflict "Worktree claim held by another session on THIS machine" \
"Held by session_id=$holder_session (machine_id=$holder, same box). A concurrent session is editing this tree." \
    "session:$holder_session"
