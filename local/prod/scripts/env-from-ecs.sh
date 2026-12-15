#!/usr/bin/env bash
# DRIVER: render Nilan's env files from what production runs RIGHT NOW.
#
# Reads the live task definitions of ECS services coord and web and resolves
# every secret they name (aws_helpers.py collect-env), and pipes that bundle over
# ssh to receive-env.sh on Nilan. receive-env.sh renders coord.env, web.env,
# migrator.env and compose.env under /data/prod/secrets, then proves the
# containers receive every value byte for byte (envcheck). Safe to re-run: the
# passwords generated on Nilan are kept, and the image tags and tunnel token in
# compose.env are left alone.
#
# Needs: iam-keys.sh run first (the IAM keys are placeholders in the overrides).
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

require_prod_account
say "collecting the live coord and web task definitions and their secrets"
aws_helpers collect-env coord web | on_prod receive-env.sh
