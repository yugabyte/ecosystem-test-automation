#!/bin/bash
rm -f "$WORKSPACE"/artifacts/test_report_*.json  # driver-upgrade-agent
set -e
set -o pipefail

# Tests the YugabyteDB Npgsql smart driver (github.com/yugabyte/npgsql,
# NuGet NpgsqlYugabyteDB):
#  1. the fork's own smart-driver tests (test/Npgsql.Tests/YB*.cs: uniform and
#     topology-aware load balancing, read replicas, fallback, pooling), which
#     create and change their own yb-ctl clusters on 127.0.0.1-9 through
#     YBDB_PATH and read ENABLE_CM;
#  2. the C# example in driver-examples (csharp/MultithreadedTestApp): 20
#     load-balanced readers against a 3-node yb-ctl cluster while
#     csharp/toggle.sh stops node 2 and starts it again. It is built against
#     the npgsql checkout instead of the NuGet package its project pins, so both
#     parts test one build.
#
# NPGSQL_BRANCH: the fork branch to test (default 9.0.2.x, the branch every
# NpgsqlYugabyteDB 9.0.x release came from). NPGSQL_REPO: owner/name of the
# GitHub repository to clone it from (default yugabyte/npgsql), or a git URL.
# DRIVER_EXAMPLES_BRANCH: the driver-examples branch the C# example comes from
# (default main).
# NPGSQL_TEST_TFM: the framework to test on (default the lowest one the tests
# target that the checkout's SDK builds).
# YSQL_READY_TIMEOUT: seconds to wait for YSQL on the example's cluster after
# yb-ctl create (default 180).
#
# A test whose test host crashes or hangs fails, and the rest run in a new test
# host (utils/dotnet_resume.py). A failed test on retry_list.tsv is rerun
# alone, up to twice, and passes as flaky if a rerun passes. Tests on
# skip_list.tsv are not run unless UPSTREAM_RUN_SKIP_LISTED=true.

DIR="npgsql"
REPO="${NPGSQL_REPO:-yugabyte/npgsql}"
[[ "$REPO" == */*/* || "$REPO" == *:* ]] || REPO="https://github.com/$REPO.git"
BRANCH="${NPGSQL_BRANCH:-9.0.2.x}"
STAGE_DIR="$(cd "$(dirname "$0")" && pwd)"
UTILS="$WORKSPACE/integrations/utils"
OUT="$WORKSPACE/artifacts/npgsql"
REPORT_FILE="$WORKSPACE/artifacts/test_report_npgsql.json"
TOOL="Npgsql Smart Driver"
YB="$YUGABYTE_HOME_DIRECTORY"
# What the tests and the example's cluster use for bin/yb-ctl.
export YBDB_PATH="${YBDB_PATH:-$YB}"
export ENABLE_CM="${ENABLE_CM:-false}"
export UTILS
CM_FLAGS="enable_ysql_conn_mgr=true,allowed_preview_flags_csv=enable_ysql_conn_mgr"

setup_failed() {
    echo "$2" > "$OUT/stack4json.log"
    echo "[" > "$REPORT_FILE"
    python3 "$UTILS/create_json.py" --test_name "$1" --script_name "npgsql/run-app.sh" \
        --result FAILED --file_path "$OUT/stack4json.log" >> "$REPORT_FILE"
    sed -i '$ s/,$//' "$REPORT_FILE"
    echo "]" >> "$REPORT_FILE"
    echo "TEST REPORT -------------------------"
    cat "$REPORT_FILE"
    exit 1
}

rm -rf "$OUT"
mkdir -p "$OUT"
cd "$STAGE_DIR"

if [ -d "$DIR" ]; then
    echo "npgsql repository is already present"
    git -C "$DIR" remote set-url origin "$REPO"
    git -C "$DIR" fetch origin "$BRANCH"
    git -C "$DIR" checkout -B "$BRANCH" "origin/$BRANCH"
    git -C "$DIR" clean -fdxq
else
    echo "Cloning $REPO, branch $BRANCH"
    git clone --branch "$BRANCH" "$REPO" "$DIR"
fi
# The driver-upgrade-agent puts its checkout of the commit under test after
# this `git log --oneline -1`, which must stay the only one, run in $DIR.
cd "$DIR"
git log --oneline -1
# --- driver-upgrade-agent: test yugabyte/npgsql@e99ed39b2d88a327f11932e5d7bf03ed3c6ed17d, not the branch.
git fetch --quiet "https://github.com/yugabyte/npgsql.git" e99ed39b2d88a327f11932e5d7bf03ed3c6ed17d
git checkout --quiet --detach e99ed39b2d88a327f11932e5d7bf03ed3c6ed17d
git log --oneline -1
# --- end driver-upgrade-agent
cd "$STAGE_DIR"

source "$UTILS/dotnet_setup.sh" "$DIR" > "$OUT/dotnet-setup.log" 2>&1 \
    || setup_failed "dotnet_setup" "$(tail -n 40 "$OUT/dotnet-setup.log")"
# Each Npgsql major drops older frameworks (11 targets net10.0 and up), so a
# fixed default breaks the build of the next one.
TFM="${NPGSQL_TEST_TFM:-$(python3 "$UTILS/dotnet_tfm.py" "$DIR/test/Npgsql.Tests" 2>> "$OUT/dotnet-setup.log")}" \
    || setup_failed "dotnet_tfm" "$(tail -n 40 "$OUT/dotnet-setup.log")"
dotnet_setup "$DIR" "${TFM#net}" >> "$OUT/dotnet-setup.log" 2>&1 \
    || setup_failed "dotnet_setup" "$(tail -n 40 "$OUT/dotnet-setup.log")"
cat "$OUT/dotnet-setup.log"

# --- 1. The fork's smart-driver tests -------------------------------------------------
BUILD_ARGS=(-c Release -f "$TFM" -p:NuGetAudit=false -nodeReuse:false -p:UseSharedCompilation=false)
(cd "$DIR" && dotnet build "${BUILD_ARGS[@]}" test/Npgsql.Tests) > "$OUT/build.log" 2>&1 \
    || setup_failed "dotnet_build" "$(tail -n 60 "$OUT/build.log")"
# `|| true`: head can SIGPIPE sed; an empty NS is caught below.
NS=$(sed -n 's/^namespace \([A-Za-z_]*\)\.Tests;.*/\1/p' "$DIR/test/Npgsql.Tests/TestUtil.cs" | head -n 1) || true
[ -n "$NS" ] || setup_failed "namespace" "No namespace found in test/Npgsql.Tests/TestUtil.cs"

WHERE="class =~ /^$NS\\.Tests\\.YB/"
if [ "${UPSTREAM_RUN_SKIP_LISTED:-false}" != "true" ]; then
    SKIPS=$(python3 "$UTILS/upstream_skiplist.py" active "$STAGE_DIR/skip_list.tsv" --cm "$ENABLE_CM" | cut -f3) \
        || setup_failed "skip_list" "utils/upstream_skiplist.py could not read $STAGE_DIR/skip_list.tsv"
    if [ -n "$SKIPS" ]; then
        echo "$SKIPS" | sed 's/^/Skipping /'
        WHERE="($WHERE) and $(python3 -c 'import os, sys; sys.path.insert(0, os.environ["UTILS"]); from dotnet_resume import not_names; print(not_names(sys.stdin.read().split("\n")[:-1]))' <<< "$SKIPS")"
    fi
fi

echo "Running the fork's smart-driver tests (ENABLE_CM=$ENABLE_CM)"
"$YBDB_PATH/bin/yb-ctl" destroy > /dev/null 2>&1 || true
"$YB/bin/yugabyted" destroy > /dev/null 2>&1 || true
set +e
# Each test alone, in a test host of its own: they all create and destroy the
# same yb-ctl cluster, and the driver's static pools and per-host load counts
# carry over from one test to the next within a process.
(cd "$DIR" && python3 "$UTILS/dotnet_resume.py" --out "$OUT" --name yb-tests --where "$WHERE" --workers 1 \
    --each "^$NS\\.Tests\\.YB" \
    -- dotnet test "${BUILD_ARGS[@]}" --no-build test/Npgsql.Tests)
RETRIED=()
n=0
while IFS=$'\t' read -r name group first; do
    echo "RETRY $name: $group. First error: $first"
    for attempt in 1 2; do
        n=$((n + 1))
        (cd "$DIR" && python3 "$UTILS/dotnet_resume.py" --out "$OUT" --name "retry-$n" --no-isolate \
            --where "test == $(python3 -c 'import os, sys; sys.path.insert(0, os.environ["UTILS"]); from dotnet_resume import where_literal; print(where_literal(sys.argv[1]))' "$name")" \
            -- dotnet test "${BUILD_ARGS[@]}" --no-build test/Npgsql.Tests > /dev/null)
        RETRIED+=(--retried "$OUT/retry-$n.1.trx")
        if python3 -c 'import os, sys; sys.path.insert(0, os.environ["UTILS"]); import trx_to_json as t; r = t.parse(sys.argv[1]); sys.exit(0 if r and all(x["result"] == "PASSED" for x in r.values()) else 1)' "$OUT/retry-$n.1.trx" 2> /dev/null; then
            echo "RETRY $name: attempt $attempt/2 passed alone, reported as flaky ($group)"
            break
        fi
        echo "RETRY $name: attempt $attempt/2 failed alone"
    done
done < <(python3 "$UTILS/trx_to_json.py" --list-retries --retry-list "$STAGE_DIR/retry_list.tsv" \
    --suite Npgsql.Tests "$OUT" yb-tests)
set -e
"$YBDB_PATH/bin/yb-ctl" destroy > /dev/null 2>&1 || true

OVERALL_STATUS=0
python3 "$UTILS/trx_to_json.py" --tool "$TOOL" --skip-list "$STAGE_DIR/skip_list.tsv" \
    --retry-list "$STAGE_DIR/retry_list.tsv" --cm "$ENABLE_CM" --suite Npgsql.Tests "$OUT" yb-tests \
    "${RETRIED[@]}" > "$OUT/yb-tests.json" || OVERALL_STATUS=1

# --- 2. driver-examples ---------------------------------------------------------------
EXAMPLE="csharp/MultithreadedTestApp"
example_result() {
    python3 "$UTILS/create_json.py" --test_name "MultithreadedTestApp" --script_name "npgsql/$EXAMPLE" \
        --result "$1" ${2:+--file_path "$2"} >> "$OUT/examples.json"
}
example_failed() {
    printf '%s\n' "$1" > "$OUT/stack4json.log"
    example_result FAILED "$OUT/stack4json.log"
    return 1
}

run_example() {
    local branch="${DRIVER_EXAMPLES_BRANCH:-main}"
    if [ -d driver-examples ]; then
        echo "driver-examples repository is already present"
        git -C driver-examples fetch origin "$branch" && git -C driver-examples checkout -f -B "$branch" "origin/$branch"
    else
        echo "Cloning the driver-examples repository, branch $branch"
        git clone --branch "$branch" "${DRIVER_EXAMPLES_URL:-git@github.com:yugabyte/driver-examples.git}" driver-examples
    fi || { example_failed "driver-examples branch $branch could not be cloned or updated"; return 1; }
    git -C driver-examples log --oneline -1
    local app_dir="$STAGE_DIR/driver-examples/$EXAMPLE"
    local proj="$app_dir/MultithreadedTestApp/MultithreadedTestApp.csproj"
    sed -i -E "s#<PackageReference Include=\"NpgsqlYugabyteDB\"[^>]*/>#<ProjectReference Include=\"$STAGE_DIR/$DIR/src/Npgsql/Npgsql.csproj\" />#" "$proj"
    grep -q "Npgsql.csproj" "$proj" \
        || { example_failed "$proj no longer references NpgsqlYugabyteDB as this stage expects"; return 1; }
    # The example targets net8.0; Npgsql 11 supports only net10.0 and up. Build
    # it for the framework the tests use, which the driver under test supports.
    sed -i -E "s#<TargetFramework>[^<]*</TargetFramework>#<TargetFramework>$TFM</TargetFramework>#" "$proj"
    grep -q "<TargetFramework>$TFM</TargetFramework>" "$proj" \
        || { example_failed "$proj has no TargetFramework to set to $TFM"; return 1; }
    # The example's own global.json asks for SDK 8.0 with latestMinor; build
    # with the SDK the npgsql checkout needs.
    rm -f "$app_dir/global.json"
    # The project, not the .sln: the solution does not list the npgsql project, so
    # building it would build npgsql as Debug (Debug.Assert aborts the app).
    (cd "$app_dir" && dotnet build -c Release -p:NuGetAudit=false -nodeReuse:false -p:UseSharedCompilation=false \
        MultithreadedTestApp/MultithreadedTestApp.csproj) > "$OUT/example-build.log" 2>&1 \
        || { example_failed "$(tail -n 30 "$OUT/example-build.log")"; return 1; }

    local flags=()
    [ "$ENABLE_CM" == "true" ] && flags=(--tserver_flags "$CM_FLAGS")
    "$YBDB_PATH/bin/yb-ctl" destroy > /dev/null 2>&1 || true
    "$YBDB_PATH/bin/yb-ctl" create --rf 3 "${flags[@]}" > "$OUT/example-cluster.log" 2>&1 \
        || { example_failed "$(tail -n 30 "$OUT/example-cluster.log")"; return 1; }
    # yb-ctl returns before YSQL accepts connections.
    local ready_timeout="${YSQL_READY_TIMEOUT:-180}" up=0
    local deadline=$((SECONDS + ready_timeout))
    while :; do
        "$YB/bin/ysqlsh" -h 127.0.0.1 -c 'select 1' > /dev/null 2>&1 && { up=1; break; }
        [ "$SECONDS" -lt "$deadline" ] || break
        sleep 2
    done
    [ "$up" == 1 ] || { example_failed "YSQL on 127.0.0.1 did not come up in ${ready_timeout}s"; return 1; }
    # The example reads ids 1..10 from an employee table it does not create.
    # Right after create, with Connection Manager, the first DDL's backend can be
    # terminated ("terminating connection due to administrator command"), so retry.
    local made=0
    for _ in 1 2 3 4 5; do
        "$YB/bin/ysqlsh" -h 127.0.0.1 -v ON_ERROR_STOP=1 >> "$OUT/example-cluster.log" 2>&1 <<'SQL' && { made=1; break; }
CREATE TABLE IF NOT EXISTS employee (id int PRIMARY KEY, name varchar, age int, language text);
INSERT INTO employee SELECT i, 'name' || i, 20 + i, 'csharp' FROM generate_series(1, 10) i ON CONFLICT DO NOTHING;
SQL
        sleep 5
    done
    [ "$made" == 1 ] || { example_failed "$(tail -n 30 "$OUT/example-cluster.log")"; return 1; }
    local log="$OUT/MultithreadedTestApp.log" toggle_log="$OUT/toggle.log"
    # The app reads until Ctrl+C (SIGINT, which it handles). After 20 s,
    # csharp/toggle.sh stops node 2 for 60 s, starts it again and waits 60 s.
    (cd "$app_dir/MultithreadedTestApp" && exec timeout -s INT -k 30 170 \
        dotnet run -c Release --no-build < /dev/null) > "$log" 2>&1 &
    local app=$!
    sleep 20
    (cd "$STAGE_DIR/driver-examples/csharp" && exec bash ./toggle.sh 120 < /dev/null) > "$toggle_log" 2>&1 &
    local toggle=$! restarted=""
    while kill -0 "$toggle" 2> /dev/null; do
        if [ -z "$restarted" ] && grep -q "Cycle complete" "$toggle_log"; then
            restarted=$(wc -l < "$log")
        fi
        sleep 1
    done
    wait "$toggle" || echo "toggle.sh failed: $(tail -n 5 "$toggle_log")"
    restarted=${restarted:-$(wc -l < "$log")}
    wait "$app"
    "$YBDB_PATH/bin/yb-ctl" destroy > /dev/null 2>&1 || true

    # Pass: every reader kept reading after node 2 came back. Errors while node 2
    # is down are what the example shows (connections it held fail) and are
    # reported, not judged; so is how the app exits on Ctrl+C (before
    # driver-examples' csharp fix, Task.Delay's cancellation escapes unhandled).
    local reads errors late_threads
    reads=$(grep -c "Read: id=" "$log" || true)
    errors=$(grep -c "Error:" "$log" || true)
    late_threads=$(tail -n +"$((restarted + 1))" "$log" | sed -n 's/^\[Thread \([0-9]*\)\] Read: .*/\1/p' | sort -u | wc -l)
    echo "MultithreadedTestApp: $reads reads, $errors errors, $late_threads/20 threads reading after node 2 restarted"
    if [ "$late_threads" -eq 20 ]; then
        example_result PASSED
    else
        example_failed "$reads reads, $errors errors, $late_threads/20 threads reading after node 2 restarted
$(grep -m 20 "Error:" "$log")
$(tail -n 30 "$log")"
    fi
}

echo "[" > "$OUT/examples.json"
run_example || OVERALL_STATUS=1
sed -i '$ s/,$//' "$OUT/examples.json"
echo "]" >> "$OUT/examples.json"

python3 - "$OUT/yb-tests.json" "$OUT/examples.json" "$TOOL" > "$REPORT_FILE" <<'PY'
import json, sys
rows = json.load(open(sys.argv[1]))
for r in json.load(open(sys.argv[2])):
    r.setdefault("metadata", {"tool_name": sys.argv[3]})
    rows.append(r)
print(json.dumps(rows, indent=4, ensure_ascii=False))
PY

echo "TEST REPORT -------------------------"
cat "$REPORT_FILE"
readlink -f "$REPORT_FILE"

exit $OVERALL_STATUS
