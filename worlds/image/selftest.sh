#!/usr/bin/env bash
# The canary test on the task image: a throwaway PostgreSQL inside the container (loopback only, data
# under /tmp) and the profiler's canary and production tests against it. Run as the image's postgres
# user with no network:
#   docker run --rm --network none --user postgres --entrypoint /worlds/image/selftest.sh <image id>
# Exit 0 only when every test ran and passed.
set -euo pipefail

bin="$(pg_config --bindir)"
data="$(mktemp -d /tmp/selftest.XXXXXX)"
trap '"$bin/pg_ctl" -D "$data/pg" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$data"' EXIT

"$bin/initdb" -D "$data/pg" -U postgres --auth=trust --no-sync >/dev/null
"$bin/pg_ctl" -D "$data/pg" -w -l "$data/log" -o "-c listen_addresses=127.0.0.1 -c unix_socket_directories=$data \
 -c fsync=off -c full_page_writes=off -c synchronous_commit=off -c log_error_verbosity=verbose" start >/dev/null

export QWORLD_REQUIRE_PG=1 QWORLD_TEST_DSN="postgresql://postgres@127.0.0.1:5432/postgres"
# Side by side on the one server: only ProductionTests touches a role, and each test has its own database.
python3 -I /worlds/tests/test_profiler.py CanaryTests & canary=$!
python3 -I /worlds/tests/test_profiler.py ProductionTests & production=$!
failed=0
wait "$canary" || failed=1
wait "$production" || failed=1
exit "$failed"
