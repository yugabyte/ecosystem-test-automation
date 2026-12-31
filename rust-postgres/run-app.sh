#!/bin/bash
rm -f "$WORKSPACE"/artifacts/test_report_*.json  # driver-upgrade-agent
set -e

DIR="driver-examples"
REPORT_FILE="$WORKSPACE/artifacts/test_report_rust_postgres.json"
OVERALL_STATUS=0

# Function to run individual test cases and capture their results
run_test() {
    local test_name=$1
    local script_name=$2
    echo "Running $test_name from $script_name..."

    # Run the specific test case and capture errors
    cargo run --bin "$test_name"  2>&1 | tee ${test_name}.log
    if ! grep "End of Example" ${test_name}.log; then
      tail -n 30 ${test_name}.log > stack4json.log
      python $WORKSPACE/integrations/utils/create_json.py --test_name $test_name --script_name $script_name --result FAILED --file_path stack4json.log >> temp_report.json
      OVERALL_STATUS=1
    else
      echo "Example $test_name completed"
      python $WORKSPACE/integrations/utils/create_json.py --test_name $test_name --script_name $script_name --result PASSED >> temp_report.json
    fi
}

if [ -d "$DIR" ]; then
 echo "driver-examples repository is already present"
 cd driver-examples
 git checkout main
 git pull
else
 echo "Cloning the driver examples repository"
 git clone git@github.com:yugabyte/driver-examples.git
 cd driver-examples
fi

cd rust/rust_ysql
# --- driver-upgrade-agent release: build the examples against the PUBLISHED crates.
git checkout --quiet -- .
DUT_EXAMPLES="$(pwd)"
trap 'git -C "$DUT_EXAMPLES" checkout --quiet -- .' EXIT
PY=$(command -v python3 || command -v python)
"$PY" - Cargo.toml <<'PYEOF'
import pathlib, re, sys
m = pathlib.Path(sys.argv[1]); text = m.read_text()
want = {'yb-postgres': '0.19.14-yb-1', 'yb-postgres-openssl': '0.5.3-yb-1', 'yb-tokio-postgres': '0.7.19-yb-1'}
for name, ver in want.items():
    text, a = re.subn(r'^(%s\s*=\s*)"[^"]*"' % re.escape(name), r'\g<1>"=%s"' % ver, text, flags=re.M)
    text, b = re.subn(r'^(%s\s*=\s*\{[^}\n]*version\s*=\s*)"[^"]*"' % re.escape(name), r'\g<1>"=%s"' % ver, text, flags=re.M)
    if not (a or b):
        text = text.replace("[dependencies]\n", '[dependencies]\n%s = "=%s"\n' % (name, ver), 1)
text = re.sub(r'\n*^\[patch\.crates-io\]\n(?:(?!\[).*\n?)*', '', text, flags=re.M)
for name, (url, branch) in {'yb-postgres-rustls': ('https://github.com/yugabyte/tokio-postgres-rustls', 'release/yb-tokio-postgres-0.7.19-yb-1')}.items():
    # Not on crates.io yet: build it from its release branch, keeping the features.
    line = re.search(r'^%s\s*=.*$' % re.escape(name), text, flags=re.M)
    feats = re.search(r'features\s*=\s*(\[[^\]]*\])', line.group(0)) if line else None
    new = '%s = { git = "%s", branch = "%s"%s }' % (
        name, url, branch, ", features = %s" % feats.group(1) if feats else "")
    text = text.replace(line.group(0), new) if line else text.replace(
        "[dependencies]\n", "[dependencies]\n%s\n" % new, 1)
m.write_text(text)
print("driver-upgrade-agent: examples pinned to", ", ".join("%s=%s" % kv for kv in sorted(want.items())),
      "; from git:", {'yb-postgres-rustls': ('https://github.com/yugabyte/tokio-postgres-rustls', 'release/yb-tokio-postgres-0.7.19-yb-1')} or "none")
PYEOF
cargo update
for pair in yb-postgres=0.19.14-yb-1 yb-postgres-openssl=0.5.3-yb-1 yb-tokio-postgres=0.7.19-yb-1; do
  c="${pair%%=*}"; v="${pair#*=}"
  got=$(cargo tree -e normal -i "$c" --depth 0 | head -1)
  if [ "$got" != "$c v$v" ]; then
    echo "driver-upgrade-agent: $c resolved to '$got', not $c v$v from crates.io; refusing to test"
    exit 1
  fi
done
for c in yb-postgres-rustls; do
  got=$(cargo tree -e normal -i "$c" --depth 0 | head -1)
  case "$got" in
    *"(https://github.com/"*) ;;
    *) echo "driver-upgrade-agent: $c resolved to '$got', not its git branch; refusing to test"; exit 1 ;;
  esac
done
if cargo tree -e normal -d | grep -q '^yb-tokio-postgres '; then
  echo "driver-upgrade-agent: two yb-tokio-postgres versions in the build; refusing to test"
  exit 1
fi
echo "driver-upgrade-agent: examples use the published crates"
# --- end driver-upgrade-agent

echo "Building the example"

cargo build

echo "Exporting environment variable YB_PATH with the value of the path of the YugabyteDB installation directory."

export YB_PATH="$YUGABYTE_HOME_DIRECTORY"
export ENABLE_CM="$ENABLE_CM"

# Initialize the JSON report
echo "[" > temp_report.json

echo "Running examples"

run_test "ybsql_load_balance" "rust-postgres/start.sh"

run_test "ybsql_fallback_example1" "rust-postgres/start.sh"

run_test "ybsql_fallback_example2" "rust-postgres/start.sh"

run_test "ybsql_fallback_example3" "rust-postgres/start.sh"

run_test "ulb_multithread" "rust-postgres/start.sh"

run_test "talb_multithread" "rust-postgres/start.sh"

# Finalize the JSON report
sed -i '$ s/,$//' temp_report.json # Remove trailing comma from the last JSON object
echo "]" >> temp_report.json
sed -i 's/\t/    /g' temp_report.json # Replace tabs with spaces

# Move the temporary report to the final report file
mv temp_report.json "$REPORT_FILE"

# Display the JSON report
echo "TEST REPORT -------------------------"
cat "$REPORT_FILE"

readlink -f "$REPORT_FILE"

# Exit with the overall status
exit $OVERALL_STATUS
