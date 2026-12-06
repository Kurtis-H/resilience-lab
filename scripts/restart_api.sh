#!/usr/bin/env bash
# Kill the booking API the hard way (SIGKILL: requests in flight die with it),
# then start it again and wait until it serves. Used by tests/test_chaos.py in
# CI, where the API was started from stack/api with its pid in stack/api.pid.
#
#   API_DIR        the API checkout (default stack/api)
#   API_PID_FILE   where its pid is (default stack/api.pid)
#   API_DB_URL     the DATABASE_URL it runs with (through the db proxy)
set -euo pipefail
API_DIR=${API_DIR:-stack/api}
API_PID_FILE=${API_PID_FILE:-stack/api.pid}
: "${API_DB_URL:?set API_DB_URL}"
kill -9 "$(cat "$API_PID_FILE")" 2>/dev/null || true
sleep 0.5
(
  cd "$API_DIR"
  DATABASE_URL="$API_DB_URL" nohup uvicorn app.main:app --host 127.0.0.1 --port 8000 >> ../api.log 2>&1 &
  echo $! > "$OLDPWD/$API_PID_FILE"
)
for _ in $(seq 1 60); do
  curl -sf http://127.0.0.1:8000/health > /dev/null && exit 0
  sleep 0.5
done
echo "the API didn't come back" >&2
exit 1
