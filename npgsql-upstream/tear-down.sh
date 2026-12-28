#!/bin/bash

# The stage's own cluster (run-app.sh); this catches an aborted run.
$YUGABYTE_HOME_DIRECTORY/bin/yugabyted destroy --base_dir "$WORKSPACE/npgsql-upstream-yb" || true
[ -f "$WORKSPACE/npgsql-upstream-yb.tmpdir" ] && rm -rf "$(cat "$WORKSPACE/npgsql-upstream-yb.tmpdir")" "$WORKSPACE/npgsql-upstream-yb.tmpdir"
true
