#!/usr/bin/env bash
# Asks $SITE whether every part works, and keeps one issue open for as long as something doesn't.
set -euo pipefail

TITLE="The live site has a problem"
TRIES=${TRIES:-4}
PAUSE=${PAUSE:-75}  # seconds; the site looks again at most once a minute

# Free hosting sleeps when nobody visits, and takes about a minute to wake up.
curl --silent --output /dev/null --max-time 60 --retry 5 --retry-delay 10 --retry-all-errors --fail "$SITE/healthz" || true

for try in $(seq "$TRIES"); do
  status=$(curl --silent --max-time 60 --output answer.json --write-out "%{http_code}" "$SITE/statusz") || status=000
  [ "$status" = 200 ] && break
  [ "$try" = "$TRIES" ] || sleep "$PAUSE"  # a problem that is gone by the next try isn't worth an email
done

issue=$(gh issue list --state open --author "app/github-actions" --limit 100 --json number,title \
  --jq "map(select(.title == \"$TITLE\"))[0].number // empty")

if [ "$status" = 200 ]; then
  echo "Everything works."
  if [ -n "$issue" ]; then
    gh issue close "$issue" --comment "Everything works again."
  fi
  exit
fi

problem=$(jq --raw-output .error.message answer.json 2>/dev/null) || problem=""
[ "$status" != 000 ] && [ -n "$problem" ] && [ "$problem" != null ] || problem="The site didn't answer as expected (HTTP $status)."
echo "$problem"
if [ -z "$issue" ]; then
  gh issue create --title "$TITLE" --assignee "$OWNER" --body "$problem

Admins can see more on the Status page: $SITE/#status

This issue closes by itself once a later look finds that everything works."
fi
