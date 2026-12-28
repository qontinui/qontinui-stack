#!/usr/bin/env bash
# job-started.sh -- the ACTIONS_RUNNER_HOOK_JOB_STARTED guard of Nilan's
# production-deploy runners (label qontinui-prod-deploy, the frontend's
# qontinui-prod-deploy-frontend), one per service.
#
# Plan: qontinui-dev-notes plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md
# (Phase 4, D6). Installed ROOT-OWNED by install-deploy-runner.sh, rendered once
# per runner, at /usr/local/lib/qontinui-prod-deploy/job-started-<svc>.sh, and
# named by the runner's root-owned .env and by its systemd unit.
#
# The runner runs this before the first step of every job it picks up; a
# non-zero exit fails the job, so none of the job's steps, action-container
# builds or service containers run. A repo-scoped runner takes a job from ANY
# workflow on ANY branch of its repo that names its labels, and its user can
# reach the rootful docker daemon (root-equivalent) and sudo deploy.sh. So this
# is the boundary: the job runs only when GITHUB_WORKFLOW_REF is EXACTLY
#   <repo>/.github/workflows/<deploy workflow>@refs/heads/main
# i.e. the deploy workflow's definition as it is on main. Every other branch,
# tag, pull request ref and workflow file is refused, and so is an unset value
# ("cannot check" never reads as "allowed").
#
# Why the variables can be trusted (actions/runner JobHookProvider.RunHook and
# ScriptHandler.RunAsync, the same reading as qontinui-claude-config's
# coord-trusted-job-started.sh): the hook's handler is built with an EMPTY step
# environment, so no workflow or job `env:` reaches it; the GITHUB_* variables
# come from the github context the Worker builds from GitHub's job message; the
# rest is the runner process's own environment (root-owned .env and unit). The
# `bash` that runs this is found on the runner's root-owned .path, whose
# directories install-deploy-runner.sh verifies are root-owned and unwritable.
#
# What it does NOT bound: a RE-RUN of an earlier run of that workflow on main
# carries the same GITHUB_WORKFLOW_REF, and runs that run's own (older)
# workflow definition at its own sha. GitHub allows re-runs for 30 days to
# anyone with write access. Both are main's code, inside "main is trusted";
# refusing re-runs or stale definitions (GITHUB_RUN_ATTEMPT,
# GITHUB_WORKFLOW_SHA against main's head) is the workflow's job, since this
# hook has no network.
#
# There is deliberately no knob: the allowed ref is baked into this file.
#
# Exit: 0 allowed, 1 refused.
set -euo pipefail
PATH=/usr/bin:/bin
export PATH
IFS=$' \t\n'

# -- BAKED: install-deploy-runner.sh render_hook rewrites exactly these two
# -- lines (and refuses unless each matches exactly once). Unrendered, the
# -- empty ALLOWED_WORKFLOW_REF refuses every job.
ALLOWED_WORKFLOW_REF=""
POOL_LABEL="qontinui-prod-deploy"

refuse() {
  printf '::error title=%s refused this job::%s\n' "$POOL_LABEL" "$1"
  printf '%s: REFUSED -- %s\n' "$POOL_LABEL" "$1" >&2
  printf 'This runner runs only %s. Nothing else runs here.\n' "${ALLOWED_WORKFLOW_REF:-<unrendered hook: nothing>}" >&2
  exit 1
}

[ -n "$ALLOWED_WORKFLOW_REF" ] || refuse "this hook was not rendered for a runner (ALLOWED_WORKFLOW_REF is empty)"
allowed_repo="${ALLOWED_WORKFLOW_REF%%/.github/workflows/*}"

wfref="${GITHUB_WORKFLOW_REF:-}"
repo="${GITHUB_REPOSITORY:-}"

[ -n "$wfref" ] || refuse "GITHUB_WORKFLOW_REF is unset, so the workflow cannot be checked"
[ "$wfref" = "$ALLOWED_WORKFLOW_REF" ] || refuse "GITHUB_WORKFLOW_REF is '$wfref', not $ALLOWED_WORKFLOW_REF"
[ "$repo" = "$allowed_repo" ] || refuse "GITHUB_REPOSITORY is '${repo:-<unset>}', not $allowed_repo"

printf '%s: allowed -- %s (event %s, ref %s, sha %s)\n' "$POOL_LABEL" "$wfref" \
  "${GITHUB_EVENT_NAME:-?}" "${GITHUB_REF:-?}" "${GITHUB_SHA:-?}"
exit 0
