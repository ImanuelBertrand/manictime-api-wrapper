#!/bin/bash
set -e

export FLASK_APP="wsgi.py"

CONFIG_MODE=${FLASK_ENV:-production}
echo "Running in $CONFIG_MODE mode..."

# Exactly one worker process: the response cache (SimpleCache), the rate limits
# and the proposed-tags write lock live in process memory. A successful write
# clears the cache, which only works if every request is served by the same
# process. --threads 4 (gthread worker): a slow write (up to the 80 s budget
# below) must not block reads and /health; writes are serialised by the write
# lock in app/proposed_tags.py.
#
# A worker must never be killed between a proposed-tag write and its
# verification. Each write request waits at most 10 s for the write lock
# (LOCK_WAIT_SECONDS) and otherwise runs under an 80 s operation deadline, which
# covers the checks before the lock, too (OPERATION_BUDGET_SECONDS in
# app/proposed_tags.py; about 100 s in total): every upstream exchange
# is capped at min(10 s, time left), its response body is read only until the
# deadline (overrunning it by at most one 10 s read timeout), and a
# create/delete is only sent while 50 s remain for its read-back and rollback.
# - --timeout 120: with gthread workers this is a heartbeat of the worker's main
#   loop, not a per-request limit, so a slow request alone never gets the
#   worker killed.
# - --graceful-timeout 120: on SIGTERM (docker stop, deploy) in-flight writes
#   get 120 s to finish; docker-compose.yml's stop_grace_period (130 s) must
#   stay above it.
# If a worker is killed anyway, the open audit intent locks writes.
exec python -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 \
    --timeout 120 --graceful-timeout 120 --access-logfile - \
    --limit-request-line 4094 --limit-request-fields 50 --limit-request-field_size 4094 \
    "wsgi:app"
