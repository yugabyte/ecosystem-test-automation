"""Convert the ruby-pg upstream stage's rspec results into the test report JSON
the pipeline reads, one row per example.

Usage:
  python3 rspec_to_json.py [--tool upstream:ruby-pg] [--skip-list skip_list.tsv --cm true] \
      <examples.jsonl> <rspec exit code> [<rspec.log> [<retries.jsonl>]] > report.json

examples.jsonl has one line per finished example (ruby-pg-upstream/
yb_external_server.rb, and rspec_resume.py for an example the process
crashed in). test_name is the baseline workbook's test_id: `<spec file>::<full
description>`, the spec file being the one in the example's id (for shared
examples, the file that includes them). script_name is the spec file. An
example whose description repeats in one file is one row, FAILED if any
failed. Pending examples are left out, as the pipeline counts any result other
than PASSED as a failure.

A test on the skip list (the entries that apply with --cm) gets
metadata.skip_listed and skip_reason; its failure does not fail the run. The
stage runs skip-listed tests only in upgrade builds; otherwise they are not in
examples.jsonl at all.

retries.jsonl has one line per rerun of a failed test (retry.py). A failed
test that passed on a rerun is PASSED, with metadata.flaky (its group) and
metadata.first_error.

Exits 1 if any other test failed, rspec ran nothing, or rspec failed outside
the examples (a spec file that does not load) or with no failing example.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import upstream_skiplist  # noqa: E402

# Report size limits: a test's failure output and metadata.first_error.
MAX_ERROR_LEN = 6000
MAX_FIRST_ERROR_LEN = 2000
# Lines of the rspec log kept when rspec failed without a failing example.
LOG_TAIL = 60
OUTSIDE = "occurred outside of examples"


def spec_file(e):
    """The spec file in the example's id. file_path is where the code is,
    which for shared examples (connection_sync_spec runs connection_spec's) is
    the other file; the workbook names them by the id's."""
    i = str(e.get("id") or "")
    return (i.split("[", 1)[0] if "[" in i else str(e.get("file_path") or "")).removeprefix("./")


def test_id(e):
    return "%s::%s" % (spec_file(e), e.get("description") or e.get("id"))


class Report:
    def __init__(self, tool, skips):
        self.tool = tool
        self.skips = skips
        self.rows = {}

    def problem(self, name, text):
        self.rows[name] = {"test_name": name, "script_name": "rspec", "result": "FAILED",
                           "error_stack": text, "metadata": {"tool_name": self.tool}}

    def row(self, tid, spec):
        row = self.rows.setdefault(tid, {"test_name": tid, "script_name": spec, "result": "PASSED",
                                         "error_stack": "", "metadata": {"tool_name": self.tool}})
        if tid in self.skips:
            row["metadata"].update(skip_listed=True, skip_reason=self.skips[tid])
        return row

    def examples(self, path):
        """Add examples.jsonl's examples. Returns the number read."""
        n = 0
        try:
            f = open(path, errors="replace")
        except OSError:
            return 0
        with f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict) or e.get("status") == "pending":
                    continue
                n += 1
                r = self.row(test_id(e), spec_file(e))
                if e.get("status") == "failed":
                    r["result"] = "FAILED"
                    if e.get("crashed"):
                        r["metadata"]["crashed"] = True
                    r["error_stack"] = (r["error_stack"] + (e.get("error") or "(no message)") + "\n")[:MAX_ERROR_LEN]
        return n

    def retries(self, path):
        """Apply retry.py's reruns: a pass makes a failed test flaky."""
        try:
            with open(path, errors="replace") as f:
                tries = [json.loads(x) for x in f if x.strip()]
        except (OSError, ValueError):
            return
        for t in tries:
            r = self.rows.get(t.get("test_id"))
            if not r or r["result"] == "PASSED":
                continue
            if t.get("status") == "passed":
                r["metadata"].update(flaky=t.get("group") or "retry",
                                     first_error=r["error_stack"][:MAX_FIRST_ERROR_LEN])
                r["result"], r["error_stack"] = "PASSED", ""
            else:
                r["error_stack"] += "[retry %s, alone] %s\n" % (t.get("attempt"), t.get("error") or "(no output)")

    def failed(self):
        return any(r["result"] == "FAILED" and not r["metadata"].get("skip_listed")
                   for r in self.rows.values())

    def json(self):
        return json.dumps(sorted(self.rows.values(), key=lambda r: r["test_name"]),
                          indent=4, ensure_ascii=False)


def tail(path, n=LOG_TAIL):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except (OSError, TypeError):
        return ""


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--tool", default="upstream:ruby-pg")
    p.add_argument("--skip-list")
    p.add_argument("--cm", default="false")
    p.add_argument("examples")
    p.add_argument("code", type=int)
    p.add_argument("log", nargs="?")
    p.add_argument("retries", nargs="?")
    args = p.parse_args(argv)

    skips = {}
    if args.skip_list:
        cm = args.cm.lower() == "true"
        skips = {r["test_id"]: r["reason"]
                 for r in upstream_skiplist.active(upstream_skiplist.load(args.skip_list), cm)}
    report = Report(args.tool, skips)
    ran = report.examples(args.examples)
    if args.retries:
        report.retries(args.retries)

    log = tail(args.log, n=10 ** 6) if args.log else ""
    failed = False
    if not ran:
        report.problem("rspec", "rspec exited %d and ran no example.\n%s" % (args.code, tail(args.log)))
        failed = True
    elif OUTSIDE in log:
        # A spec file that does not load: its examples are missing, not failed.
        i = log.rfind("An error occurred while loading")
        report.problem("rspec (outside examples)", log[i if i >= 0 else -4000:][:MAX_ERROR_LEN])
        failed = True
    elif args.code != 0 and not any(r["result"] == "FAILED" or "flaky" in r["metadata"]
                                    for r in report.rows.values()):
        report.problem("rspec", "rspec exited %d with no failing example.\n%s" % (args.code, tail(args.log)))
        failed = True
    print(report.json())
    return 1 if failed or report.failed() else 0


if __name__ == "__main__":
    sys.exit(main())
