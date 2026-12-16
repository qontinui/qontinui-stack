#!/usr/bin/env bash
# DRIVER: export production's data to S3 and bring it onto Nilan.
#
#   dump.sh rds [RUN]                  pg_dump RDS (one-off Fargate task) -> S3
#   dump.sh jetstream [RUN] [--live]   tar the JetStream store off EFS -> S3
#                                      (--live: NATS still running; rehearsal only)
#   dump.sh fetch RUN                  download s3://<blob>/prodmove/RUN/ to
#                                      Nilan's /data/prod/transfer/RUN/, detached
#                                      under systemd, through presigned URLs, so
#                                      Nilan needs no AWS credential
#   dump.sh clean RUN                  delete s3://<blob>/prodmove/RUN/ (ask-first:
#                                      run it only after the restore is verified)
#
# RUN (a UTC timestamp like 20261215T180000Z) defaults to now for rds and
# jetstream and is printed; fetch and clean require it.
# Every step's wall time goes to the runbook's Phase 5 table.
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

cmd="${1:-}"; shift || true
if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then run="$1"; shift
else
  case "$cmd" in fetch|clean) die "dump.sh $cmd needs the RUN the export printed" ;; esac
  run="$(date -u +%Y%m%dT%H%M%SZ)"
fi
case "$run" in *[!0-9TZ]*) die "RUN must look like 20261215T180000Z, got $run" ;; esac
require_prod_account
t0=$(date +%s)

case "$cmd" in
  rds)
    say "run $run: dumping RDS (counts, roles, pg_dump -Fd -j 8)"
    aws_helpers dump-rds "$run"
    ;;
  jetstream)
    say "run $run: exporting the JetStream store"
    aws_helpers dump-jetstream "$run" "$@"
    ;;
  fetch)
    say "run $run: presigning s3://$BLOB_BUCKET/$PRODMOVE_PREFIX/$run/ for Nilan"
    aws_helpers presign "$BLOB_BUCKET" "$PRODMOVE_PREFIX/$run/" \
      | on_prod fetch.sh --receive "$run"
    on_prod_detached "prodmove-fetch-$run" fetch.sh "$run"
    prod_wait "prodmove-fetch-$run"
    ;;
  clean)
    aws s3 rm --recursive --only-show-errors "s3://$BLOB_BUCKET/$PRODMOVE_PREFIX/$run/"
    say "deleted s3://$BLOB_BUCKET/$PRODMOVE_PREFIX/$run/"
    ;;
  *) die "usage: dump.sh rds|jetstream|fetch|clean [RUN]" ;;
esac
say "run $run: $cmd took $(( $(date +%s) - t0 ))s"
