#!/bin/bash
rm -f "$WORKSPACE"/artifacts/test_report_*.json  # driver-upgrade-agent
set -e

# Runs the upstream spec suite of the ruby-pg fork (github.com/yugabyte/ruby-pg)
# against a single-node YugabyteDB the stage starts: rspec over every spec in
# one process, as upstream CI does, with spec/helpers.rb's own PostgreSQL
# replaced by that server (yb_external_server.rb). Each example is one report
# row named by the driver-upgrade-agent baseline workbook's test_id
# (utils/rspec_to_json.py).
#
# A Ruby crash (RPG-08, YB libpq) fails the example it happened in and the
# rest of the suite runs in a new process (rspec_resume.py).
#
# A failed test on retry_list.tsv is rerun alone, up to twice (retry.py); if a
# rerun passes it is reported PASSED with metadata.flaky and does not fail
# the stage.
#
# Tests on skip_list.tsv are not run, except in upgrade builds (the
# driver-upgrade-agent's, run from a driver-upgrade/ branch of this repo) or
# with UPSTREAM_RUN_SKIP_LISTED=true: then they run, are reported with
# skip_listed, and their failures do not fail the stage, so a test an upgrade
# fixes shows up.
#
# RUBY_PG_BRANCH (default master) is the branch tested, as in the ruby-pg
# smart-driver stage; RUBY_PG_REPO overrides the repository URL.

DIR="ruby-pg"
BRANCH="${RUBY_PG_BRANCH:-master}"
REPO="${RUBY_PG_REPO:-https://github.com/yugabyte/ruby-pg.git}"
STAGE_DIR="$(cd "$(dirname "$0")" && pwd)"
UTILS="$WORKSPACE/integrations/utils"
OUT="$WORKSPACE/artifacts/ruby-pg-upstream"
REPORT_FILE="$WORKSPACE/artifacts/test_report_ruby_pg_upstream.json"
TOOL="upstream:ruby-pg"
YB="$YUGABYTE_HOME_DIRECTORY"
# Outside $OUT, which is cleared before tear-down.sh can destroy a leftover cluster.
BASE="$WORKSPACE/ruby-pg-upstream-yb"
# The target_session_attrs specs' read-only YugabyteDB (yb_external_server.rb).
export RUBY_PG_RO_DIR="$WORKSPACE/ruby-pg-upstream-ro"

# One FAILED row and exit, so a setup failure is not reported as an empty pass.
setup_failed() {
    echo "$2" > "$OUT/stack4json.log"
    echo "[" > "$REPORT_FILE"
    python3 "$UTILS/create_json.py" --test_name "$1" --script_name "ruby-pg-upstream/run-app.sh" \
        --result FAILED --file_path "$OUT/stack4json.log" >> "$REPORT_FILE"
    sed -i '$ s/,$//' "$REPORT_FILE"
    echo "]" >> "$REPORT_FILE"
    echo "TEST REPORT -------------------------"
    cat "$REPORT_FILE"
    exit 1
}

rm -rf "$OUT"
mkdir -p "$OUT/tmp"

if [ -d "$DIR" ]; then
    echo "ruby-pg repository is already present"
    cd "$DIR"
    git remote set-url origin "$REPO"
    git fetch origin "$BRANCH"
    # -f: drops the psych pin below if an earlier run added it.
    git checkout -f -B "$BRANCH" "origin/$BRANCH"
    git clean -fdxq
else
    echo "Cloning the ruby-pg repository, branch $BRANCH"
    git clone --branch "$BRANCH" "$REPO" "$DIR"
    cd "$DIR"
fi
git log --oneline -1
# --- driver-upgrade-agent: test yugabyte/ruby-pg@3d944aa282922865309048da734f077a22ca0f1a, not the branch.
git fetch --quiet "https://github.com/yugabyte/ruby-pg.git" 3d944aa282922865309048da734f077a22ca0f1a
git checkout --quiet --detach 3d944aa282922865309048da734f077a22ca0f1a
git log --oneline -1
# --- end driver-upgrade-agent

export PATH="$PATH:/var/lib/jenkins/bin"
# On Ruby 3.0 (the Jenkins agents' system Ruby) 43 specs fail on the
# interpreter, not the driver: its mkmf builds the extension without
# PQenterPipelineMode, and the specs' Fiber scheduler helper recurses in
# Fiber.set_scheduler(nil). Below 3.1 the stage builds the Ruby the
# driver-upgrade-agent workbook baseline ran on, once per
# RUBY_PG_UPSTREAM_RUBY_DIR (not relocatable: it stays where it was built).
if ! ruby -e 'exit(Gem::Version.new(RUBY_VERSION) >= Gem::Version.new("3.1"))' 2> /dev/null; then
    export RUBY_VERSION_PIN=3.2.8
    RUBY_PREFIX="${RUBY_PG_UPSTREAM_RUBY_DIR:-$WORKSPACE/ruby-pg-upstream-ruby}/ruby-$RUBY_VERSION_PIN"
    if [ ! -f "$RUBY_PREFIX/.complete" ]; then
        echo "Building Ruby $RUBY_VERSION_PIN into $RUBY_PREFIX"
        rm -rf "$RUBY_PREFIX"
        mkdir -p "$(dirname "$RUBY_PREFIX")"
        "$STAGE_DIR/build-ruby.sh" "$RUBY_PREFIX" > "$OUT/ruby-build.log" 2>&1 \
            || setup_failed "ruby_build" "$(tail -60 "$OUT/ruby-build.log")"
        touch "$RUBY_PREFIX/.complete"
    fi
    export PATH="$RUBY_PREFIX/bin:$PATH"
    # Set for the system Ruby, they would point this one at its gems.
    unset GEM_HOME GEM_PATH
fi
echo "ruby: $(ruby -v)"
# rdoc needs psych >= 4. psych 5 no longer embeds libyaml and fails to build
# without yaml.h, which the Jenkins agents lack; psych 4 embeds it when the
# header is missing.
if ! (cd "$OUT/tmp" && ruby -rmkmf -e 'exit(find_header("yaml.h") ? 0 : 1)') > /dev/null 2>&1; then
    echo "No yaml.h: pinning psych to ~> 4.0"
    echo 'gem "psych", "~> 4.0"' >> Gemfile
fi
command -v bundle > /dev/null || gem install bundler
# Gems go to a workspace dir bundler owns. Without it, where the system gem
# dir is not writable (the Jenkins agents' RHEL ruby 3.0), bundler 2.2 builds
# each gem in /tmp and sudo-copies it into the system dir, but not where RHEL's
# rubygems looks for native extensions, so `bundle exec` then ignores every
# native gem ("extensions are not built").
bundle config set --local path "$WORKSPACE/ruby-pg-upstream-gems" > /dev/null
# `bundle check` first: an install with every gem present still contacts rubygems.org.
bundle check > "$OUT/bundle.log" 2>&1 || bundle install --jobs 4 > "$OUT/bundle.log" 2>&1 \
    || setup_failed "bundle_install" "$(tail -40 "$OUT/bundle.log")"
bundle exec rake compile -- --with-pg-config="$YB/postgres/bin/pg_config" > "$OUT/compile.log" 2>&1 \
    || setup_failed "compile" "$(tail -60 "$OUT/compile.log")"

# The suite's own server has, and these specs need:
# * TLS: the SSL specs expect an encrypted connection. With TLS on, YB's
#   default hba allows only hostssl, and the TcpGate specs connect with
#   sslmode=disable, so the hba is the helper's own (md5 line first, then trust);
# * transactional DDL: spec/helpers.rb wraps each example in BEGIN/ROLLBACK,
#   and with DDL outside the transaction (the 2025.2 default) a CREATE TABLE
#   survives the rollback and the next example's CREATE fails (RPG-02);
# * LISTEN/NOTIFY, off by default (RPG-01).
CERTS="$OUT/certs"
mkdir -p "$CERTS"
# Not YugabyteDB's bin/openssl, which may be first on PATH: it reads an
# openssl.cnf under its build host's paths and fails.
OPENSSL=/usr/bin/openssl
[ -x "$OPENSSL" ] || OPENSSL=openssl
(
    cd "$CERTS"
    "$OPENSSL" req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=ruby-pg-ca \
        -keyout ca.key -out ca.crt
    "$OPENSSL" req -newkey rsa:2048 -nodes -subj /CN=127.0.0.1 -keyout node.127.0.0.1.key -out node.csr
    printf 'subjectAltName=IP:127.0.0.1,DNS:localhost\n' > san.ext
    "$OPENSSL" x509 -req -in node.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 30 \
        -extfile san.ext -out node.127.0.0.1.crt
) > "$OUT/certs.log" 2>&1 || setup_failed "certs" "$(tail -20 "$OUT/certs.log")"
# "can work with changing IO while connection setup" connects with
# sslcert=tmp_test_specs/data/ruby-pg-ca-cert (a cert without its key, so the
# TLS attempt fails and libpq falls back to plain), a file the helper's own
# server setup writes. Without it libpq ignores sslcert and TLS succeeds.
mkdir -p tmp_test_specs/data
cp "$CERTS/ca.crt" tmp_test_specs/data/ruby-pg-ca-cert

COMMON_FLAGS="ysql_yb_enable_listen_notify=true,ysql_yb_ddl_transaction_block_enabled=true"
MASTER_FLAGS="$COMMON_FLAGS"
TSERVER_FLAGS="$COMMON_FLAGS,use_client_to_server_encryption=true,certs_for_client_dir=$CERTS"
TSERVER_FLAGS="$TSERVER_FLAGS,ysql_hba_conf_csv={host all testusermd5 ::1/128 md5,host all all all trust}"
if [ "$ENABLE_CM" == "true" ]; then
    echo "Starting YugabyteDB with Connection Manager"
    TSERVER_FLAGS="$TSERVER_FLAGS,enable_ysql_conn_mgr=true,allowed_preview_flags_csv=enable_ysql_conn_mgr"
fi

"$YB/bin/yb-ctl" destroy || true
"$YB/bin/yugabyted" destroy || true
"$YB/bin/yugabyted" destroy --base_dir "$BASE" || true
rm -rf "$BASE"
pkill -KILL -f "$RUBY_PG_RO_DIR/" || true
rm -rf "$RUBY_PG_RO_DIR"
# yugabyted can exit 0 when the database failed to start; the ysqlsh wait
# below is what decides.
"$YB/bin/yugabyted" start --advertise_address=127.0.0.1 --base_dir "$BASE" --ui=false \
    --master_flags "$MASTER_FLAGS" --tserver_flags "$TSERVER_FLAGS" > "$OUT/yugabyted.log" 2>&1 \
    || setup_failed "yugabyted_start" "$(tail -40 "$OUT/yugabyted.log")"
up=0
for _ in $(seq 1 90); do
    err="$("$YB/bin/ysqlsh" -h 127.0.0.1 -U yugabyte -c 'select 1' 2>&1 >/dev/null)" && { up=1; break; }
    sleep 2
done
if [ "$up" != 1 ]; then
    setup_failed "yugabyted_start" "ysqlsh never connected in 180s: $err
$(tr '\r' '\n' < "$OUT/yugabyted.log" | tail -8)"
fi
# The first LISTEN on a new cluster creates pg_yb_notifications in the
# background and fails with "please try after a few seconds" until it exists;
# without this the first notify specs fail on setup, not on the driver.
for _ in $(seq 1 30); do
    "$YB/bin/ysqlsh" -h 127.0.0.1 -U yugabyte -c 'LISTEN warmup' > /dev/null 2>&1 && break
    sleep 2
done

RUN_SKIPPED="${UPSTREAM_RUN_SKIP_LISTED:-false}"
# The job's ECOSYS_TEST_AUTO_BRANCH_NAME, e.g. */driver-upgrade/ruby-pg-1a2b3c4d-1.
if [[ "${ECOSYS_TEST_AUTO_BRANCH_NAME#\*/}" == driver-upgrade/* ]]; then
    RUN_SKIPPED=true
fi
# Skipped test_ids, one per line; yb_external_server.rb excludes exactly these.
SKIPS="$OUT/skips.txt"
: > "$SKIPS"
if [ "$RUN_SKIPPED" != "true" ]; then
    python3 "$UTILS/upstream_skiplist.py" active "$STAGE_DIR/skip_list.tsv" --cm "$ENABLE_CM" \
        | cut -f3 > "$SKIPS"
    sed 's/^/Skipping /' "$SKIPS"
else
    echo "Running skip-listed tests too (UPSTREAM_RUN_SKIP_LISTED=true)"
fi

# RPG-06: the socket specs build postgres://<dir with '/' as %2F>:5433/test,
# and the ':' in YSQL's socket directory (/tmp/.yb.127.0.0.1:5433) breaks
# that URI. A short link to it without ':' is the same socket.
SOCKET_LINK="$(mktemp -u /tmp/ruby-pg-sock.XXXXXX)"
ln -s /tmp/.yb.127.0.0.1:5433 "$SOCKET_LINK"
export RSPEC_UNIX_SOCKET="$SOCKET_LINK"
export PGHOST=127.0.0.1 PGPORT=5433 PGUSER=yugabyte RUBY_PG_TEST_DIR="$OUT/tmp"
export RSPEC_EXAMPLES_OUT="$OUT/examples.jsonl" RSPEC_SKIP_IDS="$SKIPS"
# Loading the driver pulls in YB's bundled libssl, whose default CA file does
# not exist, so HTTPS from the specs (Net::HTTP) fails certificate checks.
[ -f /etc/pki/tls/cert.pem ] && export SSL_CERT_FILE=/etc/pki/tls/cert.pem
RSPEC=(bundle exec rspec --require "$STAGE_DIR/yb_external_server.rb" -I lib)
set +e
# Not through tee: when rspec dies, its tcp_gate_switcher_process.rb child
# lives on holding the pipe, and the stage hangs until its timeout.
python3 "$STAGE_DIR/rspec_resume.py" "$OUT/examples.jsonl" "$OUT/rspec.log" \
    "${RSPEC[@]}" --format progress spec
rc=$?
pkill -f "$PWD/spec/helpers/tcp_gate_switcher_process.rb" 2> /dev/null
python3 "$STAGE_DIR/retry.py" "$OUT/examples.jsonl" "$STAGE_DIR/retry_list.tsv" "$OUT/retries.jsonl" \
    "${RSPEC[@]}"
pkill -f "$PWD/spec/helpers/tcp_gate_switcher_process.rb" 2> /dev/null
rm -f "$SOCKET_LINK"
set -e

OVERALL_STATUS=0
python3 "$UTILS/rspec_to_json.py" --tool "$TOOL" --skip-list "$STAGE_DIR/skip_list.tsv" --cm "$ENABLE_CM" \
    "$OUT/examples.jsonl" "$rc" "$OUT/rspec.log" "$OUT/retries.jsonl" > "$REPORT_FILE" \
    || OVERALL_STATUS=1
[ -s "$REPORT_FILE" ] || setup_failed "report" "utils/rspec_to_json.py wrote no report"

echo "TEST REPORT -------------------------"
cat "$REPORT_FILE"
readlink -f "$REPORT_FILE"

exit $OVERALL_STATUS
