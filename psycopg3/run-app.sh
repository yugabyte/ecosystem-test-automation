#!/bin/bash
set -e

# Runs the test suite of the YugabyteDB psycopg 3 smart driver
# (github.com/yugabyte/psycopg): the unit tests, then the load-balancing
# integration tests, which create their own clusters with yb-ctl.
# The xCluster integration tests (test_smart_driver_xcluster*.py) are not run.

DIR="psycopg"
PSYCOPG3_BRANCH="${PSYCOPG3_BRANCH:-3.3.4.x}"
VENV="$WORKSPACE/environments/psycopg3-test"
RESULTS="$WORKSPACE/artifacts/psycopg3"
REPORT_FILE="$WORKSPACE/artifacts/test_report_psycopg3.json"
OVERALL_STATUS=0

# The driver needs Python 3.10 or later.
PYTHON=""
for p in python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$p" >/dev/null 2>&1 &&
        "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
        PYTHON="$p"
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "psycopg3 tests need Python 3.10 or later, and none was found"
    exit 1
fi
echo "Using $($PYTHON --version)"

# Clone or update the repository
if [ -d "$DIR" ]; then
    echo "psycopg repository is already present"
    cd "$DIR"
    git fetch origin "$PSYCOPG3_BRANCH"
    git checkout -B "$PSYCOPG3_BRANCH" "origin/$PSYCOPG3_BRANCH"
else
    echo "Cloning the psycopg repository, branch $PSYCOPG3_BRANCH"
    git clone --branch "$PSYCOPG3_BRANCH" https://github.com/yugabyte/psycopg.git "$DIR"
    cd "$DIR"
fi
git log --oneline -1

# Setup Python virtual environment
rm -rf "$VENV"
"$PYTHON" -m venv "$VENV"
source "$VENV/bin/activate"
pip install --upgrade pip
pip install -e "./psycopg[test,pool]"

# Remove the last run's reports, so a run that writes none is reported as failed.
rm -rf "$RESULTS"
mkdir -p "$RESULTS"

# test_hung_check_does_not_block_process_exit fails with the pure-Python libpq
# wrapper: it passes the test's sys.path (which includes the repo root) to a
# child process, and the import there fails on a circular import.
echo "Running unit tests"
pytest --import-mode=importlib -p no:randomly -m yb_unit tests/yb/ \
    --deselect tests/yb/test_check_timeout.py::test_hung_check_does_not_block_process_exit \
    -o junit_family=xunit1 --junitxml="$RESULTS/unit.xml" || OVERALL_STATUS=1

# The cluster fixtures pkill every yb-master and yb-tserver on the host, so
# these tests run in their own pytest invocation.
echo "Running load-balancing integration tests"
export YB_CTL="$YUGABYTE_HOME_DIRECTORY/bin/yb-ctl"
LB_TESTS=$(ls tests/yb/test_smart_driver*.py | grep -v xcluster)
pytest --import-mode=importlib -p no:randomly -m yb $LB_TESTS \
    -o junit_family=xunit1 --junitxml="$RESULTS/lb.xml" || OVERALL_STATUS=1

deactivate

python3 "$WORKSPACE/integrations/utils/junit_to_json.py" \
    "$RESULTS/unit.xml" "$RESULTS/lb.xml" > "$REPORT_FILE"

echo "TEST REPORT -------------------------"
cat "$REPORT_FILE"
readlink -f "$REPORT_FILE"

exit $OVERALL_STATUS
