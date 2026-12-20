#!/bin/bash
# Use on an isolated simulator with alerts enabled and fixtures.mjs --media.
set -eu
device=${1:?simulator UDID}
run=${2:?unique run name}
qa=$(cd "$(dirname "$0")" && pwd)
test ! -e "$run.log" || { echo "Choose a new test name"; exit 1; }

push() {
  local stage=$1 chat=$2 membership=$3 deadline=$((SECONDS + 120))
  until grep -q "^push-ready $stage" "$run.log" 2>/dev/null; do
    if (( SECONDS >= deadline )); then echo "Missing push-ready $stage" >&2; return 1; fi
    sleep 0.2
  done
  # Same fields as notifications.application.delivery.alert. No APNs request.
  xcrun simctl push "$device" dev.simplechat.mobile - <<EOF
{"aps":{"alert":{"body":"Новое сообщение"}},"kind":"message",
 "chat_id":"00000000-0000-4000-8000-000000000$chat",
 "membership_id":"00000000-0000-4000-8000-000000000$membership"}
EOF
}

(
  push current 201 301
  # Chat 200 is real but its membership is 300. Opening it here would lose
  # the user's place in 201 after a leave/rejoin.
  push stale 200 999
) &
sender=$!
trap 'kill "$sender" 2>/dev/null || true' EXIT
bash "$qa/run.sh" "$device" "$run" testNotificationRoute
wait "$sender"
