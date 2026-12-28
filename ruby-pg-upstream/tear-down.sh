#!/bin/bash
"$YUGABYTE_HOME_DIRECTORY/bin/yugabyted" destroy --base_dir "$WORKSPACE/ruby-pg-upstream-yb" >/dev/null 2>&1 || true
pkill -KILL -f "$WORKSPACE/ruby-pg-upstream-ro/" >/dev/null 2>&1 || true
