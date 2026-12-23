#!/bin/bash
rm -f "$WORKSPACE"/artifacts/test_report_*.json  # driver-upgrade-agent
set -e

STAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="driver-examples"
REPORT_FILE="$WORKSPACE/artifacts/test_report_ruby-pg_tests.json"
# The ysql gem is built from this branch of the fork, not installed from rubygems.org.
RUBY_PG_BRANCH="${RUBY_PG_BRANCH:-master}"
RUBY_PG_REPO="${RUBY_PG_REPO:-https://github.com/yugabyte/ruby-pg.git}"
GEM_SRC="$WORKSPACE/ruby-pg-gem-src"

if [ -d "$DIR" ]; then
 echo "$DIR repository is already present"
else
 echo "Cloning the $DIR repository"
 git clone "git@github.com:yugabyte/$DIR.git"
fi

cd $DIR
git checkout main
git pull
cd ruby/ysql

export YBDB_PATH=$YUGABYTE_HOME_DIRECTORY
export ENABLE_CM=$ENABLE_CM

$YBDB_PATH/bin/yugabyted destroy
$YBDB_PATH/bin/yb-ctl destroy
$YBDB_PATH/bin/yb-ctl start
sleep 15
echo "Checking YugabyteDB's PG version ..."
YB_VERSION=`$YBDB_PATH/bin/ysqlsh -c "select version()"`
$YBDB_PATH/bin/yb-ctl destroy
if grep "PostgreSQL 11.2" <<< "$YB_VERSION"; then
  echo "------------ SKIPPING RUBY TESTS SINCE YBDB VERSION IS NOT SUPPORTED ----------"
  echo "[]" > "$REPORT_FILE"
  exit 0
fi

echo "which gem? $(which gem)"
echo "Gem.user_dir: $(ruby -e 'puts Gem.user_dir')"
echo "ruby version: $(ruby -v) and gem version: $(gem -v)"
echo "listing /var/lib/jenkins/bin: $(ls -l /var/lib/jenkins/bin)"
echo "PATH: $PATH"
echo "GEM_HOME: $GEM_HOME"
export PATH=$PATH:/var/lib/jenkins/bin
# ruby-pg 1.7 and later need Ruby >= 3.1 (gemspec required_ruby_version);
# the Jenkins agents' system Ruby is 3.0. Below 3.1, use the Ruby that
# ruby-pg-upstream/build-ruby.sh builds, from the same cache directory as the
# upstream stage, so an agent builds it at most once per workspace.
if ! ruby -e 'exit(Gem::Version.new(RUBY_VERSION) >= Gem::Version.new("3.1"))' 2> /dev/null; then
  export RUBY_VERSION_PIN=3.2.8
  RUBY_PREFIX="${RUBY_PG_UPSTREAM_RUBY_DIR:-$WORKSPACE/ruby-pg-upstream-ruby}/ruby-$RUBY_VERSION_PIN"
  if [ ! -f "$RUBY_PREFIX/.complete" ]; then
    echo "Building Ruby $RUBY_VERSION_PIN into $RUBY_PREFIX"
    rm -rf "$RUBY_PREFIX"
    mkdir -p "$(dirname "$RUBY_PREFIX")" "$WORKSPACE/artifacts"
    if ! "$STAGE_DIR/../ruby-pg-upstream/build-ruby.sh" "$RUBY_PREFIX" > "$WORKSPACE/artifacts/ruby-pg-ruby-build.log" 2>&1; then
      tail -60 "$WORKSPACE/artifacts/ruby-pg-ruby-build.log"
      echo "Ruby $RUBY_VERSION_PIN build failed"
      exit 1
    fi
    touch "$RUBY_PREFIX/.complete"
  fi
  export PATH="$RUBY_PREFIX/bin:$PATH"
  # Set for the system Ruby, they would point this one at its gems.
  unset GEM_HOME GEM_PATH
  echo "ruby now: $(ruby -v)"
fi
echo "Building the ysql gem from ruby-pg branch $RUBY_PG_BRANCH..."
rm -rf "$GEM_SRC"
git clone --depth 1 --branch "$RUBY_PG_BRANCH" "$RUBY_PG_REPO" "$GEM_SRC"
git -C "$GEM_SRC" log --oneline -1
# --- driver-upgrade-agent: build the gem from yugabyte/ruby-pg@f61a59da4d8f285b804b92d490180b9cf9d1d1ab, not the branch.
git -C "$GEM_SRC" fetch --quiet --depth 1 "https://github.com/yugabyte/ruby-pg.git" f61a59da4d8f285b804b92d490180b9cf9d1d1ab
git -C "$GEM_SRC" checkout --quiet --detach f61a59da4d8f285b804b92d490180b9cf9d1d1ab
git -C "$GEM_SRC" log --oneline -1
# --- end driver-upgrade-agent
(cd "$GEM_SRC" && gem build yugabytedb-ysql.gemspec)
# Any other installed version (the published one has the same number) would
# be what `require 'ysql'` loads.
gem uninstall -a -x -I yugabytedb-ysql || true
gem install "$(ls "$GEM_SRC"/yugabytedb-ysql-*.gem)" -- --with-pg-config=$YBDB_PATH/postgres/bin/pg_config
echo "Installing the concurrent gem..."
gem install concurrent-ruby
echo "Installing the pg gem..."
gem install pg -v 1.5.9 -- --with-pg-config=$YBDB_PATH/postgres/bin/pg_config

# Function to run individual test cases and capture their results
run_test() {
    local script_name=$1
    local test_case=$2

    # Run the specific test case and capture errors
    echo "Running ${script_name} ${test_case}..."
    ./${script_name} ${test_case} 2>&1 | tee "${script_name}-${test_case}.log"
    if grep "Error" "${script_name}-${test_case}.log"; then
      # Get the lines after 'Error' which is the stack trace
      sed -n '/Error/,$p' "${script_name}-${test_case}.log" > stack4json.log
      python $WORKSPACE/integrations/utils/create_json.py --test_name $test_case --script_name $script_name --result FAILED --file_path stack4json.log >> temp_report.json  
      RESULT=1
    else
      python $WORKSPACE/integrations/utils/create_json.py --test_name $test_case --script_name $script_name --result PASSED >> temp_report.json  
    fi
}

echo "[" > temp_report.json

run_test "cluster_aware_lb_test.rb" test_with_single_placement_info
run_test "cluster_aware_lb_test.rb" test_with_multiple_placement_info
run_test "fallback_options_lb_test.rb" check_basic_behavior
run_test "fallback_options_lb_test.rb" check_node_down_behavior
run_test "fallback_options_lb_test.rb" check_node_down_behavior_multi_fallback
run_test "fallback_lb_test_extended.rb" check_multi_node_down_with_url
run_test "fallback_lb_test_extended.rb" check_node_down_primary_with_url
run_test "fallback_lb_test_extended.rb" check_multi_node_down_with_props
run_test "fallback_lb_test_extended.rb" check_node_down_primary_with_props
run_test "load_balance_test.rb" basic
run_test "load_balance_test.rb" with_topology_keys
run_test "rr_cluster_aware_test.rb" all
run_test "rr_topology_aware_test.rb" all

sed -i '$ s/,$//' temp_report.json # Remove trailing comma from the last JSON object
echo "]" >> temp_report.json
sed -i 's/\t/    /g' temp_report.json # Replace tabs with spaces

# Move the temporary report to the final report file
mv temp_report.json "$REPORT_FILE"

# Display the JSON report
echo "TEST REPORT -------------------------"
cat "$REPORT_FILE"

readlink -f "$REPORT_FILE"

exit $RESULT

