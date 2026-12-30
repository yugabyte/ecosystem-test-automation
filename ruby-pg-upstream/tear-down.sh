#!/bin/bash
"$YUGABYTE_HOME_DIRECTORY/bin/yugabyted" destroy --base_dir "$WORKSPACE/ruby-pg-upstream-yb" >/dev/null 2>&1 || true
RO="$WORKSPACE/ruby-pg-upstream-ro"
pkill -KILL -f "$RO/" >/dev/null 2>&1 || true
# The read-only servers' --tmp_dir under /tmp, recorded by yb_external_server.rb.
for f in "$RO"/*/tmp_dir; do
    [ -f "$f" ] || continue
    d="$(cat "$f")"
    case "$d" in /tmp/rpg-ro*) rm -rf "$d" ;; esac
done
