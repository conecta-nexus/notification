#!/usr/bin/env bash
set -e

echo "[notification-entrypoint] Applying Alembic database migrations..."
attempt=1
until python -m alembic upgrade head; do
    if [ "$attempt" -ge 3 ]; then
        echo "[notification-entrypoint] ERROR: Alembic migrations failed after $attempt attempts." >&2
        exit 1
    fi
    echo "[notification-entrypoint] Migration attempt $attempt failed; retrying in 2s..." >&2
    attempt=$((attempt + 1))
    sleep 2
done
echo "[notification-entrypoint] Database migrations applied successfully."

exec "$@"
