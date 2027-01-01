# The profiler task image (README "The boundary ruling"): qworld, the psql it drives and the tests that
# show no canary leaves it. local/prod/scripts/world-profile.sh builds it on the production host from a
# landed commit (context: worlds/), runs image/selftest.sh in it, then runs the profiler by the same
# image id. No credential, tenant id or DSN is baked in; the container has no network, only the
# server's unix socket.
#
# Everything in it comes from two digests: nothing is fetched by name at build time, so one commit builds
# one image. The base has the server too, so the self-test needs nothing outside the image; Python is
# copied from the official image of the same Debian release.
# released: 2026-10-21 pinned: 2026-12-31
FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70 AS python

# released: 2026-08-13 pinned: 2026-11-22
FROM pgvector/pgvector:0.8.6-pg16@sha256:ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b

COPY --from=python /usr/local/bin/ /usr/local/bin/
COPY --from=python /usr/local/lib/ /usr/local/lib/
RUN ldconfig && python3 -c "import hashlib, json, ssl, subprocess, tomllib, uuid"

WORKDIR /worlds
COPY qworld ./qworld
COPY coord ./coord
COPY tests ./tests
COPY image/selftest.sh ./image/selftest.sh
RUN python3 -m compileall -q qworld tests && chmod -R a+rX /worlds

# Overridden by both callers; a bare run prints the verbs.
ENTRYPOINT ["python3", "-m", "qworld"]
CMD ["--help"]
