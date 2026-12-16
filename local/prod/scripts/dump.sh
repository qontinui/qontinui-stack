#!/usr/bin/env bash
# DRIVER: export production's data to S3 and bring it onto Nilan.
#
#   dump.sh rds [RUN] [--ledger-prestaged PRUN|latest]
#                                      pg_dump RDS (one-off Fargate task) -> S3.
#                                      With --ledger-prestaged, coord.git_write_ledger's
#                                      data is left out of pg_dump and only its delta
#                                      past prestage PRUN is copied (`latest`: the
#                                      newest finished prestage before RUN)
#   dump.sh prestage-ledger [RUN]      DAYS BEFORE the window, production serving:
#                                      read-only copy of coord.git_write_ledger up to
#                                      a watermark (compacted) -> S3, then fetched to
#                                      Nilan as `dump.sh fetch RUN` does
#   dump.sh jetstream [RUN] [--live]   tar the JetStream store off EFS -> S3
#                                      (--live: NATS still running; rehearsal only)
#   dump.sh fetch RUN                  download s3://<blob>/prodmove/RUN/ to
#                                      Nilan's /data/prod/transfer/RUN/, detached
#                                      under systemd, through presigned URLs, so
#                                      Nilan needs no AWS credential
#   dump.sh clean RUN                  delete s3://<blob>/prodmove/RUN/ (ask-first:
#                                      run it only after the restore is verified)
#
# RUN (a UTC timestamp like 20261215T180000Z) defaults to now for rds,
# prestage-ledger and jetstream and is printed; fetch and clean require it.
# restore.sh finds a prestage through the window run's ledger-delta/prestage_run,
# so the prestage run must be fetched and kept on Nilan until the restore is done.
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

# Download one run to Nilan (see fetch.sh).
fetch_run() {
  say "run $1: presigning s3://$BLOB_BUCKET/$PRODMOVE_PREFIX/$1/ for Nilan"
  aws_helpers presign "$BLOB_BUCKET" "$PRODMOVE_PREFIX/$1/" \
    | on_prod fetch.sh --receive "$1"
  on_prod_detached "prodmove-fetch-$1" fetch.sh "$1"
  prod_wait "prodmove-fetch-$1"
}

prestaged=""
if [ "$cmd" = rds ]; then
  while [ $# -gt 0 ]; do
    case "$1" in
      --ledger-prestaged)
        [ $# -ge 2 ] || die "--ledger-prestaged needs a prestage RUN or 'latest'"
        prestaged="$2"; shift 2
        case "$prestaged" in latest) ;; ''|*[!0-9TZ]*) die "--ledger-prestaged takes a RUN or 'latest', got $prestaged" ;; esac
        ;;
      *) die "dump.sh rds: unknown argument $1" ;;
    esac
  done
fi

require_prod_account
t0=$(date +%s)

case "$cmd" in
  rds)
    if [ -n "$prestaged" ]; then
      say "run $run: dumping RDS (counts, roles, git_write_ledger delta past prestage $prestaged, pg_dump -Fd -j 8 without the ledger's data)"
      aws_helpers dump-rds "$run" --ledger-prestaged "$prestaged"
    else
      say "run $run: dumping RDS (counts, roles, pg_dump -Fd -j 8)"
      aws_helpers dump-rds "$run"
    fi
    ;;
  prestage-ledger)
    [ $# -eq 0 ] || die "dump.sh prestage-ledger takes only a RUN"
    say "run $run: prestaging coord.git_write_ledger (read-only, production keeps serving)"
    aws_helpers prestage-ledger "$run"
    fetch_run "$run"
    say "run $run: prestage on Nilan at $PROD_ROOT/transfer/$run/ledger-prestage/; in the window: dump.sh rds RUN --ledger-prestaged $run"
    ;;
  jetstream)
    say "run $run: exporting the JetStream store"
    aws_helpers dump-jetstream "$run" "$@"
    ;;
  fetch)
    fetch_run "$run"
    ;;
  clean)
    aws s3 rm --recursive --only-show-errors "s3://$BLOB_BUCKET/$PRODMOVE_PREFIX/$run/"
    say "deleted s3://$BLOB_BUCKET/$PRODMOVE_PREFIX/$run/"
    ;;
  *) die "usage: dump.sh rds|prestage-ledger|jetstream|fetch|clean [RUN]" ;;
esac
say "run $run: $cmd took $(( $(date +%s) - t0 ))s"
