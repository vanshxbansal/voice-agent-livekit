#!/usr/bin/env bash
# Runs all tests. Queue tests use a throwaway Postgres container, never the app's database.
set -euo pipefail
cd "$(dirname "$0")/.."
name="voice-agent-test-db-$$"
docker run -d --rm --name "$name" -e POSTGRES_HOST_AUTH_METHOD=trust \
  -p 127.0.0.1::5432 postgres:17-alpine >/dev/null
trap 'docker stop "$name" >/dev/null' EXIT
port=$(docker port "$name" 5432/tcp | head -1 | sed 's/.*://')
until docker exec "$name" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 0.5; done
TEST_DATABASE_URL="postgresql://postgres@127.0.0.1:$port/postgres" .venv/bin/python -m pytest "$@"
