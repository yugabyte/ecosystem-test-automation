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
# --- driver-upgrade-agent: build against Sfurti-yb/rust-postgres@c371c1a642c12470473d021097825cd318b36598, not the published crates.
DUT="$WORKSPACE/driver-under-test"
rm -rf "$DUT"
git clone --quiet "https://github.com/Sfurti-yb/rust-postgres.git" "$DUT"
git -C "$DUT" checkout --quiet c371c1a642c12470473d021097825cd318b36598
# The stage's `git pull` keeps local edits, so an earlier run's patch would
# still be here; start from the committed manifest and put it back on exit.
git checkout --quiet -- .
DUT_EXAMPLES="$(pwd)"
trap 'git -C "$DUT_EXAMPLES" checkout --quiet -- .' EXIT
PY=$(command -v python3 || command -v python)
"$PY" - "$DUT" Cargo.toml <<'PYEOF'
import pathlib, re, sys
dut, manifest = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
crates = {}
for toml in dut.glob("*/Cargo.toml"):
    text = toml.read_text()
    name = re.search(r'^name\s*=\s*"([^"]+)"', text, re.M)
    ver = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    if name and ver and name.group(1).startswith("yb-"):
        crates[name.group(1)] = (str(toml.parent), ver.group(1))
if not crates:
    sys.exit("driver-upgrade-agent: no yb- crates in the driver checkout")
text = manifest.read_text()
for name, (_, ver) in crates.items():
    text = re.sub(r'^(%s\s*=\s*)"[^"]*"' % re.escape(name), r'\1"=%s"' % ver, text, flags=re.M)
    text = re.sub(r'^(%s\s*=\s*\{[^}]*version\s*=\s*)"[^"]*"' % re.escape(name),
                  r'\1"=%s"' % ver, text, flags=re.M)
text = re.sub(r'\n*^\[patch\.crates-io\]\n(?:(?!\[).*\n?)*', '', text, flags=re.M)
text += "\n[patch.crates-io]\n" + "".join(
    '%s = { path = "%s" }\n' % (n, p) for n, (p, _) in sorted(crates.items()))
manifest.write_text(text)
print("driver-upgrade-agent: patched", ", ".join("%s=%s" % (n, v) for n, (_, v) in sorted(crates.items())))
PYEOF
cargo build
for c in yb-postgres yb-tokio-postgres; do
  if ! cargo tree -i "$c" --depth 0 2>/dev/null | grep -q "$DUT"; then
    echo "driver-upgrade-agent: $c did not resolve to $DUT; refusing to test the published crate"
    exit 1
  fi
done
echo "driver-upgrade-agent: examples built against Sfurti-yb/rust-postgres@c371c1a642c12470473d021097825cd318b36598"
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
