#!/bin/sh
# Entry point: apply database migrations, then start the server.
#
# The real-time hub keeps live state (connections, live drawings, lock
# cache) in memory, so the server MUST run as a single process: one
# uvicorn worker.  Scale vertically, not with --workers.
set -eu

case "${1:-serve}" in
  serve)
    echo "Applying database migrations..."
    alembic upgrade head
    exec uvicorn app.main:app \
      --host 0.0.0.0 --port 8000 \
      --workers 1 \
      --proxy-headers --forwarded-allow-ips "${COLLAB_FORWARDED_ALLOW_IPS:-*}" \
      --ws-max-size "${COLLAB_WS_MAX_SIZE:-262144}" \
      --ws-ping-interval 20 --ws-ping-timeout 20 \
      --timeout-graceful-shutdown 10 \
      --no-server-header
    ;;
  migrate)
    exec alembic upgrade head
    ;;
  cli)
    shift
    exec python -m app.cli "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
