"""Rerun each failed example that is on the retry list, alone, up to RETRIES
times, and record every attempt for utils/rspec_to_json.py, which reports a
test that passed on a rerun as PASSED with metadata.flaky.

Usage: retry.py <examples.jsonl> <retry_list.tsv> <retries.jsonl> <rspec command...>
The rspec command is everything before the example id, e.g.
`bundle exec rspec --require .../yb_external_server.rb -I lib`."""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "utils"))
import rspec_to_json  # noqa: E402
import upstream_skiplist  # noqa: E402

RETRIES = 2
# Per rerun; the example itself has RSPEC_EXAMPLE_TIMEOUT.
RERUN_TIMEOUT = 900


def failed_examples(path):
    """test_id -> the last failed example with that id."""
    out = {}
    with open(path, errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("status") == "failed":
                out[rspec_to_json.test_id(e)] = e
    return out


def rerun(cmd, example_id, out):
    """One rerun of the example alone: (status, error)."""
    if os.path.exists(out):
        os.remove(out)
    try:
        subprocess.run([*cmd, example_id], env={**os.environ, "RSPEC_EXAMPLES_OUT": out},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=RERUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "failed", "(the rerun took over %ds)" % RERUN_TIMEOUT
    try:
        with open(out) as f:
            got = [json.loads(x) for x in f if x.strip()]
    except (OSError, ValueError):
        got = []
    if not got:
        return "failed", "(the rerun reported nothing)"
    return got[-1].get("status"), got[-1].get("error") or ""


def main(argv):
    examples, listed, out, cmd = argv[1], argv[2], argv[3], argv[4:]
    hints = upstream_skiplist.load_retry(listed)
    with open(out, "a") as log:
        for tid, e in failed_examples(examples).items():
            group = upstream_skiplist.retry_group(hints, e.get("error") or "", test_id=tid)
            if not group:
                continue
            for attempt in range(1, RETRIES + 1):
                status, error = rerun(cmd, e["id"], out + ".one")
                print("RETRY %s (%s): attempt %d/%d %s" % (tid, group, attempt, RETRIES, status))
                log.write(json.dumps({"test_id": tid, "group": group, "attempt": attempt,
                                      "status": status, "error": error[:2000]}) + "\n")
                if status == "passed":
                    break
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
