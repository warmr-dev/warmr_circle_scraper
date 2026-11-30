#!/bin/sh
# warmr-join.timer: join one community, then refresh up to two expired sessions.
# Both use warmr-browser. A join failure must not skip the refresh. The join's
# status wins when both fail, so an existing alert still means the join.
set -u
join_status=0
refresh_status=0
/opt/warmr/current/venv/bin/circle-leads auto-join \
  --driver cdp --account 4 --limit 1 \
  --screenshot-dir /var/lib/warmr/join-shots || join_status=$?
/opt/warmr/current/venv/bin/circle-leads refresh-session \
  --limit 2 \
  --screenshot-dir /var/lib/warmr/join-shots || refresh_status=$?
if [ "$join_status" -ne 0 ]; then
  exit "$join_status"
fi
exit "$refresh_status"
