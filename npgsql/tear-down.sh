#!/bin/bash

# The tests' and the example's yb-ctl clusters; this catches an aborted run.
"${YBDB_PATH:-$YUGABYTE_HOME_DIRECTORY}/bin/yb-ctl" destroy || true
