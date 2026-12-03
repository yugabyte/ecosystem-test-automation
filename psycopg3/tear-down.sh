#!/bin/bash

rm -rf $WORKSPACE/environments/psycopg3-test

# The test fixtures destroy their clusters; this catches an aborted run.
$YUGABYTE_HOME_DIRECTORY/bin/yb-ctl destroy || true
