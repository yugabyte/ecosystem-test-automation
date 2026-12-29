#!/bin/bash
rm -f "$WORKSPACE"/artifacts/test_report_*.json  # driver-upgrade-agent
set -e
set -o pipefail

# Runs the upstream test suites of the Npgsql fork (github.com/yugabyte/npgsql)
# the way upstream CI (.github/workflows/build.yml) runs them, against a
# single-node YugabyteDB the stage starts and configures like upstream CI's
# PostgreSQL: test/Npgsql.Tests (without the fork's own YB* smart-driver tests,
# which the npgsql stage runs), test/Npgsql.DependencyInjection.Tests and
# test/Npgsql.PluginTests, on the lowest framework the tests target that the
# checkout's SDK builds (NPGSQL_TEST_TFM overrides it). Each test is one report row named by the
# driver-upgrade-agent baseline workbook's test_id, its NUnit full name
# (utils/trx_to_json.py).
#
# NPGSQL_BRANCH: the fork branch to test (default 9.0.2.x, the branch every
# NpgsqlYugabyteDB 9.0.x release came from). NPGSQL_REPO: owner/name of the
# GitHub repository to clone it from (default yugabyte/npgsql), or a git URL.
#
# A test whose test host crashes or hangs fails, and the rest of its suite runs
# in a new test host (utils/dotnet_resume.py).
#
# A failed test on retry_list.tsv is rerun alone, up to twice; if a rerun
# passes it is reported PASSED with metadata.flaky and does not fail the stage.
#
# Tests on skip_list.tsv are not run, except in upgrade builds (the
# driver-upgrade-agent's, run from a driver-upgrade/ branch of this repo) or
# with UPSTREAM_RUN_SKIP_LISTED=true: then they run, are reported with
# skip_listed, and their failures do not fail the stage, so a test an upgrade
# fixes shows up.

DIR="npgsql"
REPO="${NPGSQL_REPO:-yugabyte/npgsql}"
[[ "$REPO" == */*/* || "$REPO" == *:* ]] || REPO="https://github.com/$REPO.git"
BRANCH="${NPGSQL_BRANCH:-9.0.2.x}"
STAGE_DIR="$(cd "$(dirname "$0")" && pwd)"
UTILS="$WORKSPACE/integrations/utils"
OUT="$WORKSPACE/artifacts/npgsql-upstream"
REPORT_FILE="$WORKSPACE/artifacts/test_report_npgsql_upstream.json"
TOOL="upstream:npgsql"
YB="$YUGABYTE_HOME_DIRECTORY"
# Jenkins runs one cluster per agent on 127.0.0.1; a host running several side
# by side gives each its own loopback address.
YB_HOST="${YB_HOST:-127.0.0.1}"
# Outside $OUT, which is cleared before tear-down.sh can destroy a leftover cluster.
BASE="$WORKSPACE/npgsql-upstream-yb"
SUITES=(Npgsql.Tests Npgsql.DependencyInjection.Tests Npgsql.PluginTests)

# One FAILED row and exit, so a setup failure is not reported as an empty pass.
setup_failed() {
    echo "$2" > "$OUT/stack4json.log"
    cp -r "$BASE/logs" "$OUT/yugabyted-logs" 2> /dev/null || true
    cp -r "$BASE/data/yb-data/tserver/logs" "$OUT/postgres-logs" 2> /dev/null || true
    echo "[" > "$REPORT_FILE"
    python3 "$UTILS/create_json.py" --test_name "$1" --script_name "npgsql-upstream/run-app.sh" \
        --result FAILED --file_path "$OUT/stack4json.log" >> "$REPORT_FILE"
    sed -i '$ s/,$//' "$REPORT_FILE"
    echo "]" >> "$REPORT_FILE"
    echo "TEST REPORT -------------------------"
    cat "$REPORT_FILE"
    exit 1
}

rm -rf "$OUT"
mkdir -p "$OUT"

if [ -d "$DIR" ]; then
    echo "npgsql repository is already present"
    cd "$DIR"
    git remote set-url origin "$REPO"
    git fetch origin "$BRANCH"
    git checkout -B "$BRANCH" "origin/$BRANCH"
    git clean -fdxq
else
    echo "Cloning $REPO, branch $BRANCH"
    git clone --branch "$BRANCH" "$REPO" "$DIR"
    cd "$DIR"
fi
# The driver-upgrade-agent puts its checkout of the commit under test after
# this line, which must stay the only `git log --oneline -1`.
git log --oneline -1
# --- driver-upgrade-agent: test yugabyte/npgsql@27ac8e02d45d52ff1d8a9711f5f9eafa1b7d254d, not the branch.
git fetch --quiet "https://github.com/yugabyte/npgsql.git" 27ac8e02d45d52ff1d8a9711f5f9eafa1b7d254d
git checkout --quiet --detach 27ac8e02d45d52ff1d8a9711f5f9eafa1b7d254d
git log --oneline -1
# --- end driver-upgrade-agent

source "$UTILS/dotnet_setup.sh" . > "$OUT/dotnet-setup.log" 2>&1 \
    || setup_failed "dotnet_setup" "$(tail -n 40 "$OUT/dotnet-setup.log")"
# Each Npgsql major drops older frameworks (11 targets net10.0 and up), so a
# fixed default breaks the build of the next one.
TFM="${NPGSQL_TEST_TFM:-$(python3 "$UTILS/dotnet_tfm.py" test/Npgsql.Tests 2>> "$OUT/dotnet-setup.log")}" \
    || setup_failed "dotnet_tfm" "$(tail -n 40 "$OUT/dotnet-setup.log")"
dotnet_setup . "${TFM#net}" >> "$OUT/dotnet-setup.log" 2>&1 \
    || setup_failed "dotnet_setup" "$(tail -n 40 "$OUT/dotnet-setup.log")"
cat "$OUT/dotnet-setup.log"

# NuGetAudit: the branch pins packages with advisories published after it was
# released, and the build treats the audit warnings as errors. No MSBuild node
# reuse or compiler server, so nothing outlives the stage.
BUILD_ARGS=(-c Release -f "$TFM" -p:NuGetAudit=false -nodeReuse:false -p:UseSharedCompilation=false)
for s in "${SUITES[@]}"; do
    dotnet build "${BUILD_ARGS[@]}" "test/$s" > "$OUT/build-$s.log" 2>&1 \
        || setup_failed "dotnet_build" "$(tail -n 60 "$OUT/build-$s.log")"
done
# The tests' root namespace (YBNpgsql in the fork), for the where-expressions.
# `|| true`: head can SIGPIPE sed; an empty NS is caught below.
NS=$(sed -n 's/^namespace \([A-Za-z_]*\)\.Tests;.*/\1/p' test/Npgsql.Tests/TestUtil.cs | head -n 1) || true
[ -n "$NS" ] || setup_failed "namespace" "No namespace found in test/Npgsql.Tests/TestUtil.cs"

# Upstream CI's server: its test certificate, md5 and scram users, SSL-only and
# non-SSL-only users, 500 connections, scram-sha-256 password encryption.
CERTS="$OUT/certs"
mkdir -p "$CERTS"
cp .build/server.crt .build/server.key .build/ca.crt "$CERTS/"
chmod 600 "$CERTS"/*
# YB-only: yugabyted's own checks and the setup SQL log in as yugabyte.
HBA="local all all trust,host all yugabyte 127.0.0.0/8 trust"
HBA="$HBA,host all npgsql_tests_scram all scram-sha-256"
HBA="$HBA,hostssl all npgsql_tests_ssl all md5,hostnossl all npgsql_tests_ssl all reject"
HBA="$HBA,hostnossl all npgsql_tests_nossl all md5,hostssl all npgsql_tests_nossl all reject"
HBA="$HBA,host all all all md5,host replication all all md5"
PG_CONF="ssl=on,ssl_cert_file='$CERTS/server.crt',ssl_key_file='$CERTS/server.key',ssl_ca_file='$CERTS/ca.crt'"
PG_CONF="$PG_CONF,password_encryption=scram-sha-256,max_prepared_transactions=100"
# What the replication tests check for before they run.
PG_CONF="$PG_CONF,wal_level=logical,max_wal_senders=50,logical_decoding_work_mem=64kB,wal_sender_timeout=3s"
PG_CONF="$PG_CONF,synchronous_standby_names='npgsql_test_sync_standby',synchronous_commit=local"
PG_CONF="$PG_CONF,max_replication_slots=500"
# For the type-loading report after the tests.
PG_CONF="$PG_CONF,log_min_duration_statement=500"
# The cluster's own tmp_dir keeps its sockets and port locks apart from other
# clusters' on the host. YB ignores a tmp_dir over 60 characters (the socket
# path limit) and falls back to /tmp, so it is not under $WORKSPACE.
YB_TMP=$(mktemp -d /tmp/npgsql-yb.XXXXXX)
echo "$YB_TMP" > "$BASE.tmpdir"
# LISTEN/NOTIFY is off by default (NotificationTests).
COMMON_FLAGS="ysql_yb_enable_listen_notify=true,tmp_dir=$YB_TMP"
# Upstream CI's PostgreSQL has 10 slots, enough because each test drops its
# own; on YB a failed slot test can leave its slot behind, and once 10 are
# left every later replication test fails with "all replication slots are in
# use" instead of its own result. The master gflag is the cluster's limit; the
# GUC (ysql_pg_conf_csv below) must match it, or before the #33830 fix a node's
# 11th slot writes past the slot array into WalSndCtl and walsenders PANIC on a
# stuck spinlock (yugabyte-db#35660).
MASTER_FLAGS="$COMMON_FLAGS,max_replication_slots=500"
TSERVER_FLAGS="$COMMON_FLAGS,ysql_enable_auth=true,ysql_max_connections=500"
TSERVER_FLAGS="$TSERVER_FLAGS,ysql_hba_conf_csv={$HBA},ysql_pg_conf_csv={$PG_CONF}"
# YB calls a slot active for 60 s after its last use, creation included, and
# refuses to drop it meanwhile (yugabyte-db#36956). The tests drop slots at once.
TSERVER_FLAGS="$TSERVER_FLAGS,ysql_cdc_active_replication_slot_window_ms=0"
if [ "$ENABLE_CM" == "true" ]; then
    echo "Starting YugabyteDB with Connection Manager"
    TSERVER_FLAGS="$TSERVER_FLAGS,enable_ysql_conn_mgr=true,allowed_preview_flags_csv=enable_ysql_conn_mgr"
    # Connection Manager serves TLS from certs_for_client_dir, not ysql_pg_conf_csv.
    cp "$CERTS/server.crt" "$CERTS/node.$YB_HOST.crt"
    cp "$CERTS/server.key" "$CERTS/node.$YB_HOST.key"
    TSERVER_FLAGS="$TSERVER_FLAGS,use_client_to_server_encryption=true,certs_for_client_dir=$CERTS"
else
    # SCRAM-SHA-256-PLUS (SecurityTests' channel binding tests) is offered only
    # with this flag, and only without Connection Manager.
    TSERVER_FLAGS="$TSERVER_FLAGS,ysql_enable_scram_channel_binding=true"
fi

if [ "$YB_HOST" == "127.0.0.1" ]; then
    "$YB/bin/yb-ctl" destroy > /dev/null 2>&1 || true
    "$YB/bin/yugabyted" destroy > /dev/null 2>&1 || true
fi
"$YB/bin/yugabyted" destroy --base_dir "$BASE" > /dev/null 2>&1 || true
rm -rf "$BASE"
# yugabyted can exit 0 when the database failed to start; the ysqlsh wait
# below is what decides.
"$YB/bin/yugabyted" start --advertise_address="$YB_HOST" --base_dir "$BASE" --ui=false \
    --master_flags "$MASTER_FLAGS" --tserver_flags "$TSERVER_FLAGS" > "$OUT/yugabyted.log" 2>&1 \
    || setup_failed "yugabyted_start" "$(tail -n 40 "$OUT/yugabyted.log")"
up=0
for _ in $(seq 1 90); do
    err="$("$YB/bin/ysqlsh" -h "$YB_HOST" -U yugabyte -d yugabyte -c 'select 1' 2>&1 > /dev/null)" && { up=1; break; }
    sleep 2
done
[ "$up" == 1 ] || setup_failed "yugabyted_start" "ysqlsh never connected in 180s: $err"
"$YB/bin/ysqlsh" -h "$YB_HOST" -U yugabyte -d yugabyte -v ON_ERROR_STOP=1 > "$OUT/setup.log" 2>&1 <<'SQL' \
    || setup_failed "sql_setup" "$(cat "$OUT/setup.log")"
CREATE USER npgsql_tests SUPERUSER PASSWORD 'md5adf74603a5772843f53e812f03dacb02';
CREATE USER npgsql_tests_ssl SUPERUSER PASSWORD 'npgsql_tests_ssl';
CREATE USER npgsql_tests_nossl SUPERUSER PASSWORD 'npgsql_tests_nossl';
CREATE USER npgsql_tests_scram SUPERUSER PASSWORD 'npgsql_tests_scram';
CREATE DATABASE npgsql_tests OWNER npgsql_tests;
SQL
# The first LISTEN on a new cluster creates pg_yb_notifications in the
# background and fails with "please try after a few seconds" until it exists.
for _ in $(seq 1 30); do
    "$YB/bin/ysqlsh" -h "$YB_HOST" -U yugabyte -d yugabyte -c 'LISTEN warmup' > /dev/null 2>&1 && break
    sleep 2
done

RUN_SKIPPED="${UPSTREAM_RUN_SKIP_LISTED:-false}"
# The job's ECOSYS_TEST_AUTO_BRANCH_NAME, e.g. */driver-upgrade/npgsql-1a2b3c4d-1.
if [[ "${ECOSYS_TEST_AUTO_BRANCH_NAME#\*/}" == driver-upgrade/* ]]; then
    RUN_SKIPPED=true
fi
SKIPS="$OUT/skips.txt"
: > "$SKIPS"
if [ "$RUN_SKIPPED" != "true" ]; then
    python3 "$UTILS/upstream_skiplist.py" active "$STAGE_DIR/skip_list.tsv" --cm "$ENABLE_CM" | cut -f3 > "$SKIPS" \
        || setup_failed "skip_list" "utils/upstream_skiplist.py could not read $STAGE_DIR/skip_list.tsv"
    sed 's/^/Skipping /' "$SKIPS"
else
    echo "Running skip-listed tests too (UPSTREAM_RUN_SKIP_LISTED=true)"
fi
export UTILS
# An NUnit where-expression: the suite's tests minus the skipped ones.
where() {
    python3 -c '
import os, sys
sys.path.insert(0, os.environ["UTILS"])
from dotnet_resume import not_names
skips = [l.rstrip("\n") for l in open(sys.argv[1]) if l.strip()]
print("(%s) and %s" % (sys.argv[2], not_names(skips)) if skips else sys.argv[2])
' "$SKIPS" "$1"
}

# Upstream runs fixtures in parallel (assembly-level Parallelizable). One
# worker keeps one fixture's DDL from failing another's statements on YB.
WORKERS="${NPGSQL_TEST_WORKERS:-1}"
# As on upstream CI (GitHub Actions sets CI): tests that find the server
# misconfigured fail instead of being ignored (TestUtil.IgnoreExceptOnBuildServer).
export CI=true
# ConnectionTests.Unix_domain_socket looks for .s.PGSQL.<port> in
# /var/run/postgresql, /tmp and $TMP; YB's socket is in its own directory.
export TMP="$YB_TMP/.yb.$YB_HOST:5433"
# Upstream CI connects to localhost, the name in its test certificate
# (SecurityTests' VerifyFull cases check it).
TEST_HOST="$YB_HOST"
[ "$YB_HOST" == "127.0.0.1" ] && TEST_HOST=localhost
# No Multiplexing=False, unlike TestUtil.DefaultConnectionString: false is the
# default, and Npgsql 11 rejects the keyword.
export NPGSQL_TEST_DB="Host=$TEST_HOST;Port=5433;Username=npgsql_tests;Password=npgsql_tests;Database=npgsql_tests;Timeout=0;Command Timeout=0;SSL Mode=Disable"

SUITE_ARGS=()
set +e
for s in "${SUITES[@]}"; do
    base="class =~ /^$NS\\./"
    # The fork's own tests (YBLoadBalancerTests, ...) need yb-ctl clusters; the npgsql stage runs them.
    [ "$s" == "Npgsql.Tests" ] && base="$base and class !~ /^$NS\\.Tests\\.YB/"
    # NPGSQL_TEST_WHERE narrows a run by hand, e.g. "class =~ /Replication/".
    [ -n "${NPGSQL_TEST_WHERE:-}" ] && base="$base and ($NPGSQL_TEST_WHERE)"
    echo "Running test/$s ($TFM, $WORKERS worker(s))"
    # Npgsql 11's tests have no time limit of their own (9.0.2's had 30 s), so a
    # test that never finishes on YB runs until --hang-timeout.
    # NPGSQL_TEST_EACH (a regex) runs the matching tests one per test host, to
    # retry failures alone by hand.
    python3 "$UTILS/dotnet_resume.py" --out "$OUT" --name "$s" --where "$(where "$base")" --workers "$WORKERS" \
        --hang-timeout "${NPGSQL_TEST_HANG_TIMEOUT:-2m}" --source "test/$s" \
        ${NPGSQL_TEST_EACH:+--each "$NPGSQL_TEST_EACH"} \
        -- dotnet test "${BUILD_ARGS[@]}" --no-build "test/$s"
    SUITE_ARGS+=(--suite "$s" "$OUT" "$s")
done

RETRIED=()
n=0
while IFS=$'\t' read -r name group first; do
    echo "RETRY $name: $group. First error: $first"
    suite=$(python3 -c 'import sys; n = sys.argv[1]; print("Npgsql.PluginTests" if ".PluginTests." in n else "Npgsql.DependencyInjection.Tests" if ".DependencyInjection." in n else "Npgsql.Tests")' "$name")
    for attempt in 1 2; do
        n=$((n + 1))
        sleep 2
        python3 "$UTILS/dotnet_resume.py" --out "$OUT" --name "retry-$n" --no-isolate \
            --where "test == $(python3 -c 'import sys, os; sys.path.insert(0, os.environ["UTILS"]); from dotnet_resume import where_literal; print(where_literal(sys.argv[1]))' "$name")" \
            -- dotnet test "${BUILD_ARGS[@]}" --no-build "test/$suite" > /dev/null
        RETRIED+=(--retried "$OUT/retry-$n.1.trx")
        if python3 -c 'import sys, os; sys.path.insert(0, os.environ["UTILS"]); import trx_to_json as t; r = t.parse(sys.argv[1]); sys.exit(0 if r and all(x["result"] == "PASSED" for x in r.values()) else 1)' "$OUT/retry-$n.1.trx" 2> /dev/null; then
            echo "RETRY $name: attempt $attempt/2 passed alone, reported as flaky ($group)"
            break
        fi
        echo "RETRY $name: attempt $attempt/2 failed alone (retry-$n.1.log)"
    done
done < <(python3 "$UTILS/trx_to_json.py" --list-retries --retry-list "$STAGE_DIR/retry_list.tsv" "${SUITE_ARGS[@]}")
set -e

# tear-down.sh destroys the cluster and its logs; keep the PostgreSQL logs of a
# failed run (a crashed backend shows up there, not in the test output).
grep -q 'outcome="Failed"' "$OUT"/*.trx 2> /dev/null \
    && { cp -r "$BASE/data/yb-data/tserver/logs" "$OUT/postgres-logs" 2> /dev/null || true; }
# Jenkins does not keep $OUT: show a crashed backend in the console.
if [ -d "$OUT/postgres-logs" ]; then
    crashes=$(grep -rhE -A2 'terminated by signal|PANIC:|exited with exit code [2-9]' "$OUT/postgres-logs" --include='postgresql*' | tail -n 60) || true
    if [ -n "$crashes" ]; then
        echo "POSTGRES CRASHES ---------------------"
        echo "$crashes"
    fi
fi
# Npgsql loads the database's types when a data source first connects, under the
# connection string's command timeout: 1 s in CommandTests.Timeout. Show when the
# server took over 500 ms for that batch, or was still running it at the cancel.
if [ -d "$OUT/postgres-logs" ]; then
    echo "SLOW TYPE LOADING -------------------"
    python3 "$UTILS/npgsql_type_loading.py" "$OUT/postgres-logs" || true
fi
OVERALL_STATUS=0
python3 "$UTILS/trx_to_json.py" --tool "$TOOL" --skip-list "$STAGE_DIR/skip_list.tsv" \
    --retry-list "$STAGE_DIR/retry_list.tsv" --cm "$ENABLE_CM" "${SUITE_ARGS[@]}" "${RETRIED[@]}" \
    > "$REPORT_FILE" || OVERALL_STATUS=1
[ -s "$REPORT_FILE" ] || setup_failed "report" "utils/trx_to_json.py wrote no report"

python3 - "$REPORT_FILE" <<'PY'
import collections, json, sys
rows = json.load(open(sys.argv[1]))
c = collections.Counter(r["result"] for r in rows)
m = [r["metadata"] for r in rows]
print("SUMMARY: %d tests, %d passed (%d flaky), %d failed (%d skip-listed), %d crashed or hung" % (
    len(rows), c["PASSED"], sum(1 for x in m if x.get("flaky")), c["FAILED"],
    sum(1 for r in rows if r["result"] == "FAILED" and r["metadata"].get("skip_listed")),
    sum(1 for x in m if x.get("crashed"))))
failed = [r["test_name"] + (" (skip-listed)" if r["metadata"].get("skip_listed") else "")
          for r in rows if r["result"] == "FAILED"]
for name in failed[:50]:
    print("FAILED: " + name)
if len(failed) > 50:
    print("... and %d more failed tests" % (len(failed) - 50))
PY
echo "TEST REPORT -------------------------"
echo "Full report: $(readlink -f "$REPORT_FILE")"

exit $OVERALL_STATUS
