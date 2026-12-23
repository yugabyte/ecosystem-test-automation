#!/bin/bash
rm -f "$WORKSPACE"/artifacts/test_report_*.json  # driver-upgrade-agent
set -e

# Runs the upstream test suite of the rust-postgres fork (github.com/yugabyte/rust-postgres)
# the way upstream CI does, against YugabyteDB:
#   cargo test --all
#   cargo test --manifest-path tokio-postgres/Cargo.toml --no-default-features
#   cargo test --manifest-path tokio-postgres/Cargo.toml --all-features
# Each test is one report row named by the driver-upgrade-agent baseline
# workbook's test_id (utils/libtest_to_json.py).
#
# A failure whose error matches retry_list.tsv (an order-dependent YB bug,
# RP-G01, or a read restart on a catalog read, RP-G12) is rerun alone, up to
# twice, 2 s after the previous cargo process (both hit a session opened right
# after one that used temp objects); if a rerun passes it is reported PASSED
# with metadata.flaky and does not fail the stage.
#
# Tests on skip_list.tsv are not run, except in upgrade builds (the
# driver-upgrade-agent's, run from a driver-upgrade/ branch of this repo) or
# with UPSTREAM_RUN_SKIP_LISTED=true: then they run, are reported with
# skip_listed, and their failures do not fail the stage, so a test an upgrade
# fixes shows up.

DIR="rust-postgres"
BRANCH="${RUST_POSTGRES_UPSTREAM_BRANCH:-master}"
STAGE_DIR="$(cd "$(dirname "$0")" && pwd)"
UTILS="$WORKSPACE/integrations/utils"
OUT="$WORKSPACE/artifacts/rust-postgres-upstream"
REPORT_FILE="$WORKSPACE/artifacts/test_report_rust_postgres_upstream.json"
TOOL="upstream:rust-postgres"
YB="$YUGABYTE_HOME_DIRECTORY"

# One FAILED row and exit, so a setup failure is not reported as an empty pass.
setup_failed() {
    echo "$2" > "$OUT/stack4json.log"
    echo "[" > "$REPORT_FILE"
    python3 "$UTILS/create_json.py" --test_name "$1" --script_name "rust-postgres-upstream/run-app.sh" \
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
    echo "rust-postgres repository is already present"
    cd "$DIR"
    git fetch origin "$BRANCH"
    git checkout -B "$BRANCH" "origin/$BRANCH"
else
    echo "Cloning the rust-postgres repository, branch $BRANCH"
    git clone --branch "$BRANCH" https://github.com/yugabyte/rust-postgres.git "$DIR"
    cd "$DIR"
fi
git log --oneline -1
# --- driver-upgrade-agent: test Sfurti-yb/rust-postgres@c371c1a642c12470473d021097825cd318b36598, not the branch.
git fetch --quiet "https://github.com/Sfurti-yb/rust-postgres.git" c371c1a642c12470473d021097825cd318b36598
git checkout --quiet --detach c371c1a642c12470473d021097825cd318b36598
git log --oneline -1
# --- end driver-upgrade-agent

# Upstream CI configures its server with docker/sql_setup.sh (certificate, key,
# postgresql.conf, pg_hba.conf, then SQL through psql). Run it with a psql that
# only records the SQL, and turn the files into YugabyteDB flags, so the
# checkout's own setup (e.g. a renewed certificate) is what the tests get.
SETUP="$OUT/setup"
mkdir -p "$SETUP/bin"
printf '#!/bin/bash\ncat >> "%s/setup.sql"\n' "$SETUP" > "$SETUP/bin/psql"
chmod +x "$SETUP/bin/psql"
PGDATA="$SETUP" POSTGRES_USER=postgres PATH="$SETUP/bin:$PATH" bash docker/sql_setup.sh \
    || setup_failed "sql_setup" "docker/sql_setup.sh failed"
HBA=$(grep -v '^[[:space:]]*#' "$SETUP/pg_hba.conf" | grep -v '^[[:space:]]*$' | tr -s ' \t' ' ' | paste -sd, -)
# YB-only: yugabyted's own checks log in as yugabyte, and so does the setup SQL below.
HBA="$HBA,host all yugabyte 127.0.0.1/32 trust"

# RP-G02: LISTEN/NOTIFY is off by default and must be on for masters and tservers.
MASTER_FLAGS="ysql_yb_enable_listen_notify=true"
TSERVER_FLAGS="ysql_yb_enable_listen_notify=true,ysql_enable_auth=true,ysql_hba_conf_csv={$HBA}"
TSERVER_FLAGS="$TSERVER_FLAGS,ysql_pg_conf_csv={ssl=on,ssl_cert_file='$SETUP/server.crt',ssl_key_file='$SETUP/server.key'}"
if [ "$ENABLE_CM" == "true" ]; then
    echo "Starting YugabyteDB with Connection Manager"
    TSERVER_FLAGS="$TSERVER_FLAGS,enable_ysql_conn_mgr=true,allowed_preview_flags_csv=enable_ysql_conn_mgr"
    # Connection Manager does not use ysql_pg_conf_csv's ssl settings; it serves
    # TLS from certs_for_client_dir (node.<ip>.crt/key, ca.crt).
    CERTS="$SETUP/certs"
    mkdir -p "$CERTS"
    cp "$SETUP/server.crt" "$CERTS/node.127.0.0.1.crt"
    cp "$SETUP/server.key" "$CERTS/node.127.0.0.1.key"
    cp "$SETUP/server.crt" "$CERTS/ca.crt"
    TSERVER_FLAGS="$TSERVER_FLAGS,use_client_to_server_encryption=true,certs_for_client_dir=$CERTS"
else
    # RP-G05: SCRAM-SHA-256-PLUS is offered only with this flag (start-time only).
    # With CM on, the test that needs it is on the skip list instead.
    TSERVER_FLAGS="$TSERVER_FLAGS,ysql_enable_scram_channel_binding=true"
fi

"$YB/bin/yb-ctl" destroy || true
"$YB/bin/yugabyted" destroy || true
"$YB/bin/yugabyted" start --advertise_address=127.0.0.1 \
    --master_flags "$MASTER_FLAGS" --tserver_flags "$TSERVER_FLAGS" \
    || setup_failed "yugabyted_start" "yugabyted start failed with master_flags=$MASTER_FLAGS tserver_flags=$TSERVER_FLAGS"
sleep 10
"$YB/bin/ysqlsh" -h 127.0.0.1 -U yugabyte -d postgres -v ON_ERROR_STOP=1 -f "$SETUP/setup.sql" \
    > "$OUT/setup.log" 2>&1 || setup_failed "sql_setup_replay" "$(cat "$OUT/setup.log")"

RUN_SKIPPED="${UPSTREAM_RUN_SKIP_LISTED:-false}"
# The job's ECOSYS_TEST_AUTO_BRANCH_NAME, e.g. */driver-upgrade/rust-postgres-1a2b3c4d-1.
if [[ "${ECOSYS_TEST_AUTO_BRANCH_NAME#\*/}" == driver-upgrade/* ]]; then
    RUN_SKIPPED=true
fi
SKIP_ARGS=()
if [ "$RUN_SKIPPED" != "true" ]; then
    # --exact: libtest's --skip is a substring match otherwise.
    SKIP_ARGS=(--exact)
    while IFS=$'\t' read -r crate name test_id; do
        echo "Skipping $test_id"
        SKIP_ARGS+=(--skip "$name")
    done < <(python3 "$UTILS/upstream_skiplist.py" active "$STAGE_DIR/skip_list.tsv" --cm "$ENABLE_CM")
else
    echo "Running skip-listed tests too (UPSTREAM_RUN_SKIP_LISTED=true)"
fi

cargo metadata --no-deps --format-version 1 > "$OUT/metadata.json"

RUNS=()
run_variant() {
    local variant=$1
    shift
    echo "Running cargo test $* ($variant)"
    # `|| true` on purpose: a build failure fails the run below too, and
    # libtest_to_json.py reports it ("cargo exited N with no failing test").
    cargo test "$@" --no-run --message-format=json > "$OUT/$variant.artifacts.json" 2> "$OUT/$variant.build.log" || true
    set +e
    cargo test "$@" --no-fail-fast -- --test-threads=1 "${SKIP_ARGS[@]}" 2>&1 | tee "$OUT/$variant.log"
    local rc=${PIPESTATUS[0]}
    set -e
    RUNS+=(--run "$variant" "$OUT/$variant.artifacts.json" "$OUT/$variant.log" "$rc")

    local n=0 name group first
    while IFS=$'\t' read -r name group first; do
        echo "RETRY ($variant) $name: $group signature. First error: $first"
        for attempt in 1 2; do
            n=$((n + 1))
            sleep 2
            set +e
            cargo test "$@" --no-fail-fast -- --test-threads=1 --exact "$name" < /dev/null > "$OUT/$variant.retry.$n.log" 2>&1
            set -e
            RUNS+=(--retried "$variant" "$OUT/$variant.retry.$n.log")
            if grep -qxF "test $name ... ok" "$OUT/$variant.retry.$n.log"; then
                echo "RETRY ($variant) $name: attempt $attempt/2 passed alone, reported as flaky ($group)"
                break
            fi
            echo "RETRY ($variant) $name: attempt $attempt/2 failed alone ($variant.retry.$n.log)"
        done
    done < <(python3 "$UTILS/libtest_to_json.py" --list-retries --metadata "$OUT/metadata.json" \
        --retry-list "$STAGE_DIR/retry_list.tsv" \
        --run "$variant" "$OUT/$variant.artifacts.json" "$OUT/$variant.log" "$rc")
}

run_variant all --all
run_variant nodefault --manifest-path tokio-postgres/Cargo.toml --no-default-features
run_variant allfeat --manifest-path tokio-postgres/Cargo.toml --all-features

OVERALL_STATUS=0
python3 "$UTILS/libtest_to_json.py" --tool "$TOOL" --metadata "$OUT/metadata.json" \
    --skip-list "$STAGE_DIR/skip_list.tsv" --retry-list "$STAGE_DIR/retry_list.tsv" \
    --cm "$ENABLE_CM" "${RUNS[@]}" > "$REPORT_FILE" \
    || OVERALL_STATUS=1
[ -s "$REPORT_FILE" ] || setup_failed "report" "utils/libtest_to_json.py wrote no report"

echo "TEST REPORT -------------------------"
cat "$REPORT_FILE"
readlink -f "$REPORT_FILE"

exit $OVERALL_STATUS
